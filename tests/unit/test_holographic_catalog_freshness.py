"""BURN-08 — pin the on-disc catalog's self-staleness contract.

The holographic catalog is copied into staging BEFORE the ISO is
mastered; burn results (volume_copies rows, VERIFIED statuses) reach
the hot DB only AFTER the burn.  Every disc of session N therefore
carries a catalog in which session N's own volumes are STAGING with
zero copies at zero locations — and the FINAL session's discs are
permanently self-stale: nothing newer ever supersedes them.

These tests document that contract (so any change to the write
ordering shows up here) and pin the on-disc disclosure of it: the
START_HERE.txt staleness NOTE must live in the same staged tree as
the stale catalog.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.db.connection import get_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from tests.unit.test_session_pipeline import (
    _make_config,
    _seed_packs,
    _wire_drive_identity,
    _zeros_device_reader,
)


@pytest.fixture
def staged(tmp_path):
    """Stage a 2-volume session against a FILE-backed hot DB.

    Unlike the in-memory env of test_session_pipeline, the orchestrator
    connection here IS ``config.db_path``, so the catalog.db injected
    into each staged tree contains the session's own volume rows — the
    exact artifact a burned disc carries.
    """
    config = _make_config(tmp_path, num_repos=2)
    conn = get_connection(config.db_path)
    create_all(conn)

    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))

    # 3 packs @ 370 KB: two fit a 2 MB TEST_TINY volume beside its disc
    # metadata (#811), three do not → exactly 2 volumes.  The window was
    # about 290–445 KB when measured (rc15): mid-window, so the disc
    # metadata (python_reader.py, the docs) can grow or shrink a little.
    _seed_packs(conn, config, num_packs=3, pack_size=370_000)

    xorriso = MagicMock()

    def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 1024)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _fake_create_iso
    _wire_drive_identity(xorriso)
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            device_reader=_zeros_device_reader)

    result = orch.stage()
    assert len(result.manifests) == 2, "fixture must span two volumes"
    return {"config": config, "conn": conn, "orch": orch, "result": result}


def _disc_catalog(staging_path: Path) -> sqlite3.Connection:
    """Open the catalog.db inside a staged tree, read-only."""
    catalog = staging_path / "catalog.db"
    assert catalog.is_file(), f"no holographic catalog in {staging_path}"
    conn = sqlite3.connect(f"file:{catalog}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


class TestOnDiscCatalogSelfStaleness:
    def test_own_volume_is_staging_with_zero_copies(self, staged):
        """Contract: a disc's catalog predates its own burn.

        Each staged tree's catalog shows its OWN volume as STAGING with
        no volume_copies rows — the disc cannot say where its copies
        are.  This is inherent to the write ordering (the catalog must
        be mastered before the burn); the durable receipts and the
        START_HERE NOTE are the compensations.
        """
        for manifest in staged["result"].manifests:
            disc = _disc_catalog(manifest.staging_path)
            try:
                row = disc.execute(
                    "SELECT volume_id, status FROM volumes WHERE label = ?",
                    (manifest.volume_label,),
                ).fetchone()
                assert row is not None, (
                    f"{manifest.volume_label}: own volume row missing "
                    f"from its holographic catalog"
                )
                assert row["status"] == "STAGING"
                copies = disc.execute(
                    "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ?",
                    (row["volume_id"],),
                ).fetchone()[0]
                assert copies == 0
            finally:
                disc.close()

    def test_staleness_is_frozen_at_master_time(self, staged):
        """Burning never retro-updates the already-mastered catalogs.

        After the burn the HOT DB says VERIFIED with a copy at the
        location — but the staged catalog.db (the bytes on the disc)
        still says STAGING with zero copies.  For the final session
        this gap is permanent; the durable receipts under
        ``<db dir>/receipts/`` are the only surviving record.
        """
        result = staged["result"]
        staged["orch"].burn_session(result.session_id, "Home_Shelf",
                                    skip_burn=True)

        for manifest in result.manifests:
            # Hot DB: burn evidence recorded.
            hot = staged["conn"].execute(
                "SELECT v.status, COUNT(c.volume_id) AS copies "
                "FROM volumes v LEFT JOIN volume_copies c "
                "ON c.volume_id = v.volume_id WHERE v.label = ?",
                (manifest.volume_label,),
            ).fetchone()
            assert hot["status"] == "VERIFIED"
            assert hot["copies"] == 1

            # On-disc catalog: still pre-burn.
            disc = _disc_catalog(manifest.staging_path)
            try:
                row = disc.execute(
                    "SELECT v.status, COUNT(c.volume_id) AS copies "
                    "FROM volumes v LEFT JOIN volume_copies c "
                    "ON c.volume_id = v.volume_id WHERE v.label = ?",
                    (manifest.volume_label,),
                ).fetchone()
                assert row["status"] == "STAGING"
                assert row["copies"] == 0
            finally:
                disc.close()

    def test_newer_disc_catalog_supersedes_older(self, staged):
        """Freshest-catalog selection basis: later discs know more.

        Volume 1's catalog was injected before volume 2 existed, so it
        lacks volume 2's row; volume 2's catalog lists both.  This is
        why recovery prefers the NEWEST disc's catalog — and why the
        final session's discs (which nothing supersedes) need the
        receipt instead.
        """
        first, second = staged["result"].manifests

        disc1 = _disc_catalog(first.staging_path)
        try:
            labels1 = {
                r[0] for r in disc1.execute("SELECT label FROM volumes")
            }
        finally:
            disc1.close()
        assert first.volume_label in labels1
        assert second.volume_label not in labels1

        disc2 = _disc_catalog(second.staging_path)
        try:
            labels2 = {
                r[0] for r in disc2.execute("SELECT label FROM volumes")
            }
        finally:
            disc2.close()
        assert {first.volume_label, second.volume_label} <= labels2


class TestStalenessDisclosure:
    def test_start_here_discloses_catalog_staleness(self, staged):
        """The gap must be disclosed wherever it exists: every staged
        tree's START_HERE.txt carries the staleness NOTE pointing the
        heir at a newer disc's catalog.  #1317: not at a "printed
        receipt filed with the discs": the routine prints none."""
        for manifest in staged["result"].manifests:
            text = (manifest.staging_path / "START_HERE.txt").read_text(
                encoding="utf-8"
            )
            assert "catalog was written BEFORE this disc" in text
            assert "The catalog on any NEWER disc" in text
            assert "printed receipt" not in text


def _journal_header(db: Path) -> tuple[int, int]:
    """SQLite header bytes 18/19 (write/read format): 1 = rollback, 2 = WAL."""
    header = db.read_bytes()[:20]
    return header[18], header[19]


def _read_only_copy(src: Path, where: Path) -> Path:
    """*src* copied alone into a directory nothing can write to (a disc)."""
    where.mkdir()
    dst = where / "catalog.db"
    shutil.copyfile(src, dst)
    where.chmod(0o555)
    return dst


class TestOnDiscCatalogOpensOnReadOnlyMedia:
    """#534: the hot DB runs in WAL mode, and a byte copy kept it.  SQLite
    cannot open a WAL database on read-only media (it must create -shm and
    -wal beside it), so tier 1's disc-swap hints and a stock sqlite3 could
    not read the catalog on a burned disc."""

    def test_staged_catalog_uses_a_rollback_journal(self, staged):
        assert _journal_header(staged["config"].db_path) == (2, 2), (
            "fixture: the hot DB should be in WAL mode"
        )
        for manifest in staged["result"].manifests:
            catalog = manifest.staging_path / "catalog.db"
            assert _journal_header(catalog) == (1, 1), manifest.volume_label
            sidecars = sorted(
                p.name for p in manifest.staging_path.iterdir()
                if p.name.startswith("catalog.db") and p.name != "catalog.db"
            )
            assert sidecars == [], f"would be burned onto the disc: {sidecars}"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    def test_staged_catalog_opens_read_only_from_a_read_only_directory(
        self, staged, tmp_path,
    ):
        manifest = staged["result"].manifests[0]
        disc = _read_only_copy(manifest.staging_path / "catalog.db", tmp_path / "disc")
        # Control: the hot DB copied the old way (byte copy, WAL header).
        old = _read_only_copy(staged["config"].db_path, tmp_path / "old-disc")
        try:
            conn = sqlite3.connect(f"file:{old}?mode=ro", uri=True)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    conn.execute("SELECT COUNT(*) FROM volumes").fetchone()
            finally:
                conn.close()

            conn = sqlite3.connect(f"file:{disc}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT status FROM volumes WHERE label = ?",
                    (manifest.volume_label,),
                ).fetchone()
            finally:
                conn.close()
            assert row == ("STAGING",)
            assert sorted(p.name for p in disc.parent.iterdir()) == ["catalog.db"]
        finally:
            for d in (disc.parent, old.parent):
                d.chmod(0o755)
