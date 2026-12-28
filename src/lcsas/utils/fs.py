"""Filesystem helper utilities."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shutil
import signal
import stat
import time
from collections.abc import Callable
from pathlib import Path

_logger = logging.getLogger(__name__)

# ``copytree`` ignore for Python bytecode.  A .pyc file records the full
# path of its source on the machine that compiled it (a user name and a
# folder layout), and is of no use to another Python version, so none
# goes on a disc (#815).  Python compiles the .py files again as needed.
PYTHON_BYTECODE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")


def ensure_dir(path: Path) -> Path:
    """Create a directory (and parents) if it doesn't exist. Returns the path."""
    path.mkdir(parents=True, exist_ok=True)
    return path


#: link(2) errors after which a copy is the right answer (#1091):
#: EXDEV, another file system or another mount of the same one (a bind
#: mount or a Docker volume, same ``st_dev``); EPERM, the kernel's
#: ``fs.protected_hardlinks`` refusing a file another user owns; EMLINK,
#: the file has too many links already.
LINK_FALLBACK_ERRNOS = frozenset({errno.EXDEV, errno.EPERM, errno.EMLINK})


def hardlink_or_copy(src: Path, dst: Path) -> None:
    """Create a hardlink from src to dst, or copy when a link is refused.

    Creates parent directories of dst if needed.  The copy fallback runs
    on :data:`LINK_FALLBACK_ERRNOS` only; any other OSError (no space,
    no permission to write dst's folder) is re-raised, as is an error of
    the copy itself.
    """
    ensure_dir(dst.parent)
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno not in LINK_FALLBACK_ERRNOS:
            _logger.warning(
                "hardlink %s -> %s failed (errno %d: %s); will NOT fall back to copy",
                src, dst, exc.errno, exc.strerror,
            )
            raise
        _logger.debug("hardlink refused (%s), copying %s -> %s",
                      exc.strerror, src, dst)
        shutil.copy2(str(src), str(dst))


def dir_size_bytes(path: Path) -> int:
    """Calculate the total size in bytes of all files under a directory."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fname in filenames:
            fp = os.path.join(dirpath, fname)
            with contextlib.suppress(OSError):
                total += os.path.getsize(fp)
    return total


def copy_tree(
    src: Path, dst: Path,
    ignore: Callable[[str, list[str]], set[str]] | None = None,
) -> None:
    """Copy an entire directory tree. Overwrites dst if it exists.

    *ignore* is passed to ``shutil.copytree``: given a folder and the
    names in it, it returns the names to leave out.

    Uses a three-step sequence (copy to temp → move old to backup → move temp
    to dst → delete backup). A crash between the move steps can leave dst absent
    and backup (.copy_old) present; callers should detect and handle
    leftover .copy_old directories at startup.

    Handles read-only source files/dirs (e.g. from rustic repositories).
    """
    tmp_dst = dst.with_name(dst.name + ".copy_tmp")
    old_dst = dst.with_name(dst.name + ".copy_old")
    if tmp_dst.exists():
        _make_writable(tmp_dst)
        shutil.rmtree(tmp_dst)
    shutil.copytree(str(src), str(tmp_dst), ignore=ignore)
    # Swap: rename dst → .copy_old, then tmp → dst, then delete .copy_old.
    # Crash window: dst is absent between the first and second rename.
    if dst.exists():
        _make_writable(dst)
        dst.rename(old_dst)
    tmp_dst.rename(dst)
    if old_dst.exists():
        shutil.rmtree(old_dst)


def _make_writable(path: Path) -> None:
    """Recursively ensure all files and dirs under path are writable.

    A file with more than one link is left alone (#1092): a staged pack
    is a hardlink to the mirror's file, one inode, so a chmod here would
    make the mirror's read-only pack writable.  Removing a file needs
    write permission on its folder, not on the file, so it still goes.
    """
    for dirpath, _dirnames, filenames in os.walk(path):
        dp = Path(dirpath)
        with contextlib.suppress(OSError):
            dp.chmod(dp.stat().st_mode | 0o700)
        for fname in filenames:
            fp = dp / fname
            with contextlib.suppress(OSError):
                st = fp.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    fp.chmod(st.st_mode | 0o600)


def copy_file(src: Path, dst: Path) -> None:
    """Copy a single file atomically, creating parent directories as needed.

    Uses a temp-file-then-rename pattern to guarantee dst is never absent
    during the operation, even if a crash occurs mid-copy.
    """
    ensure_dir(dst.parent)
    tmp_dst = dst.with_suffix(dst.suffix + ".copy_tmp")

    # Clean up any leftover temp file from a prior failed copy
    if tmp_dst.exists():
        tmp_dst.chmod(0o644)
        tmp_dst.unlink()

    # Copy to temp file
    shutil.copy2(str(src), str(tmp_dst))

    # Atomic rename: this is guaranteed atomic on same-fs by POSIX
    os.rename(str(tmp_dst), str(dst))


def safe_remove_tree(path: Path) -> None:
    """Remove a directory tree if it exists. No error if missing.

    Handles read-only files/dirs by making them writable first.
    """
    if path.exists():
        _make_writable(path)
        shutil.rmtree(path)


#: The name of a key file: the SHA-256 of its content.
_KEY_ID = re.compile(r"[0-9a-f]{64}")


def read_repo_key_ids(repo_path: Path) -> list[str]:
    """Read key IDs from a rustic/restic repository.

    Key IDs are the filenames in the ``keys/`` subdirectory: 64 hex
    digits.  Where one is there, any other file (``.DS_Store``, an
    editor's backup) is left out: it is no key (#1220).

    Returns:
        Sorted list of key ID strings. Empty list if no keys found.
    """
    keys_dir = repo_path / "keys"
    if not keys_dir.is_dir():
        return []
    names = sorted(f.name for f in keys_dir.iterdir() if f.is_file())
    return [n for n in names if _KEY_ID.fullmatch(n)] or names


def real_key_ids(repo_path: Path) -> list[str]:
    """:func:`read_repo_key_ids` with only the names a key file has (64
    hex digits), so empty when ``keys/`` holds nothing but other files."""
    return [n for n in read_repo_key_ids(repo_path) if _KEY_ID.fullmatch(n)]


#: Seconds a mirror probe waits before it reports the mirror unknown
#: (a stale or hung mount, #427).
MIRROR_PROBE_TIMEOUT_S = 5.0


def is_dir_bounded(
    path: Path, timeout: float = MIRROR_PROBE_TIMEOUT_S
) -> bool | None:
    """``path.is_dir()`` with a wall-clock bound.

    Returns ``True``/``False`` as ``is_dir()`` would, or ``None`` when
    the probe did not answer within *timeout* — i.e. the path is on a
    hung mount and the answer is unknowable without blocking.

    The probe runs in a forked **child process**, not a thread.  That is
    not a style preference: a blocking ``stat()`` cannot be interrupted,
    so the probe must be *abandonable*, and an abandoned daemon thread
    still stops CPython 3.12 from exiting — it never reaches a GIL
    checkpoint where finalization could discard it, so the build hangs
    at exit instead of in the middle.  Measured against a FUSE mount
    whose ``getattr`` never returns: with a thread the process never
    exits; with a child process it exits immediately.  A child that
    ignores SIGKILL (a hard NFS mount's uninterruptible ``stat()``) is
    simply left behind and reparented to init when we exit — which is
    why the kill below is *not* followed by a blocking wait.

    ``OSError`` is caught in the child: ``pathlib`` swallows
    ENOENT/ENOTDIR/ELOOP but not ESTALE, and "cannot read this mirror"
    is the same decision as ``False``.
    """
    if not hasattr(os, "fork"):  # pragma: no cover — Linux build host
        try:
            return path.is_dir()
        except OSError:
            return False
    try:
        pid = os.fork()
    except OSError:  # pragma: no cover — fork exhaustion
        try:
            return path.is_dir()
        except OSError:
            return False

    if pid == 0:
        # Child: report through the exit status and never run any
        # interpreter cleanup (our parent's buffers are shared).
        code = 1
        try:
            # Detach the inherited stdio first.  An abandoned child
            # holding the write end of our stdout keeps a downstream
            # `lcsas meta build | tee` (or any pipeline, or CI's log
            # capture) waiting for EOF long after we exit — measured:
            # the build itself finished in 5s and the pipeline hung
            # forever.  Nothing here writes, so /dev/null loses nothing.
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
            code = 0 if path.is_dir() else 1
        except BaseException:
            code = 1
        finally:
            os._exit(code)

    deadline = time.monotonic() + timeout
    while True:
        try:
            reaped, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            # Someone else reaped it (a host application's SIGCHLD
            # handler) — the answer is gone, so report "unknown" rather
            # than invent one.
            return None
        if reaped == pid:
            return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)

    # Abandon it.  SIGKILL is best-effort — a process wedged in an
    # uninterruptible stat() will not take it — so the reap is
    # non-blocking and the child, if still alive, is left to init.
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        os.waitpid(pid, os.WNOHANG)
    return None
