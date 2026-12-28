"""Unit tests for database catalog rebuild functionality."""

from __future__ import annotations

import os
from pathlib import Path

from lcsas.db import rebuild, schema
from lcsas.db.connection import get_connection
from lcsas.restore.planner import RestorePlanner
from tests.unit.test_db_volume_packs import assert_a_pack_is_on_a_volume_once

# Shared fixtures for the recency-aware merge tests (FMA-06).
# VOLUME_CREATED_AT is 2026-01-01 00:00:00 UTC == epoch 1767225600;
# both mtimes lie after it so freshness is mtime-driven unless a test
# deliberately equalises the mtimes.
VOLUME_CREATED_AT = "2026-01-01 00:00:00"
STALE_MTIME = 1_770_000_000.0  # 2026-02-02
FRESH_MTIME = 1_780_000_000.0  # 2026-05-29

def _build_disc(
    base: Path,
    name: str,
    mtime: float,
    volumes: list[tuple[str, str, str, str]],
    packs: tuple[tuple[str, int, int, str], ...] = (),
) -> Path:
    """Create a disc dir with a catalog.db holding *volumes* and *packs*.

    volumes: (label, uuid, status, created_at) tuples.
    packs:   (sha256, size_bytes, is_pruned, volume_uuid) tuples.
    The catalog file's mtime is forced to *mtime* (the freshness signal).
    """
    disc_dir = base / name
    disc_dir.mkdir()
    catalog_db = disc_dir / "catalog.db"
    conn = get_connection(catalog_db)
    schema.create_all(conn)
    conn.execute(
        "INSERT INTO repositories (repo_id, name, mirror_path, created_at) "
        "VALUES (?, ?, ?, ?)",
        ("repo1", "Test", "/mnt/mirror", VOLUME_CREATED_AT),
    )
    for label, uuid_, status, created_at in volumes:
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (label, uuid_, "BD25", 25_000_000_000, status, created_at),
        )
    for sha, size_bytes, is_pruned, volume_uuid in packs:
        conn.execute(
            "INSERT INTO packs (sha256, size_bytes, repo_id, is_pruned, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (sha, size_bytes, "repo1", is_pruned, VOLUME_CREATED_AT),
        )
        conn.execute(
            "INSERT INTO volume_packs (volume_id, pack_id) "
            "SELECT v.volume_id, p.pack_id FROM volumes v, packs p "
            "WHERE v.uuid = ? AND p.sha256 = ?",
            (volume_uuid, sha),
        )
    conn.commit()
    conn.close()
    os.utime(catalog_db, (mtime, mtime))
    return disc_dir


def _dump_catalog(db_path: Path) -> dict[str, object]:
    """Every row of every table a rebuild writes, sorted, plus the label
    mark (``user_version``).  ``schema_version`` is left out: its
    ``applied_at`` is the time the output was created.  So are SQLite's
    planner statistics (#1225): they say nothing of the archive."""
    conn = get_connection(db_path)
    try:
        tables = [
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT IN ('schema_version', 'sqlite_sequence', "
                "'sqlite_stat1', 'sqlite_stat4') "
                "ORDER BY name"
            )
        ]
        dump: dict[str, object] = {
            table: sorted(
                (tuple(row) for row in conn.execute(f"SELECT * FROM {table}")),
                key=repr,
            )
            for table in tables
        }
        dump["user_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    return dump


def _disc_catalog(base: Path, name: str) -> Path:
    """The ``catalog.db`` path of a new, empty disc folder *base/name*."""
    disc = base / name
    disc.mkdir()
    return disc / "catalog.db"


def merged(
    tmp_path: Path, *discs: Path, into: Path | None = None,
) -> tuple[rebuild.RebuildResult, Path]:
    """Rebuild a catalog from *discs* in every order they can be given.

    Each order rebuilds into a fresh copy of the catalog *into* (one
    that holds no records but locations: a rebuild refuses any other,
    #1181), or into a new catalog.  Every order must give the same tables and the same
    result (counts, warnings, errors, as-of date, label mark): a catalog
    rebuild does not depend on the order of its discs (FMA-06, #686).
    Returns the result and the catalog of the first order (the order
    given).
    """
    import dataclasses
    import itertools
    import shutil

    runs = []
    for n, order in enumerate(itertools.permutations(discs)):
        output = tmp_path / f"rebuilt-{n}" / "catalog.db"
        output.parent.mkdir()
        if into is not None:
            shutil.copy2(into, output)
        runs.append((rebuild.rebuild_catalog(list(order), output), output))
    first, first_output = runs[0]
    for result, output in runs[1:]:
        assert _dump_catalog(output) == _dump_catalog(first_output)
        assert dataclasses.asdict(result) == dataclasses.asdict(first)
    return first, first_output


def _scalar(db_path: Path, sql: str, params: tuple = ()) -> object:
    conn = get_connection(db_path)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


class TestRebuildMerge:
    """Test merging disc catalogs into a master database."""

    def test_merge_simple_volumes(self, tmp_path):
        """Merge a simple set of volumes from a source disc."""
        # Create source DB with one volume
        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)
        source_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Test Repo", "/mnt/mirror"),
        )
        source_conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status) "
            "VALUES (?, ?, ?, ?, ?)",
            ("VOL001", "uuid-001", "BD25", 25000000000, "VERIFIED"),
        )
        source_conn.commit()
        source_conn.close()

        # Merge
        result, output = merged(tmp_path, source_db.parent)

        assert result.repositories_merged == 1
        assert result.volumes_merged == 1

        # Verify data was copied
        target_conn = get_connection(output)
        vol = target_conn.execute(
            "SELECT label, status FROM volumes WHERE uuid = ?", ("uuid-001",)
        ).fetchone()
        assert vol[0] == "VOL001"
        assert vol[1] == "VERIFIED"

        target_conn.close()

    def test_a_pack_two_discs_list_on_a_volume_is_there_once(self, tmp_path):
        """#1335: both disc catalogs say that the volume holds the pack;
        the rebuilt catalog has one row for it, and refuses a second."""
        volumes = [("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)]
        packs = (("ab" * 32, 100, 0, "uuid-001"),)
        _result, output = merged(
            tmp_path,
            _build_disc(tmp_path, "old", STALE_MTIME, volumes, packs),
            _build_disc(tmp_path, "new", FRESH_MTIME, volumes, packs))
        conn = get_connection(output)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM volume_packs").fetchone()[0] == 1
            assert_a_pack_is_on_a_volume_once(conn)
        finally:
            conn.close()

    def test_merge_packs_deduplicates_by_sha256(self, tmp_path):
        """Packs are merged with natural-key deduplication: a pack two
        discs list is one pack."""
        target_db = _disc_catalog(tmp_path, "disc0")
        target_conn = get_connection(target_db)
        schema.create_all(target_conn)

        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)

        # Create a repo first
        target_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Test", "/mnt/mirror"),
        )
        target_conn.commit()

        source_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Test", "/mnt/mirror"),
        )
        source_conn.commit()

        # Create packs in both DBs
        pack_sha = "a" * 64  # 64-char SHA-256
        target_conn.execute(
            "INSERT INTO packs (sha256, size_bytes, repo_id) VALUES (?, ?, ?)",
            (pack_sha, 1000, "repo1"),
        )
        target_conn.commit()
        target_conn.close()

        source_conn.execute(
            "INSERT INTO packs (sha256, size_bytes, repo_id) VALUES (?, ?, ?)",
            (pack_sha, 1000, "repo1"),  # Same pack
        )
        source_conn.commit()
        source_conn.close()

        # Both discs list the pack.
        result, output = merged(tmp_path, target_db.parent, source_db.parent)

        # The pack is merged once, from the disc merged first.
        assert result.packs_merged == 1
        count = _scalar(
            output, "SELECT COUNT(*) FROM packs WHERE sha256 = ?", (pack_sha,)
        )
        assert count == 1

    def test_rebuild_catalog_skip_missing_disc(self, tmp_path):
        """Skip discs that don't have a catalog.db file."""
        output_db = tmp_path / "master.db"

        # Create a disc directory without catalog.db
        disc_dir = tmp_path / "disc1"
        disc_dir.mkdir()

        result = rebuild.rebuild_catalog([disc_dir], output_db)

        assert result.discs_skipped == 1
        assert result.discs_processed == 0
        assert len(result.errors) == 1
        assert "No catalog.db" in result.errors[0]

    def test_rebuild_catalog_processes_multiple_discs(self, tmp_path):
        """Process multiple discs and merge their catalogs."""
        output_db = tmp_path / "master.db"

        # Create two disc directories with catalogs
        disc1_dir = tmp_path / "disc1"
        disc1_dir.mkdir()
        disc1_cat = disc1_dir / "catalog.db"
        disc1_conn = get_connection(disc1_cat)
        schema.create_all(disc1_conn)
        disc1_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Repo 1", "/mnt/mirror1"),
        )
        disc1_conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status) "
            "VALUES (?, ?, ?, ?, ?)",
            ("VOL001", "uuid-1", "BD25", 25000000000, "VERIFIED"),
        )
        disc1_conn.commit()
        disc1_conn.close()

        disc2_dir = tmp_path / "disc2"
        disc2_dir.mkdir()
        disc2_cat = disc2_dir / "catalog.db"
        disc2_conn = get_connection(disc2_cat)
        schema.create_all(disc2_conn)
        # A later disc of the archive lists every repository (#1182).
        disc2_conn.executemany(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            [("repo1", "Repo 1", "/mnt/mirror1"),
             ("repo2", "Repo 2", "/mnt/mirror2")],
        )
        disc2_conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status) "
            "VALUES (?, ?, ?, ?, ?)",
            ("VOL002", "uuid-2", "BD25", 25000000000, "BURNED"),
        )
        disc2_conn.commit()
        disc2_conn.close()

        # Rebuild from both discs
        result = rebuild.rebuild_catalog([disc1_dir, disc2_dir], output_db)

        assert result.discs_processed == 2
        assert result.discs_skipped == 0
        assert result.repositories_merged >= 2
        assert result.volumes_merged >= 2

        # Verify merged data
        output_conn = get_connection(output_db)
        repos = output_conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0]
        vols = output_conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0]
        assert repos >= 2
        assert vols >= 2
        output_conn.close()

    def test_rebuild_handles_corrupt_source(self, tmp_path):
        """Handle corrupted source database gracefully."""
        output_db = tmp_path / "master.db"

        disc_dir = tmp_path / "disc"
        disc_dir.mkdir()
        catalog_file = disc_dir / "catalog.db"

        # Create a file that looks like a DB but is truncated/corrupt
        catalog_file.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        result = rebuild.rebuild_catalog([disc_dir], output_db)

        assert result.discs_skipped == 1
        assert len(result.errors) == 1

    def test_merge_snapshots(self, tmp_path):
        """Test step 5: snapshots are merged correctly."""
        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)

        source_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Test", "/mnt/mirror"),
        )
        source_conn.commit()

        # Add snapshots to source
        source_conn.execute(
            "INSERT INTO snapshots "
            "(snapshot_id, repo_id, hostname, timestamp, paths, tags, description) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("snap-001", "repo1", "myhost", "2026-01-01T00:00:00",
             '[\"/\"]', "[]", "Snapshot 1"),
        )
        source_conn.commit()
        source_conn.close()

        # Merge
        result, output = merged(tmp_path, source_db.parent)
        target_conn = get_connection(output)

        # Verify snapshot was merged
        assert result.snapshots_merged == 1
        snap = target_conn.execute(
            "SELECT snapshot_id, hostname FROM snapshots WHERE snapshot_id = ?",
            ("snap-001",),
        ).fetchone()
        assert snap is not None
        assert snap[0] == "snap-001"
        assert snap[1] == "myhost"

        target_conn.close()

    def test_merge_volume_packs_with_id_translation(self, tmp_path):
        """Test step 6: volume_packs with ID translation across DBs: the
        disc's volume and pack ids are not the rebuilt catalog's."""
        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)

        source_conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) VALUES (?, ?, ?)",
            ("repo1", "Test", "/mnt/mirror"),
        )
        source_conn.commit()

        # Add volume with pack in source, with ids a new catalog would
        # not give them.
        source_conn.execute(
            "INSERT INTO volumes (volume_id, label, uuid, media_type, "
            "capacity_bytes, status) VALUES (?, ?, ?, ?, ?, ?)",
            (77, "VOL001", "uuid-001", "BD25", 25000000000, "VERIFIED"),
        )
        source_conn.execute(
            "INSERT INTO packs (pack_id, sha256, size_bytes, repo_id) "
            "VALUES (?, ?, ?, ?)",
            (55, "a" * 64, 5000, "repo1"),
        )
        # Get auto-incremented IDs
        src_vol_id = source_conn.execute(
            "SELECT volume_id FROM volumes WHERE uuid = ?", ("uuid-001",)
        ).fetchone()[0]
        src_pack_id = source_conn.execute(
            "SELECT pack_id FROM packs WHERE sha256 = ?", ("a" * 64,)
        ).fetchone()[0]

        # Link pack to volume
        source_conn.execute(
            "INSERT INTO volume_packs (volume_id, pack_id) VALUES (?, ?)",
            (src_vol_id, src_pack_id),
        )
        source_conn.commit()
        source_conn.close()

        # Merge
        result, output = merged(tmp_path, source_db.parent)
        target_conn = get_connection(output)

        # Verify volume_packs was created with correct ID translation
        assert result.volumes_merged == 1 and result.packs_merged == 1
        assert target_conn.execute(
            "SELECT COUNT(*) FROM volume_packs").fetchone()[0] == 1
        vp = target_conn.execute(
            """SELECT vp.volume_id, vp.pack_id, v.uuid, p.sha256
               FROM volume_packs vp
               JOIN volumes v ON v.volume_id = vp.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id""",
        ).fetchone()
        assert vp is not None
        assert vp[2] == "uuid-001"  # Volume UUID
        assert vp[3] == "a" * 64  # Pack SHA-256

        target_conn.close()

    def test_merge_volume_copies_preserves_all_fields(self, tmp_path):
        """Test step 7: volume_copies with all fields preserved."""
        target_db = tmp_path / "target.db"
        target_conn = get_connection(target_db)
        schema.create_all(target_conn)

        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)

        # Setup
        target_conn.execute(
            "INSERT INTO locations (name, description) VALUES (?, ?)",
            ("LOC1", "Location 1"),
        )
        target_conn.commit()

        source_conn.execute(
            "INSERT INTO locations (name, description) VALUES (?, ?)",
            ("LOC1", "Location 1"),
        )
        source_conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status) "
            "VALUES (?, ?, ?, ?, ?)",
            ("VOL001", "uuid-001", "BD25", 25000000000, "VERIFIED"),
        )
        src_vol_id = source_conn.execute(
            "SELECT volume_id FROM volumes WHERE uuid = ?", ("uuid-001",)
        ).fetchone()[0]

        # Add volume_copy with all fields
        source_conn.execute(
            "INSERT INTO volume_copies "
            "(volume_id, location, status, burn_date, notes, iso_sha256, "
            "last_verified_at, media_serial) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (src_vol_id, "LOC1", "ACTIVE", "2026-01-15", "Test copy",
             "b" * 64, "2026-02-01T12:00:00", "SERIAL123"),
        )
        source_conn.commit()
        source_conn.close()

        # Merge
        target_conn.close()
        result, output = merged(tmp_path, source_db.parent, into=target_db)
        target_conn = get_connection(output)

        # Verify volume_copies with all fields
        assert result.ok and result.locations_merged == 0
        assert target_conn.execute(
            "SELECT COUNT(*) FROM volume_copies").fetchone()[0] == 1
        vc = target_conn.execute(
            "SELECT location, status, burn_date, notes, iso_sha256, last_verified_at, media_serial "
            "FROM volume_copies WHERE location = ?",
            ("LOC1",),
        ).fetchone()
        assert vc is not None
        assert vc[0] == "LOC1"
        assert vc[1] == "ACTIVE"
        assert vc[2] == "2026-01-15"
        assert vc[3] == "Test copy"
        assert vc[4] == "b" * 64
        assert vc[5] == "2026-02-01T12:00:00"
        assert vc[6] == "SERIAL123"

        target_conn.close()

    def test_rebuild_merges_events_and_sessions(self, tmp_path):
        """FMA-10: a source catalog carrying volume_events + session rows
        ends up in the rebuilt master with the volume_id translated via
        uuid (autoincrement ids differ between databases)."""
        target_db = tmp_path / "target.db"
        target_conn = get_connection(target_db)
        schema.create_all(target_conn)

        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)

        # Bump the source volume's surrogate id so a naive (untranslated)
        # merge would attach the audit rows to the wrong/absent volume.
        source_conn.execute(
            "INSERT INTO volumes (volume_id, label, uuid, media_type, "
            "capacity_bytes, status) VALUES (?, ?, ?, ?, ?, ?)",
            (77, "VOL001", "uuid-evt", "BD25", 25000000000, "VERIFIED"),
        )
        source_conn.execute(
            "INSERT INTO burn_sessions (session_id, media_type, status, "
            "staging_dir) VALUES (?, ?, ?, ?)",
            ("sess-abc", "BD25", "COMPLETE", "/staging/sess-abc"),
        )
        source_conn.execute(
            "INSERT INTO session_volumes (session_id, volume_id, iso_path, "
            "iso_sha256, iso_size_bytes) VALUES (?, ?, ?, ?, ?)",
            ("sess-abc", 77, "/staging/sess-abc/VOL001.iso", "c" * 64, 4096),
        )
        source_conn.execute(
            "INSERT INTO volume_events (volume_id, event_type, event_date, "
            "detail) VALUES (?, ?, ?, ?)",
            (77, "VERIFY_PASS", "2026-03-01 00:00:00", "post-burn read-back"),
        )
        source_conn.commit()
        source_conn.close()

        target_conn.close()
        result, output = merged(tmp_path, source_db.parent, into=target_db)
        target_conn = get_connection(output)
        assert result.events_merged == 1
        assert result.sessions_merged == 1
        assert result.session_volumes_merged == 1

        tgt_vol_id = target_conn.execute(
            "SELECT volume_id FROM volumes WHERE uuid = ?", ("uuid-evt",)
        ).fetchone()[0]

        evt = tuple(target_conn.execute(
            "SELECT volume_id, event_type, detail FROM volume_events"
        ).fetchone())
        assert evt == (tgt_vol_id, "VERIFY_PASS", "post-burn read-back")

        sess = tuple(target_conn.execute(
            "SELECT session_id, status, staging_dir FROM burn_sessions"
        ).fetchone())
        assert sess == ("sess-abc", "COMPLETE", "/staging/sess-abc")

        sv = tuple(target_conn.execute(
            "SELECT session_id, volume_id, iso_sha256, iso_size_bytes "
            "FROM session_volumes"
        ).fetchone())
        assert sv == ("sess-abc", tgt_vol_id, "c" * 64, 4096)

        target_conn.close()

    def test_rebuild_events_dedupe_across_two_discs(self, tmp_path):
        """The same event present on two discs must land once (the natural
        triple is volume-uuid + type + date + detail)."""

        def _make_source(path: Path) -> Path:
            conn = get_connection(path)
            schema.create_all(conn)
            conn.execute(
                "INSERT INTO volumes (label, uuid, media_type, "
                "capacity_bytes, status) VALUES (?, ?, ?, ?, ?)",
                ("VOL001", "uuid-dup", "BD25", 25000000000, "VERIFIED"),
            )
            vid = conn.execute(
                "SELECT volume_id FROM volumes WHERE uuid = ?", ("uuid-dup",)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO volume_events (volume_id, event_type, "
                "event_date, detail) VALUES (?, ?, ?, ?)",
                (vid, "VERIFY_PASS", "2026-03-01 00:00:00", "rb"),
            )
            conn.commit()
            conn.close()
            return path

        src1 = _make_source(_disc_catalog(tmp_path, "s1"))
        src2 = _make_source(_disc_catalog(tmp_path, "s2"))

        result, output = merged(tmp_path, src1.parent, src2.parent)
        # Merged from the first disc; the second's is already there.
        assert result.discs_processed == 2
        assert result.events_merged == 1

        count = _scalar(output, "SELECT COUNT(*) FROM volume_events")
        assert count == 1

    def test_rebuild_tolerates_catalog_without_event_tables(self, tmp_path):
        """A v3-era-shaped source (no volume_events/burn_sessions/
        session_volumes) merges cleanly; other tables stay intact and the
        provenance counts are zero rather than raising."""
        target_db = tmp_path / "target.db"
        target_conn = get_connection(target_db)
        schema.create_all(target_conn)

        # A v3-era catalog: the live schema minus the three provenance
        # tables that arrived later (volume_events / burn_sessions /
        # session_volumes).  Dropping them off a real schema keeps every
        # other table shaped exactly as the rebuild SELECTs expect.
        source_db = _disc_catalog(tmp_path, "disc")
        source_conn = get_connection(source_db)
        schema.create_all(source_conn)
        for tbl in ("session_volumes", "burn_sessions", "volume_events"):
            source_conn.execute(f"DROP TABLE {tbl}")
        source_conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, "
            "status) VALUES (?, ?, ?, ?, ?)",
            ("VOL001", "uuid-old", "BD25", 25000000000, "VERIFIED"),
        )
        source_conn.commit()
        source_conn.close()

        target_conn.close()
        result, output = merged(tmp_path, source_db.parent, into=target_db)
        target_conn = get_connection(output)
        assert result.volumes_merged == 1
        assert result.events_merged == 0
        assert result.sessions_merged == 0
        assert result.session_volumes_merged == 0

        vol = target_conn.execute(
            "SELECT label FROM volumes WHERE uuid = ?", ("uuid-old",)
        ).fetchone()
        assert vol[0] == "VOL001"
        target_conn.close()


class TestRebuildPreservesRepoStatus:
    """#437 follow-up: `catalog rebuild` must not resurrect a retired repo.

    Disc catalogs are complete v10 snapshots and carry
    `repositories.status`. If the merge dropped the column, every retired
    repo would come back as 'active' (the table default) and the next
    `lcsas meta build` would hard-fail on a repo the operator had already
    retired — right after the catalog loss that made the rebuild necessary.
    """

    @staticmethod
    def _source_with_repo(path, *, status=None, with_status_col=True):
        conn = get_connection(path)
        schema.create_all(conn)
        if not with_status_col:
            # Rewind `repositories` to its v9 shape (no status column).
            conn.executescript(
                """
                ALTER TABLE repositories RENAME TO repositories_v9_tmp;
                CREATE TABLE repositories (
                    repo_id          TEXT PRIMARY KEY,
                    name             TEXT NOT NULL,
                    mirror_path      TEXT NOT NULL,
                    encryption_key_id TEXT NOT NULL DEFAULT '',
                    created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                DROP TABLE repositories_v9_tmp;
                """
            )
        cols = "repo_id, name, mirror_path"
        vals = ["ghost", "Ghost", "/mnt/gone"]
        if with_status_col and status is not None:
            cols += ", status"
            vals.append(status)
        conn.execute(
            f"INSERT INTO repositories ({cols}) "
            f"VALUES ({', '.join('?' * len(vals))})",
            tuple(vals),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _ghost_status(db: Path) -> object:
        return _scalar(
            db, "SELECT status FROM repositories WHERE repo_id = ?", ("ghost",)
        )

    def test_retired_survives_a_rebuild(self, tmp_path):
        source_db = _disc_catalog(tmp_path, "disc")
        self._source_with_repo(source_db, status="retired")

        result, output = merged(tmp_path, source_db.parent)
        assert result.repositories_merged == 1
        assert self._ghost_status(output) == "retired"

    def test_active_stays_active(self, tmp_path):
        source_db = _disc_catalog(tmp_path, "disc")
        self._source_with_repo(source_db, status="active")

        _result, output = merged(tmp_path, source_db.parent)
        assert self._ghost_status(output) == "active"

    def test_pre_v10_disc_catalog_merges_as_active(self, tmp_path):
        """A v≤9 disc has no `status` column at all — probe, don't raise."""
        source_db = _disc_catalog(tmp_path, "disc")
        self._source_with_repo(source_db, with_status_col=False)

        result, output = merged(tmp_path, source_db.parent)
        assert result.repositories_merged == 1
        assert self._ghost_status(output) == "active"

    def test_freshest_disc_owns_the_status(self, tmp_path):
        """rebuild_catalog merges discs freshest-first with INSERT OR IGNORE,
        so the freshest catalog that mentions a repo owns its status — the
        same rule volumes follow."""
        stale = _disc_catalog(tmp_path, "stale")
        fresh = _disc_catalog(tmp_path, "fresh")
        self._source_with_repo(stale, status="active")
        self._source_with_repo(fresh, status="retired")
        # No row has a timestamp that counts: the file times decide.
        os.utime(stale, (STALE_MTIME, STALE_MTIME))
        os.utime(fresh, (FRESH_MTIME, FRESH_MTIME))

        _result, output = merged(tmp_path, stale.parent, fresh.parent)
        assert self._ghost_status(output) == "retired"


class TestRecencyAwareRebuild:
    """FMA-06: rebuild merges newest-first; stale discs cannot resurrect
    deprecated/destroyed volumes, and feed order never changes the output."""

    def test_destroyed_volume_not_resurrected_either_order(self, tmp_path):
        """A stale catalog says VERIFIED, a fresh one says DESTROYED:
        DESTROYED must survive in both feed orders, with exactly one
        resurrection warning, and the rebuilt catalog must route the
        volume's packs through the planner's deprecated channel."""
        sha = "a" * 64
        stale = _build_disc(
            tmp_path,
            "stale",
            STALE_MTIME,
            volumes=[("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)],
            packs=((sha, 1000, 0, "uuid-001"),),
        )
        fresh = _build_disc(
            tmp_path,
            "fresh",
            FRESH_MTIME,
            volumes=[("VOL001", "uuid-001", "DESTROYED", VOLUME_CREATED_AT)],
            packs=((sha, 1000, 0, "uuid-001"),),
        )

        # merged() rebuilds in both feed orders and asserts the same
        # tables and warnings.
        result, output_db = merged(tmp_path, stale, fresh)
        assert result.ok

        conn = get_connection(output_db)
        status = conn.execute(
            "SELECT status FROM volumes WHERE uuid = ?", ("uuid-001",)
        ).fetchone()[0]
        assert status == "DESTROYED"

        # Exactly one resurrection warning (emitted when the stale
        # disc was processed), naming the volume and the remedy.
        assert len(result.warnings) == 1
        warning = result.warnings[0]
        assert "VOL001" in warning
        assert "VERIFIED" in warning
        assert "DESTROYED" in warning
        assert "lcsas verify VOL001 --disc" in warning

        # Restore planning on the rebuilt catalog must NOT offer the
        # destroyed volume as a pick — its packs go through the
        # deprecated_disc_labels warning channel instead.
        pick = RestorePlanner(conn).generate_pick_list([sha])
        assert pick.volumes == {}
        assert sha in pick.missing_packs
        assert pick.deprecated_disc_labels == {"VOL001": [sha]}
        conn.close()

    def test_pack_fields_prefer_freshest_catalog(self, tmp_path):
        """Sources disagree on is_pruned/size_bytes: both feed orders must
        yield the freshest catalog's view, plus one summary warning."""
        sha = "b" * 64
        stale = _build_disc(
            tmp_path,
            "stale",
            STALE_MTIME,
            volumes=[("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)],
            packs=((sha, 1111, 0, "uuid-001"),),
        )
        fresh = _build_disc(
            tmp_path,
            "fresh",
            FRESH_MTIME,
            volumes=[("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)],
            packs=((sha, 2222, 1, "uuid-001"),),
        )

        result, output_db = merged(tmp_path, stale, fresh)
        assert result.ok

        conn = get_connection(output_db)
        row = conn.execute(
            "SELECT size_bytes, is_pruned FROM packs WHERE sha256 = ?",
            (sha,),
        ).fetchone()
        conn.close()
        assert (row[0], row[1]) == (2222, 1)

        # One summary warning about the is_pruned disagreement —
        # statuses agree, so it is the only warning.
        assert len(result.warnings) == 1
        assert "is_pruned" in result.warnings[0]

    def test_staler_lower_rank_keeps_the_fresh_status_quietly(self, tmp_path):
        """A stale catalog with a LESS-alive status is ignored without a
        warning — only the resurrection direction is alarming."""
        stale = _build_disc(
            tmp_path, "stale", STALE_MTIME,
            [("VOL001", "uuid-001", "BURNED", VOLUME_CREATED_AT)],
        )
        fresh = _build_disc(
            tmp_path, "fresh", FRESH_MTIME,
            [("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)],
        )
        result, output_db = merged(tmp_path, stale, fresh)
        assert result.ok
        assert _scalar(
            output_db, "SELECT status FROM volumes WHERE uuid = ?",
            ("uuid-001",),
        ) == "VERIFIED"
        assert result.warnings == []

    def test_freshness_falls_back_to_max_created_at(self, tmp_path):
        """Equal mtimes (older than every row): the row-derived
        MAX(volumes.created_at) must decide which catalog is fresher."""
        equal_mtime = 1000.0
        stale = _build_disc(
            tmp_path,
            "stale",
            equal_mtime,
            volumes=[("VOL001", "uuid-001", "VERIFIED", "2026-01-01 00:00:00")],
        )
        # The fresh catalog knows a volume created months later — its
        # MAX(created_at) outranks the stale catalog's despite the mtimes.
        fresh = _build_disc(
            tmp_path,
            "fresh",
            equal_mtime,
            volumes=[
                ("VOL001", "uuid-001", "DESTROYED", "2026-01-01 00:00:00"),
                ("VOL002", "uuid-002", "VERIFIED", "2026-04-01 00:00:00"),
            ],
        )

        result, output_db = merged(tmp_path, stale, fresh)
        assert result.ok
        status = _scalar(
            output_db, "SELECT status FROM volumes WHERE uuid = ?",
            ("uuid-001",),
        )
        assert status == "DESTROYED"
        assert len(result.warnings) == 1

    def test_newer_rows_beat_a_newer_file_mtime(self, tmp_path):
        """#686: the older catalog was copied without keeping its mtime, so
        its file looks newer.  The catalog whose rows are newer still wins:
        rows rank first, mtime only breaks a tie."""
        older_rows = _build_disc(
            tmp_path,
            "older",
            FRESH_MTIME,
            volumes=[("VOL001", "uuid-001", "VERIFIED", "2026-01-01 00:00:00")],
        )
        newer_rows = _build_disc(
            tmp_path,
            "newer",
            STALE_MTIME,
            volumes=[
                ("VOL001", "uuid-001", "DESTROYED", "2026-01-01 00:00:00"),
                ("VOL002", "uuid-002", "VERIFIED", "2026-04-01 00:00:00"),
            ],
        )
        result, output_db = merged(tmp_path, older_rows, newer_rows)
        assert result.ok
        assert result.newest_disc == str(newer_rows)
        status = _scalar(
            output_db, "SELECT status FROM volumes WHERE uuid = ?",
            ("uuid-001",),
        )
        assert status == "DESTROYED"
        # The older catalog's VERIFIED is reported, not applied.
        assert len(result.warnings) == 1
        assert "VOL001" in result.warnings[0]

    def test_event_dates_count_as_row_freshness(self, tmp_path):
        """A later event (a verify, a location move) makes a catalog newer
        even when no volume was created after the other catalog's."""
        a = _build_disc(
            tmp_path, "a", FRESH_MTIME,
            volumes=[("VOL001", "uuid-001", "BURNED", VOLUME_CREATED_AT)],
        )
        b = _build_disc(
            tmp_path, "b", STALE_MTIME,
            volumes=[("VOL001", "uuid-001", "VERIFIED", VOLUME_CREATED_AT)],
        )
        conn = get_connection(b / "catalog.db")
        conn.execute(
            "INSERT INTO volume_events (volume_id, event_type, event_date, "
            "detail) VALUES (1, 'VERIFY_PASS', '2026-02-01 00:00:00', 'x')"
        )
        conn.commit()
        conn.close()
        os.utime(b / "catalog.db", (STALE_MTIME, STALE_MTIME))
        # Without the event, a's newer file would make it the fresher
        # catalog, its BURNED would win and b's VERIFIED would warn.
        result, output_db = merged(tmp_path, a, b)
        assert result.ok
        assert result.newest_disc == str(b)
        assert _scalar(
            output_db, "SELECT status FROM volumes WHERE uuid = ?",
            ("uuid-001",),
        ) == "VERIFIED"
        assert result.warnings == []


class TestRebuildKeepsPasswordSplits:
    """#573: a rebuilt catalog keeps the recorded password splits."""

    @staticmethod
    def _disc_with_split(base: Path, name: str, mtime: float,
                         split: tuple[int, int, int, str] | None) -> Path:
        disc = _build_disc(
            base, name, mtime,
            [(f"LCSAS_{name}", f"uuid-{name}", "BURNED", VOLUME_CREATED_AT)],
        )
        if split is not None:
            k, n, ident, split_at = split
            conn = get_connection(disc / "catalog.db")
            conn.execute(
                "INSERT INTO key_escrow (repo_id, threshold, shares, "
                "slip39_id, split_at) VALUES (?, ?, ?, ?, ?)",
                ("repo1", k, n, ident, split_at),
            )
            conn.commit()
            conn.close()
            os.utime(disc / "catalog.db", (mtime, mtime))
        return disc

    def test_split_survives_and_passes_the_stage_preflight(
        self, tmp_path: Path,
    ) -> None:
        from lcsas.config.settings import LCSASConfig
        from lcsas.db.password_state import password_states

        disc = self._disc_with_split(
            tmp_path, "d1", 1_000, (3, 5, 4242, "2026-10-01T10:00:00+00:00"),
        )
        out = tmp_path / "rebuilt.db"
        result = rebuild.rebuild_catalog([disc], out)
        assert result.ok and result.splits_merged == 1
        conn = get_connection(out)
        record = password_states(conn).record_for("repo1")
        assert record is not None
        assert (record.k, record.n, record.split_id) == (3, 5, 4242)
        config = LCSASConfig(
            mirror_base_path=tmp_path, staging_path=tmp_path,
            db_path=out, key_split=True, key_threshold=3, key_shares=5,
        )
        assert password_states(conn, config).first_drift(
            within=["repo1"]) is None
        conn.close()

    def test_newest_split_wins_whatever_the_disc_order(
        self, tmp_path: Path,
    ) -> None:
        """A re-split replaces the record: the later split_at is kept even
        when it sits on the staler catalog."""
        from lcsas.db.password_state import password_states

        old_split = self._disc_with_split(
            tmp_path, "fresh", 2_000, (2, 5, 1, "2026-09-01T10:00:00+00:00"),
        )
        new_split = self._disc_with_split(
            tmp_path, "stale", 1_000, (3, 4, 2, "2026-10-01T10:00:00+00:00"),
        )
        result, out = merged(tmp_path, old_split, new_split)
        assert result.ok
        conn = get_connection(out)
        record = password_states(conn).record_for("repo1")
        conn.close()
        assert record is not None
        assert (record.k, record.n, record.split_id) == (3, 4, 2)

    def test_cleared_split_stays_cleared(self, tmp_path: Path) -> None:
        """#686: disc 1 records a split; the split was cleared before disc 2
        was staged.  Disc 2 knows the repository and has no split row, so
        the rebuild ends with no split record, whatever the disc order and
        even though disc 1's file carries the newer mtime."""
        from lcsas.db.password_state import password_states

        disc1 = self._disc_with_split(
            tmp_path, "d1", FRESH_MTIME,
            (2, 3, 7, "2026-02-01T10:00:00+00:00"),
        )
        disc2 = _build_disc(
            tmp_path, "d2", STALE_MTIME,
            [("LCSAS_d2", "uuid-d2", "STAGING", "2026-03-01 00:00:00")],
        )
        result, out = merged(tmp_path, disc1, disc2)
        assert result.ok
        assert result.splits_merged == 0
        conn = get_connection(out)
        assert password_states(conn).record_for("repo1") is None
        conn.close()

    def test_split_kept_when_the_newer_disc_still_records_it(
        self, tmp_path: Path,
    ) -> None:
        """Positive control for the test above: the newer disc carries the
        split, so it survives."""
        from lcsas.db.password_state import password_states

        old = _build_disc(
            tmp_path, "old", FRESH_MTIME,
            [("LCSAS_old", "uuid-old", "VERIFIED", VOLUME_CREATED_AT)],
        )
        new = self._disc_with_split(
            tmp_path, "new", STALE_MTIME,
            (2, 3, 7, "2026-02-01T10:00:00+00:00"),
        )
        out = tmp_path / "rebuilt.db"
        result = rebuild.rebuild_catalog([old, new], out)
        assert result.ok and result.splits_merged == 1
        conn = get_connection(out)
        record = password_states(conn).record_for("repo1")
        conn.close()
        assert record is not None and record.split_id == 7

    def test_disc_without_the_table_is_fine(self, tmp_path: Path) -> None:
        disc = self._disc_with_split(tmp_path, "d1", 1_000, None)
        conn = get_connection(disc / "catalog.db")
        conn.execute("DROP TABLE key_escrow")
        conn.commit()
        conn.close()
        result = rebuild.rebuild_catalog([disc], tmp_path / "rebuilt.db")
        assert result.ok and result.splits_merged == 0

    #: #1159: splits recorded from a card's day (``D/R``) and from a card
    #: with no date (``../R``).  ``julianday()`` reads neither.  R lies
    #: after every row of the disc but its volume, so a freshness that
    #: read R would move.
    CARD_DAY = "2026-02-27/2026-03-01T10:00:00.000+00:00"
    UNDATED = "../2026-03-01T11:00:00.000+00:00"

    @classmethod
    def _disc_with_card_splits(
        cls, base: Path, name: str, mtime: float, volume_created_at: str,
    ) -> Path:
        disc = _build_disc(
            base, name, mtime,
            [(f"LCSAS_{name}", f"uuid-{name}", "BURNED", volume_created_at)],
        )
        conn = get_connection(disc / "catalog.db")
        conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path, "
            "created_at) VALUES ('repo2', 'Papers', '/mnt/papers', ?)",
            (VOLUME_CREATED_AT,),
        )
        conn.executemany(
            "INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
            "split_at) VALUES (?, ?, ?, ?, ?)",
            [("repo1", 2, 3, 7, cls.CARD_DAY), ("repo2", 3, 5, 9, cls.UNDATED)],
        )
        conn.commit()
        conn.close()
        os.utime(disc / "catalog.db", (mtime, mtime))
        return disc

    def test_card_splits_leave_the_freshness_unchanged(
        self, tmp_path: Path,
    ) -> None:
        """A catalog's freshness is that of its other rows: the ``D/R``
        and ``../R`` rows are skipped, not read as an error."""
        disc = self._disc_with_card_splits(
            tmp_path, "d1", 1_000, VOLUME_CREATED_AT)
        conn = get_connection(disc / "catalog.db")
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM key_escrow WHERE julianday(split_at) "
                "IS NULL").fetchone()[0] == 2
            with_rows = rebuild._row_freshness(conn)
            conn.execute("DELETE FROM key_escrow")
            assert rebuild._row_freshness(conn) == with_rows
        finally:
            conn.close()
        # Before either R (2026-03-01): neither was read.
        assert with_rows < 1_772_323_200.0

    def test_card_splits_survive_the_merge_verbatim(
        self, tmp_path: Path,
    ) -> None:
        """The disc with the newer volume decides (its rows, not its
        file's mtime): its ``D/R`` and ``../R`` records are copied as
        stored, over the older disc's instant, whatever the disc
        order."""
        from lcsas.db.password_state import password_states

        old = self._disc_with_split(
            tmp_path, "old", FRESH_MTIME,
            (2, 3, 1, "2026-01-15T10:00:00.000+00:00"),
        )
        new = self._disc_with_card_splits(
            tmp_path, "new", STALE_MTIME, "2026-04-01 00:00:00")
        result, out = merged(tmp_path, old, new)
        assert result.ok and result.newest_disc == str(new)
        conn = get_connection(out)
        try:
            assert [tuple(r) for r in conn.execute(
                "SELECT repo_id, threshold, shares, slip39_id, split_at "
                "FROM key_escrow ORDER BY repo_id")] == [
                ("repo1", 2, 3, 7, self.CARD_DAY),
                ("repo2", 3, 5, 9, self.UNDATED)]
            states = password_states(conn)
            card_day, undated = (states.record_for("repo1"),
                                 states.record_for("repo2"))
        finally:
            conn.close()
        assert card_day is not None and card_day.made is not None
        assert card_day.made.precision == "day"
        assert undated is not None and undated.made is not None
        assert undated.made.precision == "unknown"


class TestSplitRecordColumns:
    """A rebuild copies every column of a split record (``key_escrow``)
    that the disc catalog and the output catalog both have, so a column a
    later schema adds travels through a rebuild with no edit to it."""

    @staticmethod
    def _rows(db: Path) -> list[tuple]:
        conn = get_connection(db)
        try:
            return [tuple(r) for r in conn.execute(
                "SELECT * FROM key_escrow ORDER BY repo_id")]
        finally:
            conn.close()

    def test_every_column_survives_a_rebuild(self, tmp_path: Path) -> None:
        disc = TestRebuildKeepsPasswordSplits._disc_with_split(
            tmp_path, "d1", FRESH_MTIME,
            (3, 5, 4242, "2026-10-01T10:00:00+00:00"),
        )
        result, output = merged(tmp_path, disc)
        assert result.ok and result.splits_merged == 1
        assert self._rows(output) == self._rows(disc / "catalog.db")

    def test_a_column_both_catalogs_have_travels(self, tmp_path: Path) -> None:
        """The output and one disc have an extra column: its value is
        copied.  A disc without the column gives it the default."""
        extra = ("ALTER TABLE key_escrow ADD COLUMN probe TEXT NOT NULL "
                 "DEFAULT 'unset'")
        master = tmp_path / "master.db"
        conn = get_connection(master)
        schema.create_all(conn)
        conn.execute(extra)
        conn.commit()
        conn.close()

        with_column = _build_disc(
            tmp_path, "with", FRESH_MTIME,
            [(_label(1), "uuid-1", "BURNED", VOLUME_CREATED_AT)],
        )
        _keep_mtime_write(with_column / "catalog.db", [
            (extra, ()),
            ("INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
             "split_at, probe) VALUES ('repo1', 2, 3, 7, "
             "'2026-02-01T00:00:00+00:00', 'carried')", ()),
        ])
        # The staler disc knows repo1 too, so its repo2 split is the one
        # it decides.
        without_column = _build_disc(
            tmp_path, "without", STALE_MTIME,
            [(_label(2), "uuid-2", "BURNED", VOLUME_CREATED_AT)],
        )
        _keep_mtime_write(without_column / "catalog.db", [(
            "INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
            "split_at) VALUES ('repo2', 3, 5, 9, '2026-01-15T00:00:00+00:00')",
            (),
        )])

        result, output = merged(
            tmp_path, with_column, without_column, into=master,
        )
        assert result.ok and result.splits_merged == 2
        assert self._rows(output) == [
            ("repo1", 2, 3, 7, "2026-02-01T00:00:00+00:00", "carried"),
            ("repo2", 3, 5, 9, "2026-01-15T00:00:00+00:00", "unset"),
        ]


class TestRebuildCarriesEventDiscs:
    """#1183 (schema v12): ``volume_events.disc_id`` names the disc an
    event is about by its number in its own catalog.  Two disc catalogs
    may number different discs the same, and a rebuild keeps a disc's
    number only when no other disc has it, so the event's disc travels
    by the disc's uuid."""

    @staticmethod
    def _disc_with_checked_disc(base: Path, name: str, mtime: float,
                                n: int) -> Path:
        """A disc catalog holding volume *n*, its one disc at Home
        (number 1 in this catalog) and a VERIFY_PASS naming that disc."""
        disc = _build_disc(base, name, mtime, [
            (_label(n), f"uuid-{n}", "VERIFIED", VOLUME_CREATED_AT)])
        _keep_mtime_write(disc / "catalog.db", [
            ("INSERT INTO locations (name) VALUES ('Home')", ()),
            ("INSERT INTO volume_copies (id, volume_id, location, status, "
             "burn_date, uuid) SELECT 1, volume_id, 'Home', 'ACTIVE', ?, ? "
             "FROM volumes WHERE uuid = ?",
             (f"2026-0{n}-01T00:00:00+00:00", f"disc-{n}", f"uuid-{n}")),
            ("INSERT INTO volume_events (volume_id, event_type, event_date, "
             "location, detail, disc_id) SELECT volume_id, 'VERIFY_PASS', "
             "?, 'Home', ?, 1 FROM volumes WHERE uuid = ?",
             (f"2026-0{n}-01T00:00:00+00:00", f"Post-burn {n}",
              f"uuid-{n}")),
        ])
        return disc

    @staticmethod
    def _event_discs(db: Path) -> list[tuple[str, str | None]]:
        """(event detail, uuid of the disc it names) of every check."""
        conn = get_connection(db)
        try:
            return [(str(r[0]), r[1]) for r in conn.execute(
                "SELECT e.detail, c.uuid FROM volume_events e "
                "LEFT JOIN volume_copies c ON c.id = e.disc_id "
                "WHERE e.event_type = 'VERIFY_PASS' ORDER BY e.detail")]
        finally:
            conn.close()

    def test_an_event_names_its_own_disc_after_a_rebuild(
        self, tmp_path: Path,
    ) -> None:
        one = self._disc_with_checked_disc(tmp_path, "d1", STALE_MTIME, 1)
        two = self._disc_with_checked_disc(tmp_path, "d2", FRESH_MTIME, 2)
        result, output = merged(tmp_path, one, two)
        assert result.ok, result.errors
        # Both discs were number 1; one of them is renumbered.
        assert _scalar(output, "SELECT COUNT(DISTINCT id) FROM "
                               "volume_copies") == 2
        assert self._event_discs(output) == [
            ("Post-burn 1", "disc-1"), ("Post-burn 2", "disc-2")]

    def test_an_event_from_a_catalog_older_than_v12_names_no_disc(
        self, tmp_path: Path,
    ) -> None:
        disc = self._disc_with_checked_disc(tmp_path, "d1", FRESH_MTIME, 1)
        _keep_mtime_write(disc / "catalog.db", [
            ("ALTER TABLE volume_events DROP COLUMN disc_id", ()),
            ("UPDATE schema_version SET version = 11 WHERE version = 12", ()),
        ])
        result, output = merged(tmp_path, disc)
        assert result.ok, result.errors
        assert self._event_discs(output) == [("Post-burn 1", None)]


def test_repo_remove_drops_its_split_record(tmp_path: Path, capsys) -> None:
    """#573: `repo remove` no longer leaves the split record behind, under
    the repo_id or (splits recorded before #571) the name."""
    from lcsas.cli.main import main
    from lcsas.db.repos import list_repos
    from tests.unit.split_rows import read_split_row, write_split_row

    db = tmp_path / "test.db"
    assert main(["init", "--catalog", str(db)]) == 0
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository",
                 "photos", "/mnt/photos"]) == 0
    conn = get_connection(db)
    repo_id = next(r.repo_id for r in list_repos(conn) if r.name == "photos")
    write_split_row(conn, repo_id, 2, 3, 7)
    write_split_row(conn, "photos", 2, 3, 7)  # pre-#571 shape
    write_split_row(conn, "other", 2, 5, 8)
    conn.close()

    assert main(["--catalog", str(db), "repo", "remove", repo_id]) == 0
    conn = get_connection(db)
    assert read_split_row(conn, repo_id) is None
    assert read_split_row(conn, "photos") is None
    assert read_split_row(conn, "other") is not None
    conn.close()


class TestRebuildDamagedDisc:
    """#820: one disc that fails to merge leaves no trace and blocks nothing.

    Before the fix a failed merge left its transaction open, so DETACH
    failed ("database src is locked"), every later disc failed with
    "database src is already in use", and the failed disc's partial rows
    were committed with the next disc's work.
    """

    @staticmethod
    def _damage_table(disc_dir: Path, table: str) -> None:
        """Overwrite the root page of *table* in the disc's catalog file.

        The tables merged before it (repositories, packs, volumes,
        snapshots, ...) still read, so the merge fails part way through:
        the case that left partial rows behind.
        """
        catalog_db = disc_dir / "catalog.db"
        conn = get_connection(catalog_db)
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        rootpage = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)
        ).fetchone()[0]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        mtime = catalog_db.stat().st_mtime
        data = bytearray(catalog_db.read_bytes())
        offset = (rootpage - 1) * page_size
        data[offset:offset + page_size] = b"\xff" * page_size
        catalog_db.write_bytes(bytes(data))
        os.utime(catalog_db, (mtime, mtime))

    def _three_discs(self, tmp_path: Path) -> list[Path]:
        # Row freshness would put the damaged disc between good1 and
        # good2, but its catalog is refused when it is read (#963), so
        # it never reaches the merge (see the #820 rollback tests).
        good1 = _build_disc(
            tmp_path, "good1", FRESH_MTIME,
            [("LCSAS_BD25_2026_0003", "uuid-g1", "VERIFIED",
              "2026-03-01 00:00:00")],
            (("a" * 64, 100, 0, "uuid-g1"),),
        )
        damaged = _build_disc(
            tmp_path, "damaged", FRESH_MTIME,
            [("LCSAS_BD25_2026_0002", "uuid-bad", "VERIFIED",
              "2026-02-01 00:00:00")],
            (("b" * 64, 100, 0, "uuid-bad"),),
        )
        (damaged / "volume_info.json").write_text(
            '{"label": "LCSAS_BD25_2026_0002", "uuid": "uuid-bad"}',
            encoding="utf-8",
        )
        self._damage_table(damaged, "volume_copies")
        good2 = _build_disc(
            tmp_path, "good2", FRESH_MTIME,
            [("LCSAS_BD25_2026_0001", "uuid-g2", "VERIFIED",
              "2026-01-01 00:00:00")],
            (("c" * 64, 100, 0, "uuid-g2"),),
        )
        return [good1, damaged, good2]

    def test_good_damaged_good(self, tmp_path: Path) -> None:
        discs = self._three_discs(tmp_path)
        output_db = tmp_path / "master.db"
        # Since #963 the damaged file is refused when it is read, before
        # any merge (the #820 rollback itself: TestRebuildRollbackReached).
        damaged = discs[1]
        assert rebuild._read_source(damaged).refusal

        result = rebuild.rebuild_catalog(discs, output_db)

        assert result.discs_processed == 2
        assert result.discs_skipped == 1
        assert len(result.errors) == 1
        message = result.errors[0]
        assert "\n" not in message
        assert "LCSAS_BD25_2026_0002" in message
        assert "malformed" in message
        assert "locked" not in message and "in use" not in message

        conn = get_connection(output_db)
        labels = {r[0] for r in conn.execute("SELECT label FROM volumes")}
        packs = {r[0] for r in conn.execute("SELECT sha256 FROM packs")}
        conn.close()
        # Both good discs merged; nothing at all from the damaged one,
        # though its volumes and packs read before the damaged table.
        assert labels == {"LCSAS_BD25_2026_0003", "LCSAS_BD25_2026_0001"}
        assert packs == {"a" * 64, "c" * 64}

    def test_cli_exits_one_with_one_line(self, tmp_path: Path, capsys) -> None:
        from lcsas.cli.main import main

        discs = self._three_discs(tmp_path)
        output_db = tmp_path / "master.db"

        code = main([
            "catalog", "rebuild", "--output", str(output_db),
            *[str(d) for d in discs],
        ])

        assert code == 1
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert "Traceback" not in text
        assert "Unexpected error" not in text
        assert "Discs processed  : 2" in text
        lines = [ln for ln in text.splitlines()
                 if "LCSAS_BD25_2026_0002" in ln and "damaged" in ln]
        assert lines


def test_known_values_are_the_schema_checks() -> None:
    """#963: the values rebuild accepts from a disc are exactly those the
    schema's CHECK constraints (and the repository statuses) allow, so a
    value only a newer LCSAS knows refuses its disc instead of dropping
    its row."""
    import re

    from lcsas.db.repos import REPO_STATUSES

    ddl = {
        "volumes": schema.SQL_CREATE_VOLUMES,
        "volume_copies": schema.SQL_CREATE_VOLUME_COPIES,
        "burn_sessions": schema.SQL_CREATE_BURN_SESSIONS,
        "volume_events": schema.SQL_CREATE_VOLUME_EVENTS,
        "meta_discs": schema.SQL_CREATE_META_DISCS,
    }
    seen = set()
    for table, column, known in rebuild._KNOWN_VALUES:
        seen.add(table)
        if table == "repositories":
            assert known == set(REPO_STATUSES)
            continue
        m = re.search(rf"CHECK\s*\(\s*{column}\s+IN\s*\((.*?)\)\s*\)",
                      ddl[table], re.S)
        assert m, table
        assert set(re.findall(r"'([^']+)'", m.group(1))) == known, table
    assert seen == {*ddl, "repositories"}


def test_disc_catalog_states(tmp_path: Path) -> None:
    """#963: the opener's worded verdicts: unreadable, newer, fine."""
    import sqlite3

    from lcsas.db.disc_catalog import inspect_disc_catalog

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    state = inspect_disc_catalog(empty)
    assert state.kind == "unreadable"
    assert "not an LCSAS catalog" in state.describe()

    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all" * 100)
    assert inspect_disc_catalog(junk).kind == "unreadable"

    good = tmp_path / "good.db"
    conn = get_connection(good)
    schema.ensure_schema(conn)
    conn.close()
    state = inspect_disc_catalog(good)
    assert (state.kind, state.version) == ("fine", schema.CURRENT_SCHEMA_VERSION)

    conn = sqlite3.connect(good)
    conn.execute("INSERT INTO schema_version (version) VALUES (?)",
                 (schema.CURRENT_SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    state = inspect_disc_catalog(good)
    assert state.kind == "newer"
    assert f"schema v{schema.CURRENT_SCHEMA_VERSION + 1}" in state.describe()


# ── Characterization of the merge state (C3, #1160) ──────────────────
#
# These pin what a catalog rebuild does through rebuild_catalog: the
# #820 rollback (actually reached: since #963 a damaged file is refused
# before any merge), a rebuild into an existing master catalog (the
# freshness baseline and its +inf tie), and the order and text of every
# warning, error and log line.

def _label(n: int) -> str:
    return f"LCSAS_BD25_2026_{n:04d}"


def _keep_mtime_write(catalog_db: Path, sql: list[tuple[str, tuple]]) -> None:
    """Run *sql* on a disc catalog with foreign keys off (a raw
    connection), keeping the file's mtime."""
    import sqlite3

    mtime = catalog_db.stat().st_mtime
    conn = sqlite3.connect(catalog_db)
    for statement, params in sql:
        conn.execute(statement, params)
    conn.commit()
    conn.close()
    os.utime(catalog_db, (mtime, mtime))


def _add_disc_at_unknown_place(disc: Path, volume_uuid: str,
                               burn_date: str) -> None:
    """A disc record whose location is in no locations row: the merge of
    this disc catalog fails on the output's FOREIGN KEY check."""
    _keep_mtime_write(disc / "catalog.db", [(
        "INSERT INTO volume_copies (volume_id, location, status, burn_date, "
        "uuid) SELECT volume_id, 'nowhere', 'ACTIVE', ?, ? FROM volumes "
        "WHERE uuid = ?",
        (burn_date, f"disc-of-{volume_uuid}", volume_uuid),
    )])


def _write_volume_info(disc: Path, label: str, uuid_: str) -> None:
    (disc / "volume_info.json").write_text(
        f'{{"label": "{label}", "uuid": "{uuid_}"}}', encoding="utf-8",
    )


def _status(db: Path, uuid_: str) -> str:
    conn = get_connection(db)
    try:
        return str(conn.execute(
            "SELECT status FROM volumes WHERE uuid = ?", (uuid_,)
        ).fetchone()[0])
    finally:
        conn.close()


def _split(db: Path, repo_id: str = "repo1") -> tuple | None:
    conn = get_connection(db)
    try:
        row = conn.execute(
            "SELECT threshold, shares, slip39_id FROM key_escrow "
            "WHERE repo_id = ?", (repo_id,)
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else tuple(row)


def _resurrection(label: str, stale: str, fresh: str) -> str:
    return (
        f"volume {label}: an older disc catalog records {stale} but a "
        f"newer one records {fresh} — keeping {fresh}. If you physically "
        f"hold a disc of this volume, verify it with 'lcsas verify {label} "
        f"--disc'."
    )


class TestRebuildRollbackReached:
    """#820, reached: a disc catalog that reads fine but fails to merge."""

    def test_failed_disc_leaves_no_warning_and_no_status(
        self, tmp_path: Path,
    ) -> None:
        fresh = _build_disc(
            tmp_path, "fresh", STALE_MTIME,
            [(_label(1), "uuid-1", "DESTROYED", "2026-03-01 00:00:00")],
        )
        stale = _build_disc(
            tmp_path, "stale", FRESH_MTIME,
            [(_label(1), "uuid-1", "VERIFIED", "2026-01-01 00:00:00")],
        )
        _add_disc_at_unknown_place(stale, "uuid-1", "2026-01-02")
        assert not rebuild._read_source(stale).refusal

        output = tmp_path / "master.db"
        result = rebuild.rebuild_catalog([stale, fresh], output)

        assert (result.discs_processed, result.discs_skipped) == (1, 1)
        assert len(result.errors) == 1
        assert "FOREIGN KEY constraint failed" in result.errors[0]
        # The stale disc's resurrection warning went with its merge.
        assert result.warnings == []
        assert _status(output, "uuid-1") == "DESTROYED"

    def test_failed_fresher_disc_does_not_keep_its_freshness(
        self, tmp_path: Path,
    ) -> None:
        """The failed disc is the freshest and touched a volume and a
        split record a staler disc also has.  Its freshness for them is
        rolled back with its rows, so the staler disc decides both."""
        failing = _build_disc(
            tmp_path, "failing", STALE_MTIME,
            [(_label(1), "uuid-1", "DESTROYED", "2026-01-01 00:00:00"),
             (_label(3), "uuid-3", "VERIFIED", "2026-05-01 00:00:00")],
        )
        # repo1 (known, no split: it would clear repo1's record) sorts
        # before repo2, whose split row breaks the output's NOT NULL.
        _keep_mtime_write(failing / "catalog.db", [
            ("DROP TABLE key_escrow", ()),
            ("CREATE TABLE key_escrow (repo_id TEXT PRIMARY KEY, "
             "threshold INTEGER, shares INTEGER, slip39_id INTEGER, "
             "split_at DATETIME)", ()),
            ("INSERT INTO key_escrow VALUES ('repo2', NULL, 3, 9, "
             "'2026-04-01T00:00:00+00:00')", ()),
        ])
        middle = _build_disc(
            tmp_path, "middle", STALE_MTIME,
            [(_label(1), "uuid-1", "DEPRECATED", "2026-01-01 00:00:00"),
             (_label(2), "uuid-2", "VERIFIED", "2026-03-01 00:00:00")],
        )
        _keep_mtime_write(middle / "catalog.db", [(
            "INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
            "split_at) VALUES ('repo1', 2, 3, 7, '2026-02-15T00:00:00+00:00')",
            (),
        )])

        output = tmp_path / "rebuilt.db"
        result = rebuild.rebuild_catalog([failing, middle], output)

        assert (result.discs_processed, result.discs_skipped) == (1, 1)
        assert "NOT NULL constraint failed" in result.errors[0]
        assert result.warnings == []
        assert _status(output, "uuid-1") == "DEPRECATED"
        assert _split(output) == (2, 3, 7)
        assert result.splits_merged == 1
        # The failed disc's own rows went with it (#820).
        assert _scalar(
            output, "SELECT COUNT(*) FROM volumes WHERE uuid = ?", ("uuid-3",),
        ) == 0


def test_every_message_in_order(tmp_path: Path, caplog) -> None:
    """A golden of every warning, error and log line a rebuild gives,
    in order: discs in merge order (freshest first, a missing catalog
    last), each disc's resurrection warnings before its newer-LCSAS
    warning, then the is_pruned summary, then the VERIFY_FAIL hold."""
    import logging

    caplog.set_level(logging.INFO, logger="lcsas.db.rebuild")
    a, b = "a" * 64, "b" * 64
    # d1, the freshest: L1 destroyed; L2 is its own volume, still
    # STAGING, with a failed verification.
    d1 = _build_disc(
        tmp_path, "d1", STALE_MTIME,
        [(_label(1), "uuid-1", "DESTROYED", "2026-01-01 00:00:00"),
         (_label(2), "uuid-2", "STAGING", "2026-05-01 00:00:00")],
        ((a, 100, 1, "uuid-1"),),
    )
    _keep_mtime_write(d1 / "catalog.db", [(
        "INSERT INTO volume_events (volume_id, event_type, event_date, "
        "detail) SELECT volume_id, 'VERIFY_FAIL', '2026-05-01 00:00:00', "
        "'x' FROM volumes WHERE uuid = 'uuid-2'", (),
    )])
    _write_volume_info(d1, _label(2), "uuid-2")
    # d4 reads fine but fails to merge.
    d4 = _build_disc(
        tmp_path, "d4", STALE_MTIME,
        [(_label(5), "uuid-5", "VERIFIED", "2026-04-01 00:00:00")],
    )
    _add_disc_at_unknown_place(d4, "uuid-5", "2026-04-01")
    _write_volume_info(d4, _label(5), "uuid-5")
    # d3 holds a repository status this LCSAS does not know.
    d3 = _build_disc(
        tmp_path, "d3", STALE_MTIME,
        [(_label(4), "uuid-4", "VERIFIED", "2026-03-01 00:00:00")],
    )
    _keep_mtime_write(d3 / "catalog.db", [
        ("UPDATE repositories SET status = 'frozen'", ()),
    ])
    # d2, the stalest catalog, written by a newer LCSAS.
    d2 = _build_disc(
        tmp_path, "d2", STALE_MTIME,
        [(_label(1), "uuid-1", "VERIFIED", "2026-01-01 00:00:00"),
         (_label(3), "uuid-3", "VERIFIED", "2026-02-01 00:00:00")],
        ((a, 100, 0, "uuid-1"), (b, 100, 0, "uuid-3")),
    )
    newer = schema.CURRENT_SCHEMA_VERSION + 1
    _keep_mtime_write(d2 / "catalog.db", [
        ("INSERT INTO schema_version (version) VALUES (?)", (newer,)),
    ])
    d5 = tmp_path / "d5"
    d5.mkdir()

    output = tmp_path / "master.db"
    result = rebuild.rebuild_catalog([d5, d2, d3, d4, d1], output)

    current = schema.CURRENT_SCHEMA_VERSION
    assert result.warnings == [
        _resurrection(_label(1), "VERIFIED", "DESTROYED"),
        f"disc at {d2} was written by a newer LCSAS (schema v{newer}). "
        f"Every value in it fits this LCSAS and was merged, but a newer "
        f"LCSAS may record more than this one reads: rebuild with that "
        f"version if you have it.",
        "1 pack record(s) in staler disc catalogs disagreed on is_pruned "
        "— kept the freshest catalog's view (discs are merged "
        "newest-first).",
        f"volume {_label(2)}: its disc was read, but a catalog records "
        f"that a burn of it failed verification, so it stays STAGING. "
        f"Check the disc with 'lcsas verify {_label(2)} --disc --location "
        f"<where it is kept>'.",
    ]
    refusal = (
        f"disc at {d3}: its catalog holds values this LCSAS does not know "
        f"(repositories.status holds 'frozen'), though it says schema "
        f"v{current}: it may be damaged. Nothing from it was merged."
    )
    failure = (
        f"disc {_label(5)} ({d4}): its catalog is damaged or unreadable "
        f"(FOREIGN KEY constraint failed). Nothing from it was merged."
    )
    assert result.errors == [failure, refusal, f"No catalog.db at {d5}"]
    assert (result.discs_processed, result.discs_skipped) == (2, 3)
    assert (result.as_of, result.newest_disc) == ("2026-05-01", _label(2))
    assert result.needs_verify == []
    # L2 stays STAGING with no disc record, and a failed verification is
    # no burn evidence: its burn state is unknown (#758).
    assert result.burn_unknown == [_label(2)]
    assert (result.label_mark, result.label_mark_label) == (5, "")

    logged = [(r.levelname, r.getMessage()) for r in caplog.records
              if r.name == "lcsas.db.rebuild"]
    assert logged == [
        ("INFO", f"Merging catalog from: {d1}"),
        ("INFO", "  → 1 repositories, 2 volumes, 1 packs, 0 snapshots merged"),
        ("INFO", f"Merging catalog from: {d4}"),
        ("ERROR", failure),
        ("ERROR", refusal),
        ("INFO", f"Merging catalog from: {d2}"),
        ("INFO", "  → 0 repositories, 1 volumes, 1 packs, 0 snapshots merged"),
        ("WARNING", f"No catalog.db found at {d5} — skipping."),
    ]
