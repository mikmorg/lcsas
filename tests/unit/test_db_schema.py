"""Tests for database schema creation and versioning."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from lcsas.db.connection import get_memory_connection
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    SchemaVersionError,
    WedgedMigrationError,
    create_all,
    detect_wedged_migration,
    ensure_schema,
    get_schema_version,
    migrate,
)
from tests.unit.test_db_volume_packs import assert_a_pack_is_on_a_volume_once

# Historical v5 catalog DDL, replayed verbatim (FMA-02).  This is the
# shape of a real catalog created at v4 and migrated 4→5: the v5
# migration recreated only `volumes` (adding CONSOLIDATING), so
# `volume_events` keeps the v4-era 6-type CHECK — no VERIFY_FAIL_REBURN,
# no BURN_RECEIPT_IMPORTED — and `session_volumes`/`volume_copies` lack
# the v7/v8 `iso_size_bytes` columns.
V5_HISTORICAL_DDL = """
CREATE TABLE schema_version (
    version INTEGER NOT NULL,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO schema_version (version) VALUES (4);
INSERT INTO schema_version (version) VALUES (5);
CREATE TABLE volumes (
    volume_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT UNIQUE NOT NULL,
    uuid        TEXT UNIQUE NOT NULL,
    media_type  TEXT NOT NULL,
    capacity_bytes INTEGER NOT NULL,
    used_bytes  INTEGER NOT NULL DEFAULT 0,
    location    TEXT NOT NULL DEFAULT 'Home_Shelf',
    status      TEXT NOT NULL DEFAULT 'STAGING'
                CHECK (status IN (
                    'STAGING', 'BURNING', 'BURNED',
                    'VERIFIED', 'CONSOLIDATING', 'DEPRECATED', 'DESTROYED'
                )),
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at   DATETIME,
    verified_at DATETIME
);
CREATE TABLE repositories (
    repo_id          TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    mirror_path      TEXT NOT NULL,
    encryption_key_id TEXT NOT NULL DEFAULT '',
    created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE packs (
    pack_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT UNIQUE NOT NULL,
    size_bytes  INTEGER NOT NULL,
    repo_id     TEXT NOT NULL,
    is_pruned   INTEGER NOT NULL DEFAULT 0,
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (repo_id) REFERENCES repositories (repo_id)
);
CREATE TABLE volume_packs (
    volume_id   INTEGER NOT NULL,
    pack_id     INTEGER NOT NULL,
    PRIMARY KEY (volume_id, pack_id),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id),
    FOREIGN KEY (pack_id)   REFERENCES packs (pack_id)
);
CREATE TABLE snapshots (
    snapshot_id TEXT PRIMARY KEY,
    repo_id     TEXT NOT NULL,
    hostname    TEXT NOT NULL DEFAULT '',
    timestamp   DATETIME,
    paths       TEXT NOT NULL DEFAULT '[]',
    tags        TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (repo_id) REFERENCES repositories (repo_id)
);
CREATE TABLE locations (
    name        TEXT PRIMARY KEY,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    description TEXT DEFAULT ''
);
CREATE TABLE volume_copies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id       INTEGER NOT NULL,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    notes           TEXT    DEFAULT '',
    iso_sha256      TEXT,
    last_verified_at DATETIME,
    media_serial    TEXT    NOT NULL DEFAULT '',
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id),
    FOREIGN KEY (location) REFERENCES locations (name),
    UNIQUE(volume_id, location)
);
CREATE TABLE burn_sessions (
    session_id  TEXT PRIMARY KEY,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    media_type  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'STAGED'
                CHECK (status IN ('STAGED', 'PARTIAL', 'COMPLETE', 'CLEANED')),
    staging_dir TEXT NOT NULL
);
CREATE TABLE session_volumes (
    session_id  TEXT    NOT NULL,
    volume_id   INTEGER NOT NULL,
    iso_path    TEXT    NOT NULL,
    iso_sha256  TEXT,
    PRIMARY KEY (session_id, volume_id),
    FOREIGN KEY (session_id) REFERENCES burn_sessions (session_id),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id)
);
CREATE TABLE volume_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id   INTEGER NOT NULL,
    event_type  TEXT NOT NULL CHECK(event_type IN (
        'VERIFY_PASS', 'VERIFY_FAIL', 'ECC_REPAIR',
        'LOCATION_MOVE', 'CONDITION_CHECK', 'NOTE')),
    event_date  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    location    TEXT,
    detail      TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id),
    FOREIGN KEY (location)  REFERENCES locations (name)
);
"""


def seed_v5_catalog(conn: sqlite3.Connection) -> None:
    """Build a v5-shaped catalog by replaying the historical DDL."""
    conn.executescript(V5_HISTORICAL_DDL)
    conn.commit()


def seed_v5_rows(conn: sqlite3.Connection) -> None:
    """One row in every table of a v5 catalog that has a foreign key.

    ``PRAGMA foreign_key_check`` only reports rows, so a migration test
    needs a child row in each referencing table to see a broken key.
    """
    conn.executescript(
        """
        INSERT INTO repositories (repo_id, name, mirror_path)
            VALUES ('r1', 'family', '/mnt/mirror');
        INSERT INTO locations (name) VALUES ('Home_Shelf');
        INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status)
            VALUES ('VOL-0001', 'uuid-1', 'BD25', 25000000000, 'VERIFIED');
        INSERT INTO packs (sha256, size_bytes, repo_id)
            VALUES ('aa', 100, 'r1');
        INSERT INTO volume_packs (volume_id, pack_id) VALUES (1, 1);
        INSERT INTO snapshots (snapshot_id, repo_id) VALUES ('s1', 'r1');
        INSERT INTO volume_copies (volume_id, location, burn_date)
            VALUES (1, 'Home_Shelf', '2026-01-01T00:00:00+00:00');
        INSERT INTO burn_sessions (session_id, media_type, staging_dir)
            VALUES ('sess1', 'BD25', '/staging/sess1');
        INSERT INTO session_volumes (session_id, volume_id, iso_path)
            VALUES ('sess1', 1, '/staging/sess1/VOL-0001.iso');
        INSERT INTO volume_events (volume_id, event_type, location, detail)
            VALUES (1, 'VERIFY_PASS', 'Home_Shelf', 'ok');
        """
    )
    conn.commit()


def assert_foreign_keys_clean(
    conn: sqlite3.Connection, *, whole_catalog: bool = True,
) -> None:
    """Every row's foreign keys resolve, and (for a whole catalog, not a
    one-step fixture holding only some tables) every foreign key names a
    table that exists.  #822: a migration once left keys pointing at a
    dropped ``volumes_old``."""
    if whole_catalog:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for table in sorted(tables):
            for fk in conn.execute(
                f"PRAGMA foreign_key_list({table})"
            ).fetchall():
                assert fk[2] in tables, (
                    f"{table} has a foreign key to missing table {fk[2]}"
                )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# Historical v4 catalog DDL (FMA-07 crash-atomicity fixtures): the v4
# `volumes` CHECK lacks CONSOLIDATING and `volume_events` has the
# 6-type CHECK, so a full migrate() exercises BOTH table-recreating
# steps (v4→v5 rebuilds volumes, v5→v6 rebuilds volume_events).
V4_HISTORICAL_DDL = """
CREATE TABLE schema_version (
    version INTEGER NOT NULL,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO schema_version (version) VALUES (4);
CREATE TABLE volumes (
    volume_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT UNIQUE NOT NULL,
    uuid        TEXT UNIQUE NOT NULL,
    media_type  TEXT NOT NULL,
    capacity_bytes INTEGER NOT NULL,
    used_bytes  INTEGER NOT NULL DEFAULT 0,
    location    TEXT NOT NULL DEFAULT 'Home_Shelf',
    status      TEXT NOT NULL DEFAULT 'STAGING'
                CHECK (status IN (
                    'STAGING', 'BURNING', 'BURNED',
                    'VERIFIED', 'DEPRECATED', 'DESTROYED'
                )),
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at   DATETIME,
    verified_at DATETIME
);
CREATE TABLE locations (
    name        TEXT PRIMARY KEY,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    description TEXT DEFAULT ''
);
CREATE TABLE volume_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id   INTEGER NOT NULL,
    event_type  TEXT NOT NULL CHECK(event_type IN (
        'VERIFY_PASS', 'VERIFY_FAIL', 'ECC_REPAIR',
        'LOCATION_MOVE', 'CONDITION_CHECK', 'NOTE')),
    event_date  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    location    TEXT,
    detail      TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id),
    FOREIGN KEY (location)  REFERENCES locations (name)
);
INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status)
    VALUES ('VOL-0001', 'uuid-1', 'BD25', 25000000000, 'VERIFIED');
INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status)
    VALUES ('VOL-0002', 'uuid-2', 'BD25', 25000000000, 'BURNED');
INSERT INTO volume_events (volume_id, event_type, detail)
    VALUES (1, 'VERIFY_PASS', 'initial verify');
"""


class _SimulatedCrashError(RuntimeError):
    """Stands in for the process dying right after a statement ran."""


class _InstrumentedCursor(sqlite3.Cursor):
    """Records the txn state after each RENAME, and optionally raises
    right after a marked statement executed (the statement itself
    succeeds — like a kill -9 between it and the next one)."""

    def execute(self, sql, params=()):  # type: ignore[override]
        super().execute(sql, params)
        conn = self.connection
        if "RENAME TO" in sql:
            conn.rename_txn_states.append((sql, conn.in_transaction))
        marker = conn.crash_after_sql
        if marker is not None and marker in sql:
            raise _SimulatedCrashError(sql)
        return self


class _InstrumentedConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.crash_after_sql: str | None = None
        self.rename_txn_states: list[tuple[str, bool]] = []

    def cursor(self, factory=_InstrumentedCursor):  # type: ignore[override]
        return super().cursor(factory)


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
        """Schema v4 should include the volume_events table."""
        tables = {
            r["name"]
            for r in memory_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "volume_events" in tables

    def test_volume_copies_v4_columns(self, memory_db):
        """Schema v4 volume_copies should have iso_sha256, last_verified_at, media_serial."""
        cols = {
            r[1]
            for r in memory_db.execute("PRAGMA table_info(volume_copies)").fetchall()
        }
        assert "iso_sha256" in cols
        assert "last_verified_at" in cols
        assert "media_serial" in cols

    def test_foreign_keys_enabled(self, memory_db):
        row = memory_db.execute("PRAGMA foreign_keys").fetchone()
        assert row[0] == 1

    def test_uninitialized_version(self):
        conn = get_memory_connection()
        assert get_schema_version(conn) == 0
        conn.close()


class TestMigrateV3ToV4:
    """A v3 catalog is refused, unchanged (#822).

    Ported: these tests pinned the v3 → v4 step, which was removed with
    every step below v5.  Each now checks that the step's effect does
    NOT happen and the refusal names the last release with the steps.
    """

    def _make_v3_db(self):
        """Create a minimal v3-era database (no volume_events, no extra volume_copies cols)."""
        conn = get_memory_connection()
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (3)")
        # volumes with verified_at (v3)
        conn.execute(
            """CREATE TABLE volumes (
                volume_id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT UNIQUE NOT NULL,
                uuid TEXT UNIQUE NOT NULL,
                media_type TEXT NOT NULL,
                capacity_bytes INTEGER NOT NULL,
                used_bytes INTEGER NOT NULL DEFAULT 0,
                location TEXT NOT NULL DEFAULT 'Home_Shelf',
                status TEXT NOT NULL DEFAULT 'STAGING',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at DATETIME,
                verified_at DATETIME
            )"""
        )
        conn.execute(
            """CREATE TABLE locations (
                name TEXT PRIMARY KEY,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                description TEXT DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE repositories (
                repo_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mirror_path TEXT NOT NULL,
                encryption_key_id TEXT NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # volume_copies WITHOUT extra v4 columns
        conn.execute(
            """CREATE TABLE volume_copies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                volume_id INTEGER NOT NULL,
                location TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                burn_date TEXT NOT NULL,
                notes TEXT DEFAULT '',
                FOREIGN KEY (volume_id) REFERENCES volumes (volume_id),
                FOREIGN KEY (location) REFERENCES locations (name),
                UNIQUE(volume_id, location)
            )"""
        )
        conn.commit()
        return conn

    def test_migrate_creates_volume_events(self):
        conn = self._make_v3_db()
        assert get_schema_version(conn) == 3
        with pytest.raises(SchemaVersionError, match=r"v1\.0\.0-rc9"):
            migrate(conn)
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "volume_events" not in tables
        conn.close()

    def test_migrate_adds_volume_copies_columns(self):
        conn = self._make_v3_db()
        with pytest.raises(SchemaVersionError):
            migrate(conn)
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(volume_copies)").fetchall()
        }
        assert "iso_sha256" not in cols
        assert "last_verified_at" not in cols
        assert "media_serial" not in cols
        conn.close()

    def test_migrate_updates_version(self):
        conn = self._make_v3_db()
        with pytest.raises(SchemaVersionError, match="schema is v3"):
            migrate(conn)
        assert get_schema_version(conn) == 3
        conn.close()

    def test_migrate_idempotent(self):
        """Refused every time, the same way."""
        conn = self._make_v3_db()
        for _ in range(2):
            with pytest.raises(SchemaVersionError, match="schema is v3"):
                migrate(conn)
        assert get_schema_version(conn) == 3
        conn.close()

    def test_migrate_preserves_existing_data(self):
        conn = self._make_v3_db()
        conn.execute("INSERT INTO locations (name) VALUES ('Home_Shelf')")
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes) "
            "VALUES ('V1', 'uuid1', 'BD25', 25000000000)"
        )
        conn.execute(
            "INSERT INTO volume_copies (volume_id, location, burn_date) "
            "VALUES (1, 'Home_Shelf', '2025-01-01')"
        )
        conn.commit()
        with pytest.raises(SchemaVersionError):
            migrate(conn)
        row = conn.execute("SELECT * FROM volume_copies WHERE id = 1").fetchone()
        assert row["volume_id"] == 1
        assert row["location"] == "Home_Shelf"
        assert row["burn_date"] == "2025-01-01"
        conn.close()

    def test_volume_events_indexes_created(self):
        conn = self._make_v3_db()
        with pytest.raises(SchemaVersionError):
            migrate(conn)
        indexes = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_volume_events_volume" not in indexes
        assert "idx_volume_events_type" not in indexes
        conn.close()

    def test_v2_catalog_is_refused(self):
        """A v2 catalog used to fail part way through; now it is refused."""
        conn = self._make_v3_db()
        conn.execute("UPDATE schema_version SET version = 2")
        conn.commit()
        with pytest.raises(SchemaVersionError, match="schema is v2"):
            migrate(conn)
        assert get_schema_version(conn) == 2
        conn.close()


class TestMigrateV4ToV5:
    """A v4 catalog is refused, unchanged (#822).

    Ported: these tests pinned the v4 → v5 step (CONSOLIDATING in the
    volumes CHECK).  That step renamed ``volumes`` to ``volumes_old`` and
    left the other tables' foreign keys pointing at the dropped copy, so
    it was removed with the other steps below v5.
    """

    def _make_v4_db(self):
        """Create a minimal v4 database with data in volume_copies and volume_events."""
        from lcsas.db.schema import SQL_CREATE_VOLUME_EVENTS
        conn = get_memory_connection()
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
        # v4 volumes table — no CONSOLIDATING in CHECK
        conn.execute(
            """CREATE TABLE volumes (
                volume_id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT UNIQUE NOT NULL,
                uuid TEXT UNIQUE NOT NULL,
                media_type TEXT NOT NULL,
                capacity_bytes INTEGER NOT NULL,
                used_bytes INTEGER NOT NULL DEFAULT 0,
                location TEXT NOT NULL DEFAULT 'Home_Shelf',
                status TEXT NOT NULL DEFAULT 'STAGING',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at DATETIME,
                verified_at DATETIME
            )"""
        )
        conn.execute(
            """CREATE TABLE locations (
                name TEXT PRIMARY KEY,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                description TEXT DEFAULT ''
            )"""
        )
        conn.executescript(SQL_CREATE_VOLUME_EVENTS)
        conn.commit()
        return conn

    def test_migrate_adds_consolidating_status(self):
        conn = self._make_v4_db()
        assert get_schema_version(conn) == 4
        with pytest.raises(SchemaVersionError, match=r"v1\.0\.0-rc9"):
            migrate(conn)
        assert get_schema_version(conn) == 4
        # The volumes table was not recreated (no CHECK added).
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'volumes'"
        ).fetchone()[0]
        assert "CONSOLIDATING" not in sql
        conn.close()

    def test_migrate_v4_preserves_existing_data(self):
        conn = self._make_v4_db()
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status) "
            "VALUES ('EXISTING', 'uuid2', 'BD25', 25000000000, 'VERIFIED')"
        )
        conn.commit()
        with pytest.raises(SchemaVersionError):
            migrate(conn)
        row = conn.execute("SELECT label, status FROM volumes WHERE label='EXISTING'").fetchone()
        assert row[0] == "EXISTING"
        assert row[1] == "VERIFIED"
        conn.close()

    def test_migrate_idempotent_from_v4(self):
        conn = self._make_v4_db()
        for _ in range(2):
            with pytest.raises(SchemaVersionError, match="schema is v4"):
                migrate(conn)
        assert get_schema_version(conn) == 4
        conn.close()

    def test_migrate_v4_to_v5_recreates_status_index(self):
        """No index or table is added to a refused catalog."""
        conn = self._make_v4_db()
        before = conn.execute(
            "SELECT type, name FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        with pytest.raises(SchemaVersionError):
            migrate(conn)
        after = conn.execute(
            "SELECT type, name FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        assert after == before
        conn.close()

    def test_create_all_and_ensure_schema_refuse_v4(self):
        """create_all would add the missing tables before migrating: the
        refusal comes first, so nothing is added."""
        for entry in (create_all, ensure_schema):
            conn = self._make_v4_db()
            with pytest.raises(SchemaVersionError, match="schema is v4"):
                entry(conn)
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "packs" not in tables
            assert "key_escrow" not in tables
            conn.close()

    def test_readonly_v4_catalog_still_opens(self, tmp_path):
        """A read-only (disc) catalog is never migrated, so not refused."""
        db = tmp_path / "disc-catalog.db"
        conn = sqlite3.connect(db)
        conn.executescript(V4_HISTORICAL_DDL)
        conn.close()
        db.chmod(0o444)
        conn = sqlite3.connect(db)
        assert ensure_schema(conn) == 4
        conn.close()

    def test_cli_refuses_v4_catalog(self, tmp_path, capsys):
        """The CLI prints the refusal and exits 1, not 'Unexpected error'."""
        from lcsas.cli.main import main

        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.executescript(V4_HISTORICAL_DDL)
        conn.close()

        assert main(["--catalog", str(db), "init"]) == 1
        err = capsys.readouterr().err
        assert "Unexpected error" not in err
        assert "schema is v4" in err
        assert "v1.0.0-rc9" in err
        conn = sqlite3.connect(db)
        assert get_schema_version(conn) == 4
        conn.close()


class TestMigrateV6ToV7:
    """v6 → v7: session_volumes.iso_size_bytes for device read-back
    verification (BURN-04)."""

    def _make_v6_db(self):
        """Minimal v6-era database: session_volumes without iso_size_bytes."""
        conn = get_memory_connection()
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (6)")
        conn.execute(
            """CREATE TABLE session_volumes (
                session_id  TEXT    NOT NULL,
                volume_id   INTEGER NOT NULL,
                iso_path    TEXT    NOT NULL,
                iso_sha256  TEXT,
                PRIMARY KEY (session_id, volume_id)
            )"""
        )
        conn.execute(
            "INSERT INTO session_volumes (session_id, volume_id, iso_path, iso_sha256) "
            "VALUES ('s1', 1, '/staging/V1.iso', 'abc123')"
        )
        conn.commit()
        return conn

    def test_migration_v6_to_v7(self):
        conn = self._make_v6_db()
        assert get_schema_version(conn) == 6
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION

        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(session_volumes)").fetchall()
        }
        assert "iso_size_bytes" in cols

        # Pre-upgrade rows stay NULL (and keep their other columns)
        row = conn.execute(
            "SELECT iso_path, iso_sha256, iso_size_bytes FROM session_volumes"
        ).fetchone()
        assert row["iso_size_bytes"] is None
        assert row["iso_path"] == "/staging/V1.iso"
        assert row["iso_sha256"] == "abc123"
        assert_foreign_keys_clean(conn, whole_catalog=False)
        conn.close()

    def test_migrate_idempotent_from_v6(self):
        conn = self._make_v6_db()
        migrate(conn)
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        conn.close()

    def test_create_all_applies_pending_migrations(self):
        """create_all on an existing old-version DB must migrate it:
        every CLI entry point calls create_all, none called migrate."""
        conn = self._make_v6_db()
        create_all(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(session_volumes)").fetchall()
        }
        assert "iso_size_bytes" in cols
        conn.close()


class TestMigrateV7ToV8:
    """v7 → v8: volume_copies.iso_size_bytes so device verification
    survives receipt import / catalog rebuild (FMA-03)."""

    def _make_v7_db(self):
        """Minimal v7-era database: volume_copies without iso_size_bytes."""
        conn = get_memory_connection()
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (7)")
        conn.execute(
            """CREATE TABLE volume_copies (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                volume_id       INTEGER NOT NULL,
                location        TEXT    NOT NULL,
                status          TEXT    NOT NULL DEFAULT 'ACTIVE',
                burn_date       TEXT    NOT NULL,
                notes           TEXT    DEFAULT '',
                iso_sha256      TEXT,
                last_verified_at DATETIME,
                media_serial    TEXT    NOT NULL DEFAULT '',
                UNIQUE(volume_id, location)
            )"""
        )
        # The parents its row names: the v11 step rebuilds volume_copies
        # with its foreign keys (#969), which then must resolve.
        conn.execute("CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE locations (name TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO volumes VALUES (1)")
        conn.execute("INSERT INTO locations VALUES ('Home_Shelf')")
        conn.execute(
            "INSERT INTO volume_copies "
            "(volume_id, location, burn_date, iso_sha256) "
            "VALUES (1, 'Home_Shelf', '2026-01-01T00:00:00+00:00', 'abc123')"
        )
        conn.commit()
        return conn

    def test_migration_v7_to_v8(self):
        conn = self._make_v7_db()
        assert get_schema_version(conn) == 7
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION

        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(volume_copies)").fetchall()
        }
        assert "iso_size_bytes" in cols

        # Pre-upgrade rows stay NULL (and keep their other columns)
        row = conn.execute(
            "SELECT location, iso_sha256, iso_size_bytes FROM volume_copies"
        ).fetchone()
        assert row["iso_size_bytes"] is None
        assert row["location"] == "Home_Shelf"
        assert row["iso_sha256"] == "abc123"
        assert_foreign_keys_clean(conn, whole_catalog=False)
        conn.close()

    def test_migrate_idempotent_from_v7(self):
        conn = self._make_v7_db()
        migrate(conn)
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        conn.close()

    def test_fresh_create_all_has_column(self):
        conn = get_memory_connection()
        create_all(conn)
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(volume_copies)").fetchall()
        }
        assert "iso_size_bytes" in cols
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        conn.close()


class TestMigrateV9ToV10:
    """v9 → v10: repositories.status, so a repo whose mirror is gone for
    good can be marked retired instead of guessed at (#437)."""

    def _make_v9_db(self):
        """Minimal v9-era database: repositories without `status`."""
        conn = get_memory_connection()
        conn.execute(
            """CREATE TABLE schema_version (
                version INTEGER NOT NULL,
                applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (9)")
        conn.execute(
            """CREATE TABLE repositories (
                repo_id          TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                mirror_path      TEXT NOT NULL,
                encryption_key_id TEXT NOT NULL DEFAULT '',
                created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute(
            "INSERT INTO repositories "
            "(repo_id, name, mirror_path, encryption_key_id) "
            "VALUES ('r1', 'Family', '/mnt/mirror/family', 'keyabc')"
        )
        conn.commit()
        return conn

    def test_migration_v9_to_v10(self):
        conn = self._make_v9_db()
        assert get_schema_version(conn) == 9
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION

        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(repositories)").fetchall()
        }
        assert "status" in cols

        # Pre-upgrade rows survive intact and default to 'active' — the
        # migration must not silently retire anybody.
        row = conn.execute(
            "SELECT repo_id, name, mirror_path, encryption_key_id, status "
            "FROM repositories"
        ).fetchone()
        assert row["repo_id"] == "r1"
        assert row["name"] == "Family"
        assert row["mirror_path"] == "/mnt/mirror/family"
        assert row["encryption_key_id"] == "keyabc"
        assert row["status"] == "active"
        assert_foreign_keys_clean(conn, whole_catalog=False)
        conn.close()

    def test_migrate_idempotent_from_v9(self):
        conn = self._make_v9_db()
        migrate(conn)
        migrate(conn)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        conn.close()

    def test_fresh_create_all_has_status(self):
        conn = get_memory_connection()
        create_all(conn)
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(repositories)").fetchall()
        }
        assert "status" in cols
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        conn.close()

    def test_migrated_and_fresh_shapes_match(self):
        """A migrated v9→v10 catalog and a freshly-created v10 one must
        agree on `repositories` down to name/type/notnull/default.

        This is the assertion that would have caught a CHECK constraint
        added to SQL_CREATE_REPOSITORIES: SQLite cannot retro-apply one
        through ALTER TABLE ADD COLUMN, so it would exist on fresh
        catalogs only.  (PRAGMA table_info does not surface CHECKs, so
        the sqlite_master comparison below is the one that catches it.)
        """
        migrated = self._make_v9_db()
        migrate(migrated)
        fresh = get_memory_connection()
        create_all(fresh)

        def shape(conn):
            return [
                (r[1], r[2].upper(), r[3], r[4])  # name, type, notnull, default
                for r in conn.execute(
                    "PRAGMA table_info(repositories)"
                ).fetchall()
            ]

        assert shape(migrated) == shape(fresh)

        def ddl(conn):
            row = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='repositories'"
            ).fetchone()
            # Normalize whitespace; the migrated table's DDL is the
            # original CREATE with the ADD COLUMN clause appended.
            return " ".join(row[0].split()).upper()

        migrated_ddl, fresh_ddl = ddl(migrated), ddl(fresh)
        assert ("CHECK" in migrated_ddl) == ("CHECK" in fresh_ddl), (
            "repositories gained a CHECK on one creation path but not the "
            "other — see the note above SQL_CREATE_REPOSITORIES"
        )
        migrated.close()
        fresh.close()

    def test_v10_repositories_is_outside_the_tier1_frozen_surface(self):
        """The bump is legal under the additive-only policy (FMT-05)
        precisely because tier-1 C never reads `repositories`."""
        from lcsas.db.schema import TIER1_FROZEN_SURFACE

        assert "repositories" not in TIER1_FROZEN_SURFACE


class TestEnsureSchema:
    """FMA-02: ensure_schema is the single production schema entry point —
    auto-migrate hot catalogs, refuse future schemas, never write to
    read-only snapshots."""

    def test_cli_auto_migrates_old_catalog(self, tmp_path):
        """A v5 catalog opened by a write CLI command is migrated in place.

        FUP-02 made read-only commands (status/repo list/restore) genuinely
        read-only, so migration now happens via the lock-taking write entry
        points (here ``init``, which calls ``ensure_schema`` under the lock).
        """
        from lcsas.cli.main import main

        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        seed_v5_catalog(conn)
        conn.close()

        assert main(["--catalog", str(db), "init"]) == 0

        conn = sqlite3.connect(db)
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        # The recreated volume_events CHECK accepts the new event types.
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes) "
            "VALUES ('V1', 'uuid1', 'BD25', 25000000000)"
        )
        conn.execute(
            "INSERT INTO volume_events (volume_id, event_type) "
            "VALUES (1, 'VERIFY_FAIL_REBURN')"
        )
        conn.commit()
        assert_foreign_keys_clean(conn)
        conn.close()

    def test_v5_catalog_with_rows_migrates_with_clean_foreign_keys(self, tmp_path):
        """#822: the oldest supported catalog, with a row in every table
        that has a foreign key, migrates to the current schema with every
        key resolving and every referenced table present."""
        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        seed_v5_catalog(conn)
        seed_v5_rows(conn)
        assert_foreign_keys_clean(conn)
        conn.close()

        conn = sqlite3.connect(db)
        conn.execute("PRAGMA foreign_keys=ON")
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
        assert_foreign_keys_clean(conn)
        counts = {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("volumes", "packs", "volume_packs", "volume_copies",
                      "session_volumes", "volume_events", "snapshots")
        }
        assert set(counts.values()) == {1}, counts
        conn.close()

    def test_v5_catalog_keeps_a_pack_on_a_volume_once(self):
        """#1335: after every migration step too, the table refuses a
        second row for one volume and pack."""
        conn = get_memory_connection()
        seed_v5_catalog(conn)
        seed_v5_rows(conn)
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
        assert_a_pack_is_on_a_volume_once(conn)
        conn.close()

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

    def test_readonly_catalog_not_migrated(self, tmp_path, caplog):
        """Disc/RO-mount snapshots open in compat mode: warn, no write."""
        db = tmp_path / "disc-catalog.db"
        conn = sqlite3.connect(db)
        seed_v5_catalog(conn)
        conn.close()
        db.chmod(0o444)

        conn = sqlite3.connect(db)
        with caplog.at_level(logging.WARNING, logger="lcsas.db.schema"):
            assert ensure_schema(conn) == 5
        assert any("compat mode" in r.message for r in caplog.records)
        assert get_schema_version(conn) == 5
        conn.close()

    def test_query_only_connection_not_migrated(self):
        """PRAGMA query_only connections are detected as read-only too."""
        conn = sqlite3.connect(":memory:")
        seed_v5_catalog(conn)
        conn.execute("PRAGMA query_only=ON")
        assert ensure_schema(conn) == 5
        assert get_schema_version(conn) == 5
        conn.close()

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


class TestMigrationCrashAtomicity:
    """FMA-07: table-recreating migrations run in one transaction (a
    crash rolls the whole step back), and catalogs wedged by a pre-fix
    crash (leftover *_old tables) are refused loudly — never masked as
    an empty catalog by create_all's IF NOT EXISTS."""

    def _seed_v4_file(self, db: Path) -> None:
        conn = sqlite3.connect(db)
        conn.executescript(V4_HISTORICAL_DDL)
        conn.commit()
        conn.close()

    def _wedged_conn(self) -> sqlite3.Connection:
        """Hand-build the pre-fix crash state: the v4→v5 RENAME was
        autocommitted, then the process died — volumes_old holds all
        the data and there is no volumes table."""
        conn = get_memory_connection()
        conn.executescript(V4_HISTORICAL_DDL)
        conn.execute("ALTER TABLE volumes RENAME TO volumes_old")
        conn.commit()
        return conn

    @staticmethod
    def _tables(conn: sqlite3.Connection) -> set[str]:
        return {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

    def test_migration_crash_window_is_atomic(self, tmp_path):
        """Ported (#822): the v4→v5 step and its crash window are gone.
        A v4 catalog is refused before any statement runs (no RENAME),
        and reopening the file shows the intact v4 catalog."""
        db = tmp_path / "catalog.db"
        self._seed_v4_file(db)

        conn = sqlite3.connect(db, factory=_InstrumentedConnection)
        conn.crash_after_sql = "ALTER TABLE volumes RENAME"
        with pytest.raises(SchemaVersionError, match="schema is v4"):
            migrate(conn)
        assert conn.rename_txn_states == []
        conn.close()

        conn = sqlite3.connect(db)
        tables = self._tables(conn)
        assert "volumes" in tables
        assert "volumes_old" not in tables
        assert get_schema_version(conn) == 4
        labels = {r[0] for r in conn.execute("SELECT label FROM volumes").fetchall()}
        assert labels == {"VOL-0001", "VOL-0002"}
        conn.close()

    def test_migration_crash_window_is_atomic_v5_to_v6(self, tmp_path):
        """Same crash drill for the v5→v6 volume_events recreate."""
        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.executescript(V5_HISTORICAL_DDL)
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes) "
            "VALUES ('VOL-0001', 'uuid-1', 'BD25', 25000000000)"
        )
        conn.execute(
            "INSERT INTO volume_events (volume_id, event_type, detail) "
            "VALUES (1, 'VERIFY_PASS', 'ok')"
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(db, factory=_InstrumentedConnection)
        conn.crash_after_sql = "ALTER TABLE volume_events RENAME"
        with pytest.raises(_SimulatedCrashError):
            migrate(conn)
        conn.close()

        conn = sqlite3.connect(db)
        tables = self._tables(conn)
        assert "volume_events" in tables
        assert "volume_events_old" not in tables
        assert get_schema_version(conn) == 5
        rows = conn.execute("SELECT event_type, detail FROM volume_events").fetchall()
        assert rows == [("VERIFY_PASS", "ok")]

        assert migrate(conn) == CURRENT_SCHEMA_VERSION
        rows = conn.execute("SELECT event_type, detail FROM volume_events").fetchall()
        assert rows == [("VERIFY_PASS", "ok")]
        assert_foreign_keys_clean(conn)
        conn.close()

    def test_migration_is_in_transaction_during_recreate(self, tmp_path):
        """Pins the isolation fix directly: the RENAME executes inside
        an open transaction (legacy isolation autocommitted it — the
        exact crash window this plan closes).  Ported to a v5 seed: the
        v4→v5 rename is gone (#822)."""
        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        seed_v5_catalog(conn)
        conn.close()

        conn = sqlite3.connect(db, factory=_InstrumentedConnection)
        assert migrate(conn) == CURRENT_SCHEMA_VERSION
        # v5→v6 renames volume_events; v10→v11 renames the rebuilt
        # volume_copies into place (#969).
        assert [sql.split()[2] for sql, _ in conn.rename_txn_states] == [
            "volume_events", "volume_copies_v11"]
        for sql, in_txn in conn.rename_txn_states:
            assert in_txn, f"{sql!r} ran outside a transaction (autocommitted)"
        conn.close()

    def test_create_all_refuses_when_volumes_old_present(self):
        conn = self._wedged_conn()
        with pytest.raises(WedgedMigrationError, match="RUNBOOK_migration_recovery"):
            create_all(conn)
        # No empty shadow table was created over the renamed original.
        tables = self._tables(conn)
        assert "volumes" not in tables
        assert "volumes_old" in tables
        assert conn.execute("SELECT COUNT(*) FROM volumes_old").fetchone()[0] == 2
        conn.close()

    def test_ensure_schema_refuses_wedged_catalog(self):
        conn = self._wedged_conn()
        with pytest.raises(WedgedMigrationError, match="RUNBOOK_migration_recovery"):
            ensure_schema(conn)
        assert "volumes" not in self._tables(conn)
        conn.close()

    def test_migrate_refuses_wedged_catalog(self):
        """migrate() on a wedged catalog raises the recovery error, not
        OperationalError('no such table: volumes')."""
        conn = self._wedged_conn()
        with pytest.raises(WedgedMigrationError, match="volumes_old"):
            migrate(conn)
        conn.close()

    def test_cli_fails_loud_on_wedged_catalog(self, tmp_path):
        """No CLI command may present the empty-catalog illusion."""
        from lcsas.cli.main import main

        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.executescript(V4_HISTORICAL_DDL)
        conn.execute("ALTER TABLE volumes RENAME TO volumes_old")
        conn.commit()
        conn.close()

        assert main(["--catalog", str(db), "status"]) == 1

        conn = sqlite3.connect(db)
        assert "volumes" not in self._tables(conn)
        assert conn.execute("SELECT COUNT(*) FROM volumes_old").fetchone()[0] == 2
        conn.close()

    def test_runbook_commands_recover_wedged_catalog(self):
        """The runbook quotes the exact recovery statements, and those
        statements actually un-wedge a catalog — including one a
        pre-fix create_all already masked with an empty shadow table."""
        from lcsas.db.schema import SQL_CREATE_VOLUMES

        repo_root = Path(__file__).resolve().parents[2]
        runbook = (
            repo_root / "docs" / "RUNBOOK_migration_recovery.md"
        ).read_text(encoding="utf-8")
        recovery_volumes = (
            "DROP TABLE volumes;",
            "ALTER TABLE volumes_old RENAME TO volumes;",
        )
        recovery_events = (
            "DROP TABLE volume_events;",
            "ALTER TABLE volume_events_old RENAME TO volume_events;",
        )
        for stmt in recovery_volumes + recovery_events:
            assert stmt in runbook, f"runbook lost recovery statement {stmt!r}"

        conn = self._wedged_conn()
        conn.execute(SQL_CREATE_VOLUMES)  # the pre-fix empty shadow
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 0

        for stmt in recovery_volumes:
            conn.execute(stmt)
        conn.commit()

        assert detect_wedged_migration(conn) == []
        labels = {r[0] for r in conn.execute("SELECT label FROM volumes").fetchall()}
        assert labels == {"VOL-0001", "VOL-0002"}
        # Ported (#822): the un-wedged catalog is v4, which this build no
        # longer migrates; it is refused with its rows intact.
        with pytest.raises(SchemaVersionError, match="schema is v4"):
            migrate(conn)
        labels = {r[0] for r in conn.execute("SELECT label FROM volumes").fetchall()}
        assert labels == {"VOL-0001", "VOL-0002"}
        conn.close()
