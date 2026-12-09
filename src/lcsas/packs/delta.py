"""Delta analysis: identifies packs needing archival."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from lcsas.db.models import Pack
from lcsas.db.packs import bulk_register, warn_size_mismatch
from lcsas.db.queries import get_total_unarchived_bytes, get_unarchived_packs

_logger = logging.getLogger(__name__)


class DeltaAnalyzer:
    """Compares packs on disk (scanner result) against the catalog.

    Identifies new packs to register and unarchived packs to burn.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        scanner_result: dict[str, int],
        repo_id: str | None = None,
        mirror_data_dir: Path | None = None,
    ) -> None:
        self._conn = conn
        self._scanner_result = scanner_result
        self._repo_id = repo_id
        # #1092: where to read a pack whose size disagrees with the
        # catalog; without it a mismatch is only reported.
        self._mirror_data_dir = mirror_data_dir

    def register_new_packs(self) -> list[Pack]:
        """Register packs found on disk but not yet in the catalog.

        Uses bulk_register() for efficient batch insertion (2 queries
        instead of 2N). Returns list of newly registered Pack objects.

        Raises ValueError if no repo_id was provided at construction
        time, since packs require a repository association.
        """
        if not self._scanner_result:
            return []

        if self._repo_id is None:
            raise ValueError(
                "DeltaAnalyzer.register_new_packs() requires a repo_id; "
                "pass repo_id to the constructor"
            )

        all_tuples = [
            (sha256, size_bytes, self._repo_id)
            for sha256, size_bytes in self._scanner_result.items()
        ]

        # Filter out already-known packs in batches to avoid SQLite variable limit
        _batch = 900
        sha_list = [t[0] for t in all_tuples]
        existing_sizes: dict[str, int] = {}
        for i in range(0, len(sha_list), _batch):
            batch = sha_list[i : i + _batch]
            placeholders = ",".join("?" * len(batch))
            rows = self._conn.execute(
                f"SELECT sha256, size_bytes FROM packs WHERE sha256 IN ({placeholders})",
                batch,
            ).fetchall()
            existing_sizes.update((row["sha256"], row["size_bytes"]) for row in rows)

        # Known packs never reach bulk_register(), so check their sizes
        # here: a re-scan is how mirror truncation is noticed (#524), and
        # how a size recorded from a half-written pack is corrected (#1092).
        for sha256, size_bytes, _repo in all_tuples:
            known = existing_sizes.get(sha256)
            if known is not None and known != size_bytes \
                    and not self._correct_size(sha256, known, size_bytes):
                warn_size_mismatch(sha256, known, size_bytes)

        new_tuples = [t for t in all_tuples if t[0] not in existing_sizes]
        if not new_tuples:
            return []

        return bulk_register(self._conn, new_tuples)

    def _correct_size(self, sha256: str, known: int, found: int) -> bool:
        """#1092: record *found* as the pack's size when its file proves it.

        The first size a scan records was kept for ever; a scan that
        caught a pack half-written recorded too few bytes, and every
        later stage failed on it.  When the file's content hashes to its
        pack ID, the file is complete and its size is the size: the
        catalog takes it.  Otherwise (truncated or damaged, #524) nothing
        changes and the caller warns.

        Only a pack on no volume yet is corrected: a pack linked to any
        volume (staged or burned) keeps its recorded size, so a volume's
        records and ``used_bytes`` never change under it; it is warned
        about here instead.  Returns whether the mismatch was handled
        (corrected, or reported here); False leaves it to the caller.
        """
        if self._mirror_data_dir is None:
            return False
        from lcsas.utils.hashing import sha256_file
        from lcsas.utils.pack_layout import find_pack_file

        src = find_pack_file(self._mirror_data_dir, sha256)
        if src is None or src.is_symlink():
            return False
        try:
            if src.stat().st_size != found or sha256_file(src) != sha256:
                return False
        except OSError:
            return False
        on_volume = self._conn.execute(
            "SELECT 1 FROM volume_packs vp JOIN packs p "
            "ON p.pack_id = vp.pack_id WHERE p.sha256 = ? LIMIT 1",
            (sha256,),
        ).fetchone()
        if on_volume is not None:
            _logger.warning(
                "Pack %s is on a volume already, recorded as %d bytes; its "
                "file in the mirror is %d bytes and matches its pack ID. "
                "The recorded size is kept: the volume's records do not "
                "change.",
                sha256[:16], known, found,
            )
            return True
        self._conn.execute(
            "UPDATE packs SET size_bytes = ? WHERE sha256 = ?",
            (found, sha256),
        )
        self._conn.commit()
        _logger.warning(
            "Pack %s: the catalog recorded %d bytes (a scan read it while "
            "it was still being written); its content matches its pack ID "
            "at %d bytes, so the catalog now records %d.",
            sha256[:16], known, found, found,
        )
        return True

    def unprune_found(self) -> list[Pack]:
        """Clear ``is_pruned`` for pruned packs that are in the mirror again (#667).

        Prune-sync marks a pack pruned when one scan does not find it (a
        network share that was partly unavailable looks the same).  When a
        later scan finds it, it is in the mirror, so it goes back to the
        active pool and the next ``lcsas stage`` can select it.  Registration
        skips known SHAs, so without this it would stay pruned for good.
        Only this analyzer's repository is touched.  Returns the packs that
        were un-pruned.
        """
        if not self._scanner_result or self._repo_id is None:
            return []
        from lcsas.db.packs import bulk_unmark_pruned, list_packs

        found = [
            p for p in list_packs(
                self._conn, repo_id=self._repo_id, include_pruned=True
            )
            if p.is_pruned and p.sha256 in self._scanner_result
        ]
        bulk_unmark_pruned(self._conn, [p.pack_id for p in found])
        return found

    def get_unarchived(self) -> list[Pack]:
        """Return packs in the catalog not yet assigned to any volume."""
        return get_unarchived_packs(self._conn, self._repo_id)

    def get_total_unarchived_bytes(self) -> int:
        """Return total bytes of unarchived packs."""
        return get_total_unarchived_bytes(self._conn, self._repo_id)

    def detect_pruned(self) -> list[Pack]:
        """Find packs in the catalog that are no longer present on the mirror.

        Returns active (non-pruned) packs whose pack ID is absent from
        the scanner_result.  These are packs that rustic has pruned from
        the local mirror but are still tracked as active in the catalog.
        """
        from lcsas.db.packs import list_packs

        all_active = list_packs(self._conn, repo_id=self._repo_id, include_pruned=False)

        if not self._scanner_result:
            # No scanner data — cannot detect pruned packs
            if all_active:
                _logger.warning(
                    "Mirror scan returned no packs but the catalog has %d active pack(s) "
                    "for this repository — skipping prune detection (is the mirror path "
                    "correct? permission error?)",
                    len(all_active),
                )
            return []

        mirror_hashes = set(self._scanner_result.keys())
        return [p for p in all_active if p.sha256 not in mirror_hashes]

    @staticmethod
    def split_gone(
        gone: list[Pack], live: set[str] | None,
    ) -> tuple[list[Pack], list[Pack]]:
        """Split packs gone from the mirror into (pruned, damaged) (#947).

        *live* is the pack IDs the mirror's index lists as live packs
        (``packs.mirror_damage.live_pack_ids``).  A gone pack the index
        still lists is damage: the repository still needs it.  One the
        index no longer lists, or lists "to delete", was pruned.  With
        *live* None (the index could not be read) every gone pack counts
        as pruned, as before.
        """
        if live is None:
            return list(gone), []
        pruned = [p for p in gone if p.sha256 not in live]
        damaged = [p for p in gone if p.sha256 in live]
        return pruned, damaged
