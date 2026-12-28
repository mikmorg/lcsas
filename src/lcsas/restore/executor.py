"""Restore executor — fetches packs from volumes and runs rustic restore."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from lcsas.log import get_logger
from lcsas.rustic.wrapper import RusticRunner
from lcsas.utils.fs import copy_file, ensure_dir, safe_remove_tree
from lcsas.utils.hashing import sha256_file
from lcsas.utils.pack_layout import METADATA_SUBDIRS, find_pack_file, pack_dest_path

logger = get_logger()


class PackCorruptionError(Exception):
    """Raised when a pack file fails SHA-256 verification after copy."""


class _UnreadableError(Exception):
    """The disc gave a read error; the text says which."""


#: How much of a pack is read at a time.
_COPY_CHUNK = 1024 * 1024


def _read_chunks(src: Path) -> Iterator[bytes]:
    """The bytes of *src*; a read error raises :class:`_UnreadableError`."""
    try:
        with open(src, "rb") as f:
            while chunk := f.read(_COPY_CHUNK):
                yield chunk
    except OSError as exc:
        raise _UnreadableError(str(exc)) from exc


def _copy_pack(data_dir: Path, sha256: str, dst: Path) -> bool:
    """Copy pack *sha256* from a volume's *data_dir* to *dst*, whole or
    not at all; False when the volume does not have it.

    A read error of the volume (a scratched disc) raises
    :class:`_UnreadableError`.  An error of the cache's side (a full disk)
    stays the ``OSError`` it is: no other disc can help there.
    """
    try:
        src = find_pack_file(data_dir, sha256)
    except OSError as exc:  # the damage is in the disc's folder
        raise _UnreadableError(str(exc)) from exc
    if src is None:
        return False
    tmp = dst.with_suffix(dst.suffix + ".copy_tmp")
    tmp.unlink(missing_ok=True)
    try:
        with open(tmp, "wb") as out:
            for chunk in _read_chunks(src):
                out.write(chunk)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _remove(path: Path) -> None:
    """Remove the file or folder *path*, if there is one."""
    if path.is_dir() and not path.is_symlink():
        safe_remove_tree(path)
    else:
        path.unlink(missing_ok=True)


def _swap_in(folder: Path, new: dict[str, Path], old: dict[str, Path]) -> None:
    """Rename each of *new* to its name in *folder*, and what was there to
    its path in *old*; when a rename fails, put everything back."""
    done: list[str] = []
    try:
        for name, path in new.items():
            done.append(name)
            if os.path.lexists(folder / name):
                os.rename(folder / name, old[name])
            os.rename(path, folder / name)
    except OSError:
        for name in done:
            if os.path.lexists(old[name]):
                _remove(folder / name)
                os.rename(old[name], folder / name)
        raise


@dataclass
class IngestionResult:
    """Result of a single-volume pack ingestion."""

    ingested: int
    failed: list[str] = field(default_factory=list)


class RestoreExecutor:
    """Executes a restore operation by assembling packs into a cache."""

    def __init__(self, rustic_runner: RusticRunner) -> None:
        self._rustic = rustic_runner

    def prepare_cache(
        self,
        cache_dir: Path,
        metadata_source: Path,
    ) -> None:
        """Give a restore cache the metadata of a source.

        Copies index/, snapshots/, keys/, and config from the metadata
        source (a disc mount point or local mirror) into the cache, on
        every run: a cache kept from an earlier run (``--cache-dir``) had
        the index and the snapshot list of that run, and rustic then did
        not find a newer snapshot, after all the disc work (#1226).  The
        packs in data/ stay.

        All of it is copied beside the old metadata first and put in place
        only when every file was copied: when the copy fails, the cache
        is as it was.

        Args:
            cache_dir: The local restore cache directory.
            metadata_source: Path containing repository metadata
                (e.g., from a mounted disc's metadata/<repo_id>/ dir).
        """
        missing_dirs = [d for d in METADATA_SUBDIRS
                        if not (metadata_source / d).is_dir()]
        if missing_dirs:
            raise FileNotFoundError(
                f"Required metadata missing from source '{metadata_source}': "
                f"{', '.join(missing_dirs)}. "
                "Each directory (index/, snapshots/, keys/) must be present. "
                "Try another disc — every disc in this archive contains a full "
                "copy of the repository metadata."
            )
        config_src = metadata_source / "config"
        if not config_src.is_file():
            raise FileNotFoundError(
                f"Repository config file missing from metadata source "
                f"(expected at {config_src}). "
                "Try another disc — every disc contains a copy of the config."
            )

        ensure_dir(cache_dir)
        ensure_dir(cache_dir / "data")
        if os.path.samefile(cache_dir, metadata_source):
            return

        names = [*METADATA_SUBDIRS, "config"]
        # Beside the old ones, not in a folder of their own: a read-only
        # folder (a disc's are) can be renamed, not moved to another one.
        new = {n: cache_dir / f".{n}.new" for n in names}
        old = {n: cache_dir / f".{n}.old" for n in names}
        for leftover in (*new.values(), *old.values()):
            _remove(leftover)
        try:
            for name in METADATA_SUBDIRS:
                shutil.copytree(str(metadata_source / name), str(new[name]))
            copy_file(config_src, new["config"])
            _swap_in(cache_dir, new, old)
        finally:
            for leftover in (*new.values(), *old.values()):
                _remove(leftover)

    def ingest_volume(
        self,
        cache_dir: Path,
        volume_mount: Path,
        required_packs: list[str],
        *,
        verify: bool = True,
        collect_failures: bool = False,
    ) -> IngestionResult:
        """Copy needed packs from a mounted volume into the restore cache.

        A pack's name is the SHA-256 of its bytes, so what was read is
        checked by itself.  An ISO image that lies beside the volume is
        not looked at: the packs are not read from it (#1219).

        Args:
            cache_dir: The local restore cache directory.
            volume_mount: Path where the disc is mounted.
            required_packs: Pack IDs of the packs to copy from this volume.
            verify: If True (default), verify SHA-256 of copied packs.
            collect_failures: If True, collect the IDs of corrupt, missing
                and unreadable packs in IngestionResult.failed instead of
                raising PackCorruptionError.

        Returns:
            IngestionResult with ingested count and (optionally) failed pack IDs.

        Raises:
            PackCorruptionError: When a pack is corrupt, missing or cannot
                be read from the volume, and collect_failures is False.
            OSError: When the cache cannot be written (a full disk).
        """
        data_dir = volume_mount / "data"
        cache_data = cache_dir / "data"
        ensure_dir(cache_data)
        ingested = 0
        failed: list[str] = []

        for i, sha256 in enumerate(required_packs, 1):
            if i % 50 == 0 or i == len(required_packs):
                logger.info(
                    "Ingesting packs: %d/%d", i, len(required_packs),
                )
            # Place packs in two-level layout via shared helper
            dst = pack_dest_path(cache_data, sha256)
            ensure_dir(dst.parent)

            if dst.exists():
                # Re-verify existing file if verification is enabled
                # (guards against zero-byte or corrupt files from prior aborted runs)
                if verify:
                    actual = sha256_file(dst)
                    if actual != sha256:
                        logger.warning(
                            "Cached pack %s is CORRUPT (SHA-256 mismatch: got %s). "
                            "Removing and will re-ingest from volume.",
                            sha256, actual,
                        )
                        dst.unlink()
                        # Fall through to re-copy from source
                    else:
                        # Cached file is valid; skip (don't re-ingest)
                        continue
                else:
                    # No verification; at least check for zero-byte files
                    if dst.stat().st_size == 0:
                        logger.warning(
                            "Cached pack %s is zero-byte (partial copy). "
                            "Removing and will re-ingest from volume.",
                            sha256,
                        )
                        dst.unlink(missing_ok=True)
                        # Fall through to re-copy from source
                    else:
                        # File exists and is non-zero; assume valid
                        continue

            # Locate pack on the source volume (flat or two-level)
            try:
                copied = _copy_pack(data_dir, sha256, dst)
            except _UnreadableError as exc:
                # A scratched disc: only this pack is lost, not the restore.
                if not collect_failures:
                    raise PackCorruptionError(
                        f"Pack {sha256} cannot be read from volume "
                        f"{data_dir}: {exc}"
                    ) from exc
                logger.error(
                    "Pack %s cannot be read from this volume (%s). "
                    "Will try alternate volumes if available.",
                    sha256, exc,
                )
                failed.append(sha256)
                continue

            if copied:
                if verify:
                    actual = sha256_file(dst)
                    if actual != sha256:
                        dst.unlink(missing_ok=True)
                        if collect_failures:
                            logger.error(
                                "Pack %s is CORRUPT on this volume "
                                "(SHA-256 mismatch: got %s). "
                                "Will try alternate volumes if available.",
                                sha256, actual,
                            )
                            failed.append(sha256)
                            continue
                        raise PackCorruptionError(
                            f"Pack {sha256} failed integrity check: "
                            f"expected {sha256}, got {actual}"
                        )
                    logger.debug(
                        f"Verified pack {sha256} ({dst.stat().st_size} bytes)"
                    )

                ingested += 1
            else:
                # Pack not found on this volume — record failure for retry
                if collect_failures:
                    logger.warning(
                        "Pack %s not found on this volume (%s). "
                        "Will try alternate volumes if available.",
                        sha256, data_dir,
                    )
                    failed.append(sha256)
                else:
                    raise PackCorruptionError(
                        f"Pack {sha256} not found on volume {data_dir}"
                    )

        return IngestionResult(ingested=ingested, failed=failed)

    def execute_restore(
        self,
        cache_dir: Path,
        snapshot_id: str,
        target_path: Path,
        password_file: Path,
    ) -> None:
        """Run rustic restore against the assembled cache.

        The cache_dir must contain all required data packs plus metadata.
        """
        self._rustic.restore(
            snapshot_id=snapshot_id,
            repo_path=cache_dir,
            password_file=password_file,
            target_path=target_path,
        )

    @staticmethod
    def verify_cache_completeness(
        cache_dir: Path,
        required_packs: list[str],
        *,
        verify_hashes: bool = False,
    ) -> list[str]:
        """Check that every required pack is present in the cache.

        Walks ``cache_dir/data/`` looking for each pack ID in the
        two-level layout (``data/<prefix>/<sha256>``).

        Args:
            cache_dir: The assembled restore cache directory.
            required_packs: Pack IDs of every pack the restore needs.
            verify_hashes: If True, re-verify the SHA-256 of each cached
                pack — catches corruption after ingest.

        Returns:
            List of missing or corrupted pack IDs (empty if complete).
        """
        data_dir = cache_dir / "data"
        missing: list[str] = []
        for sha256 in required_packs:
            path = data_dir / sha256[:2] / sha256
            if not path.is_file():
                missing.append(sha256)
            elif verify_hashes:
                actual = sha256_file(path)
                if actual != sha256:
                    logger.error(
                        "Pack %s is CORRUPT in cache (SHA-256 mismatch: got %s)",
                        sha256, actual,
                    )
                    missing.append(sha256)
        return missing


def verify_iso_sha256(iso_path: Path, expected_sha256: str) -> bool:
    """Portable ISO verifier — compares SHA-256 against an expected hash.

    Phase 21.2.b helper: detects corruption without needing xorriso or
    dvdisaster on the restore host.  Cannot repair (that's still
    DVDisaster's job during the Linux burn flow); this is detect-only,
    which is exactly the right shape for macOS / Windows restore
    hosts where neither ECC tool is bundled.

    The ``expected_sha256`` value normally comes from the
    ``session_volumes.iso_sha256`` column written at burn time
    (``src/lcsas/db/sessions.py``) or from a burn receipt's
    JSON.  Case-insensitive compare so hex strings from different
    sources match cleanly.
    """
    if not iso_path.is_file():
        logger.error(f"verify_iso_sha256: file not found: {iso_path}")
        return False
    expected = expected_sha256.strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        logger.error(
            "verify_iso_sha256: malformed expected SHA-256 %r for %s",
            expected_sha256, iso_path.name,
        )
        return False
    actual = sha256_file(iso_path).lower()
    if actual == expected:
        logger.info(
            "SHA-256 verification passed: %s", iso_path.name,
        )
        return True
    logger.error(
        "SHA-256 verification FAILED for %s: expected %s, got %s",
        iso_path.name, expected, actual,
    )
    return False
