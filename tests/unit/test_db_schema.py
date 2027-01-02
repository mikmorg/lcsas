"""Tests for database schema creation and versioning."""

from __future__ import annotations

import gzip
import logging
import sqlite3
from pathlib import Path

import pytest

from lcsas.db.connection import get_memory_connection
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    MIGRATION_STEPS,
    MIN_MIGRATABLE_SCHEMA_VERSION,
    OLDEST_SUPPORTED_RELEASE,
    SchemaVersionError,
    create_all,
    ensure_schema,
    get_schema_version,
    migrate,
)
from tests.unit.next_schema import NEXT, use_next_schema

V13_CATALOG = (Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"
               / "schema-v13" / "catalog.db.gz")


def _v13(db: Path) -> Path:
    """The schema v13 catalog kept for good, at *db*."""
    db.write_bytes(gzip.decompress(V13_CATALOG.read_bytes()))
    return db


def _dump(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _make_it_older(db: Path, version: int = 12) -> Path:
    """*db* with the version row of an older schema: a catalog this LCSAS
    must refuse before it reads anything else of it."""
    conn = sqlite3.connect(db)
    conn.execute("UPDATE schema_version SET version = ?", (version,))
    conn.commit()
    conn.close()
    return db


class TestSchema:
    def test_create_all_idempotent(self, memory_db):
        """Creating schema twice should not raise."""
        def tables():
            return memory_db.execute(
                "SELECT name, sql FROM sqlite_master ORDER BY name"
            ).fetchall()

        before = [tuple(r) for r in tables()]
        create_all(memory_db)  # already done in fixture
        create_all(memory_db)  # should be fine
        assert [tuple(r) for r in tables()] == before

    def test_schema_version_recorded(self, memory_db):
        version = get_schema_version(memory_db)
        assert version == CURRENT_SCHEMA_VERSION

    def test_tables_exist(self, memory_db):
        cursor = memory_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        tables = {row["name"] for row in cursor.fetchall()}
        expected = {
            "schema_version", "volumes", "repositories",
            "packs", "volume_packs", "snapshots",
        }
        assert expected.issubset(tables)

    def test_volume_events_table_exists(self, memory_db):
        """The schema includes the volume_events table."""
        tables = {
            r["name"]
            for r in memory_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "volume_events" in tables

    def test_volume_copies_columns(self, memory_db):
        """volume_copies should have last_verified_at and media_serial.
        Its ISO hash is the volume's."""
        cols = {
            r[1]
            for r in memory_db.execute("PRAGMA table_info(volume_copies)").fetchall()
        }
        assert "iso_sha256" not in cols
        assert "last_verified_at" in cols
        assert "media_serial" in cols

    def test_foreign_keys_enabled(self, memory_db):
        row = memory_db.execute("PRAGMA foreign_keys").fetchone()
        assert row[0] == 1

    def test_uninitialized_version(self):
        conn = get_memory_connection()
        assert get_schema_version(conn) == 0
        conn.close()

    def test_repositories_is_outside_the_tier1_frozen_surface(self):
        """Its columns may change (FMT-05): tier 1 never reads it."""
        from lcsas.db.schema import TIER1_FROZEN_SURFACE

        assert "repositories" not in TIER1_FROZEN_SURFACE


class TestEnsureSchema:
    """FMA-02: ensure_schema is the single production schema entry point:
    it migrates, and refuses a newer schema and one too old."""

    def test_refuses_future_schema(self):
        """Opening a catalog from a newer LCSAS must fail loud, not write."""
        conn = get_memory_connection()
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (99)")
        conn.commit()

        with pytest.raises(SchemaVersionError, match="newer LCSAS"):
            ensure_schema(conn)

        # No write occurred: version untouched, no tables created.
        assert get_schema_version(conn) == 99
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "volumes" not in tables
        conn.close()

    def test_every_version_from_the_oldest_has_a_step(self):
        """One step for each version after the oldest this LCSAS opens."""
        assert sorted(MIGRATION_STEPS) == list(range(
            MIN_MIGRATABLE_SCHEMA_VERSION + 1, CURRENT_SCHEMA_VERSION + 1))

    def test_a_current_catalog_is_opened_as_it_is(self, tmp_path):
        """A v13 catalog of v1.0.0-rc18: no row of it changes."""
        db = _v13(tmp_path / "catalog.db")
        before = _dump(db)
        conn = sqlite3.connect(db)
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
        conn.close()
        assert _dump(db) == before

    def test_no_bare_create_all_in_cli(self):
        """Production code must go through ensure_schema, never bare
        create_all — otherwise the future-version guard and the
        read-only compat path are silently bypassed."""
        repo_root = Path(__file__).resolve().parents[2]
        # Every module of the CLI (#690 split cli/main.py into several).
        cli = sorted((repo_root / "src/lcsas/cli").rglob("*.py"))
        assert len(cli) > 2
        rels = [p.relative_to(repo_root).as_posix() for p in cli]
        for rel in (*rels, "src/lcsas/db/rebuild.py"):
            source = (repo_root / rel).read_text(encoding="utf-8")
            assert "create_all(" not in source, (
                f"{rel} calls create_all() directly — use "
                "lcsas.db.schema.ensure_schema instead (FMA-02)."
            )


class TestTooOld:
    """#822, #1356: a catalog older than v1.0.0-rc18 wrote is refused
    before anything is changed, by every way in."""

    def test_the_oldest_schema_is_the_oldest_releases(self):
        assert (MIN_MIGRATABLE_SCHEMA_VERSION, OLDEST_SUPPORTED_RELEASE) == (
            13, "v1.0.0-rc18")

    @pytest.mark.parametrize("version", [5, 10, 12])
    @pytest.mark.parametrize("entry", [create_all, ensure_schema, migrate])
    def test_refused_and_nothing_changed(self, entry, version, tmp_path):
        db = _make_it_older(_v13(tmp_path / "catalog.db"), version)
        before = _dump(db)
        conn = sqlite3.connect(db)
        with pytest.raises(
                SchemaVersionError, match=f"is schema v{version}") as refused:
            entry(conn)
        conn.close()
        assert f"LCSAS {OLDEST_SUPPORTED_RELEASE} or newer" in str(refused.value)
        assert "Nothing was changed" in str(refused.value)
        hint = str(refused.value.recovery_hint)
        assert f"LCSAS {OLDEST_SUPPORTED_RELEASE} upgrades" in hint
        assert "restore.sh" in hint
        assert _dump(db) == before
        assert [p.name for p in tmp_path.iterdir()] == ["catalog.db"]

    def test_a_read_only_one_too(self, tmp_path):
        db = _make_it_older(_v13(tmp_path / "catalog.db"))
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        with pytest.raises(SchemaVersionError, match="is schema v12"):
            ensure_schema(conn)
        conn.close()

    @pytest.mark.parametrize("command", [["init"], ["status"]])
    def test_the_cli_says_it_and_what_to_do(self, command, tmp_path, capsys):
        """A command that writes and one that only reads (#968)."""
        from lcsas.cli.main import main

        db = _make_it_older(_v13(tmp_path / "catalog.db"))
        assert main(["--catalog", str(db), *command]) == 1
        err = capsys.readouterr().err
        assert "Unexpected error" not in err
        assert "schema v12" in err
        assert f"LCSAS {OLDEST_SUPPORTED_RELEASE} upgrades" in err
        conn = sqlite3.connect(db)
        assert get_schema_version(conn) == 12
        conn.close()


class TestNextVersion:
    """What every migration step relies on, tried with a made-up v14."""

    def test_the_step_runs_once_and_its_version_is_recorded(
            self, tmp_path, monkeypatch):
        db = _v13(tmp_path / "catalog.db")
        use_next_schema(monkeypatch)
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA foreign_keys = ON")
        for _ in range(2):
            assert ensure_schema(conn) == NEXT
        assert [r[0] for r in conn.execute(
            "SELECT version FROM schema_version ORDER BY rowid")] == [13, NEXT]
        assert [r[1] for r in conn.execute(
            "PRAGMA table_info(volumes)")][-1] == "shelf"
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 15
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.close()

    def test_create_all_applies_it(self, tmp_path, monkeypatch):
        use_next_schema(monkeypatch)
        conn = sqlite3.connect(_v13(tmp_path / "catalog.db"))
        create_all(conn)
        assert get_schema_version(conn) == NEXT
        conn.close()

    def test_an_index_may_be_on_a_new_column(self, tmp_path, monkeypatch):
        """create_all makes the indices after the steps."""
        from lcsas.db import schema

        use_next_schema(monkeypatch)
        monkeypatch.setattr(schema, "SQL_CREATE_INDICES", [
            *schema.SQL_CREATE_INDICES,
            "CREATE INDEX IF NOT EXISTS idx_shelf ON volumes (shelf);"])
        conn = sqlite3.connect(_v13(tmp_path / "catalog.db"))
        assert ensure_schema(conn) == NEXT
        conn.close()

    def test_a_crash_in_the_step_leaves_the_old_catalog(
            self, tmp_path, monkeypatch):
        """FMA-07: the step builds a table again, in one transaction with
        foreign keys off; a failure in the middle takes all of it back,
        and the next try works."""
        db = _v13(tmp_path / "catalog.db")
        before = _dump(db)
        fail = [True]
        seen = []

        def step(conn):
            seen.append((conn.in_transaction, conn.execute(
                "PRAGMA foreign_keys").fetchone()[0]))
            conn.execute("CREATE TABLE packs_new AS SELECT * FROM packs")
            conn.execute("DROP TABLE packs")
            if fail[0]:
                raise sqlite3.OperationalError("disk I/O error")
            conn.execute("ALTER TABLE packs_new RENAME TO packs")

        use_next_schema(monkeypatch, step)
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            ensure_schema(conn)
        assert not conn.in_transaction
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert get_schema_version(conn) == 13
        conn.close()
        assert _dump(db) == before
        fail[0] = False
        conn = sqlite3.connect(db)
        assert ensure_schema(conn) == NEXT
        conn.close()
        assert seen == [(True, 0), (True, 0)]

    @pytest.mark.parametrize("how", ["file", "query_only"])
    def test_a_read_only_catalog_is_not_migrated(
            self, how, tmp_path, monkeypatch, caplog):
        """A catalog on a read-only disc is opened as it is."""
        db = _v13(tmp_path / "catalog.db")
        use_next_schema(monkeypatch)
        conn = sqlite3.connect(
            f"file:{db}?mode={'ro' if how == 'file' else 'rw'}", uri=True)
        if how == "query_only":
            conn.execute("PRAGMA query_only = ON")
        with caplog.at_level(logging.WARNING, logger="lcsas.db.schema"):
            assert ensure_schema(conn) == 13
        assert any("compat mode" in r.message for r in caplog.records)
        assert get_schema_version(conn) == 13
        conn.close()

    def test_the_first_write_says_the_catalog_was_upgraded(
            self, tmp_path, monkeypatch, caplog):
        """#969: one line when a write migrates the catalog, naming both
        versions and that an older LCSAS can no longer open it; a read and
        a later write say nothing of it.  #1203: the line names the copy
        saved first."""
        from lcsas.cli.main import main

        db = _v13(tmp_path / "catalog.db")
        use_next_schema(monkeypatch)
        saved = tmp_path / "catalog.db.v13-before-upgrade"
        line = (f"Upgrading the catalog from schema v13 to v{NEXT}. An LCSAS "
                "older than this build cannot open it afterwards. A copy of "
                f"it as it is now is saved at {saved}; an older LCSAS can "
                "still open that copy.")
        record = ["--catalog", str(db), "meta", "record", "--location",
                  "Home_Shelf"]
        assert main(["--catalog", str(db), "status"]) == 0
        assert "Upgrading the catalog" not in caplog.text
        caplog.clear()
        assert main(record) == 0
        assert caplog.text.count(line) == 1, caplog.text
        caplog.clear()
        assert main(record) == 0
        assert "Upgrading the catalog" not in caplog.text
