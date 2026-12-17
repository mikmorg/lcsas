"""Tier 3, the Python reader: restic repository restore, the last resort.

This module implements a *complete* restic repository reader using only
Python 3 standard-library primitives (plus the vendored ``_aes_pure``,
``_aes_fast`` and ``_zstd_pure`` modules).  It exists so that data can be restored even when the
``rustic`` and ``restic`` binaries cannot execute — e.g., on a future
CPU architecture or after ABI changes have rendered all bundled native
tools unusable.

**Performance:** AES-256-CTR runs through a native OpenSSL when one is
safe and proven correct (``_aes_fast``: the ``libcrypto`` library via
ctypes, or the ``openssl`` command when the caller allows it), else
through the pure-Python code at about 0.15 MB/s.  With native AES the
pure-Python zstd decoder (about 1.2 MB/s of text) and Poly1305 (about
14 MB/s) set the pace; with pure AES, AES does (about 2 hours per GB).

Crypto stack (all self-contained — no pip packages required):

    ========================  ================================
    Primitive                 Source
    ========================  ================================
    scrypt (KDF)              ``hashlib.scrypt``, else the pure
                              ``_scrypt_pure`` below (#1065)
    AES-256-CTR               ``lcsas.restore._aes_fast`` (native
                              OpenSSL if usable, else ``_aes_pure``)
    AES-128-ECB (Poly1305)    ``lcsas.restore._aes_pure``
    Poly1305-AES (MAC)        Implemented below
    SHA-256                   ``hashlib`` (stdlib)
    zstd decompression        ``zstandard`` if importable, else
                              ``lcsas.restore._zstd_pure``
    ========================  ================================

Usage::

    from lcsas.restore.restic_fallback import PurePythonRestorer

    restorer = PurePythonRestorer(
        repo_path=Path("/mnt/restore_cache"),
        password_file=Path("/keys/family.key"),
    )
    restorer.restore(target=Path("/home/user/restored"))

See ``docs/RESTIC_FORMAT_SPEC.md`` for the full format reference.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import hashlib
import json
import ntpath
import os
import re
import stat
import struct
import sys
import time
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from lcsas.restore._aes_fast import FastAesCtr
from lcsas.restore._aes_pure import (
    aes_ctr,
    aes_encrypt_block,
    key_schedule,
)
from lcsas.restore._disc_search import (
    _DISK_FULL_ERRNOS,
    SKIPPED_ATTR,
    DiscSearch,
    _visible,
)

# Re-exported: callers import these from here.
from lcsas.restore._disc_search import (
    EXIT_READER_QUIT as EXIT_READER_QUIT,
)
from lcsas.restore._disc_search import (
    RestoreAbortedError as RestoreAbortedError,
)


def visible_text(text: str) -> str:
    """*text* with control characters shown as escapes, as the reader
    prints names from a snapshot (#781).  Public for the owner side,
    which prints snapshot paths and hostnames too (#1191)."""
    return _visible(text)

# ── Progress reporting tunables ──────────────────────────────────
#
# Tier-3 restore is slow (a few MB/s at best).  An heir watching a quiet
# terminal can't tell "frozen" from "still working", so we emit a
# periodic status line whenever EITHER threshold is reached:
#
#   * _PROGRESS_FILES_INTERVAL files have been restored since last emit, OR
#   * _PROGRESS_BYTES_INTERVAL bytes have been written since last emit.
#
# These are module-level so tests can monkeypatch them down to fire
# on a tiny synthetic repository.  Set environment variable LCSAS_PROGRESS=0
# to silence progress output entirely.
_PROGRESS_FILES_INTERVAL = 50
_PROGRESS_BYTES_INTERVAL = 64 * 1024 * 1024  # 64 MiB
# #967: and by time, checked after every blob, so a slow restore is
# never silent (the reviewer saw 9 MB in 75 s with no line): the first
# line once _PROGRESS_FIRST_SECONDS have passed, then one every
# _PROGRESS_SECONDS, each with the time left at the rate so far.
_PROGRESS_FIRST_SECONDS = 5.0
_PROGRESS_SECONDS = 30.0
#: The pure-Python AES's speed, for the estimate said before the
#: restore starts (#967).  The progress lines measure the real rate.
_PURE_AES_BYTES_PER_SECOND = 0.15 * 1024 * 1024


def _node_size(node: dict[str, Any]) -> int:
    """A file node's size in bytes (0 when it has none or a bad one)."""
    size = node.get("size")
    return size if isinstance(size, int) and size > 0 else 0


# ── Malformed trees (#1127) ──────────────────────────────────────
#
# A tree blob whose MAC and content hash pass holds what the backup
# program wrote.  When that is not the shape a tree has (a writer bug,
# or format drift), the item or folder it describes is listed in
# RESTORE_FAILURES.txt with this reason and the walk goes on, as for a
# damaged pack: the last-resort reader never stops on one bad record.
# Another copy of the disc holds the same bytes, so the reason does not
# say "damaged".

#: The reason for an item (or a folder's contents) badly stored in its
#: tree blob; the tree blob's id follows.
_BADLY_STORED = "badly stored in the backup: "


def _plain_int(value: object) -> bool:
    """A JSON whole number (``true`` is no number)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _tree_nodes(tree_data: bytes) -> list[dict[str, Any]]:
    """The nodes of a tree blob's JSON.

    A tree is an object whose ``nodes`` is a list of objects; with no
    ``nodes``, or ``null`` (Go's empty list), it has none.  Raises
    ValueError (a JSONDecodeError or a UnicodeDecodeError among them)
    for anything else: bytes that are not JSON, or JSON of another
    shape (#1127).
    """
    try:
        doc = json.loads(tree_data)
    except RecursionError as exc:  # nested past the parser's limit
        raise ValueError("tree nested too deeply") from exc
    if not isinstance(doc, dict):
        raise ValueError("tree is not a JSON object")
    nodes = doc.get("nodes")
    if nodes is None:
        return []
    if not isinstance(nodes, list) or not all(
            isinstance(n, dict) for n in nodes):
        raise ValueError("tree nodes are not a list of objects")
    return nodes


def _file_content(node: dict[str, Any]) -> list[str] | None:
    """A file node's content blob ids (none when ``content`` is absent
    or ``null``), or ``None`` when ``content`` is not a list of strings
    (#1127)."""
    content = node.get("content")
    if content is None:
        return []
    if not isinstance(content, list) or not all(
            isinstance(c, str) for c in content):
        return None
    return content


def _file_malformed(node: dict[str, Any]) -> bool:
    """A file node whose content is no list of blob ids, or that has
    none (``[]``, ``null`` or absent) although its size is above zero
    (#1127).  restic never stores a non-empty file without content (a
    sparse region is stored as zero chunks), so restoring it empty would
    lose its data silently.  A zero-size file with no content is a
    normal empty file."""
    content = _file_content(node)
    return content is None or (not content and _node_size(node) > 0)


def _subtree_malformed(node: dict[str, Any]) -> bool:
    """A folder node whose ``subtree`` is there but is no string."""
    return "subtree" in node and not isinstance(node["subtree"], str)


def _duration_words(seconds: float) -> str:
    """*seconds* in words, rounded: "8 seconds", "12 minutes",
    "3 hours 10 minutes", "2 days 9 hours" (#967)."""
    def n(count: int, unit: str) -> str:
        return f"{count} {unit}" + ("" if count == 1 else "s")

    secs = max(1, int(seconds + 0.5))
    if secs < 90:
        return n(secs, "second")
    mins = int(secs / 60 + 0.5)
    if mins < 90:
        return n(mins, "minute")
    hours, mins = divmod(mins, 60)
    if hours < 48:
        return n(hours, "hour") + (f" {n(mins, 'minute')}" if mins else "")
    days, hours = divmod(hours, 24)
    return n(days, "day") + (f" {n(hours, 'hour')}" if hours else "")

# The file-count pass reads every tree blob; the restore pass then needs
# the same trees again.  On a multi-disc archive a second read can mean
# a second disc prompt (#602), so the count pass keeps the trees it read
# (checked against their hash) for the restore pass, up to this many
# bytes of tree data.  Trees past the cap are read again, as before.
_TREE_CACHE_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB

# Resume (#729): a file already at its path with the node's size and an
# mtime within this many seconds of the node's is kept, not read again.
# FAT stores times in 2-second steps (#787).
_RESUME_MTIME_SLACK = 2.0


# ── Optional zstd ────────────────────────────────────────────────

_ZSTD_MAGIC = b"\x28\xB5\x2F\xFD"

try:
    # zstandard is an optional dependency; the ignores cover the case
    # when it's not installed (and we still want mypy to pass) AND the
    # case when it IS installed but has incomplete type stubs (some
    # versions return Any from decompress()).  `unused-ignore` lets the
    # ignores stay quiet whichever mypy verdict applies on this host.
    import zstandard as _zstd  # type: ignore[import-not-found,unused-ignore]

    def _decompress_zstd(data: bytes, max_output_size: int = 0) -> bytes:
        dctx = _zstd.ZstdDecompressor()
        if max_output_size > 0:
            return dctx.decompress(data, max_output_size=max_output_size)  # type: ignore[no-any-return,unused-ignore]
        # Try without limit first; if that fails (no content size in
        # the frame header), fall back with a generous cap.
        try:
            return dctx.decompress(data)  # type: ignore[no-any-return,unused-ignore]
        except _zstd.ZstdError:
            # Generous fallback for highly-compressible data (e.g.
            # sparse database backups with long runs of zeros).
            return dctx.decompress(data, max_output_size=max(len(data) * 100, 64 * 1024 * 1024))  # type: ignore[no-any-return,unused-ignore]

    # Exception(s) _decompress_zstd raises on a corrupt zstd frame; wrapped
    # into IntegrityError at the call site so tolerant restore skips the
    # blob instead of aborting (#374).
    _ZSTD_ERRORS: tuple[type[BaseException], ...] = (_zstd.ZstdError,)

    _HAS_ZSTD = True
except ImportError:
    # No native zstandard: fall back to the vendored pure-Python zstd
    # decompressor.  It is ~100x slower but stdlib-only, so tier-3 restore
    # of zstd-compressed (rustic v2 default) repositories still works on any
    # architecture / CPython minor with nothing pre-installed.  This is the
    # whole point of tier 3 — see RST-04.
    from lcsas.restore._zstd_pure import ZstdError as _PureZstdError
    from lcsas.restore._zstd_pure import decompress as _pure_zstd_decompress

    # The pure decoder raises its own ZstdError on a corrupt frame (#374).
    _ZSTD_ERRORS = (_PureZstdError,)

    _HAS_ZSTD = False
    _warned_pure_zstd = False

    def _decompress_zstd(data: bytes, max_output_size: int = 0) -> bytes:  # noqa: F811
        global _warned_pure_zstd
        if not _warned_pure_zstd:
            _warned_pure_zstd = True
            _log(
                "zstd: using the slow built-in zstd decoder (about "
                "1.2 MB/s of text); the 'zstandard' package is not "
                "available to this Python"
            )
        return _pure_zstd_decompress(data, max_output_size)


# ── AES-256-CTR backend ─────────────────────────────────────────
#
# Chosen once, on the first decryption (see _aes_fast).  The ``openssl``
# command puts the key in its argv, so only the tier-3 restore command
# turns it on (allow_openssl_command); library use inside lcsas (stage,
# burn preflight, key checks) uses the libcrypto library or pure code.

_AES_CTR: FastAesCtr | None = None
_AES_ALLOW_OPENSSL_COMMAND = False


def allow_openssl_command() -> None:
    """Let AES use the ``openssl`` command (the key goes in its argv).

    For the tier-3 restore command only; call before the first
    decryption.
    """
    global _AES_ALLOW_OPENSSL_COMMAND, _AES_CTR
    _AES_ALLOW_OPENSSL_COMMAND = True
    if _AES_CTR is not None and _AES_CTR.backend.name == "pure":
        _AES_CTR = None  # choose again, now with the command allowed


def _aes_ctr_fast() -> FastAesCtr:
    """The process-wide AES-256-CTR, created on first use."""
    global _AES_CTR
    if _AES_CTR is None:
        _AES_CTR = FastAesCtr(allow_cli=_AES_ALLOW_OPENSSL_COMMAND, log=_log)
    return _AES_CTR


# ── Poly1305-AES MAC ────────────────────────────────────────────

def _clamp_r(r_bytes: bytes) -> int:
    """Clamp the Poly1305 r key per RFC 8439 §2.5."""
    r = int.from_bytes(r_bytes, "little")
    return r & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF


def _poly1305_mac(
    key_r: bytes,
    key_s: bytes,
    message: bytes,
) -> bytes:
    """Compute a Poly1305 MAC tag.

    Args:
        key_r: 16-byte Poly1305 *r* key (will be clamped).
        key_s: 16-byte Poly1305 *s* key (AES-encrypted nonce).
        message: Data to authenticate.

    Returns:
        16-byte MAC tag.
    """
    r = _clamp_r(key_r)
    s = int.from_bytes(key_s, "little")

    p = (1 << 130) - 5
    h = 0

    for i in range(0, len(message), 16):
        block = message[i : i + 16]
        n = int.from_bytes(block, "little") | (1 << (len(block) * 8))
        h = ((h + n) * r) % p

    tag = (h + s) & ((1 << 128) - 1)
    return tag.to_bytes(16, "little")


# ── Restic Authenticated Encryption ─────────────────────────────


@dataclass(frozen=True)
class MasterKey:
    """Decrypted restic master key triple."""

    encrypt: bytes   # 32 bytes — AES-256 key
    mac_k: bytes     # 16 bytes — AES-128 key for Poly1305 nonce
    mac_r: bytes     # 16 bytes — Poly1305 r key


class IntegrityError(Exception):
    """MAC verification failed — data corrupted or wrong key."""


class SnapshotChoiceError(ValueError):
    """#1064: "latest" was not restored because a snapshot file could
    not be read (the message is tier 1's)."""


class KeyFileCorruptError(IntegrityError):
    """A key file could not be read or parsed (#481).

    Not a password verdict: the file is unreadable, malformed, or carries
    impossible scrypt parameters.  A subclass, so code that only catches
    IntegrityError still treats it as a failed key.
    """


class NoKeyUnlockedError(IntegrityError):
    """No key file in ``keys/`` gave up the master key (#481).

    ``rejected`` lists the key files whose MAC check failed with this
    password; ``corrupt`` pairs each unreadable or malformed one with
    the reason.  Together they let a caller tell "wrong password" from
    "the key files are damaged".
    """

    def __init__(
        self,
        message: str,
        rejected: list[Path],
        corrupt: list[tuple[Path, str]],
    ) -> None:
        super().__init__(message)
        self.rejected = rejected
        self.corrupt = corrupt


#: Exit code for "a key file rejected the password" (#805).  The same
#: as tier 1's EXIT_WRONG_PASSWORD: sysexits.h EX_NOPERM.
EXIT_WRONG_PASSWORD = 77

#: Exit status of a restore stopped because the target filesystem is full.
#: The same as tier 1's EXIT_DISK_FULL: sysexits.h EX_IOERR.  Free some
#: space, or pick a bigger disk, then run the same command again.
EXIT_DISK_FULL = 74

#: Exit status of a restore that finished, but could not restore some
#: items (listed in RESTORE_FAILURES.txt under the target).  The same as
#: tier 1's EXIT_NOT_ALL_RESTORED (#872) and restore.sh's exit 4 (#799).
#: Before rc10 tier 3 exited 2 for this, which is also argparse's usage
#: error (#875).
EXIT_NOT_ALL_RESTORED = 4


def password_from_file_bytes(data: bytes) -> bytes:
    """The password a password file holds (#641): its first line.

    Read as rustic reads it: every byte before the first LF, less one CR
    at its end.  Spaces are kept, and so is a second CR.  Tier 1
    (lcsas-restore) and the ``lcsas password`` commands use the same rule, so
    every reader agrees on a file of more than one line.
    """
    line = data.split(b"\n", 1)[0]
    return line[:-1] if line.endswith(b"\r") else line


def read_password_file(path: Path) -> bytes:
    """Read *path* and return its password (see password_from_file_bytes)."""
    return password_from_file_bytes(path.read_bytes())


def _extended_path(path: str) -> str:
    """#1077: the Windows extended-length form of *path* (``\\\\?\\``
    and the full path, ``\\\\?\\UNC\\server\\share\\...`` for a share),
    which Windows takes past 260 characters without LongPathsEnabled.
    The full path is made first, as the prefix turns off Windows' own
    path parsing ("/", "." and ".."); tier 1: lcsas_w_path."""
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    full = ntpath.abspath(path)
    if full.startswith("\\\\"):
        return "\\\\?\\UNC\\" + full[2:]
    return "\\\\?\\" + full


def _io_path(target: Path) -> Path:
    """#1077: the path the restore writes *target* through: its
    extended-length form on Windows, else itself."""
    if os.name == "nt":
        return Path(_extended_path(str(target)))
    return target


def _disk_full_abort(path: Path, exc: OSError) -> RestoreAbortedError:
    """Build the abort for a full target filesystem while writing *path*."""
    return RestoreAbortedError(
        f"the filesystem that holds {path.parent} is full "
        f"({exc.strerror or exc}) while writing {path.name}.  Free some "
        "space there, or restore to a bigger disk, then run the same "
        "command again.  Files restored so far are kept.",
        exit_code=EXIT_DISK_FULL,
    )


#: The attribute a blob-read error carries its RESTORE_FAILURES.txt
#: reason in (#909).  The error itself, its class and its message are
#: unchanged, so every ``except`` and every printed line stay as they were.
_REASON_ATTR = "lcsas_reason"


def _with_reason(exc: BaseException, reason: str) -> BaseException:
    """*exc*, carrying *reason* (the row text tier 1 writes too, #909)."""
    setattr(exc, _REASON_ATTR, reason)
    return exc


class _NodeFailed(Exception):  # noqa: N818 — internal control-flow sentinel, not a public error
    """Internal: a single file node could not be restored.

    Raised by ``_restore_file`` after it has already cleaned up its
    partial output and recorded the failure, so the ``_restore_tree``
    caller can log uniformly and ``continue`` without double-recording.
    Never escapes the module.
    """


# ── Node names (issue #781) ──────────────────────────────────────
#
# rustic (and restic) store a tree node's "name" as Go strconv.Quote
# text without the outer quotes when the name holds '"', '\', a
# control character or a byte that is not valid UTF-8: ``quo"te`` is
# stored as ``quo\"te``, a tab as ``\t``, the Latin-1 byte 0xE9 as
# ``\xe9``.  The decoder below is rustic's ``unescape_filename``; the
# C twin is ``lcsas_unescape_name`` in recovery/src/lcsas-restore/path.c.

_NAME_ESCAPES = {
    "\\": b"\\", '"': b'"', "'": b"'", "`": b"`",
    "a": b"\x07", "b": b"\x08", "f": b"\x0c", "n": b"\n",
    "r": b"\r", "t": b"\t", "v": b"\x0b",
}
_NAME_HEX_WIDTH = {"x": 2, "u": 4, "U": 8}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
# Bytes an NTFS name cannot hold (besides control characters).
_WINDOWS_BAD_NAME_BYTES = frozenset(b'\\:*?"<>|')
# Which host name rule applies (module globals so tests can exercise
# each rule on any host).  macOS file systems (APFS, HFS+) only hold
# names in valid UTF-8.
_WINDOWS_NAMES = os.name == "nt"
_MACOS_NAMES = sys.platform == "darwin"


class NameDecodeError(ValueError):
    """A stored node name is not valid escaped text (issue #781)."""


def unescape_node_name(stored: str) -> bytes:
    """Decode a stored (escaped) node name to the raw bytes to create.

    The escapes are ``\\\\ \\" \\' \\` \\a \\b \\f \\n \\r \\t \\v``,
    ``\\xHH`` (one raw byte), ``\\uHHHH`` and ``\\UHHHHHHHH`` (a code
    point, written as UTF-8); every other character is written as
    UTF-8.  Raises :class:`NameDecodeError` for text no encoder writes
    (unknown escape, trailing backslash, short or non-hex digits, a
    surrogate or a code point above U+10FFFF).  rustic would use such a
    name literally; we refuse it, so it is never restored under a name
    nobody chose.
    """
    out = bytearray()
    i = 0
    n = len(stored)
    while i < n:
        c = stored[i]
        i += 1
        if c != "\\":
            try:
                out += c.encode("utf-8")
            except UnicodeEncodeError as exc:  # a lone surrogate from JSON
                raise NameDecodeError("lone surrogate in name") from exc
            continue
        if i >= n:
            raise NameDecodeError("trailing backslash")
        e = stored[i]
        i += 1
        simple = _NAME_ESCAPES.get(e)
        if simple is not None:
            out += simple
            continue
        width = _NAME_HEX_WIDTH.get(e)
        if width is None:
            raise NameDecodeError(f"unknown escape \\{e}")
        digits = stored[i:i + width]
        # Strict: int(x, 16) alone would also take '+', '_' and spaces.
        if len(digits) != width or not set(digits) <= _HEX_DIGITS:
            raise NameDecodeError(f"bad \\{e} escape")
        i += width
        value = int(digits, 16)
        if e == "x":
            out.append(value)
        elif value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            raise NameDecodeError(f"\\{e}{digits} is not a character")
        else:
            out += chr(value).encode("utf-8")
    return bytes(out)


def node_name_refusal(
    raw: bytes, *, windows: bool, macos: bool = False
) -> str | None:
    """Why the decoded name *raw* cannot be created, or ``None``.

    Refuses an empty name, ``.``, ``..``, and a name holding ``/`` or a
    NUL byte.  With *windows* also a name NTFS cannot store: one holding
    ``\\ : * ? " < > |`` or a control character, one that is not valid
    UTF-8, one that ends in a dot or a space, a device name (``CON``,
    ``nul.txt``, ``COM1``...), or one over 255 UTF-16 units (#619).
    With *macos* also a name that is not valid UTF-8.  The
    reasons match tier 1's (path.c and tree.c).
    """
    if not raw:
        return "the name is empty"
    if b"\0" in raw:
        return "the name holds a NUL byte"
    if raw in (b".", b".."):
        return "the name is '.' or '..'"
    if b"/" in raw:
        return "the name holds '/'"
    if windows and any(b < 0x20 or b in _WINDOWS_BAD_NAME_BYTES for b in raw):
        return ("Windows cannot store a name that holds "
                '\\ : * ? " < > | or a control character')
    if windows or macos:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            host = "Windows" if windows else "macOS"
            return f"{host} cannot store a name that is not valid UTF-8"
        if windows:
            return _windows_name_refusal(text)
    return None


# #619: names Windows keeps for devices, alone or with any extension.
_WINDOWS_DEVICE_STEMS = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"{p}{d}" for p in ("COM", "LPT") for d in "123456789\u00b9\u00b2\u00b3"]
)


def _windows_name_refusal(text: str) -> str | None:
    """The rest of the Windows rule (#619), on a name in valid UTF-8
    with no reserved character: a trailing dot or space (Windows drops
    it), a device name, or more than 255 UTF-16 units.  As tier 1's
    lcsas_name_windows_refusal (path.c)."""
    if text[-1] in ". ":
        return "Windows cannot store a name that ends in a dot or a space"
    stem = text.split(".", 1)[0].rstrip(" ")
    # Any case, but only ASCII letters change case (as in tier 1).
    if "".join(c.upper() if c.isascii() else c for c in stem) \
            in _WINDOWS_DEVICE_STEMS:
        return ("Windows keeps this name for a device "
                "(CON, PRN, AUX, NUL, COM1-9, LPT1-9)")
    if len(text.encode("utf-16-le")) // 2 > 255:
        return "Windows cannot store a name longer than 255 characters"
    return None


# ── Items not restored, links, special files (#782-#785) ─────────
#
# The same rules as tier 1 (recovery/src/lcsas-restore/tree.c); the
# reasons and summary sentences are word for word the same.

#: First lines of RESTORE_FAILURES.txt (tier 1 writes the same text,
#: with its own name on the second line).
_FAILURES_HEADER = (
    "LCSAS restore: items that were NOT restored.",
    "Written by the Python reader (tier 3).  Everything else was restored.",
    "A path that ends in / is a whole folder: no file in it was restored.",
    'A row whose reason starts "special file" is a pipe, socket or',
    "device that this system cannot create.  It holds no data.",
    'A row whose reason starts "link not created: the target file',
    'system" is a link that this file system cannot hold.',
    'Every other row is an error: see "ITEMS NOT RESTORED" in RESTORE.txt.',
    "",
    "path\treason\tblob_id",
)
_FAILURES_NAME = "RESTORE_FAILURES.txt"
#: The start of a row's reason for a pack on no disc in reach (#909);
#: the pack id follows.
_PACK_NOT_FOUND = "pack not found: "

#: Kinds of item not restored: an error, a special file this system
#: will not create, a link the target file system cannot hold.  Only
#: errors make the restore end non-zero.
_NR_FAILED, _NR_SPECIAL, _NR_LINK = "failed", "special", "link"

_LINK_UNSUPPORTED = (
    "link not created: the target file system does not support symlinks"
)
#: symlink() errors that mean "this file system cannot hold links"
#: (FAT32, exFAT, most SMB shares), as in tier 1.
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOSYS, getattr(errno, "EOPNOTSUPP", errno.ENOSYS)}
)
#: The longest link target Linux accepts is 4095 bytes; tier 1 refuses
#: a longer one the same way.
_LINK_TARGET_MAX = 4095

_SPECIAL_LABELS = {
    "fifo": "FIFO",
    "socket": "socket",
    "dev": "block device",
    "chardev": "character device",
}

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _mode_from_go(mode: int) -> int:
    """The POSIX mode word for a node's ``mode`` (Go ``os.FileMode``).

    rustic stores setuid, setgid and sticky at bits 23, 22 and 20, not
    at the POSIX bits 11, 10 and 9; a plain ``& 0o7777`` drops them.
    The POSIX bits are honoured too.  Tier 1: mode_from_go_filemode.
    """
    posix = mode & 0o777
    if mode & (1 << 23):
        posix |= 0o4000
    if mode & (1 << 22):
        posix |= 0o2000
    if mode & (1 << 20):
        posix |= 0o1000
    return posix | (mode & 0o7000)


def _entry_kind(path: Path | str) -> str | None:
    """What is at *path* now, without following a link there: ``None``
    (nothing), ``"dir"``, ``"link"`` (a symlink; on Windows any reparse
    point: symlink, junction), ``"file"`` or ``"other"`` (pipe, socket,
    device)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or (
        getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return "link"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def _same_file(a: Path, b: Path) -> bool:
    """#1192: are *a* and *b* one regular file (one inode), neither of
    them a link?  A hardlink an earlier run made is kept."""
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(sb.st_mode) and os.path.samestat(sa, sb)


#: #1058: the name earlier releases wrote a file under until it was
#: complete; one left behind is removed.
_OLD_PARTIAL_SUFFIX = ".lcsas-partial"


def _partial_name(name: str) -> str:
    """#1058: the name a file called *name* is written under until it is
    complete, in the same folder: ``.lcsas-`` + the first 16 hex digits
    of the SHA-256 of the name's bytes + ``.partial`` (31 bytes, so it
    fits wherever the name does; ``<name>.lcsas-partial`` did not for a
    name of 242 bytes or more).  Tier 1: lcsas_partial_name (tree.c)."""
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()
    return f".lcsas-{digest[:16]}.partial"


def _target_error_reason(err: int | None, *, writing: bool) -> str | None:
    """#1059: the NOT RESTORED reason for an error *err* (an errno) the
    target file system gave for one item, or ``None`` when it is not
    about the item.  A name a FAT32 or exFAT target cannot hold (too
    long; ``: ? * " < > |``) or a file too big for it (over 4 GiB on
    FAT32) is listed, and the restore goes on.  *writing*: the error
    came while the data was written, where EINVAL means a size the file
    system cannot hold.  A full disk is not here: it stops the restore.
    Tier 1: lcsas_target_error_reason (tree.c), the same words."""
    if err == errno.ENAMETOOLONG:
        return "the name is too long for the target file system"
    if err == errno.EFBIG or (err == errno.EINVAL and writing):
        return "the file is too big for the target file system"
    if err in (errno.EINVAL, errno.EILSEQ):
        return "the target file system cannot hold this name"
    return None


#: #1241: at most this many packs of one blob are tried (tier 1:
#: LCSAS_BLOB_LOCS_MAX, repo.h).
_BLOB_LOCS_MAX = 16


def _failure_rank(exc: BaseException) -> int:
    """#1241: how much a failure to read a blob from one pack says: a
    copy read and found damaged (3), a copy found that could not be read
    (2), no copy found (1).  Tier 1: read_fail_rank (repo.c)."""
    if isinstance(exc, IntegrityError):
        return 3
    if str(getattr(exc, _REASON_ATTR, "")).startswith("pack unreadable"):
        return 2
    return 1


#: #1187: what an error the target gives for one item, not one #1059
#: names (EACCES, EIO, a file an antivirus holds), is listed with, then
#: the system's own words for the error (tier 1: target_fail_reason,
#: tree.c).
_FILE_NOT_WRITTEN = "the file could not be written"
_FOLDER_NOT_MADE = "the folder could not be made"


def _target_fail_reason(exc: OSError, what: str, *, writing: bool) -> str:
    """#1187: the NOT RESTORED reason for *exc*, an error the target gave
    for one item: #1059's when it has one, else *what* and the error's
    text, as tier 1 words it."""
    why = _target_error_reason(exc.errno, writing=writing)
    if why is not None:
        return why
    return f"{what}: {os.strerror(exc.errno) if exc.errno else 'unknown error'}"


#: #1068: the reason a name that clashes with another one apart from
#: upper/lower case, or (#1129, #1139) trailing dots and spaces, is not
#: restored (tier 1: CASE_CLASH_REASON, tree.c).
_CASE_CLASH = ("same name as another item in this folder apart from "
               "upper/lower case or trailing dots and spaces; this "
               "computer treats them as one")

_ASCII_LOWER = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_lower(name: str) -> str:
    """*name* with A-Z lowered and nothing else (not ``str.casefold``):
    tier 1 folds the same bytes (#1068)."""
    return name.translate(_ASCII_LOWER)


def _case_clash(path: Path, other: Path) -> bool:
    """#1068: is the item at *path* the earlier item *other* of its
    folder, whose name differs only in upper/lower case?  On a file
    system that ignores case (Windows, macOS) they are one item.  On
    Windows any item at *path* counts (as tier 1, whose st_ino is 0);
    elsewhere the same device and inode, so a file system that keeps the
    two names apart (Linux, a resume there) restores both."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if os.name == "nt":
        return True
    try:
        so = os.lstat(other)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) == (so.st_dev, so.st_ino)


def _owner_rwx(folder: Path) -> None:
    """#1073: give the owner read, write and search on *folder* (a
    folder this restore made or an earlier one left, never a link) while
    its items are restored: a rerun could not make a file in a read-only
    folder.  The node's mode is applied after its items, as before.  As
    tier 1 (#654, tree.c), and rustic.  Windows: a folder's read-only
    flag does not stop files being made in it, so nothing is done."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        st = os.lstat(folder)
        if stat.S_ISDIR(st.st_mode) and st.st_mode & 0o700 != 0o700:
            os.chmod(folder, stat.S_IMODE(st.st_mode) | 0o700)


def _clear_read_only(path: Path) -> None:
    """#1068: Windows will not replace a read-only file (one an earlier
    restore made read-only): make the file at *path*, if any, writable
    first.  Tier 1 does the same in lcsas_replace_file."""
    with contextlib.suppress(OSError):
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) and not st.st_mode & stat.S_IWRITE:
            os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IWRITE)


def _make_way(path: Path, want: str) -> str | None:
    """Issue #784: make room at *path* for the item the snapshot has
    there (*want* is ``"dir"``, ``"file"`` or ``"other"``: a link or a
    special file).  Returns ``None`` when the path is ready, else the
    reason it is not.

    Whatever is in the way is replaced, except a folder: a folder where
    the snapshot has a file, link or special file is never removed.  A
    symlink is never followed: it is removed and the real item made in
    its place, so no data is written through it.  On Windows a reparse
    point is reported, not removed.  A regular file where the snapshot
    has a file is left (it is replaced when the new one is complete).
    """
    kind = _entry_kind(path)
    if kind is None:
        return None
    if kind == "dir":
        return None if want == "dir" else "a folder with this name is already there"
    if kind == "file" and want == "file":
        return None
    if kind == "link" and os.name == "nt":
        return "a link or junction with this name is already there"
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        return "the item already there with this name cannot be removed"
    return None


def _link_target(node: dict[str, Any]) -> tuple[bytes, str | None]:
    """The bytes a symlink node points at, and ``None``; or ``b""`` and
    the reason the target cannot be used.

    rustic stores a target that is not valid UTF-8 twice: ``linktarget``
    with each bad byte replaced by U+FFFD, and ``linktarget_raw``, the
    exact bytes in base64.  The raw bytes win when present.
    """
    raw = node.get("linktarget_raw")
    if raw is not None:
        if not isinstance(raw, str):
            return b"", "the link target cannot be decoded"
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            return b"", "the link target cannot be decoded"
    else:
        text = node.get("linktarget")
        if not isinstance(text, str):
            return b"", "the link has no target"
        data = text.encode("utf-8", "surrogatepass")
    if len(data) > _LINK_TARGET_MAX:
        return b"", "the link target is too long"
    if not data:
        return b"", "the link target is empty"
    if b"\0" in data:
        return b"", "the link target holds a NUL byte"
    return data, None


def _make_special(node_type: str, path: Path, device: int) -> None:
    """Make a FIFO, socket or device as rustic does.  A FIFO and a
    socket need no privilege on Linux; a device needs root.  Raises
    OSError, or NotImplementedError where the system has no such call."""
    if not hasattr(os, "mknod") or not hasattr(os, "mkfifo"):
        raise NotImplementedError
    if node_type == "fifo":
        os.mkfifo(path, 0o600)
    elif node_type == "socket":
        os.mknod(path, 0o600 | stat.S_IFSOCK)
    elif node_type == "dev":
        os.mknod(path, 0o600 | stat.S_IFBLK, device)
    else:
        os.mknod(path, 0o600 | stat.S_IFCHR, device)


def _decrypt_authenticated(
    encrypt_key: bytes,
    mac_k: bytes,
    mac_r: bytes,
    data: bytes,
    *,
    pure: bool = False,
) -> bytes:
    """Decrypt restic authenticated ciphertext.

    Format: ``IV (16) || ciphertext || MAC (16)``.

    Args:
        encrypt_key: 32-byte AES-256 key.
        mac_k: 16-byte AES key for Poly1305 nonce encryption.
        mac_r: 16-byte Poly1305 r key.
        data: Encrypted blob (minimum 33 bytes: 16 IV + 1 ct + 16 MAC).
        pure: Use the pure-Python AES even when a native one is in use
            (the second opinion after a content-hash mismatch).

    Returns:
        Decrypted plaintext.

    Raises:
        IntegrityError: MAC verification failed.
    """
    if len(data) < 33:
        raise IntegrityError(
            f"Encrypted data too short ({len(data)} bytes, need ≥33)"
        )

    iv = data[:16]
    ciphertext = data[16:-16]
    expected_mac = data[-16:]

    # Verify MAC: s = AES-128-ECB(mac_k, iv), then Poly1305(mac_r, s, ct)
    mac_rk = key_schedule(mac_k)
    s = aes_encrypt_block(iv, mac_rk)
    computed_mac = _poly1305_mac(mac_r, s, ciphertext)

    if not _constant_time_eq(computed_mac, expected_mac):
        raise IntegrityError("MAC verification failed — wrong key or corrupted data")

    if pure:
        return aes_ctr(encrypt_key, iv, ciphertext)
    return _aes_ctr_fast()(encrypt_key, iv, ciphertext)


#: What parsing a decrypted key, index, snapshot or config file raises
#: when its plaintext is wrong: bad UTF-8 or JSON, bad base64 (all
#: ValueError), a wrong shape, or (index, snapshot) a bad zstd frame.
_PARSE_ERRORS: tuple[type[BaseException], ...] = (
    ValueError, TypeError, KeyError, AttributeError, *_ZSTD_ERRORS,
)

_T = TypeVar("_T")


def _decrypt_and_parse(  # noqa: UP047 — the reader must run on Python 3.10
    encrypt_key: bytes,
    mac_k: bytes,
    mac_r: bytes,
    data: bytes,
    parse: Callable[[bytes], _T],
    what: str,
) -> _T:
    """Decrypt *data* and return ``parse(plaintext)``, with a second attempt.

    Key, index, snapshot and config files carry no content hash, so a
    native AES that turned wrong after its self-test would show only as
    a file that will not parse (#793).  When parsing fails and a native
    AES did the decryption, decrypt once more with the pure-Python AES.
    If that parses, the native AES was wrong: it is switched off for the
    rest of the run.  If not, the first parse error is raised: the file
    itself is damaged.

    Raises:
        IntegrityError: the MAC check failed.
        One of ``_PARSE_ERRORS``: *parse* failed on both attempts.
    """
    plaintext = _decrypt_authenticated(encrypt_key, mac_k, mac_r, data)
    try:
        return parse(plaintext)
    except _PARSE_ERRORS:
        if not _aes_ctr_fast().is_native(len(data) - 32):
            raise
        second = _decrypt_authenticated(
            encrypt_key, mac_k, mac_r, data, pure=True,
        )
        if second == plaintext:
            raise
        try:
            result = parse(second)
        except _PARSE_ERRORS:
            pass
        else:
            _aes_ctr_fast().disable(f"gave wrong output for {what}")
            return result
        raise


def _unpack_repo_file(data: bytes) -> bytes:
    """Strip the repository-v2 compression byte; decompress if zstd.

    Restic repository format v2 prepends a compression-type byte
    after decryption:
      - ``\\x00``  → uncompressed (strip the prefix)
      - ``\\x01``  → zstd-compressed (strip the prefix, decompress)
      - ``\\x02``  → zstd-compressed (strip the prefix, decompress)
      - ``{``       → v1 repository, raw JSON, no prefix

    After the prefix byte the data is either raw JSON or a
    zstd frame (magic ``\\x28\\xB5\\x2F\\xFD``).
    """
    # Repo v2: first byte is a compression-type indicator
    if len(data) > 5 and data[1:5] == _ZSTD_MAGIC:
        # Byte 0 is compression type (1 or 2), rest is zstd frame
        return _decompress_zstd(data[1:])
    if len(data) > 1 and data[0:1] in (b"\x00", b"\x01", b"\x02"):
        # Compression type present but no zstd magic → just strip
        return data[1:]
    return data


def _constant_time_eq(a: bytes, b: bytes) -> bool:
    """Constant-time byte comparison to prevent timing attacks."""
    if len(a) != len(b):
        return False
    result = 0
    for x, y in zip(a, b, strict=False):
        result |= x ^ y
    return result == 0


# ── Key File Parsing ─────────────────────────────────────────────

# Limits on the key file's scrypt cost parameters (#470).  They are read
# before any MAC check, so a corrupt or hostile key file must be refused
# quickly rather than run for hours or exhaust memory.  The most
# restic/rustic write is N=2^20, r=8, p=1 (2^23 work, ~1 GiB); these
# allow 4x that work and 2 GiB in all.  Tier-1 uses the same limits
# (recovery/src/lcsas-restore/scrypt.h); test_scrypt_limits_parity.py
# keeps them equal.
SCRYPT_MAX_WORK = 1 << 25   # N * r * p
SCRYPT_MAX_MEM = 1 << 31    # 128 * r * (N + p + 3) bytes


def _scrypt_maxmem(n: object, r: object, p: object) -> int:
    """Check key-file scrypt parameters; return ``maxmem`` for hashlib.

    Raises:
        IntegrityError: a parameter is not an int, or the work or memory
            limit is exceeded.  Not a password verdict: the key file is
            corrupt, so the caller moves on.
    """
    # type() rather than isinstance(): JSON true/false load as bool, a
    # subclass of int, and 32768.0 loads as float.
    if type(n) is not int or type(r) is not int or type(p) is not int:
        raise IntegrityError(
            f"scrypt N, r or p is not an integer (N={n!r} r={r!r} p={p!r}); "
            "corrupt key file?"
        )
    if (
        n < 2 or n & (n - 1) or r < 1 or p < 1
        or n * r * p > SCRYPT_MAX_WORK
        or 128 * r * (n + p + 3) > SCRYPT_MAX_MEM
    ):
        raise IntegrityError(
            f"scrypt parameters N={n} r={r} p={p} are out of range; "
            "corrupt key file?"
        )
    # OpenSSL needs maxmem >= 128*r*(N + p + 2), which the check above
    # guarantees.  hashlib refuses maxmem above INT_MAX, so the old
    # 2 * 128*r*(N + p + 2) failed (ValueError) on a repository at restic's
    # maximum, N=2^20 and r=8.
    return min(max(128 * r * (n + p + 3), 2**25), 2**31 - 1)


# ── scrypt without OpenSSL (#1065) ──────────────────────────────
#
# hashlib.scrypt (and hashlib.pbkdf2_hmac, from 3.12) come from
# OpenSSL: a Python built from source without its headers has neither.
# Tier 3 is the last resort for exactly such a Python, so RFC 7914 is
# implemented here with hashlib.sha256 alone (always built in).  It is
# slow (see _SCRYPT_PURE_NOTE) and is used only when hashlib.scrypt is
# missing.  The cost limits above apply to it as well.

_SCRYPT_PURE_NOTE = (
    "This Python has no hashlib.scrypt (it was built without OpenSSL), "
    "so the key is worked out in pure Python. This takes a few minutes "
    "for each key file tried; the restore itself is not slowed."
)
_said_scrypt_pure = False


def _hmac_sha256_pbkdf2_1(password: bytes, salt: bytes, dklen: int) -> bytes:
    """PBKDF2-HMAC-SHA256 with one iteration (RFC 8018 section 5.2), as
    scrypt uses it, with the HMAC made from ``hashlib.sha256`` alone."""
    key = password if len(password) <= 64 else hashlib.sha256(password).digest()
    key = key.ljust(64, b"\0")
    inner = hashlib.sha256(bytes(c ^ 0x36 for c in key))
    inner.update(salt)
    outer = hashlib.sha256(bytes(c ^ 0x5C for c in key))
    out = bytearray()
    i = 1
    while len(out) < dklen:
        h = inner.copy()
        h.update(i.to_bytes(4, "big"))
        o = outer.copy()
        o.update(h.digest())
        out += o.digest()
        i += 1
    return bytes(out[:dklen])


def _salsa20_8_xor(a: list[int], b: list[int], off: int) -> list[int]:
    """Salsa20/8 core (RFC 7914 section 3) of the 16 words ``a`` XOR
    ``b[off:off + 16]``, unrolled for speed."""
    j0 = x0 = a[0] ^ b[off]
    j1 = x1 = a[1] ^ b[off + 1]
    j2 = x2 = a[2] ^ b[off + 2]
    j3 = x3 = a[3] ^ b[off + 3]
    j4 = x4 = a[4] ^ b[off + 4]
    j5 = x5 = a[5] ^ b[off + 5]
    j6 = x6 = a[6] ^ b[off + 6]
    j7 = x7 = a[7] ^ b[off + 7]
    j8 = x8 = a[8] ^ b[off + 8]
    j9 = x9 = a[9] ^ b[off + 9]
    j10 = x10 = a[10] ^ b[off + 10]
    j11 = x11 = a[11] ^ b[off + 11]
    j12 = x12 = a[12] ^ b[off + 12]
    j13 = x13 = a[13] ^ b[off + 13]
    j14 = x14 = a[14] ^ b[off + 14]
    j15 = x15 = a[15] ^ b[off + 15]
    for _ in range(4):
        t = (x0 + x12) & 0xFFFFFFFF
        x4 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x4 + x0) & 0xFFFFFFFF
        x8 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x8 + x4) & 0xFFFFFFFF
        x12 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x12 + x8) & 0xFFFFFFFF
        x0 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x5 + x1) & 0xFFFFFFFF
        x9 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x9 + x5) & 0xFFFFFFFF
        x13 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x13 + x9) & 0xFFFFFFFF
        x1 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x1 + x13) & 0xFFFFFFFF
        x5 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x10 + x6) & 0xFFFFFFFF
        x14 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x14 + x10) & 0xFFFFFFFF
        x2 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x2 + x14) & 0xFFFFFFFF
        x6 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x6 + x2) & 0xFFFFFFFF
        x10 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x15 + x11) & 0xFFFFFFFF
        x3 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x3 + x15) & 0xFFFFFFFF
        x7 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x7 + x3) & 0xFFFFFFFF
        x11 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x11 + x7) & 0xFFFFFFFF
        x15 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x0 + x3) & 0xFFFFFFFF
        x1 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x1 + x0) & 0xFFFFFFFF
        x2 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x2 + x1) & 0xFFFFFFFF
        x3 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x3 + x2) & 0xFFFFFFFF
        x0 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x5 + x4) & 0xFFFFFFFF
        x6 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x6 + x5) & 0xFFFFFFFF
        x7 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x7 + x6) & 0xFFFFFFFF
        x4 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x4 + x7) & 0xFFFFFFFF
        x5 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x10 + x9) & 0xFFFFFFFF
        x11 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x11 + x10) & 0xFFFFFFFF
        x8 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x8 + x11) & 0xFFFFFFFF
        x9 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x9 + x8) & 0xFFFFFFFF
        x10 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
        t = (x15 + x14) & 0xFFFFFFFF
        x12 ^= ((t << 7) & 0xFFFFFFFF) | (t >> 25)
        t = (x12 + x15) & 0xFFFFFFFF
        x13 ^= ((t << 9) & 0xFFFFFFFF) | (t >> 23)
        t = (x13 + x12) & 0xFFFFFFFF
        x14 ^= ((t << 13) & 0xFFFFFFFF) | (t >> 19)
        t = (x14 + x13) & 0xFFFFFFFF
        x15 ^= ((t << 18) & 0xFFFFFFFF) | (t >> 14)
    return [
        (x0 + j0) & 0xFFFFFFFF,
        (x1 + j1) & 0xFFFFFFFF,
        (x2 + j2) & 0xFFFFFFFF,
        (x3 + j3) & 0xFFFFFFFF,
        (x4 + j4) & 0xFFFFFFFF,
        (x5 + j5) & 0xFFFFFFFF,
        (x6 + j6) & 0xFFFFFFFF,
        (x7 + j7) & 0xFFFFFFFF,
        (x8 + j8) & 0xFFFFFFFF,
        (x9 + j9) & 0xFFFFFFFF,
        (x10 + j10) & 0xFFFFFFFF,
        (x11 + j11) & 0xFFFFFFFF,
        (x12 + j12) & 0xFFFFFFFF,
        (x13 + j13) & 0xFFFFFFFF,
        (x14 + j14) & 0xFFFFFFFF,
        (x15 + j15) & 0xFFFFFFFF,
    ]


def _scrypt_block_mix(b: list[int], r: int) -> list[int]:
    """scryptBlockMix (RFC 7914 section 4) on 32*r words."""
    x = b[-16:]
    even: list[int] = []
    odd: list[int] = []
    for i in range(2 * r):
        x = _salsa20_8_xor(x, b, 16 * i)
        (odd if i & 1 else even).extend(x)
    return even + odd


def _scrypt_ro_mix(block: bytes, n: int, r: int) -> bytes:
    """scryptROMix (RFC 7914 section 5) of one 128*r byte block.  V is
    kept as packed bytes: 128*r bytes per entry, as OpenSSL needs."""
    words = struct.Struct(f"<{32 * r}I")
    x = list(words.unpack(block))
    v: list[bytes] = []
    for _ in range(n):
        v.append(words.pack(*x))
        x = _scrypt_block_mix(x, r)
    last = 32 * r - 16
    for _ in range(n):
        # Integerify mod N: N is a power of two below 2**32, so the low
        # word of the last 64-byte block is enough.
        vj = words.unpack(v[x[last] & (n - 1)])
        x = _scrypt_block_mix([c ^ d for c, d in zip(x, vj, strict=True)], r)
    return words.pack(*x)


def _scrypt_pure(
    password: bytes, salt: bytes, n: int, r: int, p: int, dklen: int,
) -> bytes:
    """scrypt (RFC 7914 section 6) in pure Python."""
    size = 128 * r
    b = _hmac_sha256_pbkdf2_1(password, salt, size * p)
    mixed = b"".join(
        _scrypt_ro_mix(b[i * size:(i + 1) * size], n, r) for i in range(p)
    )
    return _hmac_sha256_pbkdf2_1(password, mixed, dklen)


def _scrypt(
    password: bytes, salt: bytes, n: int, r: int, p: int, maxmem: int,
) -> bytes:
    """The 64-byte scrypt key of a key file: ``hashlib.scrypt`` when this
    Python has it, else the pure code, said once before it starts."""
    fast = getattr(hashlib, "scrypt", None)
    if fast is not None:
        derived: bytes = fast(
            password, salt=salt, n=n, r=r, p=p, dklen=64, maxmem=maxmem,
        )
        return derived
    global _said_scrypt_pure
    if not _said_scrypt_pure:
        _said_scrypt_pure = True
        _log(_SCRYPT_PURE_NOTE)
    return _scrypt_pure(password, salt, n, r, p, 64)


def _load_master_key(key_file: Path, password: bytes) -> MasterKey:
    """Parse a restic key file and derive the master key.

    Args:
        key_file: Path to a restic key file (JSON).
        password: The repository password (raw bytes).

    Returns:
        Decrypted MasterKey.

    Raises:
        KeyFileCorruptError: The key file is unreadable or malformed.
        IntegrityError: The MAC check failed: wrong password, or a
            corrupted ``data`` field (the two look the same).
    """
    # Everything read from the file before the MAC check is untrusted.
    # A bit-rotted or truncated key file raises OSError, ValueError
    # (bad JSON, UTF-8 or base64), TypeError, KeyError or AttributeError
    # (wrong shapes); all of it means "this file is damaged", never
    # "wrong password", so try_keys can move on to the next one (#481).
    try:
        with open(key_file, encoding="utf-8") as f:
            key_doc = json.load(f)
        salt = base64.b64decode(key_doc["salt"])
        n = key_doc.get("N", 32768)
        r = key_doc.get("r", 8)
        p = key_doc.get("p", 1)
        maxmem = _scrypt_maxmem(n, r, p)
        encrypted_master = base64.b64decode(key_doc["data"])
    except IntegrityError as e:
        raise KeyFileCorruptError(f"key file {key_file}: {e}") from None
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        raise KeyFileCorruptError(
            f"key file {key_file}: unreadable or malformed "
            f"({type(e).__name__}: {e}); corrupt key file?"
        ) from None

    # Derive key-encryption key via scrypt
    derived = _scrypt(password, salt, n, r, p, maxmem)

    # Split derived key into AES encryption key + Poly1305 MAC keys
    kek_encrypt = derived[:32]
    kek_mac_k = derived[32:48]
    kek_mac_r = derived[48:64]

    def parse(master_json: bytes) -> MasterKey:
        master = json.loads(master_json)
        return MasterKey(
            encrypt=base64.b64decode(master["encrypt"]),
            mac_k=base64.b64decode(master["mac"]["k"]),
            mac_r=base64.b64decode(master["mac"]["r"]),
        )

    # Decrypt the master key (the MAC check raises IntegrityError: a
    # wrong password) and parse it, with a pure-AES second attempt.
    try:
        return _decrypt_and_parse(
            kek_encrypt, kek_mac_k, kek_mac_r, encrypted_master, parse,
            f"key file {key_file.name}",
        )
    except _PARSE_ERRORS as e:
        raise KeyFileCorruptError(
            f"key file {key_file}: the password is right, but the master "
            f"key inside is malformed ({type(e).__name__}: {e})"
        ) from None


def try_keys(keys_dir: Path, password: bytes) -> MasterKey:
    """Try all key files in the directory until one works.

    Args:
        keys_dir: Path to the repository ``keys/`` directory.
        password: The repository password.

    Returns:
        The first successfully decrypted MasterKey.

    A damaged key file is skipped, like tier-1 does (``repo.c``), so a
    bit-rotted file that sorts first can't hide a good one (#481).

    Raises:
        IntegrityError: The keys directory is empty.
        NoKeyUnlockedError: No key file could be decrypted.
    """
    key_files = sorted(keys_dir.iterdir())
    if not key_files:
        raise IntegrityError(f"No key files found in {keys_dir}")

    rejected: list[Path] = []
    corrupt: list[tuple[Path, str]] = []
    for kf in key_files:
        if not kf.is_file():
            continue
        try:
            return _load_master_key(kf, password)
        except KeyFileCorruptError as e:
            corrupt.append((kf, str(e)))
        except IntegrityError:
            rejected.append(kf)

    damaged = "; ".join(why for _, why in corrupt)
    if corrupt and not rejected:
        msg = (
            f"No key file in {keys_dir} could be read: all {len(corrupt)} "
            f"are unreadable or corrupt. {damaged}"
        )
    else:
        msg = f"Could not decrypt any key file in {keys_dir} — wrong password?"
        if rejected:
            msg += f" ({len(rejected)} key file(s) rejected it)"
        if corrupt:
            msg += (
                f" {len(corrupt)} more could not be read, so were not "
                f"checked: {damaged}"
            )
    raise NoKeyUnlockedError(msg, rejected, corrupt)


# ── Repository Reader ───────────────────────────────────────────

@dataclass(slots=True)
class BlobLocation:
    """Where a blob lives inside a pack file.

    #1077: one per blob of the repository, so slotted (no per-object
    dict): a million blobs fit in about a quarter of a gigabyte.
    """

    pack_id: str
    offset: int
    length: int
    blob_type: str  # "data" or "tree"
    uncompressed_length: int | None = None


@dataclass
class SnapshotMeta:
    """Parsed snapshot metadata."""

    snapshot_id: str
    time: str
    tree: str  # root tree blob ID
    paths: list[str] = field(default_factory=list)
    hostname: str = ""
    tags: list[str] = field(default_factory=list)
    #: #1008: the snapshot's summary (rustic writes one): its count of
    #: items that are not folders, and their bytes; None when absent.
    total_files: int | None = None
    total_bytes: int | None = None


def _read_or_skip(  # noqa: UP047 — the reader must run on Python 3.10
    read: Callable[[], Any], name: str, what: str,
    parse: Callable[[Any], _T], skip: bool,
) -> _T | None:
    """#1064: ``parse`` of what *read* returns (the decrypted JSON of the
    *what* file, ``"index"`` or ``"snapshot"``, named *name*), or
    ``None`` after a warning naming it, in tier 1's words (repo.c), when
    it cannot be read: one damaged file is skipped, not the end of the
    restore.  A file whose MAC passes but will not parse is skipped too
    (tier 1 stops there and points to tier 2; this reader is the last
    resort).  Without *skip*: raised, as IntegrityError naming the file.
    """
    err: BaseException
    try:
        return parse(read())
    except IntegrityError as exc:
        why, err = "failed authentication", exc
    except OSError as exc:
        why, err = "could not be read", exc
    except _PARSE_ERRORS as exc:
        why, err = "is corrupt", exc
    if not skip:
        raise IntegrityError(
            f"{what} file {name} {why}: {err}") from err
    _log(f"WARNING: {what} file {name} {why}; skipping")
    return None


class Repository:
    """One repository, read through its index: the Python reader's core.

    The restorer reads its repository through one, and so do the owner
    side's checks of a mirror (the burn's format check, the mirror
    damage scan, the snapshot walk of ``lcsas stage``).  It is made with
    a master key already unlocked (:func:`try_keys`) and reads nothing
    until :meth:`index` or :meth:`read_blob` is first called.

    The index is the repository's map from each blob to the pack and
    place it is stored in.  Every blob is found through it.
    """

    def __init__(
        self,
        path: Path,
        key: MasterKey,
        search: DiscSearch | None = None,
        *,
        skip_damaged: bool = False,
    ) -> None:
        """No file is read here.

        Args:
            path: The repository folder (``config``, ``index/``,
                ``snapshots/``, ``data/``).
            key: Its master key, from :func:`try_keys`.
            search: Where packs are found.  ``None`` (the default):
                ``path/data`` only, with no disc prompt, no pack cache
                and no disc catalog, so the search holds nothing to close.
            skip_damaged: #1064: an index file that cannot be read is
                skipped and named (a restore).  False (the default): it
                is raised, as IntegrityError naming the file.
        """
        self._path = path
        self._key = key
        # _log is looked up at each call, so a replaced _log is used.
        self._search = search if search is not None else DiscSearch(
            [path / "data"], repo_data=path / "data", interactive=False,
            log=lambda msg: _log(msg),
        )
        self._skip_damaged = skip_damaged
        self._blob_index: dict[str, BlobLocation] = {}
        # #1241: every location of a blob the index lists in more than
        # one pack, in the order they are tried (see _merge_index).
        self._blob_more: dict[str, list[BlobLocation]] = {}
        # The loaded index, read-only; None until it has loaded whole.
        self._view: Mapping[str, BlobLocation] | None = None
        # The search is told this repository's pack ids before its
        # first read (see read_blob).
        self._index_packs_set = False

    # ── Interface ────────────────────────────────────────────────

    def index(self) -> Mapping[str, BlobLocation]:
        """Each blob's location, by blob ID: a read-only view.

        Loaded on the first call (or the first :meth:`read_blob`) and
        kept once it has loaded whole.  A blob the index files list more
        than once maps to its last entry (#1241: :meth:`read_blob` tries
        every one).

        Raises:
            FileNotFoundError: the repository has no ``index/`` folder
                ("Index directory not found: ...").
            IntegrityError: an index file cannot be read and
                ``skip_damaged`` is False ("index file X <why>: <err>").
            OSError: the ``index/`` folder cannot be listed.
        """
        if self._view is None:
            self._load_index()
        assert self._view is not None
        return self._view

    def read_blob(self, blob_id: str) -> bytes:
        """The blob *blob_id*: read from its pack, authenticated (MAC),
        decrypted, decompressed when the index says so and checked
        against its ID (SHA-256).

        Each error carries the reason RESTORE_FAILURES.txt lists it with
        (``lcsas_reason``, #909).

        Raises:
            KeyError: "blob not in index: <id>".
            FileNotFoundError: "pack not found: <pack>", or "pack
                unreadable: <pack>" when a copy was found but could not
                be read.
            OSError: "pack unreadable: <pack>".
            IntegrityError: "pack damaged: <pack>" (in every copy found).
            RestoreAbortedError: the reader stopped at the disc prompt.
        """
        self.index()
        if blob_id not in self._blob_index:
            raise _with_reason(
                KeyError(f"Blob not found in index: {blob_id}"),
                f"blob not in index: {blob_id}",
            )

        if not self._index_packs_set:
            # Only this repository's packs are copied into the cache
            # (#1241: every pack a blob is listed in).
            self._search.set_index_packs(
                b.pack_id
                for part in (self._blob_index.values(),
                             *self._blob_more.values())
                for b in part)
            self._index_packs_set = True
        locs = self._blob_more.get(blob_id)
        if locs is None:
            return self._read_blob_at(blob_id, self._blob_index[blob_id])
        return self._read_blob_any(blob_id, locs)

    def read_doc(self, name: str) -> Any:
        """The parsed JSON of the repository file *name* (``"config"``,
        ``"index/<id>"``, ``"snapshots/<id>"``): decrypted, decompressed,
        with a pure-AES second attempt when it will not parse (#793).

        Raises:
            IntegrityError: the MAC check failed.
            OSError: the file cannot be read.
            One of ``_PARSE_ERRORS``: it will not parse.
        """
        path = self._path / name
        mk = self._key
        return _decrypt_and_parse(
            mk.encrypt, mk.mac_k, mk.mac_r, path.read_bytes(),
            lambda plain: json.loads(_unpack_repo_file(plain)),
            f"{path.parent.name}/{path.name[:12]}",
        )

    # ── The index ────────────────────────────────────────────────

    def _load_index(self) -> None:
        """Read and decrypt all index files → build blob location map.

        #1064: a damaged index file is skipped and named with
        ``skip_damaged``, as tier 1 does; the blobs only it knew are
        then listed as not in the index."""
        index_dir = self._path / "index"
        if not index_dir.is_dir():
            raise FileNotFoundError(f"Index directory not found: {index_dir}")

        self._blob_index = {}
        self._blob_more = {}
        supersedes: set[str] = set()
        index_data: list[tuple[str, list[tuple[str, BlobLocation]]]] = []
        skipped = 0

        def records(
            doc: Any,
        ) -> tuple[list[str], list[tuple[str, BlobLocation]]]:
            # Read whole here, so a malformed file is skipped as a whole.
            # #1127: every field is checked here, so a file of the wrong
            # shape is skipped ("is corrupt") rather than failing later,
            # outside this parse.  A list may be absent or null (Go's
            # empty list).
            def items(value: Any) -> list[Any]:
                if value is None:
                    return []
                if not isinstance(value, list):
                    raise TypeError("not a list")
                return value

            def whole(value: Any, least: int) -> int:
                if not _plain_int(value) or value < least:
                    raise ValueError(f"bad offset or length: {value!r}")
                return int(value)

            if not isinstance(doc, dict):
                raise TypeError("index is not a JSON object")
            supersedes = items(doc.get("supersedes"))
            if not all(isinstance(s, str) for s in supersedes):
                raise TypeError("supersedes is not a list of ids")
            got: list[tuple[str, BlobLocation]] = []
            for pack_entry in items(doc.get("packs")):
                pack_id = pack_entry["id"]
                if not isinstance(pack_id, str):
                    raise TypeError("pack id is not a string")
                for blob in items(pack_entry.get("blobs")):
                    blob_id, blob_type = blob["id"], blob["type"]
                    ulen = blob.get("uncompressed_length")
                    if not (isinstance(blob_id, str)
                            and isinstance(blob_type, str)):
                        raise TypeError("blob id or type is not a string")
                    got.append((blob_id, BlobLocation(
                        pack_id=pack_id,
                        offset=whole(blob["offset"], 0),
                        length=whole(blob["length"], 1),
                        # One "data" and one "tree" string, not one each.
                        blob_type=sys.intern(blob_type),
                        uncompressed_length=(
                            None if ulen is None else whole(ulen, 0)),
                    )))
            return list(supersedes), got

        def read(name: str) -> Callable[[], Any]:
            # read_doc is looked up on the instance at each call, so a
            # replaced read_doc is used.
            return lambda: self.read_doc(f"index/{name}")

        # #1077: one pass over the files, each parsed document dropped
        # once its entries are read; the superseded files are dropped
        # once every "supersedes" list is known.
        for idx_file in sorted(index_dir.iterdir()):
            if not idx_file.is_file():
                continue
            parsed = _read_or_skip(read(idx_file.name), idx_file.name,
                                   "index", records, self._skip_damaged)
            if parsed is None:
                skipped += 1
                continue
            supersedes.update(parsed[0])
            index_data.append((idx_file.name, parsed[1]))

        files = len(index_data)
        for i, (idx_name, recs) in enumerate(index_data):
            index_data[i] = (idx_name, [])  # #1077: freed as it is merged
            if idx_name not in supersedes:
                self._merge_index(recs)
            del recs
        self._order_locations()
        self._view = MappingProxyType(self._blob_index)

        if skipped:
            _log(f"{skipped} index file(s) failed authentication and were "
                 "skipped")
        _log(f"Loaded index: {len(self._blob_index)} blobs "
             f"across {files} index files.")

    def _merge_index(self, recs: list[tuple[str, BlobLocation]]) -> None:
        """Add one index file's entries to the blob index.

        The last entry of a blob stays the one in ``_blob_index`` (what
        ``lcsas stage`` reads).  #1241: a blob listed more than once
        (after a prune that repacked, or a backup that wrote it again)
        also gets every entry in ``_blob_more``; when none is listed
        twice (the usual case) the dict is updated at C speed."""
        index = self._blob_index
        ids = [blob_id for blob_id, _loc in recs]
        if index.keys().isdisjoint(ids):
            before = len(index)
            index.update(recs)
            if len(index) - before == len(recs):
                return
            # Listed twice in this one file.
            mine: dict[str, list[BlobLocation]] = {}
            for blob_id, loc in recs:
                mine.setdefault(blob_id, []).append(loc)
            for blob_id, locs in mine.items():
                if len(locs) > 1:
                    self._blob_more[blob_id] = locs
            return
        for blob_id, loc in recs:
            old = index.get(blob_id)
            if old is not None:
                self._blob_more.setdefault(blob_id, [old]).append(loc)
            index[blob_id] = loc

    def _order_locations(self) -> None:
        """#1241: the locations of a blob listed more than once, in the
        order they are tried: by pack id, then offset, one per pack
        (tier 1: blob_id_qsort_cmp, lcsas_blob_index_next).  A blob left
        with one pack is dropped from ``_blob_more``."""
        for blob_id in list(self._blob_more):
            locs = sorted(self._blob_more[blob_id],
                          key=lambda loc: (loc.pack_id, loc.offset))
            one: list[BlobLocation] = []
            for loc in locs:
                if not one or one[-1].pack_id != loc.pack_id:
                    one.append(loc)
            if len(one) > 1:
                self._blob_more[blob_id] = one
            else:
                del self._blob_more[blob_id]

    # ── Blobs ────────────────────────────────────────────────────

    def _read_blob_any(self, blob_id: str, locs: list[BlobLocation]) -> bytes:
        """#1241: the blob from the first of its locations (by pack id;
        the first ``_BLOB_LOCS_MAX``, and a line says so when there are
        more) whose pack is found and serves it.  Every pack is first
        looked for without asking for a disc, so no disc is asked for
        while another pack of the blob is in a drive.  Then, at a
        terminal, discs are asked for in the same order: for each pack
        the catalog places on a disc, by its discs (for a pack whose copy
        was damaged or unreadable, another copy, as for a blob in one
        pack; that copy's damage is not said again); a pack it places on
        none (a pack a prune removed, or no catalog yet) only when it
        places none of them, and only the first such pack not found,
        since an 's' at a box that names no disc stops all asking.  Last,
        the packs not asked for are looked for once more in the drives.
        When none serves, the worst failure is raised (damaged, then
        unreadable, then not found; of packs not found, one that was
        asked for; else the first location with it).  Tier 1 does the
        same (repo.c, lcsas_repo_read_blob_any)."""
        search = self._search
        if len(locs) > _BLOB_LOCS_MAX:
            _log(f"the index lists a blob in more than {_BLOB_LOCS_MAX} "
                 f"packs; the first {_BLOB_LOCS_MAX} are tried.")
            locs = locs[:_BLOB_LOCS_MAX]
        asks = search.interactive
        rounds = 2 if asks and not search.stop_asking else 1
        failures: list[BaseException] = []
        asked = [False] * len(locs)
        try:
            search.interactive = asks and rounds == 1
            for loc in locs:
                try:
                    return self._read_blob_at(blob_id, loc)
                except (IntegrityError, OSError) as exc:
                    failures.append(exc)
            if rounds == 2:
                search.interactive = True
                named = [search.names_a_disc(loc.pack_id) for loc in locs]
                missing = [_failure_rank(exc) == 1 for exc in failures]
                if any(named):
                    asked = named
                elif True in missing:
                    first = missing.index(True)
                    asked = [k == first for k in range(len(locs))]
                for k, loc in enumerate(locs):
                    if not asked[k]:
                        continue
                    search.quiet_set_aside = isinstance(
                        failures[k], IntegrityError)
                    try:
                        return self._read_blob_at(blob_id, loc)
                    except (IntegrityError, OSError) as exc:
                        failures[k] = exc
                    finally:
                        search.quiet_set_aside = False
                # The packs not asked for, once more in the drives only:
                # a disc may have gone in at the prompt.
                search.interactive = False
                stop_asking = search.stop_asking
                search.stop_asking = False
                try:
                    for k, loc in enumerate(locs):
                        if asked[k] or _failure_rank(failures[k]) != 1:
                            continue
                        try:
                            return self._read_blob_at(blob_id, loc)
                        except (IntegrityError, OSError) as exc:
                            failures[k] = exc
                finally:
                    search.stop_asking = stop_asking
        finally:
            search.interactive = asks
        worst = max(range(len(failures)),
                    key=lambda k: (_failure_rank(failures[k]), asked[k], -k))
        raise failures[worst]

    def _read_blob_at(self, blob_id: str, loc: BlobLocation) -> bytes:
        """Read the blob *blob_id* at *loc*: one pack, every copy of it
        (#1072), with the reason a failure is listed with."""
        try:
            # #1072: a copy whose bytes fail authentication is set aside
            # and another copy is read; when none is left, the first
            # failure is raised here (the pack is damaged).
            return self._search.read_blob(
                loc.pack_id, loc.offset, loc.length,
                lambda encrypted: self._decrypt_and_decode(
                    blob_id, loc, encrypted),
                (IntegrityError,),
            )
        except FileNotFoundError as exc:
            # A copy that was found but could not be read is set aside
            # and the search ends here too: it is unreadable, not missing.
            why = ("pack unreadable"
                   if self._search.pack_was_unreadable(loc.pack_id)
                   else "pack not found")
            _with_reason(exc, f"{why}: {loc.pack_id}")
            raise
        except OSError as exc:
            _with_reason(exc, f"pack unreadable: {loc.pack_id}")
            raise
        except IntegrityError as exc:
            # A short pack, a MAC that fails, a bad zstd frame and a
            # wrong content hash all say the same: the stored bytes are
            # not what was written (in every copy found).
            _with_reason(exc, f"pack damaged: {loc.pack_id}")
            raise

    def _decrypt_and_decode(
        self, blob_id: str, loc: BlobLocation, encrypted: bytes,
    ) -> bytes:
        """Decrypt, decompress and hash-check the bytes of one blob."""
        mk = self._key
        plaintext = _decrypt_authenticated(
            mk.encrypt, mk.mac_k, mk.mac_r, encrypted)
        try:
            return self._decode_blob(blob_id, loc, plaintext)
        except IntegrityError:
            # The MAC passed, so the ciphertext is what was written.  If a
            # native AES did the decryption, get a second opinion from the
            # pure code before calling the blob bad: a backend that turned
            # wrong after its self-test must not cost files.
            if not _aes_ctr_fast().is_native(len(encrypted) - 32):
                raise
            second = _decrypt_authenticated(
                mk.encrypt, mk.mac_k, mk.mac_r, encrypted, pure=True)
            if second == plaintext:
                raise
            decoded = self._decode_blob(blob_id, loc, second)
            _aes_ctr_fast().disable(
                f"gave wrong output for blob {blob_id[:12]}"
            )
            return decoded

    def _decode_blob(
        self, blob_id: str, loc: BlobLocation, plaintext: bytes,
    ) -> bytes:
        """Decompress (if the index says so) and hash-check a blob."""
        # Handle zstd compression.  The restic repository-v2 index contract is
        # the discriminator: a blob is compressed iff its index entry
        # carries `uncompressed_length`.  Auto-compression stores
        # incompressible blobs (e.g. an archived `.zst` file) UNcompressed,
        # and those can legitimately begin with the zstd magic — so never
        # infer compression from leading bytes when the index has spoken.
        try:
            if loc.uncompressed_length is not None:
                plaintext = _decompress_zstd(
                    plaintext, max_output_size=loc.uncompressed_length
                )
            elif (
                plaintext[:4] == _ZSTD_MAGIC
                and hashlib.sha256(plaintext).hexdigest() != blob_id
            ):
                # Index silent (v1 repository / legacy index): the raw SHA-256 is
                # authoritative.  Only decompress if the raw bytes do not
                # already hash to the blob id.
                plaintext = _decompress_zstd(
                    plaintext, max_output_size=len(plaintext) * 20
                )
        except _ZSTD_ERRORS as exc:
            # A blob that decrypts (MAC-valid) but whose zstd frame is
            # corrupt must count as a BAD BLOB, not an abort: raise
            # IntegrityError so tolerant tier-3 restore records the failure
            # and continues, honouring the 'one bad blob never aborts'
            # contract (#374).  Strict mode still surfaces it (as an
            # IntegrityError) exactly like a hash mismatch.
            raise IntegrityError(
                f"Blob {blob_id} failed zstd decompression: {exc}"
            ) from exc

        # Verify content hash
        actual_hash = hashlib.sha256(plaintext).hexdigest()
        if actual_hash != blob_id:
            raise IntegrityError(
                f"Blob content hash mismatch: expected {blob_id}, "
                f"got {actual_hash}"
            )

        return plaintext


class PurePythonRestorer:
    """Tier 3, the Python reader: a restic repository restore engine.

    This is a *last-resort* fallback.  Use ``rustic`` or ``restic``
    whenever possible — they are orders of magnitude faster.

    The restorer expects a fully-assembled repository cache (i.e., all
    pack files already copied to ``repo_path/data/``).  Use
    ``RestoreExecutor.prepare_cache()`` and ``ingest_volume()`` first.
    """

    def __init__(
        self,
        repo_path: Path,
        password_file: Path | None = None,
        password: bytes | None = None,
        pack_search_paths: list[Path] | None = None,
        interactive: bool = True,
        catalog_path: Path | None = None,
        strict: bool = False,
        pack_cache_dir: Path | None = None,
        resume: bool = True,
        meta_disc: Path | None = None,
        prompt_in: Callable[[], str] | None = None,
        prompt_out: Callable[[str], None] | None = None,
        repo_id: str | None = None,
    ) -> None:
        """Initialize the restorer.

        Provide either *password_file* or raw *password*, not both.

        Args:
            repo_path: Path to an assembled restic repository.
            password_file: File containing the raw password on the first line.
            password: Raw password bytes (alternative to password_file).
            pack_search_paths: Optional list of additional roots to scan for
                pack files (each may contain ``data/<XX>/<hex>`` or ``data/<hex>``).
                Defaults to ``[repo_path / "data"]`` -- preserves legacy behaviour
                for single-disc / pre-assembled-cache callers.  Multi-disc tier-3
                invocation passes one ``--mount-point`` per data disc (see
                ``recovery/scripts/restore.sh``).
            interactive: If True (default), the disc search
                (``DiscSearch`` in ``_disc_search.py``) prints the
                LCSAS disc-swap prompt to stderr and blocks on stdin when
                a pack is not found in any configured search path, then
                rescans (up to ``DiscSearch._DISC_SWAP_MAX_RETRIES`` times).
                ``q`` or the end of input there raises
                ``RestoreAbortedError``, which stops the whole restore
                (#658).  If False, the search raises FileNotFoundError on
                a miss (matches pre-#234 behaviour; tests that pin the raise
                contract must opt out explicitly).  The tier-3 CLI sets
                this from ``--interactive on|off|auto`` (auto = isatty);
                see ``standalone_builder.py``.
            catalog_path: Optional **explicit override** path to an LCSAS
                disc catalog (``catalog.db``).  When supplied, the disc-swap
                prompt resolves the missing pack ID to one or more volume
                labels via the catalog and prints them in the SAME framed
                shape that tier-1 emits (see
                ``recovery/src/lcsas-restore/disc_locator.c::print_prompt``).
                Heirs (and the blind-restore test agent's pattern matcher)
                rely on that exact phrasing.  A missing, corrupt, or locked
                catalog gives tier 1's "(no disc catalog yet: insert your
                newest data disc)" line (#967), and one that cannot be
                read is named once; lookups never raise.

                When ``None`` (the default), the restorer auto-discovers a
                ``catalog.db`` lazily from ``pack_search_paths``: each
                disc-swap prompt cycle re-scans the mount roots so a catalog
                that becomes reachable mid-restore (e.g. the heir just
                inserted a data disc that carries a disc catalog)
                is picked up on the next prompt fire.  See
                ``DiscSearch._discover_catalog`` for the search order.
                This addresses issue #253 -- without
                it, ``restore.sh``'s one-shot catalog-pick scan misses any
                catalog that lives on a data disc not yet mounted at startup.
            strict: If False (default), tree traversal is *tolerant*: a
                corrupt blob, a missing index entry, or an unreadable
                pack (after disc-swap retries are exhausted) records a
                failure and the restore *continues*, so one bad blob can
                never abort the whole last-resort restore.  After
                traversal, ``restore()`` writes ``RESTORE_FAILURES.txt``
                under the target and exposes the count via ``.failures``.
                If True, the legacy raise-first contract is preserved:
                the first such error aborts the restore.  Tier 3 (the
                Python reader) defaults to tolerant; callers that
                want all-or-nothing semantics opt in explicitly.
            pack_cache_dir: Optional pack cache folder (#602), the
                ``LCSAS_PACK_CACHE_DIR`` of tier 1.  When a pack is found
                on a data disc, every pack of this repository on that
                disc is copied into ``<cache>/data/<XX>/<hex>``, so each
                data disc is needed once.  The cache is searched first.
                ``None`` (the default): no cache.
            resume: If True (default), a file already at its path with
                the node's size and mtime (within 2 seconds, for FAT)
                is kept and its data is not read (#729), as tier 1 and
                rustic do.  False restores every file again.
            meta_disc: Optional mount point of the meta disc (tier 1's
                ``--meta-disc``).  While it is mounted, nothing on it is
                searched, so it can be ejected and the drive reused.
                Each root is also searched one level down (a disc
                mounted at ``/media/<user>/<LABEL>`` under the root
                ``/media/<user>``), as tier 1 searches its mount
                parents.
            prompt_in: Reads one line of the answer at the disc prompt
                ("" at the end of input).  ``None`` (the default): stdin.
            prompt_out: Writes the disc prompt and the lines around it.
                ``None`` (the default): stderr.
            repo_id: The backup set being restored (#950: the reader
                passes its ``--repo`` folder's name, as in
                ``metadata/<id>``).  A disc catalog with no pack of it
                is another archive's and is not used for the prompt.
                ``None`` (the default): every catalog is used.
        """
        self.repo_path = repo_path
        self._strict = strict
        # (relative path, blob_id-or-"", reason) for each node that
        # could not be restored under tolerant traversal.  Reset at the
        # top of every restore() call.
        self._failures: list[tuple[str, str, str]] = []
        # Every item not restored, errors or not, in walk order: the rows
        # of RESTORE_FAILURES.txt (#783).  _skipped counts the ones that
        # are not errors (special files, links the target cannot hold).
        self._rows: list[tuple[str, str, str]] = []
        self._skipped: dict[str, int] = {_NR_SPECIAL: 0, _NR_LINK: 0}
        if password is not None:
            self._password = password
        elif password_file is not None:
            self._password = read_password_file(password_file)
        else:
            raise ValueError("Provide either password_file or password")

        self._master_key: MasterKey | None = None
        self._blob_index: dict[str, BlobLocation] | None = None
        # #1241: every location of a blob the index lists in more than
        # one pack, in the order they are tried (see _merge_index).
        self._blob_more: dict[str, list[BlobLocation]] = {}
        # Tree blobs kept from the count pass for the restore pass
        # (#602); emptied when restore() returns.
        self._tree_cache: dict[str, bytes] = {}
        self._tree_cache_bytes = 0
        self._snapshots: list[SnapshotMeta] | None = None
        # #1064: skip a damaged index or snapshot file (see _ensure_loaded).
        self._skip_damaged = False
        # #1064: the snapshot files that could not be read.
        self._unreadable_snapshots: list[str] = []
        # #1064: the walk of the snapshot's tree began (see walk_started).
        self._walk_started = False
        # #1077: (the target as written to, as given), when they differ.
        self._io_root: tuple[str, str] | None = None

        # #729: keep files an earlier run finished; count them.
        self._resume = resume
        self._resumed = 0

        # The disc search (#884): the pack cache, the search roots (the
        # legacy ``repo_path/data`` when none are given), the discs
        # mounted below them and the disc prompt.  Made after the
        # password check, so a bad call leaves no pack cache folder.
        # _log is looked up at each call, so a replaced _log is used.
        self._search = DiscSearch(
            list(pack_search_paths) if pack_search_paths
            else [repo_path / "data"],
            meta_disc=meta_disc,
            pack_cache=pack_cache_dir,
            catalog_path=catalog_path,
            interactive=interactive,
            repo_data=repo_path / "data",
            log=lambda msg: _log(msg),
            prompt_in=prompt_in,
            prompt_out=prompt_out,
            repo_id=repo_id,
        )
        # The search is told this repository's pack ids before its
        # first read (see _read_blob).
        self._index_packs_set = False

        # Progress reporting state — reset at the top of every
        # restore() call.  _progress_enabled is read from the env once
        # at construction so the heir can silence output with
        # LCSAS_PROGRESS=0 without re-reading the env per file.
        self._progress_enabled: bool = (
            os.environ.get("LCSAS_PROGRESS", "1") != "0"
        )
        self._progress_total_files: int = 0
        self._progress_done_files: int = 0
        self._progress_done_bytes: int = 0
        self._progress_last_emit_files: int = 0
        self._progress_last_emit_bytes: int = 0
        # #967: the bytes of the files to restore (from the count pass),
        # when the restore pass started, and when a line was last said.
        self._progress_total_bytes: int = 0
        self._progress_started: float = 0.0
        self._progress_last_emit_time: float = 0.0
        self._progress_emitted: bool = False

    # ── Public API ───────────────────────────────────────────────

    def restore(
        self,
        target: Path,
        snapshot_id: str | None = None,
    ) -> SnapshotMeta:
        """Restore a snapshot to *target*.

        If *snapshot_id* is ``None``, restores the most recent snapshot.

        Args:
            target: Directory to write restored files into.
            snapshot_id: Optional specific snapshot to restore.

        Returns:
            SnapshotMeta for the restored snapshot.

        Raises:
            RestoreAbortedError: the reader typed ``q`` at the disc
                prompt, its input ended there, or the target filesystem
                is full (#658).  Its ``exit_code`` says which.

        Note:
            Under the default tolerant mode (``strict=False``), a
            per-node failure does not raise — the count is available on
            ``self.failures`` after this returns, and a
            ``RESTORE_FAILURES.txt`` manifest is written under *target*.
        """
        self._walk_started = False
        self._io_root = None
        self._ensure_loaded()
        self._failures = []
        self._rows = []
        self._skipped = {_NR_SPECIAL: 0, _NR_LINK: 0}
        self._files_done = 0

        if snapshot_id is not None:
            snap = self._find_snapshot(snapshot_id)
        else:
            snap = self._latest_snapshot()
            if self._unreadable_snapshots:
                self._choose_instead_of_latest(snap)

        # #952: which backup this is, by its date, as tier 1 says it
        # (main.c).  #1064: "the newest" only when every snapshot file
        # could be read: one that could not may be newer.  #1008: "on
        # this disc", the one the backup set folder came from: the heir
        # may have chosen an older disc.
        date = backup_date(snap.time)
        newest = self._latest_snapshot()
        if self._unreadable_snapshots:
            _log(f"Restoring the backup of {date}.")
        elif snap is newest:
            _log(f"Restoring the backup of {date}, the newest on this disc.")
        else:
            _log(f"Restoring the backup of {date}; the newest on this disc "
                 f"is of {backup_date(newest.time)}.")
        # #1008: where to, not the snapshot id.
        _log(f"Restoring to {target}")

        # Reset progress state for this restore call.  The pre-pass
        # below only reads tree blobs (which are small), not data
        # blobs, so the cost is negligible relative to the restore.
        self._progress_done_files = 0
        self._progress_done_bytes = 0
        self._progress_last_emit_files = 0
        self._progress_last_emit_bytes = 0
        self._progress_total_files = 0
        self._progress_total_bytes = 0
        self._progress_emitted = False
        self._resumed = 0
        if self._progress_enabled:
            self._progress_total_files = self._count_files(snap.tree)
            # #1008: the snapshot's own totals when it has them: the
            # count above stops at a folder on a disc not in a drive.
            if snap.total_files is not None:
                self._progress_total_files = snap.total_files
            if snap.total_bytes is not None:
                self._progress_total_bytes = snap.total_bytes
            _log(f"Counted {self._progress_total_files} file(s) to restore.")
            self._say_slow_aes_estimate()
        self._progress_started = time.monotonic()
        self._progress_last_emit_time = self._progress_started

        # #1077: on Windows the walk writes through the extended-length
        # form of the target (\\?\C:\...), so a path past 260
        # characters is restored without LongPathsEnabled, as tier 1
        # does (posix_compat.h); paths are shown in the form given.
        shown_target = target
        target = _io_path(target)
        self._io_root = (str(target), str(shown_target))
        target.mkdir(parents=True, exist_ok=True)
        self._walk_started = True
        try:
            self._restore_tree(snap.tree, target)
        except BaseException:
            # #658, #1064: the restore stops here (a disc prompt quit, a
            # full disk, or an error this reader did not expect); still
            # list the items that were not restored before the stop.
            if self._rows:
                self._write_failure_manifest(target)
            raise
        finally:
            self._tree_cache.clear()
            self._tree_cache_bytes = 0

        # Force a final 100% line so the last reported count matches
        # the total — otherwise the heir sees e.g. 47/50 and
        # wonders if the last 3 files were skipped.
        self._emit_progress(force=True)

        if self._resumed:
            _log(
                f"{self._resumed} file(s) were already restored by an "
                "earlier run and were kept."
            )

        # #783: how many items were not restored, of each kind, and
        # where the list is.  Tier 1 prints the same sentences.  Only
        # errors keep the restore from being complete.
        if self._skipped[_NR_SPECIAL]:
            _log(
                f"{self._skipped[_NR_SPECIAL]} special file(s) were not "
                "restored: pipes, sockets or devices that this system "
                "cannot create.  They hold no data."
            )
        if self._skipped[_NR_LINK]:
            _log(
                f"{self._skipped[_NR_LINK]} link(s) were not restored: the "
                "target file system does not support symlinks."
            )
        # #983: a run that could not ask for a disc (no terminal) names
        # the discs that hold the packs it did not find, as the disc box
        # would have: here and above the rows of RESTORE_FAILURES.txt.
        discs: list[str] = []
        if not self._search.interactive:
            discs = self._search.name_discs(dict.fromkeys(
                reason[len(_PACK_NOT_FOUND):]
                for _path, _blob, reason in self._failures
                if reason.startswith(_PACK_NOT_FOUND)
            ))
            # The catalog copies it made are not needed again.
            self._search.close()
        for line in discs:
            _log(line)
        if self._failures:
            _log(f"ERROR: {len(self._failures)} item(s) were NOT restored.")
        self._write_failure_manifest(target, discs)
        if self._rows:
            _log(f"See {shown_target}/{_FAILURES_NAME} for the list.")
        # #949, #1008: files, not rows (a folder is one row), and what the
        # others need (tier 1 prints the same lines at the end of an
        # incomplete restore).
        if self._failures:
            need_disc = not any(self._skipped.values()) and all(
                reason.startswith(_PACK_NOT_FOUND)
                for _path, _blob, reason in self._failures)
            for line in self._search.report_skips(
                    self._files_done, snap.total_files, need_disc):
                _log(line)
        if not self._failures:
            _log(f"The backup of {date} is restored.")
            _log("Restore complete.")
        if snapshot_id is None:
            self._say_other_sources(snap)
        return snap

    def _say_other_sources(self, snap: SnapshotMeta) -> None:
        """#1191: "latest" restores one snapshot, the newest of the whole
        backup set.  When the set also has snapshots of other folders
        (or of another computer) made within a day of it
        (:func:`other_sources`), say which and how to restore one.  What
        is restored does not change.  Said after the restore ends,
        whether everything was restored or not, so each line is kept
        within 80 columns with the log's prefix."""
        assert self._snapshots is not None
        others = other_sources(self._snapshots, snap)
        if not others:
            return
        n = len(others)
        what = ("other folders or computers" if any(h for _s, h in others)
                else "other folders")
        _log("Note: a restore takes one snapshot, the newest.  This backup")
        _log(f"      set also has {n} snapshot{'' if n == 1 else 's'} of "
             f"{what},")
        _log("      made within a day of it:")
        for other, host in others[:_OTHER_SOURCES_SHOWN]:
            where = ", ".join(_visible(p) for p in
                              snapshot_source(other)[1]) or "(no folders)"
            if host:
                where += f" on computer {_visible(host)}"
            _log(f"        {where}  ({_visible(backup_date(other.time))})")
        if n > _OTHER_SOURCES_SHOWN:
            _log(f"        and {n - _OTHER_SOURCES_SHOWN} more")
        _log("      --list-snapshots lists every snapshot; to restore one,")
        _log("      run again with --snapshot ID.")

    def _choose_instead_of_latest(self, snap: SnapshotMeta) -> None:
        """#1064, #662: a snapshot file could not be read, and it may be
        the newest.  Restoring the newest that could be read without a
        word would restore older data and still end well, so: stop, or
        ask when someone is at the keyboard.  Tier 1's words (main.c).

        Raises:
            SnapshotChoiceError: not restoring "latest".
        """
        first = self._unreadable_snapshots[0]
        _log(f"WARNING: {len(self._unreadable_snapshots)} snapshot file(s) "
             f"could not be read (first: {first}).")
        _log("         The newest snapshot may be one of them.")
        _log(f"         The newest snapshot that could be read is "
             f"{snap.snapshot_id[:8]} from {snap.time}.")
        if not self._search.interactive:
            raise SnapshotChoiceError(
                'ERROR: not restoring "latest" without a choice.  Run again '
                f"with --snapshot {snap.snapshot_id[:8]} to restore that "
                "snapshot, or use another copy of the disc.")
        answer = self._search.ask(
            f"Restore snapshot {snap.snapshot_id[:8]} instead? [y/N] ")
        if answer[:1] not in ("y", "Y"):
            raise SnapshotChoiceError("Not restoring.")

    @property
    def unreadable_snapshots(self) -> list[str]:
        """#1064: the names of the snapshot files that could not be read
        (their warnings were said when they were loaded)."""
        return list(self._unreadable_snapshots)

    @property
    def key_unlocked(self) -> bool:
        """#1064: has a key file unlocked the repository?"""
        return self._master_key is not None

    @property
    def walk_started(self) -> bool:
        """#1064: did the last ``restore`` begin to write the snapshot's
        files?  An error after this point stopped a restore part way."""
        return self._walk_started

    @property
    def failures(self) -> int:
        """Number of nodes that could not be restored in the last run.

        Zero on a clean restore.  Non-zero under tolerant mode when one
        or more items could not be restored because of an error;
        ``RESTORE_FAILURES.txt`` under the target lists them.  Special
        files this system cannot create and links the target file
        system cannot hold are not counted here (see ``skipped``).
        """
        return len(self._failures)

    @property
    def skipped(self) -> int:
        """Items not restored in the last run that are not errors (#783):
        special files this system cannot create, and links the target
        file system cannot hold.  Listed in ``RESTORE_FAILURES.txt``."""
        return sum(self._skipped.values())

    def _write_failure_manifest(
        self, target: Path, notes: list[str] | None = None,
    ) -> None:
        """Write ``RESTORE_FAILURES.txt``: one row per item not restored.

        Each row is the path, the reason and the blob id implicated
        (empty when the failure was not blob-scoped), tab-separated,
        exactly as tier 1 writes them.  *notes* (#983: the discs that
        hold the packs not found) go above the column line, where the
        scripts that count the rows do not read.  With no rows, a file of that
        name left by an earlier run is removed (only one that starts
        with our header), so it never describes an older run.
        """
        manifest = target / _FAILURES_NAME
        if not self._rows:
            try:
                if _entry_kind(manifest) == "file":
                    with open(manifest, "rb") as f:
                        if f.read(6) == b"LCSAS ":
                            manifest.unlink()
            except OSError:
                pass
            return
        lines = list(_FAILURES_HEADER[:-1])
        if notes:
            lines += [*notes, ""]
        lines.append(_FAILURES_HEADER[-1])
        for path, blob_id, reason in self._rows:
            # _visible: a tab or newline in a restored name (#781) must
            # not split the row.
            lines.append(f"{_visible(path)}\t{_visible(reason)}\t{blob_id}")
        try:
            if _make_way(manifest, "file") is not None:
                raise IsADirectoryError(str(manifest))
            # backslashreplace: a restored name that is not valid UTF-8
            # (#781) reaches here as a surrogate-escaped str.
            manifest.write_text(
                "\n".join(lines) + "\n", encoding="utf-8",
                errors="backslashreplace",
            )
        except OSError as exc:
            # The manifest is best-effort: never let writing it mask the
            # fact that the bulk of the data did restore.
            _log(f"Could not write {self._shown(manifest)}: {exc}")

    def list_snapshots(self) -> list[SnapshotMeta]:
        """Return all snapshots sorted by time (oldest first)."""
        self._ensure_loaded()
        assert self._snapshots is not None
        return list(self._snapshots)

    def verify_key(self) -> bool:
        """Test whether the password can decrypt the repository.

        Returns True if key decryption succeeds, False otherwise.
        """
        try:
            self._load_key()
            return True
        except IntegrityError:
            return False

    # ── Loading / Initialization ─────────────────────────────────

    def _ensure_loaded(self) -> None:
        """Load key, index, and snapshots if not already done.

        #1064: loaded here (for a restore, a listing, a walk), a damaged
        index or snapshot file is skipped and named unless ``strict``.
        Called directly (the burn's format check), ``_load_index`` and
        ``_load_snapshots`` raise on one, as before.
        """
        if self._master_key is None:
            self._load_key()
        self._skip_damaged = not self._strict
        try:
            if self._blob_index is None:
                self._load_index()
            if self._snapshots is None:
                self._load_snapshots()
        finally:
            self._skip_damaged = False

    def _load_key(self) -> None:
        """Decrypt the master key from the repository's key files."""
        keys_dir = self.repo_path / "keys"
        self._master_key = try_keys(keys_dir, self._password)
        _log("Master key decrypted successfully.")

    def _decrypt(self, encrypted: bytes, *, pure: bool = False) -> bytes:
        """Decrypt data using the master key."""
        assert self._master_key is not None
        mk = self._master_key
        return _decrypt_authenticated(
            mk.encrypt, mk.mac_k, mk.mac_r, encrypted, pure=pure,
        )

    def _decrypt_file(self, path: Path) -> bytes:
        """Read, decrypt, and (if needed) decompress a repository file.

        See ``_unpack_repo_file`` for the compression byte.  No second
        AES attempt here: ``_read_json_file`` is the reader with one.
        """
        return _unpack_repo_file(self._decrypt(path.read_bytes()))

    def _read_json_file(self, path: Path) -> Any:
        """Decrypt, decompress and parse an index, snapshot or config file.

        With a pure-AES second attempt when it will not parse (#793).
        """
        assert self._master_key is not None
        mk = self._master_key
        return _decrypt_and_parse(
            mk.encrypt, mk.mac_k, mk.mac_r, path.read_bytes(),
            lambda plain: json.loads(_unpack_repo_file(plain)),
            f"{path.parent.name}/{path.name[:12]}",
        )

    def _read_repo_doc(
        self, path: Path, what: str, parse: Callable[[Any], _T],
    ) -> _T | None:
        """#1064: ``parse`` of the decrypted JSON of the *what* file
        (``"index"`` or ``"snapshot"``) at *path*, or ``None`` after a
        warning naming it, in tier 1's words (repo.c), when it cannot be
        read: one damaged file is skipped, not the end of the restore.
        A file whose MAC passes but will not parse is skipped too (tier
        1 stops there and points to tier 2; this reader is the last
        resort).  Outside ``_ensure_loaded`` or with ``strict``: raised,
        as IntegrityError naming the file.
        """
        err: BaseException
        try:
            return parse(self._read_json_file(path))
        except IntegrityError as exc:
            why, err = "failed authentication", exc
        except OSError as exc:
            why, err = "could not be read", exc
        except _PARSE_ERRORS as exc:
            why, err = "is corrupt", exc
        if not self._skip_damaged:
            raise IntegrityError(
                f"{what} file {path.name} {why}: {err}") from err
        _log(f"WARNING: {what} file {path.name} {why}; skipping")
        return None

    def _load_index(self) -> None:
        """Read and decrypt all index files → build blob location map.

        #1064: a damaged index file is skipped and named, as tier 1 does;
        the blobs only it knew are then listed as not in the index."""
        index_dir = self.repo_path / "index"
        if not index_dir.is_dir():
            raise FileNotFoundError(f"Index directory not found: {index_dir}")

        self._blob_index = {}
        self._blob_more = {}
        supersedes: set[str] = set()
        index_data: list[tuple[str, list[tuple[str, BlobLocation]]]] = []
        skipped = 0

        def records(
            doc: Any,
        ) -> tuple[list[str], list[tuple[str, BlobLocation]]]:
            # Read whole here, so a malformed file is skipped as a whole.
            # #1127: every field is checked here, so a file of the wrong
            # shape is skipped ("is corrupt") rather than failing later,
            # outside this parse.  A list may be absent or null (Go's
            # empty list).
            def items(value: Any) -> list[Any]:
                if value is None:
                    return []
                if not isinstance(value, list):
                    raise TypeError("not a list")
                return value

            def whole(value: Any, least: int) -> int:
                if not _plain_int(value) or value < least:
                    raise ValueError(f"bad offset or length: {value!r}")
                return int(value)

            if not isinstance(doc, dict):
                raise TypeError("index is not a JSON object")
            supersedes = items(doc.get("supersedes"))
            if not all(isinstance(s, str) for s in supersedes):
                raise TypeError("supersedes is not a list of ids")
            got: list[tuple[str, BlobLocation]] = []
            for pack_entry in items(doc.get("packs")):
                pack_id = pack_entry["id"]
                if not isinstance(pack_id, str):
                    raise TypeError("pack id is not a string")
                for blob in items(pack_entry.get("blobs")):
                    blob_id, blob_type = blob["id"], blob["type"]
                    ulen = blob.get("uncompressed_length")
                    if not (isinstance(blob_id, str)
                            and isinstance(blob_type, str)):
                        raise TypeError("blob id or type is not a string")
                    got.append((blob_id, BlobLocation(
                        pack_id=pack_id,
                        offset=whole(blob["offset"], 0),
                        length=whole(blob["length"], 1),
                        # One "data" and one "tree" string, not one each.
                        blob_type=sys.intern(blob_type),
                        uncompressed_length=(
                            None if ulen is None else whole(ulen, 0)),
                    )))
            return list(supersedes), got

        # #1077: one pass over the files, each parsed document dropped
        # once its entries are read; the superseded files are dropped
        # once every "supersedes" list is known.
        for idx_file in sorted(index_dir.iterdir()):
            if not idx_file.is_file():
                continue
            parsed = self._read_repo_doc(idx_file, "index", records)
            if parsed is None:
                skipped += 1
                continue
            supersedes.update(parsed[0])
            index_data.append((idx_file.name, parsed[1]))

        files = len(index_data)
        for i, (idx_name, recs) in enumerate(index_data):
            index_data[i] = (idx_name, [])  # #1077: freed as it is merged
            if idx_name not in supersedes:
                self._merge_index(recs)
            del recs
        self._order_locations()

        if skipped:
            _log(f"{skipped} index file(s) failed authentication and were "
                 "skipped")
        _log(f"Loaded index: {len(self._blob_index)} blobs "
             f"across {files} index files.")

    def _merge_index(self, recs: list[tuple[str, BlobLocation]]) -> None:
        """Add one index file's entries to the blob index.

        The last entry of a blob stays the one in ``_blob_index`` (what
        ``lcsas stage`` reads).  #1241: a blob listed more than once
        (after a prune that repacked, or a backup that wrote it again)
        also gets every entry in ``_blob_more``; when none is listed
        twice (the usual case) the dict is updated at C speed."""
        index = self._blob_index
        assert index is not None
        ids = [blob_id for blob_id, _loc in recs]
        if index.keys().isdisjoint(ids):
            before = len(index)
            index.update(recs)
            if len(index) - before == len(recs):
                return
            # Listed twice in this one file.
            mine: dict[str, list[BlobLocation]] = {}
            for blob_id, loc in recs:
                mine.setdefault(blob_id, []).append(loc)
            for blob_id, locs in mine.items():
                if len(locs) > 1:
                    self._blob_more[blob_id] = locs
            return
        for blob_id, loc in recs:
            old = index.get(blob_id)
            if old is not None:
                self._blob_more.setdefault(blob_id, [old]).append(loc)
            index[blob_id] = loc

    def _order_locations(self) -> None:
        """#1241: the locations of a blob listed more than once, in the
        order they are tried: by pack id, then offset, one per pack
        (tier 1: blob_id_qsort_cmp, lcsas_blob_index_next).  A blob left
        with one pack is dropped from ``_blob_more``."""
        for blob_id in list(self._blob_more):
            locs = sorted(self._blob_more[blob_id],
                          key=lambda loc: (loc.pack_id, loc.offset))
            one: list[BlobLocation] = []
            for loc in locs:
                if not one or one[-1].pack_id != loc.pack_id:
                    one.append(loc)
            if len(one) > 1:
                self._blob_more[blob_id] = one
            else:
                del self._blob_more[blob_id]

    def _load_snapshots(self) -> None:
        """Read and decrypt all snapshot files.

        #1064, #662: a snapshot file that cannot be read is skipped and
        named, as tier 1 does, and remembered: "latest" is then not
        taken without a choice (see ``restore``)."""
        snap_dir = self.repo_path / "snapshots"
        if not snap_dir.is_dir():
            raise FileNotFoundError(f"Snapshots directory not found: {snap_dir}")

        def meta(name: str) -> Callable[[Any], SnapshotMeta]:
            def parse(snap_doc: Any) -> SnapshotMeta:
                summary = snap_doc.get("summary")
                if not isinstance(summary, dict):
                    summary = {}
                tree = snap_doc["tree"]
                if not isinstance(tree, str):
                    raise TypeError("the snapshot's tree is not a string")
                return SnapshotMeta(
                    snapshot_id=name,
                    time=snap_doc.get("time", ""),
                    tree=tree,
                    paths=snap_doc.get("paths", []),
                    hostname=snap_doc.get("hostname", ""),
                    tags=snap_doc.get("tags", []),
                    total_files=_summary_count(summary,
                                               "total_files_processed"),
                    total_bytes=_summary_count(summary,
                                               "total_bytes_processed"),
                )
            return parse

        self._snapshots = []
        self._unreadable_snapshots = []
        for snap_file in sorted(snap_dir.iterdir()):
            if not snap_file.is_file():
                continue
            snap = self._read_repo_doc(snap_file, "snapshot",
                                       meta(snap_file.name))
            if snap is None:
                self._unreadable_snapshots.append(snap_file.name)
                continue
            self._snapshots.append(snap)

        # Sort by the instant, not the string (#663): two times with
        # different UTC offsets (the repeated hour when daylight saving
        # ends, a container on UTC next to a host on local time) sort
        # wrong as strings.  A time that will not parse sorts first, so
        # it is never taken as "latest"; the sort is stable, so ties keep
        # file-name order.
        self._snapshots.sort(key=_snapshot_sort_key)
        _log(f"Found {len(self._snapshots)} snapshot(s).")

    def _latest_snapshot(self) -> SnapshotMeta:
        """Return the most recent snapshot."""
        assert self._snapshots is not None
        if not self._snapshots:
            raise ValueError("No snapshots found in repository")
        return self._snapshots[-1]

    def _find_snapshot(self, snapshot_id: str) -> SnapshotMeta:
        """Find a snapshot by exact or prefix ID match."""
        assert self._snapshots is not None
        # Try exact match first
        for snap in self._snapshots:
            if snap.snapshot_id == snapshot_id:
                return snap
        # Try prefix match
        matches = [
            s for s in self._snapshots
            if s.snapshot_id.startswith(snapshot_id)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and not snapshot_id:
            # #967: an empty id names no snapshot.  Tier 1's words.
            raise ValueError("snapshot not found: ''")
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous snapshot prefix '{snapshot_id}' — "
                f"matches {len(matches)} snapshots"
            )
        raise ValueError(f"Snapshot not found: '{snapshot_id}'")

    # ── Blob Reading ─────────────────────────────────────────────

    def _read_blob(self, blob_id: str) -> bytes:
        """Read, decrypt, and (optionally) decompress a blob.

        Also verifies the SHA-256 of the decrypted content matches
        the blob ID.

        Returns:
            Raw blob content (file data or tree JSON).
        """
        cached = self._tree_cache.get(blob_id)
        if cached is not None:
            return cached  # a tree the count pass read and checked (#602)
        assert self._blob_index is not None
        if blob_id not in self._blob_index:
            raise _with_reason(
                KeyError(f"Blob not found in index: {blob_id}"),
                f"blob not in index: {blob_id}",
            )

        if not self._index_packs_set:
            # Only this repository's packs are copied into the cache
            # (#1241: every pack a blob is listed in).
            self._search.set_index_packs(
                b.pack_id
                for part in (self._blob_index.values(),
                             *self._blob_more.values())
                for b in part)
            self._index_packs_set = True
        locs = self._blob_more.get(blob_id)
        if locs is None:
            return self._read_blob_at(blob_id, self._blob_index[blob_id])
        return self._read_blob_any(blob_id, locs)

    def _read_blob_any(self, blob_id: str, locs: list[BlobLocation]) -> bytes:
        """#1241: the blob from the first of its locations (by pack id;
        the first ``_BLOB_LOCS_MAX``, and a line says so when there are
        more) whose pack is found and serves it.  Every pack is first
        looked for without asking for a disc, so no disc is asked for
        while another pack of the blob is in a drive.  Then, at a
        terminal, discs are asked for in the same order: for each pack
        the catalog places on a disc, by its discs (for a pack whose copy
        was damaged or unreadable, another copy, as for a blob in one
        pack; that copy's damage is not said again); a pack it places on
        none (a pack a prune removed, or no catalog yet) only when it
        places none of them, and only the first such pack not found,
        since an 's' at a box that names no disc stops all asking.  Last,
        the packs not asked for are looked for once more in the drives.
        When none serves, the worst failure is raised (damaged, then
        unreadable, then not found; of packs not found, one that was
        asked for; else the first location with it).  Tier 1 does the
        same (repo.c, lcsas_repo_read_blob_any)."""
        search = self._search
        if len(locs) > _BLOB_LOCS_MAX:
            _log(f"the index lists a blob in more than {_BLOB_LOCS_MAX} "
                 f"packs; the first {_BLOB_LOCS_MAX} are tried.")
            locs = locs[:_BLOB_LOCS_MAX]
        asks = search.interactive
        rounds = 2 if asks and not search.stop_asking else 1
        failures: list[BaseException] = []
        asked = [False] * len(locs)
        try:
            search.interactive = asks and rounds == 1
            for loc in locs:
                try:
                    return self._read_blob_at(blob_id, loc)
                except (IntegrityError, OSError) as exc:
                    failures.append(exc)
            if rounds == 2:
                search.interactive = True
                named = [search.names_a_disc(loc.pack_id) for loc in locs]
                missing = [_failure_rank(exc) == 1 for exc in failures]
                if any(named):
                    asked = named
                elif True in missing:
                    first = missing.index(True)
                    asked = [k == first for k in range(len(locs))]
                for k, loc in enumerate(locs):
                    if not asked[k]:
                        continue
                    search.quiet_set_aside = isinstance(
                        failures[k], IntegrityError)
                    try:
                        return self._read_blob_at(blob_id, loc)
                    except (IntegrityError, OSError) as exc:
                        failures[k] = exc
                    finally:
                        search.quiet_set_aside = False
                # The packs not asked for, once more in the drives only:
                # a disc may have gone in at the prompt.
                search.interactive = False
                stop_asking = search.stop_asking
                search.stop_asking = False
                try:
                    for k, loc in enumerate(locs):
                        if asked[k] or _failure_rank(failures[k]) != 1:
                            continue
                        try:
                            return self._read_blob_at(blob_id, loc)
                        except (IntegrityError, OSError) as exc:
                            failures[k] = exc
                finally:
                    search.stop_asking = stop_asking
        finally:
            search.interactive = asks
        worst = max(range(len(failures)),
                    key=lambda k: (_failure_rank(failures[k]), asked[k], -k))
        raise failures[worst]

    def _read_blob_at(self, blob_id: str, loc: BlobLocation) -> bytes:
        """Read the blob *blob_id* at *loc*: one pack, every copy of it
        (#1072), with the reason a failure is listed with."""
        try:
            # #1072: a copy whose bytes fail authentication is set aside
            # and another copy is read; when none is left, the first
            # failure is raised here (the pack is damaged).
            return self._search.read_blob(
                loc.pack_id, loc.offset, loc.length,
                lambda encrypted: self._decrypt_and_decode(
                    blob_id, loc, encrypted),
                (IntegrityError,),
            )
        except FileNotFoundError as exc:
            # A copy that was found but could not be read is set aside
            # and the search ends here too: it is unreadable, not missing.
            why = ("pack unreadable"
                   if self._search.pack_was_unreadable(loc.pack_id)
                   else "pack not found")
            _with_reason(exc, f"{why}: {loc.pack_id}")
            raise
        except OSError as exc:
            _with_reason(exc, f"pack unreadable: {loc.pack_id}")
            raise
        except IntegrityError as exc:
            # A short pack, a MAC that fails, a bad zstd frame and a
            # wrong content hash all say the same: the stored bytes are
            # not what was written (in every copy found).
            _with_reason(exc, f"pack damaged: {loc.pack_id}")
            raise

    def _decrypt_and_decode(
        self, blob_id: str, loc: BlobLocation, encrypted: bytes,
    ) -> bytes:
        """Decrypt, decompress and hash-check the bytes of one blob."""
        plaintext = self._decrypt(encrypted)
        try:
            return self._decode_blob(blob_id, loc, plaintext)
        except IntegrityError:
            # The MAC passed, so the ciphertext is what was written.  If a
            # native AES did the decryption, get a second opinion from the
            # pure code before calling the blob bad: a backend that turned
            # wrong after its self-test must not cost files.
            if not _aes_ctr_fast().is_native(len(encrypted) - 32):
                raise
            second = self._decrypt(encrypted, pure=True)
            if second == plaintext:
                raise
            decoded = self._decode_blob(blob_id, loc, second)
            _aes_ctr_fast().disable(
                f"gave wrong output for blob {blob_id[:12]}"
            )
            return decoded

    def _decode_blob(
        self, blob_id: str, loc: BlobLocation, plaintext: bytes,
    ) -> bytes:
        """Decompress (if the index says so) and hash-check a blob."""
        # Handle zstd compression.  The restic repository-v2 index contract is
        # the discriminator: a blob is compressed iff its index entry
        # carries `uncompressed_length`.  Auto-compression stores
        # incompressible blobs (e.g. an archived `.zst` file) UNcompressed,
        # and those can legitimately begin with the zstd magic — so never
        # infer compression from leading bytes when the index has spoken.
        try:
            if loc.uncompressed_length is not None:
                plaintext = _decompress_zstd(
                    plaintext, max_output_size=loc.uncompressed_length
                )
            elif (
                plaintext[:4] == _ZSTD_MAGIC
                and hashlib.sha256(plaintext).hexdigest() != blob_id
            ):
                # Index silent (v1 repository / legacy index): the raw SHA-256 is
                # authoritative.  Only decompress if the raw bytes do not
                # already hash to the blob id.
                plaintext = _decompress_zstd(
                    plaintext, max_output_size=len(plaintext) * 20
                )
        except _ZSTD_ERRORS as exc:
            # A blob that decrypts (MAC-valid) but whose zstd frame is
            # corrupt must count as a BAD BLOB, not an abort: raise
            # IntegrityError so tolerant tier-3 restore records the failure
            # and continues, honouring the 'one bad blob never aborts'
            # contract (#374).  Strict mode still surfaces it (as an
            # IntegrityError) exactly like a hash mismatch.
            raise IntegrityError(
                f"Blob {blob_id} failed zstd decompression: {exc}"
            ) from exc

        # Verify content hash
        actual_hash = hashlib.sha256(plaintext).hexdigest()
        if actual_hash != blob_id:
            raise IntegrityError(
                f"Blob content hash mismatch: expected {blob_id}, "
                f"got {actual_hash}"
            )

        return plaintext

    # ── Tree Traversal & File Extraction ─────────────────────────

    def _restore_tree(self, tree_id: str, target_dir: Path) -> None:
        """Restore the tree *tree_id* (a snapshot's root) to *target_dir*.

        #1077: the walk keeps its own stack of folders, one entry per
        level (see ``_walk_folder``), so no depth of folders is too deep
        for it: Python's recursion limit (about 1000) stopped a deeper
        tree with a RecursionError and lost the rest of the walk.  Tier 1
        caps the depth to keep inside its C stack; this reader has no cap.
        The order is the recursive walk's: a folder is finished (its
        mode and times set) after everything in it, before its next
        sibling.  An exception from a folder reaches its parent at the
        point of descent, as a recursive call's would.
        """
        # Track hardlink targets across the whole traversal (one map for
        # all directories) so cross-directory links restore as links, not
        # copies.  Keyed by (device_id, inode): two equal inodes on
        # different source devices must never be cross-linked.
        hardlink_map: dict[tuple[int, int], Path] = {}
        stack = [self._walk_folder(tree_id, target_dir, hardlink_map)]
        thrown: BaseException | None = None
        while stack:
            try:
                if thrown is not None:
                    exc, thrown = thrown, None
                    sub = stack[-1].throw(exc)
                else:
                    sub = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            except BaseException as exc:
                stack.pop()
                if not stack:
                    raise
                thrown = exc
                continue
            stack.append(self._walk_folder(sub[0], sub[1], hardlink_map))

    def _walk_folder(
        self,
        tree_id: str,
        target_dir: Path,
        hardlink_map: dict[tuple[int, int], Path],
    ) -> Generator[tuple[str, Path], None, None]:
        """Restore the items of the folder *tree_id* to *target_dir*;
        for each subfolder, yield its tree id and path, and go on once
        ``_restore_tree`` has restored it (or throws its error here).

        Tolerant by default: a corrupt/missing tree blob records ONE
        failure for the whole subtree and returns (the parent traversal
        continues); a per-node failure records that node and continues
        to the next sibling.  ``strict=True`` restores the legacy
        raise-first behaviour.

        Links (#782): every symlink is restored with its stored target,
        as tier 1 and rustic do: absolute, relative, pointing up and out
        of the restore, or dangling.  Making a link writes nothing
        outside the target folder; the risk is a later write THROUGH a
        link, which ``_make_way`` rules out (#784).

        Items not restored (#783): an error (refused name, unusable link
        target, unknown type, a folder in the way) is listed and makes
        ``failures`` non-zero; a special file this system will not make
        and a link the target file system cannot hold are listed only.
        """
        try:
            tree_data = self._read_blob(tree_id)
        except (IntegrityError, KeyError, OSError) as exc:
            if self._strict:
                raise
            # #1008: a folder's row ends in "/" (as tier 1's).
            self._record_failure(target_dir, tree_id, exc, folder=True)
            return
        try:
            nodes = _tree_nodes(tree_data)
        except ValueError as exc:
            # #1127: MAC-valid but not a tree: the folder is listed and
            # left empty, as for a tree blob that cannot be read.
            if self._strict:
                raise IntegrityError(
                    f"tree {tree_id} is badly stored: {exc}") from exc
            badly = f"{_BADLY_STORED}{tree_id}"
            self._record_failure(
                target_dir, tree_id,
                _with_reason(ValueError(f"{badly} ({exc})"), badly),
                folder=True)
            return

        # #1068: the names made in this folder (or kept by a resume), by
        # their A-Z-lowered form; #1129: less trailing dots and spaces.
        made: dict[str, list[str]] = {}

        for node in nodes:
            name = node.get("name")
            # A node with no type is not restored, as in tier 1: it is
            # listed as "unknown item type: ?" (it used to be read as a
            # file).
            node_type = node.get("type")
            if not isinstance(node_type, str):
                node_type = "?"
            # Issue #781: decode rustic's escaped name to raw bytes, then
            # run the path-safety checks (empty, ".", "..", "/", NUL; on
            # Windows also what NTFS cannot store) on the DECODED bytes.
            # A refused name is a failure: logged, listed in
            # RESTORE_FAILURES.txt, and the restore ends non-zero.
            safe_name = self._node_fs_name(name, target_dir)
            if safe_name is None:
                continue
            node_path = target_dir / safe_name

            # #1068: a name another item of this folder already has apart
            # from upper/lower case, on a file system that treats them as
            # one: checked before anything at the path is removed or kept.
            # #1129: or apart from trailing dots and spaces, which FAT32
            # and exFAT drop (tier 1: fold_len, tree.c).
            folded = _ascii_lower(safe_name).rstrip(". ")
            other = next((o for o in made.get(folded, ()) if o != safe_name),
                         None)
            if other is not None and _case_clash(node_path,
                                                 target_dir / other):
                self._not_restored(
                    f"{node_path}/" if node_type == "dir" else node_path,
                    _CASE_CLASH)
                continue

            # #784: never write through what an earlier restore left at
            # this path (see _make_way).  #783: an unknown type is an
            # error.
            # #1127: a record the walk cannot use (content that is no
            # list of blob ids or none for a file with data, a subtree
            # that is no id) is listed before anything is made or
            # removed at its path.
            if ((node_type == "file" and _file_malformed(node))
                    or (node_type == "dir" and _subtree_malformed(node))):
                if self._strict:
                    raise IntegrityError(
                        f"NOT RESTORED: {self._shown(node_path)} "
                        f"({_BADLY_STORED}{tree_id})")
                self._not_restored(
                    f"{node_path}/" if node_type == "dir" else node_path,
                    f"{_BADLY_STORED}{tree_id}")
                continue

            special = _SPECIAL_LABELS.get(node_type)
            if node_type == "file":
                want = "file"
            elif node_type == "dir":
                want = "dir"
            elif node_type == "symlink" or special:
                want = "other"
            else:
                self._not_restored(
                    node_path, f"unknown item type: {node_type}"
                )
                continue
            why = _make_way(node_path, want)
            if why is not None:
                self._not_restored(node_path, why)
                continue

            # Per-node containment: one bad node never aborts the rest of
            # the tree.  ``_restore_file`` and the subtree recursion have
            # already recorded + cleaned up before raising ``_NodeFailed``;
            # we just log-and-continue here.  Raw errors raised by the
            # dir/symlink paths are recorded here.  ``strict=True`` lets
            # them propagate (the inner handlers re-raise unchanged).
            try:
                if node_type == "file":
                    # #1127: a field that is no whole number counts as
                    # absent (no hardlink), as in tier 1.
                    inode = node.get("inode", 0)
                    links = node.get("links", 1)
                    device_id = node.get("device_id", 0)
                    if not (_plain_int(inode) and _plain_int(links)
                            and _plain_int(device_id)):
                        inode, links, device_id = 0, 1, 0
                    # #1077: "device_id" only (0 when absent), as tier 1
                    # keys it; "device" is a device file's number.
                    hl_key = (device_id, inode)

                    # Hardlink dedup: if inode already restored, link it.
                    # #1192: as tier 1 (tree.c), a file an earlier run
                    # finished is kept before any link is tried: on FAT
                    # or exFAT, which have no hardlinks, it is a copy,
                    # and removing it would mean reading its data from
                    # the discs again.
                    if (inode and links > 1 and hl_key in hardlink_map
                            and not (self._resume
                                     and _already_restored(node, node_path))):
                        src = hardlink_map[hl_key]
                        if _same_file(src, node_path):
                            # Already this link (an earlier run made it).
                            self._item_done(_node_size(node))
                            made.setdefault(folded, []).append(safe_name)
                            continue
                        if self._link_into_place(src, node_path):
                            self._item_done(_node_size(node))
                            made.setdefault(folded, []).append(safe_name)
                            continue
                        # Cross-device or permission issue, or no
                        # hardlinks here: fall through to a copy.
                        _log(
                            f"Hardlink {self._shown(node_path)} → {self._shown(src)} failed, "
                            f"copying instead"
                        )

                    # (A file an earlier run finished is kept here.)
                    self._restore_file(node, node_path)
                    # (_restore_file counts it for the progress line.)
                    self._files_done += 1
                    made.setdefault(folded, []).append(safe_name)

                    # Register as hardlink source for future occurrences
                    # (the first name stays the source, as in tier 1).
                    if inode and links > 1:
                        hardlink_map.setdefault(hl_key, node_path)

                elif node_type == "dir":
                    try:
                        node_path.mkdir(exist_ok=True)
                    except OSError as exc:
                        if (exc.errno in _DISK_FULL_ERRNOS or self._strict
                                or _target_error_reason(
                                    exc.errno, writing=False) is not None):
                            raise
                        # #1187: listed once, as a folder, and nothing
                        # in it is tried (tier 1's words).
                        self._not_restored(
                            f"{node_path}/",
                            _target_fail_reason(exc, _FOLDER_NOT_MADE,
                                                writing=False))
                        continue
                    # #1073: a read-only folder an earlier run finished
                    # (0555, as Go's module cache) is opened up while
                    # it is filled; its own mode is set again below.
                    _owner_rwx(node_path)
                    if "subtree" in node:
                        yield node["subtree"], node_path
                    # Restore directory permissions after contents
                    self._apply_metadata(node, node_path)
                    made.setdefault(folded, []).append(safe_name)
                elif node_type == "symlink":
                    if self._restore_symlink(node, node_path):
                        made.setdefault(folded, []).append(safe_name)
                else:
                    # #783: a FIFO, socket or device, made as rustic
                    # makes it; when this system will not, it is listed
                    # and the exit code is not affected.
                    try:
                        _make_special(
                            node_type, node_path, int(node.get("device", 0))
                        )
                    except (OSError, NotImplementedError, ValueError,
                            TypeError, OverflowError) as exc:
                        if isinstance(exc, OSError) and exc.errno:
                            why = os.strerror(exc.errno)
                        else:
                            why = "this system cannot create it"
                        self._not_restored(
                            node_path,
                            f"special file ({special}) not created: {why}",
                            _NR_SPECIAL,
                        )
                    else:
                        self._item_done()
                        self._apply_metadata(node, node_path)
                        made.setdefault(folded, []).append(safe_name)
            except _NodeFailed:
                # Already recorded + logged by the failing leaf; the
                # subtree recursion records its own. Keep going.
                continue
            except (IntegrityError, KeyError, OSError) as exc:
                if isinstance(exc, OSError) and exc.errno in _DISK_FULL_ERRNOS:
                    # #658: a full disk would fail every later file too.
                    raise _disk_full_abort(
                        Path(self._shown(node_path)), exc) from exc
                if self._strict:
                    raise
                why = (_target_error_reason(exc.errno, writing=False)
                       if isinstance(exc, OSError) else None)
                if why is not None:
                    # #1059: a folder (or link) name the target cannot
                    # hold; a folder's row ends in "/", as tier 1's.
                    self._not_restored(
                        f"{node_path}/" if node_type == "dir" else node_path,
                        why)
                    continue
                self._record_failure(node_path, "", exc)
                continue

    def _link_into_place(self, src: Path, path: Path) -> bool:
        """#1192: make *path* a hardlink of *src*.  The link is made under
        the partial name (``_partial_name``) and renamed onto *path*, so
        a file already at *path* is replaced only once the link exists.
        False when the link cannot be made: *path* is then as it was."""
        tmp = path.with_name(_partial_name(path.name))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if _entry_kind(tmp) in ("file", "link"):
                tmp.unlink()
            os.link(src, tmp)
        except OSError:
            return False
        try:
            if os.name == "nt":
                _clear_read_only(path)
            os.replace(tmp, path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
            return False
        # POSIX rename does nothing when both names are already links
        # of one file: the partial name is then left.
        if _entry_kind(tmp) == "file":
            with contextlib.suppress(OSError):
                tmp.unlink()
        return True

    def _restore_symlink(self, node: dict[str, Any], path: Path) -> bool:
        """#782: make the link with its stored target (raw bytes when
        rustic kept them in ``linktarget_raw``).  A target that cannot
        be used is an error; a target file system without links is
        listed only (#783).  Raises OSError for a full disk.  Returns
        whether the link was made."""
        data, why = _link_target(node)
        if why is not None:
            self._not_restored(path, f"link refused: {why}")
            return False
        try:
            target = os.fsdecode(data)
        except UnicodeDecodeError:
            self._not_restored(
                path, "link refused: this system cannot hold the link target"
            )
            return False
        try:
            os.symlink(target, path)
        except NotImplementedError:
            self._not_restored(path, _LINK_UNSUPPORTED, _NR_LINK)
            return False
        except OSError as exc:
            if exc.errno in _DISK_FULL_ERRNOS:
                raise
            if exc.errno in _LINK_UNSUPPORTED_ERRNOS or os.name == "nt":
                self._not_restored(path, _LINK_UNSUPPORTED, _NR_LINK)
            else:
                self._not_restored(
                    path,
                    f"link not created: {os.strerror(exc.errno or 0)}",
                )
            return False
        self._item_done()
        self._apply_metadata(node, path, is_link=True)
        return True

    def _restore_file(self, node: dict[str, Any], path: Path) -> None:
        """Extract a file from its content blobs.

        Writes to a partial file in the same folder (``_partial_name``,
        #1058) and only
        ``os.replace``s it onto the final path once every content blob has been
        written and metadata applied — so an exception mid-file never
        leaves a truncated file at the final path, and a re-run is
        idempotent.  On failure the partial is unlinked, the failure is
        recorded, and ``_NodeFailed`` is raised for the caller to log.

        Resume (#729): a file an earlier run finished (see
        ``_already_restored``) is kept and none of its data is read.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        # The walk lists a file whose content is no list of ids (#1127).
        content_ids = _file_content(node) or []
        tmp_path = path.with_name(_partial_name(path.name))
        # #1058: a partial file an earlier release left under the old
        # name (a file or a link, never a folder) is removed.  That name
        # may be too long for the file system: nothing is there then.
        old_tmp = path.with_name(path.name + _OLD_PARTIAL_SUFFIX)
        if _entry_kind(old_tmp) in ("file", "link"):
            with contextlib.suppress(OSError):
                old_tmp.unlink()

        if self._resume and _already_restored(node, path):
            self._resumed += 1
            self._progress_total_bytes = max(
                0, self._progress_total_bytes - _node_size(node))
            # A partial file left by a later, stopped run is not needed.
            if _entry_kind(tmp_path) in ("file", "link"):
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            self._progress_done_files += 1
            self._emit_progress()
            return

        bytes_written = 0
        writing = False  # #1059: while the data is written
        # #784: never write through a link at the partial file's path:
        # remove whatever is there, and open without following one.
        # os.replace below swaps a link at the final path for the file
        # itself.  #1187: what cannot be removed (a folder) lists the
        # file with the partial file's name, as tier 1 does.
        in_way = _make_way(tmp_path, "file")
        if in_way is not None:
            if self._strict:
                raise IsADirectoryError(errno.EISDIR, in_way, str(tmp_path))
            self._not_restored(str(path), f"{in_way}: {tmp_path.name}")
            raise _NodeFailed
        try:
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
                0o600,
            )
            writing = True
            with os.fdopen(fd, "wb") as f:
                for blob_id in content_ids:
                    try:
                        chunk = self._read_blob(blob_id)
                    except (IntegrityError, KeyError, OSError) as exc:
                        if self._strict:
                            raise
                        self._record_failure(path, blob_id, exc)
                        raise _NodeFailed from exc
                    f.write(chunk)
                    bytes_written += len(chunk)
                    # #967: counted per blob, so a large file shows
                    # progress while it is written.
                    self._progress_done_bytes += len(chunk)
                    self._emit_progress()
            writing = False
            self._apply_metadata(node, tmp_path)
            if os.name == "nt":
                _clear_read_only(path)
            os.replace(tmp_path, path)
        except (_NodeFailed, RestoreAbortedError):
            tmp_path.unlink(missing_ok=True)
            self._progress_done_bytes -= bytes_written
            raise
        except (IntegrityError, KeyError, OSError) as exc:
            # Failure outside the per-blob guard above (e.g. _apply_metadata
            # or os.replace) — still record + clean up under tolerant mode.
            tmp_path.unlink(missing_ok=True)
            self._progress_done_bytes -= bytes_written
            if isinstance(exc, OSError) and exc.errno in _DISK_FULL_ERRNOS:
                # #658: stop the whole restore (removing the partial file
                # above gave its space back).
                raise _disk_full_abort(Path(self._shown(path)), exc) from exc
            if self._strict:
                raise
            if isinstance(exc, OSError):
                # #1059: a name or a size the target cannot hold; #1187:
                # any other error the target gives, in tier 1's words.
                self._not_restored(str(path), _target_fail_reason(
                    exc, _FILE_NOT_WRITTEN, writing=writing))
                raise _NodeFailed from exc
            self._record_failure(path, "", exc)
            raise _NodeFailed from exc

        # Update progress counters and emit a status line if either
        # the file-count or byte-count threshold has been reached (the
        # bytes were counted blob by blob above).
        self._progress_done_files += 1
        self._emit_progress()

    def _item_done(self, size: int = 0) -> None:
        """#1008: an item made that is not a folder and whose data was
        not written here (a link, a special file, a hardlink of *size*
        bytes): counted as the snapshot's summary counts it, so a
        finished restore ends at its totals."""
        self._files_done += 1
        self._progress_done_files += 1
        self._progress_done_bytes += size

    def _node_fs_name(self, stored: object, target_dir: Path) -> str | None:
        """The file-system name for a node whose stored name is *stored*,
        or ``None`` (after recording a failure) when it is refused.

        On POSIX the decoded bytes go through ``os.fsdecode``, so a name
        that is not valid UTF-8 is created with exactly its bytes.
        """
        shown = _visible(stored) if isinstance(stored, str) else repr(stored)
        why: str | None
        raw = b""
        if not isinstance(stored, str):
            why = "the name is too long or badly stored"
        else:
            try:
                raw = unescape_node_name(stored)
            except NameDecodeError:
                why = "the name cannot be decoded"
            else:
                why = node_name_refusal(
                    raw, windows=_WINDOWS_NAMES, macos=_MACOS_NAMES
                )
        if why is None:
            return os.fsdecode(raw)
        where = f"{_visible(self._shown(target_dir))}/{shown}"
        if self._strict:
            raise IntegrityError(f"NOT RESTORED: {where} ({why})")
        self._not_restored(where, f"name refused: {why}")
        return None

    def _shown(self, path: Path | str) -> str:
        """#1077: *path* as the reader gave the target (without the
        extended-length prefix the walk writes through on Windows)."""
        text = str(path)
        if self._io_root is not None and text.startswith(self._io_root[0]):
            return self._io_root[1] + text[len(self._io_root[0]):]
        return text

    def _not_restored(
        self, path: Path | str, reason: str, kind: str = _NR_FAILED
    ) -> None:
        """#783: one item not restored: a "NOT RESTORED" line (worded as
        tier 1's) and a row in RESTORE_FAILURES.txt.  Only *kind*
        ``_NR_FAILED`` counts as a failure."""
        row = (self._shown(path), "", reason)
        self._rows.append(row)
        if kind == _NR_FAILED:
            self._failures.append(row)
        else:
            self._skipped[kind] += 1
        _log(f"NOT RESTORED: {_visible(row[0])} ({_visible(reason)})")

    def _record_failure(
        self, path: Path, blob_id: str, exc: BaseException,
        *, folder: bool = False,
    ) -> None:
        """Record one per-node failure for the manifest + summary.

        A blob that cannot be read gets the reason tier 1 gives it
        (#909: ``pack not found``, ``pack damaged``, ``pack unreadable``
        or ``blob not in index``, then the id); any other error its
        class and message.  A *folder*'s path ends in "/" (#1008).
        Data on a disc the reader answered 's' for is listed only: the
        end of the restore counts those (#1008), as tier 1 does."""
        reason = getattr(exc, _REASON_ATTR, None)
        if not isinstance(reason, str):
            reason = f"{type(exc).__name__}: {exc}"
        shown = self._shown(path) + ("/" if folder else "")
        row = (shown, blob_id, reason)
        self._failures.append(row)
        self._rows.append(row)
        if not getattr(exc, SKIPPED_ATTR, False):
            _log(f"FAILED (continuing): {shown} — {exc}")

    def _count_files(self, tree_id: str) -> int:
        """Pre-pass: count file nodes reachable from *tree_id*.

        Only tree blobs are read (which are typically a small
        fraction of total bytes), so this is cheap even on large
        repositories.  Used to provide N/M-style progress reporting.

        The trees read are kept, up to ``_TREE_CACHE_MAX_BYTES``, so the
        restore pass does not read them (and ask for their disc) again.
        """
        total = 0
        # Iterative DFS to avoid recursion-depth limits on deep trees.
        stack: list[str] = [tree_id]
        visited: set[str] = set()
        while stack:
            tid = stack.pop()
            if tid in visited:
                continue
            visited.add(tid)
            try:
                tree_data = self._read_blob(tid)
            except (IntegrityError, KeyError, OSError):
                # Corrupted, missing or unreadable (EIO) tree blob — give
                # up the count; _restore_tree catches the same errors and
                # records the failure.  Missing OSError here aborted the
                # whole restore before the tolerant pass began (#481).
                return total
            if self._tree_cache_bytes + len(tree_data) <= _TREE_CACHE_MAX_BYTES:
                self._tree_cache[tid] = tree_data
                self._tree_cache_bytes += len(tree_data)
            try:
                nodes = _tree_nodes(tree_data)
            except ValueError:
                # #1127: badly stored; the walk lists the folder.
                continue
            for node in nodes:
                ntype = node.get("type")
                if ntype == "file":
                    total += 1
                    self._progress_total_bytes += _node_size(node)
                elif ntype == "dir" and isinstance(node.get("subtree"), str):
                    stack.append(node["subtree"])
        return total

    def missing_packs_by_snapshot(
        self, held_packs: Collection[str],
    ) -> list[tuple[SnapshotMeta, frozenset[str]]]:
        """Issue #657 — the packs each snapshot needs that are not held.

        Walks every snapshot's trees and returns, per snapshot (oldest
        first), the set of pack IDs it references that are not in
        *held_packs*: the packs of its tree blobs and of its files' data
        blobs.  An empty set means the snapshot is fully restorable from
        the held packs.  A tree that cannot be read, or a blob the index
        does not know, counts as a missing pseudo-pack (``"?tree:<id>"``,
        ``"?blob:<id>"``), so a doubtful snapshot is never called complete.

        Trees shared between snapshots (most of them, between two
        backups of the same folders) are read once.  Only tree blobs are
        read, never file data.
        """
        self._ensure_loaded()
        assert self._blob_index is not None
        assert self._snapshots is not None
        if self._unreadable_snapshots:
            # A snapshot left out of the walk would go unnoticed.
            raise IntegrityError(
                f"snapshot file {self._unreadable_snapshots[0]} could not be "
                "read")
        held = held_packs if isinstance(held_packs, (set, frozenset)) else set(held_packs)
        empty: frozenset[str] = frozenset()
        memo: dict[str, frozenset[str]] = {}

        def blob_pack_missing(blob_id: str) -> str | None:
            loc = self._blob_index.get(blob_id) if self._blob_index else None
            if loc is None:
                return f"?blob:{blob_id}"
            return None if loc.pack_id in held else loc.pack_id

        def tree_missing(root: str) -> frozenset[str]:
            # Iterative post-order walk: (tree id, children expanded?).
            pending: dict[str, tuple[set[str], list[str]]] = {}
            stack: list[tuple[str, bool]] = [(root, False)]
            while stack:
                tid, expanded = stack.pop()
                if tid in memo:
                    continue
                if not expanded:
                    if tid in pending:
                        continue
                    own: set[str] = set()
                    subtrees: list[str] = []
                    m = blob_pack_missing(tid)
                    if m is not None:
                        own.add(m)
                    try:
                        nodes = _tree_nodes(self._read_blob(tid))
                    except (IntegrityError, KeyError, OSError,
                            ValueError) as exc:
                        _log(f"tree {tid[:12]} unreadable: {exc}")
                        memo[tid] = frozenset(own | {f"?tree:{tid}"})
                        continue
                    for node in nodes:
                        ntype = node.get("type")
                        content = _file_content(node)
                        if ((ntype == "dir" and _subtree_malformed(node))
                                or (ntype == "file" and _file_malformed(node))):
                            # #1127: a record the walk lists as badly
                            # stored: the snapshot is not complete.
                            own.add(f"?tree:{tid}")
                        elif ntype == "dir" and node.get("subtree"):
                            subtrees.append(node["subtree"])
                        elif ntype == "file":
                            for blob_id in content or []:
                                m = blob_pack_missing(blob_id)
                                if m is not None:
                                    own.add(m)
                    pending[tid] = (own, subtrees)
                    stack.append((tid, True))
                    for sub in subtrees:
                        if sub not in memo:
                            stack.append((sub, False))
                else:
                    own, subtrees = pending.pop(tid)
                    for sub in subtrees:
                        own |= memo.get(sub, empty)
                    memo[tid] = frozenset(own) if own else empty
            return memo.get(root, empty)

        return [(snap, tree_missing(snap.tree)) for snap in self._snapshots]

    def _emit_progress(self, *, force: bool = False) -> None:
        """Emit a progress line to stderr if a threshold has been hit.

        No-op when ``LCSAS_PROGRESS=0`` is set in the environment.

        Args:
            force: Bypass the threshold check (used for the final
                100% line at end of restore).
        """
        if not self._progress_enabled:
            return

        done_files = self._progress_done_files
        done_bytes = self._progress_done_bytes
        delta_files = done_files - self._progress_last_emit_files
        delta_bytes = done_bytes - self._progress_last_emit_bytes
        now = time.monotonic()
        wait = (_PROGRESS_SECONDS if self._progress_emitted
                else _PROGRESS_FIRST_SECONDS)
        timed = (delta_files > 0 or delta_bytes > 0) and (
            now - self._progress_last_emit_time >= wait)
        if not force and not timed and (
            delta_files < _PROGRESS_FILES_INTERVAL
            and delta_bytes < _PROGRESS_BYTES_INTERVAL
        ):
            return

        # Skip the force-emit if no files have been restored yet — no
        # point in printing "0/0 files restored, 0.0 MB" before a
        # restore that has nothing to do.
        if force and done_files == 0:
            return

        total = self._progress_total_files
        mb = done_bytes / (1024 * 1024)
        # #967: of how much, and (not on the last line) the time left at
        # the rate so far.
        of = ""
        if self._progress_total_bytes > 0:
            of = f" of {self._progress_total_bytes / (1024 * 1024):.1f} MB"
            left = self._progress_total_bytes - done_bytes
            elapsed = now - self._progress_started
            if not force and left > 0 and done_bytes > 0 and elapsed >= 1.0:
                of += (f"; about {_duration_words(left * elapsed / done_bytes)}"
                       " left")
        if total > 0:
            _log(f"Progress: {done_files}/{total} files restored, {mb:.1f} MB{of}.")
        else:
            _log(f"Progress: {done_files} files restored, {mb:.1f} MB{of}.")

        self._progress_last_emit_files = done_files
        self._progress_last_emit_bytes = done_bytes
        self._progress_last_emit_time = now
        self._progress_emitted = True

    def _say_slow_aes_estimate(self) -> None:
        """#967: with the slow pure-Python AES, say before the restore
        starts how long the snapshot takes at that speed (25 GB: about
        two days), so a heir knows what to expect, or to find a
        computer with OpenSSL.  Quiet with a native AES."""
        total = self._progress_total_bytes
        if total <= 0 or _aes_ctr_fast().backend.name != "pure":
            return
        _log(
            f"This snapshot holds {total / (1024 * 1024):.1f} MB in "
            f"{self._progress_total_files} file(s). At about 0.15 MB/s "
            "(the slow built-in AES) that takes about "
            f"{_duration_words(total / _PURE_AES_BYTES_PER_SECOND)}."
        )

    def _apply_metadata(
        self, node: dict[str, Any], path: Path, *, is_link: bool = False
    ) -> None:
        """Best-effort metadata: owner (root only), mode, xattrs, times.

        #785: rustic's order, as in tier 1.  A change of owner clears
        setuid/setgid, so the owner goes before the mode; the times go
        last.  Nothing here follows a link (*is_link*: the link's own
        owner, xattrs and times; a link has no mode of its own).
        """
        # #1127: a field of the wrong type or range is logged and skipped,
        # as tier 1 skips it: what is restored is the data.
        uid, gid = node.get("uid"), node.get("gid")
        if (
            hasattr(os, "geteuid") and os.geteuid() == 0
            and isinstance(uid, int) and isinstance(gid, int)
            and uid >= 0 and gid >= 0
        ):
            try:
                os.chown(path, uid, gid, follow_symlinks=False)
            except (OSError, NotImplementedError, OverflowError) as exc:
                _log(f"Could not set the owner of {self._shown(path)}: {exc}")

        try:
            if "mode" in node and not is_link and not path.is_symlink():
                os.chmod(path, _mode_from_go(int(node["mode"])))
        except (OSError, TypeError, ValueError, OverflowError) as exc:
            _log(f"Could not set permissions on {self._shown(path)}: {exc}")

        # Extended attributes (restic stores as list of {name, value})
        xattrs = node.get("extended_attributes")
        for xa in xattrs if isinstance(xattrs, list) else []:
            xa_name = xa.get("name") if isinstance(xa, dict) else None
            try:
                xa_value = base64.b64decode(xa.get("value", ""))
                if (isinstance(xa_name, str) and xa_name
                        and hasattr(os, "setxattr")):
                    os.setxattr(
                        str(path), xa_name, xa_value,
                        follow_symlinks=False,
                    )
            except (OSError, ValueError, TypeError, AttributeError):
                _log(
                    f"Could not set xattr {xa_name} on {self._shown(path)}"
                )

        try:
            mtime = node.get("mtime")
            atime = node.get("atime")
            # #1063: only where os.utime can leave a link alone.  Windows
            # cannot: follow_symlinks=False raises NotImplementedError
            # there before the file is touched, so no time was set and a
            # resume skipped nothing.  A file or a folder is no link, so
            # it is set without the argument; a link only where it works.
            no_follow = os.utime in os.supports_follow_symlinks
            if isinstance(mtime, str) and mtime and (no_follow or not is_link):
                # Parse ISO 8601 nanosecond timestamp → epoch float
                mt = _parse_timestamp(mtime)
                at = (_parse_timestamp(atime)
                      if isinstance(atime, str) and atime else mt)
                if no_follow:
                    os.utime(path, (at, mt), follow_symlinks=False)
                else:
                    os.utime(path, (at, mt))
        except (OSError, ValueError, NotImplementedError,
                OverflowError) as exc:
            _log(f"Could not set timestamps on {self._shown(path)}: {exc}")

    # ── Diagnostic / Info ────────────────────────────────────────

    def repo_info(self) -> dict[str, Any]:
        """Return basic repository information (config + snapshot count)."""
        self._ensure_loaded()

        config_path = self.repo_path / "config"
        config_doc = {}
        if config_path.is_file():
            import contextlib
            with contextlib.suppress(Exception):
                config_doc = self._read_json_file(config_path)

        assert self._snapshots is not None
        assert self._blob_index is not None
        return {
            "repository_id": config_doc.get("id", "unknown"),
            "version": config_doc.get("version", "unknown"),
            "snapshots": len(self._snapshots),
            "indexed_blobs": len(self._blob_index),
            "has_zstd": _HAS_ZSTD,
        }


# ── Resume (#729) ────────────────────────────────────────────────


def _summary_count(summary: dict[str, Any], key: str) -> int | None:
    """#1008: a count of a snapshot's summary (tier 1: summary_count), or
    None when absent or not a whole number of 0 or more."""
    n = summary.get(key)
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        return None
    return n


def _already_restored(node: dict[str, Any], path: Path) -> bool:
    """Did an earlier run finish this file?  True when a regular file
    (not a link) is at *path* with the node's size and an mtime within
    ``_RESUME_MTIME_SLACK`` seconds of the node's.

    A finished file carries the node's mtime: it is set on the partial
    file before the rename.  The mtime check is what tells this file
    from a same-size file of another snapshot (#661).  A node with no
    usable size or mtime is never skipped.  Tier 1 and rustic skip on
    the same test.
    """
    size = node.get("size")
    mtime = node.get("mtime")
    if (not isinstance(size, int) or isinstance(size, bool) or size < 0
            or not isinstance(mtime, str)):
        return False
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return False
    try:
        want = _parse_timestamp(mtime)
    except (ValueError, OverflowError, OSError):
        return False
    return abs(st.st_mtime - want) <= _RESUME_MTIME_SLACK


# ── Utilities ────────────────────────────────────────────────────

# A restic time: date, "T", time, an optional fraction of any length and
# an optional UTC offset ("Z" or +HH:MM).  The offset is searched for in
# the part after the "T" only, as the date has dashes of its own.
_TIMESTAMP_RE = re.compile(
    r"^(?P<base>[^T]+T\d{1,2}:\d{1,2}:\d{1,2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?P<tz>[Zz]|[+-]\d{2}:?\d{2})?$"
)


def _parse_instant(ts: str) -> datetime:
    """Parse a restic-style ISO 8601 timestamp to an aware datetime.

    Keeps the UTC offset (#659): ``2026-01-02T03:04:05.123456789+02:00``
    is the instant 01:04:05.123456 UTC.  The fraction is cut or padded
    to six digits (Python keeps microseconds), so a 3-digit fraction or
    none at all parses too.  A time with no offset is taken as UTC.

    Raises:
        ValueError: *ts* is not such a timestamp.
    """
    m = _TIMESTAMP_RE.match(ts.strip())
    if m is None:
        raise ValueError(f"not an ISO 8601 timestamp: {ts!r}")
    frac = (m.group("frac") or "")[:6].ljust(6, "0")
    tz = m.group("tz")
    if tz is None or tz in ("Z", "z"):
        tz = "+00:00"
    elif ":" not in tz:
        tz = f"{tz[:3]}:{tz[3:]}"
    # Python 3.10's fromisoformat takes exactly this shape: six fraction
    # digits and a +HH:MM offset (no "Z").  This file is concatenated
    # into ``python_reader.py``, which runs on 3.10.
    norm = f"{m.group('base')}.{frac}{tz}"
    try:
        return datetime.fromisoformat(norm)
    except ValueError:
        # A date or time without zero padding ("2026-1-5T..."), which
        # fromisoformat rejects and strptime accepts.
        return datetime.strptime(norm, "%Y-%m-%dT%H:%M:%S.%f%z")


def _parse_timestamp(ts: str) -> float:
    """Parse a restic-style ISO 8601 timestamp to epoch seconds.

    See ``_parse_instant``; raises ValueError on a malformed time.
    """
    return _parse_instant(ts).timestamp()


def time_sort_key(ts: str) -> tuple[int, float]:
    """Sort key for a snapshot time: its instant, not its text (#663).

    A time that does not parse gives ``(0, 0.0)``, before every real
    time, so a damaged snapshot file is never chosen as "latest".
    Shared with ``lcsas restore from-disc latest`` (#821).
    """
    try:
        return (1, _parse_timestamp(ts))
    except ValueError:
        return (0, 0.0)


_BACKUP_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}")


def backup_date(when: str) -> str:
    """A snapshot's date as the heir reads it (#952): "YYYY-MM-DD HH:MM",
    the date and minute of the backup computer's own clock (the offset
    is not applied).  A ``time`` of another form is given as it is, an
    empty one as "(no date recorded)".  Tier 1's
    ``lcsas_snapshot_date_text`` (repo.c) gives the same."""
    if _BACKUP_DATE.match(when):
        return f"{when[:10]} {when[11:16]}"
    return when or "(no date recorded)"


#: #1191: the other snapshots a "latest" restore names, at most.
_OTHER_SOURCES_SHOWN = 5

#: #1191: a snapshot of other folders made this close to the newest
#: snapshot is taken as part of the same backup run, which the newest
#: snapshot alone does not hold.  The one window: ``lcsas stage``
#: (``lcsas.packs.snapshot_coverage``) uses this constant too.
SAME_RUN_SECONDS = 24 * 3600

#: #1191: a Docker container ID, the hostname rustic records when it
#: runs in a container started without --hostname: a new one each run.
_CONTAINER_ID = re.compile(r"[0-9a-f]{12}")


def snapshot_source(snap: SnapshotMeta) -> tuple[str, tuple[str, ...]]:
    """#1191: what a snapshot is a backup of: the computer's name and
    the folders backed up (sorted).  A damaged field counts as empty,
    and so does a hostname that is a Docker container ID."""
    host = snap.hostname if isinstance(snap.hostname, str) else ""
    if _CONTAINER_ID.fullmatch(host):
        host = ""
    paths = snap.paths if isinstance(snap.paths, list) else []
    # An element that is not a string is no folder (as tier 1).
    return host, tuple(sorted(p for p in paths if isinstance(p, str)))


def other_sources(
    snapshots: Sequence[SnapshotMeta], latest: SnapshotMeta,
) -> list[tuple[SnapshotMeta, str]]:
    """#1191: "latest" restores one snapshot, *latest*.  The snapshots
    of *snapshots* that hold other folders, backed up within
    :data:`SAME_RUN_SECONDS` before it: the newest of each, newest
    first, each with the computer to name ("" when none is needed).

    Snapshots are grouped by their folders (sorted paths).  The
    computer's name splits a group only when two computers have
    snapshots of the same folders in the window; a Docker container ID
    is no name (see :func:`snapshot_source`).  A snapshot whose folders
    are all in *latest*'s, from the same computer or one with no name,
    is left out: an earlier backup before a folder was added.  A time
    that does not parse counts as within the window.
    """
    ok, at = time_sort_key(latest.time)

    def recent(snap: SnapshotMeta) -> bool:
        parsed, when = time_sort_key(snap.time)
        return not (ok and parsed) or 0 <= at - when <= SAME_RUN_SECONDS

    window = [s for s in snapshots if s is latest or recent(s)]
    hosts: dict[tuple[str, ...], set[str]] = {}
    for snap in window:
        host, paths = snapshot_source(snap)
        if host:
            hosts.setdefault(paths, set()).add(host)

    def group(snap: SnapshotMeta) -> tuple[str, tuple[str, ...]]:
        host, paths = snapshot_source(snap)
        return (host if len(hosts.get(paths, ())) > 1 else ""), paths

    mine = group(latest)
    my_host, my_paths = snapshot_source(latest)
    newest: dict[tuple[str, tuple[str, ...]], SnapshotMeta] = {}
    for snap in sorted(window, key=_snapshot_sort_key):
        key = group(snap)
        host, paths = snapshot_source(snap)
        if key == mine or (set(paths) <= set(my_paths)
                           and host in ("", my_host)):
            continue
        newest[key] = snap  # oldest first: the newest stays
    found = sorted(newest.items(), key=lambda kv: _snapshot_sort_key(kv[1]),
                   reverse=True)
    return [(snap, key[0]) for key, snap in found]


def _snapshot_sort_key(snap: SnapshotMeta) -> tuple[int, float]:
    """Sort key for snapshots: :func:`time_sort_key` of ``snap.time``."""
    return time_sort_key(snap.time)


_QUIET = False


@contextlib.contextmanager
def quiet_log() -> Iterator[None]:
    """Silence :func:`_log` while the reader is used as a library.

    ``lcsas stage`` walks snapshot trees with this reader (#657); its
    progress lines ("Master key decrypted", "Loaded index") mean nothing
    to someone staging discs.
    """
    global _QUIET
    saved = _QUIET
    _QUIET = True
    try:
        yield
    finally:
        _QUIET = saved


def _log(msg: str) -> None:
    """Simple stderr logger for fallback restore progress."""
    if _QUIET:
        return
    print(f"[restic-fallback] {msg}", file=sys.stderr, flush=True)
