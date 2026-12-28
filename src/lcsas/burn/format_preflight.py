"""Burn-time gate against rustic writer / pinned-reader format drift [FMT-03].

The burn pipeline treats pack files as opaque bytes; nothing else in the
pipeline ever checks the repository format version, KDF, or compression
framing.  Meanwhile the *writer* is whatever rustic the owner has on the
NAS, while every shipped recovery tier hard-codes restic/rustic v1/v2
semantics.  If a future rustic migrates the mirror to a v3 format, every disc
burned afterward would be undecodable by all three recovery tiers — and the
owner's live test-restores would keep passing because they use the same
live rustic that wrote the data.  The drift is silently masked.

This module proves, *before any ISO is mastered*, that the mirror still
decodes with the pinned readers.  It uses the tier-3 Python reader (its
:class:`~lcsas.restore.restic_fallback.Repository`), because it is the one
reader importable in a plain
``pip install lcsas`` (the tier-1 C binaries are not shipped with the wheel)
and it exercises the same v1/v2 assumptions tier-1 hard-codes:

  1. decrypt + parse ``config``; assert ``version`` in SUPPORTED_REPO_VERSIONS;
  2. load one index file (proves index crypto + framing decode);
  3. fetch + MAC-verify + content-hash-verify one blob, of the newest pack
     about to be burned (proves blob crypto + compression framing decode, as
     the live rustic writes them now).

A failure here raises :class:`FormatDriftError`, which the orchestrator turns
into a hard refusal to burn.
"""

from __future__ import annotations

import logging
import shlex
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

# The tier-3 reader on purpose (see above).  restic_fallback is a leaf: it
# imports nothing from LCSAS but its pure-Python helpers, so burn depends on
# nothing else in restore/ (tests/unit/test_import_boundaries.py).
from lcsas.exceptions import StagingError
from lcsas.restore.restic_fallback import (
    PARSE_ERRORS,
    IntegrityError,
    MasterKey,
    NoKeyUnlockedError,
    Repository,
    quiet_log,
    try_keys,
    try_keys_with_file,
)
from lcsas.utils.fs import real_key_ids
from lcsas.utils.pack_layout import find_pack_file

_logger = logging.getLogger(__name__)

# Frozen contract: the repository format versions every recovery tier
# (tier-1 C reader, tier-2 pinned rustic, tier-3 Python reader) can
# decode.  v1 and v2 only.  Bumping this is a deliberate cross-tier change,
# not an owner-side rustic upgrade — see docs/RESTIC_FORMAT_SPEC.md.
SUPPORTED_REPO_VERSIONS = (1, 2)

# What reading the config raises when it cannot be decoded: a failed MAC,
# a read error, or (#1277) any parse error, a bad zstd frame included.
_CONFIG_ERRORS: tuple[type[BaseException], ...] = (
    IntegrityError, OSError, *PARSE_ERRORS,
)


class FormatDriftError(StagingError):
    """The mirror cannot be proven restorable by the pinned recovery readers.

    Raised by :func:`check_repo_recoverable` when the repository format has
    drifted past what the shipped recovery tiers understand, when no password
    is available to prove decodability, or when the in-process decode proof
    itself fails.  The orchestrator refuses to burn on this error.  A
    :class:`~lcsas.exceptions.StagingError`, so ``main()`` prints it as the
    refusal it is, not as "Unexpected error" (#1009).
    """


def check_repo_recoverable(
    mirror_path: Path, password_file: Path,
    planned_packs: Sequence[str] = (),
) -> None:
    """Raise :class:`FormatDriftError` unless *mirror_path* decodes with the
    pinned readers (see :func:`_check_repo_recoverable`).

    The reader's own progress lines ("[restic-fallback] ...") mean nothing
    to someone staging discs: they are shown only with ``--verbose``
    (#1009), as the result line is.
    """
    if _logger.isEnabledFor(logging.DEBUG):
        _check_repo_recoverable(mirror_path, password_file, planned_packs)
        return
    with quiet_log():
        _check_repo_recoverable(mirror_path, password_file, planned_packs)


def _check_repo_recoverable(
    mirror_path: Path, password_file: Path,
    planned_packs: Sequence[str] = (),
) -> None:
    """Raise :class:`FormatDriftError` unless *mirror_path* decodes with the
    pinned readers.

    Args:
        mirror_path: Root of the Rustic mirror repository (the directory
            containing ``config``, ``keys/``, ``index/``, ``data/``).
        password_file: File whose first line is the repository password.
        planned_packs: Pack IDs about to be burned.  The blob read is one
            of the newest of them by the time of its file in the mirror
            (of two with the same time, the first one here), of those the
            index lists and the mirror holds; with none, of any pack.

    Raises:
        FormatDriftError: config version unsupported, an unknown compression
            framing byte was sampled, the password cannot unlock the repository, or
            the index/blob decode proof failed.
    """
    if not password_file.exists():
        # Defensive: the orchestrator already gates on a configured
        # password_file, but a configured-yet-missing file must also fail
        # loud rather than blow up with an opaque FileNotFoundError.
        raise FormatDriftError(
            f"password_file does not exist: {password_file} — cannot prove "
            f"discs burned from {mirror_path} will be restorable."
        )

    password_data = password_file.read_bytes()

    # Step 0 — the password must unlock the master key.  Without it we cannot
    # decrypt config/index/blobs at all, so we cannot prove anything.
    key: MasterKey | None
    try:
        key = try_keys_with_file(mirror_path / "keys", password_data)
    except IntegrityError:
        key = None
    if key is None:
        raise FormatDriftError(
            f"repository at {mirror_path} could not be unlocked with the "
            f"configured password_file ({password_file}). Discs burned now "
            f"cannot be proven restorable. Check the password_file."
        )
    repo = Repository(mirror_path, key)

    # Step 1 — config version must be a frozen-contract version.
    version = _read_config_version(repo, mirror_path)
    if version not in SUPPORTED_REPO_VERSIONS:
        raise FormatDriftError(
            f"repository at {mirror_path} is format version {version}; the "
            f"pinned recovery readers support versions "
            f"{'-'.join(str(v) for v in SUPPORTED_REPO_VERSIONS)}. Discs "
            f"burned now would be unreadable by every bundled recovery tier. "
            f"Refusing to burn. See docs/RESTIC_FORMAT_SPEC.md."
        )

    # Steps 2 & 3 — load the index and decode one blob end-to-end (crypto +
    # MAC + content hash + compression framing).  An empty repository (no index or
    # no blobs yet) cannot be decode-proven, but its version is already known
    # good, so we proceed and log that the byte-level proof was skipped.
    try:
        blob_index = repo.index()
    except FileNotFoundError:
        _logger.info(
            "repository at %s has no index yet — decode proof skipped (version "
            "%s is a supported format)", mirror_path, version,
        )
        return
    except (IntegrityError, ValueError, KeyError, OSError) as exc:
        raise FormatDriftError(
            f"repository at {mirror_path} (version {version}) has an index "
            f"the pinned readers cannot decode: {exc}. This usually means an "
            f"unknown compression or crypto framing — discs burned now would "
            f"be unreadable by every bundled recovery tier. Refusing to burn. "
            f"See docs/RESTIC_FORMAT_SPEC.md."
        ) from exc

    if not blob_index:
        _logger.info(
            "repository at %s has no blobs yet — blob decode proof skipped "
            "(version %s + index decoded cleanly)", mirror_path, version,
        )
        return

    # #947: sample a blob whose pack file is in the mirror.  A pack file
    # the mirror lost is mirror damage, which scan and stage report with
    # the discs that hold it; it is not a format the readers cannot decode.
    data = mirror_path / "data"

    # #1226: the newest pack about to be burned: a rustic that was updated
    # writes new packs, and an old one proves nothing of them.  Its file's
    # time says when it was written; the catalog does not, as one scan
    # registers its packs in the order of the mirror's folders.
    wanted = set(planned_packs)
    blob_of = {loc.pack_id: bid for bid, loc in blob_index.items()
               if loc.pack_id in wanted}
    newest: tuple[int, str] | None = None
    for pack_id in planned_packs:
        if pack_id not in blob_of:
            continue
        path = find_pack_file(data, pack_id)
        if path is None:
            continue
        written = path.stat().st_mtime_ns
        if newest is None or written > newest[0]:
            newest = (written, pack_id)
    sample_blob_id = blob_of[newest[1]] if newest is not None else next(
        (bid for bid, loc in blob_index.items()
         if find_pack_file(data, loc.pack_id) is not None),
        None,
    )
    if sample_blob_id is None:
        # #1277: not one pack file the index lists is in the mirror.
        # That is mirror damage too, not format drift, and there is
        # nothing in the mirror to burn from this repository.
        _logger.warning(
            "repository at %s holds none of the pack files its index "
            "lists — blob decode proof skipped (version %s + index "
            "decoded cleanly); 'lcsas scan' reports the missing packs",
            mirror_path, version,
        )
        return
    try:
        repo.read_blob(sample_blob_id)
    except (IntegrityError, ValueError, KeyError, OSError) as exc:
        raise FormatDriftError(
            f"repository at {mirror_path} (version {version}) has a blob the "
            f"pinned readers cannot decode: {exc}. This usually means an "
            f"unknown compression framing — discs burned now would be "
            f"unreadable by every bundled recovery tier. Refusing to burn. "
            f"See docs/RESTIC_FORMAT_SPEC.md."
        ) from exc

    _logger.debug(
        "format preflight OK for %s: config version %s, index + blob "
        "decoded by the pinned readers", mirror_path, version,
    )


def _opens(key_file: Path, passwords: Sequence[bytes]) -> bool | None:
    """Whether one of *passwords* opens *key_file*; None when the file
    cannot be read as a key file.

    It is tried through the reader's public :func:`try_keys`, alone in a
    private folder that holds a copy of it: the restore path stays as it
    is."""
    with tempfile.TemporaryDirectory(prefix="lcsas-key-") as tmp:
        one = Path(tmp)
        try:
            shutil.copyfile(key_file, one / key_file.name)
            for password in passwords:
                try:
                    try_keys(one, password)
                except NoKeyUnlockedError as exc:
                    if not exc.rejected:
                        return None
                else:
                    return True
        except (IntegrityError, OSError):
            return None
    return False


def unlocking_key_file(keys_dir: Path, password: bytes) -> str | None:
    """The name of the first key file in *keys_dir* that *password* opens.

    Tried in the order :func:`try_keys` tries them; None when none opens
    (or *keys_dir* cannot be read).  ``password split`` records it (#956).
    """
    try:
        key_files = sorted(p for p in keys_dir.iterdir() if p.is_file())
    except OSError:
        return None
    return next((kf.name for kf in key_files if _opens(kf, [password])), None)


def other_keys_note(
    mirror: Path, repo: str, passwords: Sequence[bytes], whose: str,
    password_file: Path | None,
) -> str | None:
    """#1220: what to say when the mirror of *repo* holds more than one
    key file, or None when it does not (or cannot be read).

    Each key file is a password that opens the backup set, and every disc
    carries them all, so a forgotten one is as good as the password in
    use.  *whose* names *passwords* in the sentence ("This password");
    *password_file* is the one for the ``rustic`` command.  Each key file
    is tried only when there is more than one: about a second each.
    """
    try:
        ids = real_key_ids(mirror)
    except OSError:
        return None
    if len(ids) < 2:
        return None
    opened = {i: _opens(mirror / "keys" / i, passwords) for i in ids}
    others = [i for i in ids if opened[i] is False]
    unread = [i for i in ids if opened[i] is None]
    note = (f"Repository '{repo}' has {len(ids)} key files, and every disc "
            "carries them all.")
    if others:
        file = shlex.quote(str(password_file)) if password_file else "<file>"
        note += (
            f" {whose} does not open {len(others)} of them: "
            f"{', '.join(others)}. Each of these is another password that "
            "opens the backup set. Remove each one that is no longer used "
            f"(rustic -r {shlex.quote(str(mirror))} --password-file {file} "
            "key remove ID); discs already staged or burned keep it."
        )
    if unread:
        note += (f" {len(unread)} could not be read, so it is not known what "
                 f"opens them: {', '.join(unread)}.")
    if not others and not unread:
        note += f" {whose} opens each of them."
    return note


def _read_config_version(repo: Repository, mirror_path: Path) -> int:
    """Decrypt + parse the repository ``config`` and return its ``version`` as int.

    The reader's pure-AES second attempt applies (#793): a native AES that
    gives wrong output is not taken for an undecodable config.

    Raises FormatDriftError if the config is absent, undecryptable, or carries
    a non-integer version.
    """
    config_path = mirror_path / "config"
    if not config_path.is_file():
        raise FormatDriftError(
            f"repository at {mirror_path} has no 'config' file — cannot prove "
            f"its format version. Refusing to burn."
        )
    try:
        config_doc = repo.read_doc("config")
    except _CONFIG_ERRORS as exc:
        # #1277: every parse error, not only ValueError: an unknown
        # framing is what this check names.
        raise FormatDriftError(
            f"repository config at {config_path} could not be decoded: {exc}. "
            f"Refusing to burn."
        ) from exc
    if not isinstance(config_doc, dict):
        raise FormatDriftError(
            f"repository config at {config_path} could not be decoded: it "
            f"is not a JSON object. Refusing to burn."
        )

    raw_version = config_doc.get("version")
    if not isinstance(raw_version, int):
        raise FormatDriftError(
            f"repository config at {config_path} has a non-integer version "
            f"{raw_version!r}; the pinned readers support versions "
            f"{'-'.join(str(v) for v in SUPPORTED_REPO_VERSIONS)}. "
            f"Refusing to burn."
        )
    return raw_version
