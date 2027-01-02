"""Staging directory builder for burn operations."""

from __future__ import annotations

import errno
import logging
import os
import re
from pathlib import Path

from lcsas.db.models import Pack
from lcsas.exceptions import StagingError
from lcsas.utils.fs import ensure_dir, hardlink_or_copy, safe_remove_tree
from lcsas.utils.hashing import sha256_file
from lcsas.utils.pack_layout import find_pack_file, pack_dest_path
from lcsas.utils.sizes import size_text

_logger = logging.getLogger(__name__)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class MissingPacksError(Exception):
    """Raised when one or more required packs are not found in the mirror."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(
            f"{len(missing)} pack(s) not found in mirror: "
            + ", ".join(missing[:5])
            + ("..." if len(missing) > 5 else "")
        )
        self.missing = missing


class PackStagingFailedError(MissingPacksError, StagingError):
    """Packs that are in the mirror but could not be put into the staging
    area (#1091): the link and the copy fallback both failed.

    Not "not found in mirror": that sent the owner hunting for packs that
    are there.  Names the cause (no space, no permission) and what to do.
    A :class:`MissingPacksError` so existing handlers keep working, and a
    :class:`~lcsas.exceptions.StagingError` so ``main()`` reports it as a
    refusal, not an unexpected error.
    """

    def __init__(self, failed: list[tuple[str, OSError]]) -> None:
        first_short, first_exc = failed[0]
        codes = {exc.errno for _short, exc in failed}
        if codes & {errno.ENOSPC, errno.EDQUOT}:
            fix = (
                "The staging area is full. A pack is copied, taking its "
                "full size, when the staging area and the mirror are not "
                "on one file system (another mount of the same disk, "
                "such as a bind mount or a Docker volume, counts as "
                "another); on one file system it is hardlinked and takes "
                "no space. Put the staging area (paths.staging) on the "
                "mirror's file system, stage a few volumes at a time with "
                "'lcsas stage --max-volumes N', or free space."
            )
        elif codes & {errno.EACCES, errno.EPERM}:
            fix = (
                "A pack is hardlinked into the staging area, or copied "
                "when the link is refused (another file system, or a "
                "pack owned by another user under the kernel's "
                "protected_hardlinks); the copy was refused too. The user "
                "running LCSAS must be able to read the mirror's pack "
                "files and write the staging area: fix the permissions, "
                "or run LCSAS as the user that owns the mirror."
            )
        else:
            fix = ("A pack is hardlinked into the staging area, or copied "
                   "when the link is refused; both failed. Fix the cause "
                   "above.")
        Exception.__init__(
            self,
            f"{len(failed)} pack(s) could not be put into the staging area "
            f"(first: {first_short}: {first_exc.strerror or first_exc}). "
            f"They are in the mirror. {fix} Then run 'lcsas stage' again.",
        )
        self.recovery_hint = ""
        self.missing = [short for short, _exc in failed]
        self.failed = failed


class StagedSizeMismatchError(MissingPacksError, StagingError):
    """A staged pack's content matches its ID but its size is not the
    one the catalog records (#1092): a scan caught the pack while it was
    still being written.  ``lcsas scan`` corrects the recorded size."""

    def __init__(self, details: list[str]) -> None:
        Exception.__init__(
            self,
            f"{len(details)} pack(s) have a size the catalog recorded "
            f"wrong ({'; '.join(details[:5])}"
            + ("; ..." if len(details) > 5 else "")
            + "). Their content matches their pack ID, so the files are "
            "complete. Run 'lcsas scan' (it records their real size), "
            "then 'lcsas stage' again.",
        )
        self.recovery_hint = ""
        self.missing = [d.split(":", 1)[0] for d in details]


#: Said before any repair advice for a pack whose content is not its
#: pack ID's: rustic writes a pack under its final name, so one a backup
#: has not finished looks the same as a damaged one.
UNFINISHED_BACKUP_HINT = (
    "If a backup was running, they may only be unfinished: wait until it "
    "has ended, run 'lcsas scan', then 'lcsas stage' again."
)


def _copied_text(code: int) -> str:
    """Why packs are copied into the staging area, and the way out."""
    if code == errno.EXDEV:
        why = ("the mirror and the staging area are not on one file system "
               "(another mount of the same disk, such as a bind mount or a "
               "Docker volume, counts as another)")
        fix = ("put the staging area (paths.staging) on the mirror's file "
               "system")
    elif code == errno.EPERM:
        why = ("the pack files belong to another user (the kernel's "
               "protected_hardlinks)")
        fix = ("have the backup job write the mirror as the user who runs "
               "LCSAS, and give that user the files that are there (chown)")
    else:
        why = f"the link was refused: {os.strerror(code)}"
        fix = "remove old staging folders ('lcsas stage --clean')"
    return (f"Packs are copied from the mirror into the staging area, not "
            f"linked: {why}. Each volume then takes its full size once more "
            f"while it is staged, and more time. To have them linked, {fix}.")


class CorruptPacksError(Exception):
    """Raised when a staged pack's bytes do not hash to its pack ID (its filename).

    This means the mirror copy itself is corrupt (bit-rot, truncated
    replication, filesystem bug) — burning would replicate the corruption
    to every disc at every location, discoverable only at restore time.
    """

    def __init__(self, corrupt: list[tuple[str, str]]) -> None:  # (expected, actual)
        shorts = ", ".join(expected[:12] for expected, _actual in corrupt[:5])
        super().__init__(
            f"{len(corrupt)} pack(s) on the mirror are CORRUPT (content does "
            f"not match the pack ID in the filename): {shorts}"
            + ("..." if len(corrupt) > 5 else "")
            + f". {UNFINISHED_BACKUP_HINT} If they are still corrupt then, do "
            "NOT delete them: the mirror may hold the only copy. If you keep "
            "a remote copy of the repository, copy the files back from it. "
            "Then run 'rustic check --read-data' on the repository and "
            "'lcsas stage' again. Nothing was written to the catalog."
        )
        self.corrupt = corrupt


class MirrorUnavailableError(MissingPacksError):
    """A repository's mirror (or its ``data/`` dir) is absent while packs
    from it were selected for staging.

    Subclasses :class:`MissingPacksError` so existing handlers keep working,
    but carries its own message for the owner.
    """

    def __init__(
        self,
        repo_id: str,
        mirror_path: Path | None,
        packs: list[str],
        detail: str | None = None,
    ) -> None:
        where = (
            str(mirror_path) if mirror_path is not None
            else "no mirror path registered"
        )
        what = detail or f"{len(packs)} selected pack(s) cannot be staged"
        # Bypass MissingPacksError.__init__: this error formats its own message.
        Exception.__init__(
            self,
            f"Mirror for repository '{repo_id}' is unavailable ({where}): {what}. "
            "Is the NAS mounted? Nothing was written to the catalog; "
            "fix the mirror and re-run 'lcsas stage'.",
        )
        self.missing = packs
        self.repo_id = repo_id
        self.mirror_path = mirror_path


class StagingBuilder:
    """Assembles a staging directory tree ready for ISO mastering.

    The staging tree layout matches what will appear on the disc:
        staging_root/
        ├── data/                  # Pack files (hardlinked from mirror)
        ├── metadata/              # Repository metadata (per repository)
        │   └── <repo_id>/
        │       ├── index/
        │       ├── snapshots/
        │       ├── keys/
        │       ├── config
        │       ├── LCSAS_BACKUP_SET.txt  # its name and split
        │       └── LCSAS_PACKS.txt       # its packs on discs (#1231)
        ├── catalog.db             # Disc catalog (SQLite)
        └── volume_info.json       # Self-describing volume metadata
    """

    def __init__(
        self, staging_root: Path, *, copies_said: set[int] | None = None,
    ) -> None:
        """*copies_said*: the errnos of refused links already warned of,
        shared by the volumes of one stage so each is said once."""
        self._root = staging_root
        self._copies_said = set() if copies_said is None else copies_said
        self._data_dir = staging_root / "data"
        # Bytes hashed by every stage_packs call so far: the progress line
        # counts the whole volume, not one repository (#968).
        self._hashed_bytes = 0

    @property
    def root(self) -> Path:
        return self._root

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def initialize(self) -> None:
        """Create the staging directory structure."""
        ensure_dir(self._root)
        ensure_dir(self._data_dir)

    def stage_packs(
        self,
        packs: list[Pack],
        mirror_data_dir: Path,
        *,
        done_before: int = 0,
        volume_total: int | None = None,
    ) -> int:
        """Hardlink selected packs from the mirror to the staging data dir.

        Handles both flat (data/HASH) and two-level (data/ab/abcdef...)
        mirror layouts by searching for the pack file.

        Uses a single pass: each pack is located, validated, and hardlinked
        atomically before moving to the next one.  This eliminates the race
        window that exists in a two-pass approach where a pack could be
        deleted between the check and staging.

        Every staged pack is fully read and its SHA-256 checked against
        its pack ID (the filename).  The dst is a hardlink to the
        mirror inode, so this checks the actual mirror bytes before they
        are replicated to every disc (BURN-02).

        Args:
            packs: List of Pack objects to stage.
            mirror_data_dir: Path to the mirror's data/ directory.
            done_before: Packs of this volume staged by earlier calls (one
                call per repository); the progress line counts on from it.
            volume_total: The volume's pack count, all repositories
                (default: ``done_before`` plus these packs).  The
                "complete" line is printed once, when it is reached.

        Returns:
            Number of packs successfully staged.

        Raises:
            CorruptPacksError: If any pack's content does not hash to its
                pack ID (the mirror copy is corrupt).
            MissingPacksError: If any pack cannot be found, is a symlink, or
                cannot be hardlinked/copied into staging.
        """
        ensure_dir(self._data_dir)

        missing: list[str] = []
        failed: list[tuple[str, OSError]] = []  # in the mirror, not staged
        corrupt: list[tuple[str, str]] = []  # (expected, actual)
        staged = 0
        total = len(packs)
        overall = (volume_total if volume_total is not None
                   else done_before + total)

        for i, pack in enumerate(packs, 1):
            short = pack.sha256[:12]

            # Locate the pack file immediately before using it.
            src = find_pack_file(mirror_data_dir, pack.sha256)
            if src is None:
                _logger.error("Pack %s not found in mirror (pack %d/%d)", short, i, total)
                missing.append(short)
                continue
            if src.is_symlink():
                _logger.error(
                    "Pack %s is a symlink — rejected (possible path injection): %s",
                    short, src,
                )
                missing.append(short)
                continue

            dst = pack_dest_path(self._data_dir, pack.sha256)
            ensure_dir(dst.parent)

            if dst.exists():
                # Check existing staged file matches expected size
                # (guards against partial stages from prior failed runs)
                dst_size = dst.stat().st_size if dst.exists() else 0
                if dst_size == pack.size_bytes:
                    # Content check regardless of size — bit-flips don't
                    # change st_size and we are about to burn these bytes
                    # to every disc at every location (BURN-02).
                    dst_hash = sha256_file(dst)
                    if dst_hash == pack.sha256:
                        # File is valid
                        staged += 1
                        self._hashed_bytes += dst_size
                        _logger.debug(
                            "Pack %s already staged, skipping (%d/%d)", short, i, total
                        )
                        continue
                    # Hash mismatch; re-stage from source (if the source is
                    # corrupt too, the post-link check below catches it).
                    _logger.warning(
                        "Pack %s hash mismatch (expected %s, got %s). "
                        "Re-staging from source.",
                        short, pack.sha256, dst_hash,
                    )
                    dst.unlink(missing_ok=True)
                else:
                    _logger.warning(
                        "Pack %s partially staged (expected %d bytes, got %d). "
                        "Re-staging from source.",
                        short, pack.size_bytes, dst_size,
                    )
                    dst.unlink(missing_ok=True)
                    # Fall through to re-stage from source

            try:
                refused = hardlink_or_copy(src, dst)
            except OSError as exc:
                _logger.error(
                    "Failed to stage pack %s (%s -> %s): %s",
                    short, src, dst, exc,
                )
                failed.append((short, exc))
                continue
            if refused is not None and refused not in self._copies_said:
                self._copies_said.add(refused)
                _logger.warning("WARNING: %s", _copied_text(refused))

            # Check content: dst is a hardlink to the mirror inode, so this
            # reads and checks the actual mirror bytes.
            dst_hash = sha256_file(dst)
            if dst_hash != pack.sha256:
                _logger.error(
                    "Pack %s is CORRUPT on the mirror: expected SHA-256 %s, "
                    "content hashes to %s",
                    short, pack.sha256, dst_hash,
                )
                corrupt.append((pack.sha256, dst_hash))
                dst.unlink(missing_ok=True)
                continue
            self._hashed_bytes += dst.stat().st_size

            staged += 1
            done = done_before + i
            if done % 100 == 0 or done == overall:
                _logger.info(
                    "Staging packs: %d/%d complete (%s hashed)",
                    done, overall, size_text(self._hashed_bytes),
                )

        if corrupt:
            # Corruption is the scarier message — raise it before missing.
            raise CorruptPacksError(corrupt)
        if missing:
            raise MissingPacksError(missing)
        if failed:
            raise PackStagingFailedError(failed)

        return staged

    def discard_pack(self, pack: Pack) -> None:
        """Take *pack* out of the staging tree, if it is there (#1322: an
        extra copy that could not be staged whole)."""
        pack_dest_path(self._data_dir, pack.sha256).unlink(missing_ok=True)

    def assert_staged_complete(self, packs: list[Pack]) -> None:
        """Post-stage invariant: the staged data tree holds exactly ``packs``.

        Walks ``data/`` counting files with 64-hex names and summing their
        sizes; raises :class:`MissingPacksError` on any count or byte-total
        mismatch.  Defense in depth against a silent partial stage — callers
        must invoke this before any catalog write.  Cost: one ``os.walk``
        over hardlinks, no content reads.
        """
        expected_count = len(packs)
        expected_bytes = sum(p.size_bytes for p in packs)
        found_count = 0
        found_bytes = 0
        for dirpath, _dirnames, filenames in os.walk(self._data_dir):
            for name in filenames:
                if _HEX64_RE.match(name):
                    found_count += 1
                    found_bytes += os.stat(os.path.join(dirpath, name)).st_size
        if found_count == expected_count and found_bytes == expected_bytes:
            return

        _logger.error(
            "Staged data tree mismatch in %s: %d file(s) / %d byte(s) found, "
            "expected %d / %d",
            self._data_dir, found_count, found_bytes,
            expected_count, expected_bytes,
        )
        bad: list[str] = []
        wrong_size: list[str] = []
        for p in packs:
            dst = pack_dest_path(self._data_dir, p.sha256)
            if not dst.is_file():
                bad.append(p.sha256[:12])
            elif dst.stat().st_size != p.size_bytes:
                # #1092: the content matched its ID (stage_packs hashed
                # it), so the catalog's size is what is wrong.
                wrong_size.append(
                    f"{p.sha256[:12]}: the staged file is "
                    f"{dst.stat().st_size} bytes, the catalog records "
                    f"{p.size_bytes}")
        if wrong_size:
            raise StagedSizeMismatchError(wrong_size)
        raise MissingPacksError(
            bad or [f"unexpected extra pack file(s) under {self._data_dir}"]
        )

    def cleanup(self) -> None:
        """Remove the entire staging directory tree."""
        safe_remove_tree(self._root)
