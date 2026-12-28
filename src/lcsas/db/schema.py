"""SQLite schema definitions for the LCSAS archive catalog."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from lcsas.db.schema_history import (
    SQL_CREATE_KEY_ESCROW_V12,
    SQL_CREATE_META_DISCS_V12,
    SQL_CREATE_REPOSITORIES_V12,
    SQL_CREATE_SESSION_VOLUMES_V12,
    SQL_CREATE_VOLUME_COPIES_V12,
    SQL_CREATE_VOLUME_EVENTS_V12,
)
from lcsas.exceptions import CatalogError, LcsasError

_logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 13

#: The tables ``ANALYZE`` writes
#: (:func:`~lcsas.db.connection.refresh_statistics`).  They hold no record of the archive: a
#: disc catalog is written without them, and a catalog that holds nothing
#: else is empty.
STATISTICS_TABLES = ("sqlite_stat1", "sqlite_stat4")

# The oldest catalog schema this build migrates (#822).  The steps from
# v2-v4 were removed: the v4->v5 step renamed ``volumes`` to
# ``volumes_old``, which made SQLite point the foreign keys of every other
# table at ``volumes_old`` before dropping it, and a v2 catalog failed
# part way.  No release ever wrote a catalog older than v5 (v5 dates from
# March 2026; v1.0.0-rc1 already wrote v9).
MIN_MIGRATABLE_SCHEMA_VERSION = 5
# The last release whose migrate() still had the v2-v4 steps.
LAST_RELEASE_WITH_PRE_V5_STEPS = "v1.0.0-rc9"


class SchemaVersionError(LcsasError, RuntimeError):
    """Catalog schema is newer than this LCSAS build understands, or
    older than the oldest it migrates (#822)."""


class UnusableRowsError(CatalogError, RuntimeError):
    """Catalog holds rows schema v13 cannot take and no upgrade can repair
    (:func:`lcsas.db.migrate_v13.refuse_unusable_rows`)."""


class WedgedMigrationError(CatalogError, RuntimeError):
    """Catalog holds ``*_old`` leftovers from an interrupted migration."""

# ---------------------------------------------------------------------------
# TIER-1 FROZEN SURFACE  (FMT-05, #961)
# ---------------------------------------------------------------------------
# The heir-path readers are burned onto every META disc and can NEVER be
# patched once written: the tier-1 C reader
# (recovery/src/lcsas-restore/catalog.c) and the Python reader (tier 3,
# python_reader.py, whose catalog queries are in restore/_disc_search.py).
# An older META disc's readers will routinely meet newer data discs, so what
# they read of a disc catalog is FROZEN:
#
#   schema_version : version          (the HIGHEST row is the catalog's
#                                      version; migrate() appends a row)
#   packs          : pack_id, sha256, size_bytes, repo_id
#   volume_packs   : volume_id, pack_id
#   volumes        : volume_id, label, status   (+ the status != 'DESTROYED'
#                    filter, so 'DESTROYED' must remain a valid status value)
#   snapshots      : the table only (tier 1 counts its rows)
#   PRAGMA user_version : the label mark (TIER1_LABEL_MARK_PRAGMA, below)
#
# POLICY: future schema bumps must be ADDITIVE only over this surface — never
# rename, drop, or re-type these tables and columns, never remove 'DESTROYED'
# from the volumes.status CHECK, never use user_version for anything but the
# label mark, and never write DDL the vendored SQLite of tier 1 (3.46.0)
# cannot parse: one entry in sqlite_master it cannot parse makes every table
# unreadable to tier 1.  catalog.c whose version > LCSAS_TIER1_SCHEMA_MAX (5)
# warns and reports query errors distinctly from misses, but already-burned
# binaries can only be protected by writer-side discipline here.
#
# The pin is taken from the readers (#961): tests/unit/
# test_schema_v5_columns_frozen.py prepares every SQL statement in catalog.c
# and in python_reader.py and fails on any table, column or pragma they read
# that is not listed here.  tests/recovery_hardening/
# test_catalogs_across_releases.py runs both readers and `catalog rebuild`
# over the committed disc catalog of each release (tests/fixtures/catalogs/)
# and over synthetic next-version ones.
#
# How a new version is made and rolled out (v11 was, #969; v12, #1183; v13,
# #1334):
# CURRENT_SCHEMA_VERSION goes up by one, the new DDL goes into create_all() and a
# `current < N` step into migrate() that changes the catalog and appends the
# row N (older rows are kept); the frozen surface stays as it is, and that
# release's disc catalog joins tests/fixtures/catalogs/ (until then
# test_catalogs_across_releases.py migrates the last release's catalog).  Old
# META discs keep reading the new data discs, because nothing they read has
# changed: v11 changed volume_copies and added meta_discs, v12 added
# volume_events.disc_id, none of them read; v13 added columns at the end of
# volumes and built packs and snapshots again with checks, with the same
# columns in the same order.
TIER1_FROZEN_SURFACE: dict[str, tuple[str, ...]] = {
    "schema_version": ("version",),
    "packs": ("pack_id", "sha256", "size_bytes", "repo_id"),
    "volume_packs": ("volume_id", "pack_id"),
    "volumes": ("volume_id", "label", "status"),
    "snapshots": (),
}

# Status value the tier-1 DESTROYED filter depends on; must stay in the
# volumes.status CHECK constraint forever.
TIER1_REQUIRED_VOLUME_STATUS = "DESTROYED"

# The label mark (#676): the highest disc label number ever issued, kept in
# the SQLite header field ``PRAGMA user_version`` (db/label_mark.py).  Tier 1
# ranks the catalogs it finds by it (#950), so it means this and nothing else,
# forever.  It is not the schema version (that is schema_version, above).
TIER1_LABEL_MARK_PRAGMA = "user_version"

# Every pragma an heir-path reader runs on a catalog: the label mark, and
# SQLite's own check of the file (which reads no catalog content).
TIER1_FROZEN_PRAGMAS: tuple[str, ...] = (TIER1_LABEL_MARK_PRAGMA, "quick_check")

# ``PRAGMA application_id``: LCSAS leaves it 0 and reads it nowhere.  It is
# unused, so that a later release can claim it deliberately.
CATALOG_APPLICATION_ID = 0

# ---------------------------------------------------------------------------
# DDL Statements
# ---------------------------------------------------------------------------

SQL_CREATE_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

SQL_CREATE_VOLUMES = """
CREATE TABLE IF NOT EXISTS volumes (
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
    verified_at DATETIME,
    iso_sha256  TEXT,
    iso_size_bytes INTEGER,
    deprecated_cause TEXT
                CHECK (deprecated_cause IS NULL
                       OR (status = 'DEPRECATED' AND deprecated_cause IN (
                           'consolidated', 'last-disc-lost'))),
    burn_unknown INTEGER NOT NULL DEFAULT 0 CHECK (burn_unknown IN (0, 1)),
    consolidation_session TEXT
);
"""

# The columns schema v13 adds to volumes and to volume_events (#1334), as
# ALTER TABLE ... ADD COLUMN takes them: the v12 -> v13 step adds them to an
# existing table, and the texts of the two tables end with them.  They come
# last, so no column a restore tier reads moves.
#
# - iso_sha256, iso_size_bytes: the volume's ISO image, once per volume (a
#   volume has one ISO; up to v12 each burn session and each disc had a pair
#   of its own).  NULL while its stage is not finished (#665).
# - deprecated_cause: why a DEPRECATED volume is deprecated (ADR 0003 as
#   amended).  NULL: not known, read as consolidated.
# - burn_unknown: a catalog rebuild could not tell whether the volume was
#   burned (#758).
# - consolidation_session: the burn session the volume is consolidated into,
#   while it is CONSOLIDATING (#677).
# - from_status, to_status: the statuses a status change went between, on
#   the NOTE that records it.
# - from_location: where the disc of a LOCATION_MOVE was before, under that
#   place's name of today ('location rename' and 'location merge' change it
#   as they change every other location; the detail keeps the old name).
#
# Only db/lifecycle.py and db/volume_iso.py write those of volumes.
V13_VOLUME_COLUMNS: tuple[tuple[str, str], ...] = (
    ("iso_sha256", "TEXT"),
    ("iso_size_bytes", "INTEGER"),
    ("deprecated_cause",
     "TEXT CHECK (deprecated_cause IS NULL OR (status = 'DEPRECATED' "
     "AND deprecated_cause IN ('consolidated', 'last-disc-lost')))"),
    ("burn_unknown",
     "INTEGER NOT NULL DEFAULT 0 CHECK (burn_unknown IN (0, 1))"),
    ("consolidation_session", "TEXT"),
)
V13_EVENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("from_status", "TEXT"),
    ("to_status", "TEXT"),
    ("from_location", "TEXT"),
)

# ``status`` has a CHECK since schema v13, which built the table again (up
# to v12 it was checked in Python alone).  ``key_changed_at`` (v13, #1302)
# is when a changed key file was first recorded for the repository (its
# password was changed): discs of volumes made before it may open only with
# the old password.  NULL while no change is recorded.
SQL_CREATE_REPOSITORIES = """
CREATE TABLE IF NOT EXISTS repositories (
    repo_id          TEXT NOT NULL PRIMARY KEY,
    name             TEXT NOT NULL,
    mirror_path      TEXT NOT NULL,
    encryption_key_id TEXT NOT NULL DEFAULT '',
    created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'retired')),
    key_changed_at   DATETIME
);
"""

SQL_CREATE_PACKS = """
CREATE TABLE IF NOT EXISTS packs (
    pack_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT UNIQUE NOT NULL,
    size_bytes  INTEGER NOT NULL,
    repo_id     TEXT NOT NULL,
    is_pruned   INTEGER NOT NULL DEFAULT 0 CHECK (is_pruned IN (0, 1)),
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (repo_id) REFERENCES repositories (repo_id)
);
"""

SQL_CREATE_VOLUME_PACKS = """
CREATE TABLE IF NOT EXISTS volume_packs (
    volume_id   INTEGER NOT NULL,
    pack_id     INTEGER NOT NULL,
    PRIMARY KEY (volume_id, pack_id),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (pack_id)   REFERENCES packs (pack_id)
);
"""

SQL_CREATE_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT NOT NULL PRIMARY KEY CHECK (snapshot_id != ''),
    repo_id     TEXT NOT NULL,
    hostname    TEXT NOT NULL DEFAULT '',
    timestamp   DATETIME,
    paths       TEXT NOT NULL DEFAULT '[]',
    tags        TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (repo_id) REFERENCES repositories (repo_id)
);
"""

SQL_CREATE_LOCATIONS = """
CREATE TABLE IF NOT EXISTS locations (
    name        TEXT NOT NULL PRIMARY KEY,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    description TEXT DEFAULT ''
);
"""

# One row per disc (#969, schema v11): ``id`` is the disc number the
# owner sees, and ``uuid`` names the disc across catalogs, so ``catalog
# rebuild`` merges a disc carried by many disc catalogs once (a master
# rebuilt before v11 numbered its rows afresh, so ``id`` cannot do that).
# Any number of discs of one volume may be recorded at one location: up
# to v10 the table was UNIQUE(volume_id, location), so a second disc
# there could not be recorded and a destroyed disc's row was overwritten
# by the next disc recorded there.  A row is never overwritten by another
# disc.  ``lost`` tells a lost disc (status DESTROYED, whereabouts
# unknown) from one the owner destroyed: the status stays DESTROYED for
# both (ADR 0003, Q38), so older LCSAS builds still read the value.
# The new columns come last, after the v10 ones.
#
# ``retired_at`` and ``reinstated_at`` (schema v13, #1334): when the disc was
# last recorded deprecated, destroyed or lost, and last put back in service,
# as its NOTE events say to people.  Both stay when the other is written.
# The ISO's hash and size are the volume's (``volumes.iso_sha256``).
SQL_CREATE_VOLUME_COPIES = """
CREATE TABLE IF NOT EXISTS volume_copies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id       INTEGER NOT NULL,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    notes           TEXT    NOT NULL DEFAULT '',
    last_verified_at DATETIME,
    media_serial    TEXT    NOT NULL DEFAULT '',
    uuid            TEXT    NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    lost            INTEGER NOT NULL DEFAULT 0 CHECK (lost IN (0, 1)),
    retired_at      DATETIME,
    reinstated_at   DATETIME,
    CHECK (lost = 0 OR status = 'DESTROYED'),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (location) REFERENCES locations (name)
);
"""

# The meta discs the owner has burned and where each is kept (#1009,
# schema v11).  A meta disc is not a volume (CONTEXT.md), so it has no
# row in volumes and none in volume_copies; its label is always
# LCSAS_META.  Status and ``lost`` mean what they mean for a data disc.
# ``lcsas_version`` is the LCSAS that recorded it, which tells the
# generations apart.
SQL_CREATE_META_DISCS = """
CREATE TABLE IF NOT EXISTS meta_discs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    lcsas_version   TEXT    NOT NULL DEFAULT '',
    notes           TEXT    NOT NULL DEFAULT '',
    uuid            TEXT    NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    lost            INTEGER NOT NULL DEFAULT 0 CHECK (lost IN (0, 1)),
    CHECK (lost = 0 OR status = 'DESTROYED'),
    FOREIGN KEY (location) REFERENCES locations (name)
);
"""

# Only that a session was staged, or cleaned, is stored: how far it is in
# between is worked out from its volumes (db/sessions.py, #1216).  Up to v12
# PARTIAL and COMPLETE were valid too.
SQL_CREATE_BURN_SESSIONS = """
CREATE TABLE IF NOT EXISTS burn_sessions (
    session_id  TEXT NOT NULL PRIMARY KEY,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    media_type  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'STAGED'
                CHECK (status IN ('STAGED', 'CLEANED')),
    staging_dir TEXT NOT NULL
);
"""

SQL_CREATE_SESSION_VOLUMES = """
CREATE TABLE IF NOT EXISTS session_volumes (
    session_id  TEXT    NOT NULL,
    volume_id   INTEGER NOT NULL,
    iso_path    TEXT    NOT NULL,
    PRIMARY KEY (session_id, volume_id),
    FOREIGN KEY (session_id) REFERENCES burn_sessions (session_id),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id)
);
"""

# ``disc_id`` (schema v12, #1183): the disc number (``volume_copies.id``)
# of the disc an event is about, when one is known: a disc check (burn,
# ``verify``, a receipt), a disc's fate note, a move.  NULL on every event
# written before v12, and on a check of a disc that was not recorded (a
# burn whose read-back failed).  Added by ADD COLUMN, so it comes last,
# and it has no FOREIGN KEY: a table that refers to volume_copies would
# make the next rebuild of volume_copies (the v11 step's way) point it at
# the renamed copy (#822), and ``catalog rebuild`` maps it through each
# disc's uuid itself.
#
# Event types no command writes: ``ECC_REPAIR`` (meant for a repair of a
# disc's sectors, which no command records) stays a valid value, as
# dropping it would rebuild the table and refuse catalogs that hold it.
# ``CONDITION_CHECK`` is an ISO image check (``verify --iso``) since
# v12: it never counts as a disc's verify result.
SQL_CREATE_VOLUME_EVENTS = """
CREATE TABLE IF NOT EXISTS volume_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id   INTEGER NOT NULL,
    event_type  TEXT NOT NULL CHECK(event_type IN (
        'VERIFY_PASS', 'VERIFY_FAIL', 'VERIFY_FAIL_REBURN', 'ECC_REPAIR',
        'LOCATION_MOVE', 'CONDITION_CHECK', 'NOTE',
        'BURN_RECEIPT_IMPORTED')),
    event_date  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    location    TEXT,
    detail      TEXT NOT NULL DEFAULT '',
    disc_id     INTEGER,
    from_status TEXT,
    to_status   TEXT,
    from_location TEXT,
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (location)  REFERENCES locations (name)
);
"""

# Durable record of a `lcsas password split`: the K/N actually performed and the
# SLIP-0039 identifier of that split (KEY-08).  Disc share instructions are
# derived from this row when present, and the burn pipeline aborts if the
# config's split/K/N disagrees with it — so heir-facing instructions can
# never silently drift away from the split that was really done.
SQL_CREATE_KEY_ESCROW = """
CREATE TABLE IF NOT EXISTS key_escrow (
    repo_id    TEXT NOT NULL PRIMARY KEY,
    threshold  INTEGER NOT NULL,
    shares     INTEGER NOT NULL,
    slip39_id  INTEGER NOT NULL,
    split_at   DATETIME NOT NULL,
    CHECK (threshold BETWEEN 1 AND shares)
);
"""

# ---------------------------------------------------------------------------
# Indices
# ---------------------------------------------------------------------------

SQL_CREATE_INDICES = [
    # packs.sha256 UNIQUE already creates an implicit index — no idx_packs_sha256 needed.
    "CREATE INDEX IF NOT EXISTS idx_packs_repo_id ON packs (repo_id);",
    "CREATE INDEX IF NOT EXISTS idx_packs_is_pruned ON packs (is_pruned);",
    # volume_packs PK (volume_id, pack_id) already indexes volume_id — only pack_id needs one.
    "CREATE INDEX IF NOT EXISTS idx_volume_packs_pack_id ON volume_packs (pack_id);",
    "CREATE INDEX IF NOT EXISTS idx_volumes_status ON volumes (status);",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_repo_id ON snapshots (repo_id);",
    "CREATE INDEX IF NOT EXISTS idx_volume_copies_volume_id ON volume_copies (volume_id);",
    "CREATE INDEX IF NOT EXISTS idx_volume_copies_location ON volume_copies (location);",
    "CREATE INDEX IF NOT EXISTS idx_session_volumes_session ON session_volumes (session_id);",
    "CREATE INDEX IF NOT EXISTS idx_volume_events_volume ON volume_events (volume_id);",
    "CREATE INDEX IF NOT EXISTS idx_volume_events_type ON volume_events (event_type);",
    "CREATE INDEX IF NOT EXISTS idx_volume_events_date ON volume_events (event_date);",
]

# Indexes on the v11 columns.  create_all() makes them after migrate(),
# because a v10 catalog's volume_copies has no uuid until the v11 step.
SQL_CREATE_INDICES_V11 = [
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_volume_copies_uuid ON volume_copies (uuid);",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_meta_discs_uuid ON meta_discs (uuid);",
    "CREATE INDEX IF NOT EXISTS idx_meta_discs_location ON meta_discs (location);",
]


def detect_wedged_migration(conn: sqlite3.Connection) -> list[str]:
    """Return leftover ``*_old`` table names from an interrupted migration.

    The table-recreating migrations (v4→v5 on ``volumes``, removed in
    #822 but run by older builds; v5→v6 on ``volume_events``) rename the
    live table to ``<name>_old`` while rebuilding it.  Post-FMA-07 the
    whole rebuild is one transaction, so a leftover can only come from a
    pre-fix crash — and the original rows are intact inside the
    ``*_old`` table.
    """
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name LIKE '%\\_old' ESCAPE '\\' "
        "ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _refuse_wedged(conn: sqlite3.Connection) -> None:
    """Raise if the catalog was wedged by an interrupted migration."""
    leftovers = detect_wedged_migration(conn)
    if leftovers:
        names = ", ".join(leftovers)
        raise WedgedMigrationError(
            f"Catalog contains leftover table(s) {names} from an "
            "interrupted schema migration. Do NOT continue. Restore the "
            "catalog from backup, or repair it by hand: the original data "
            f"is intact in {names}. "
            "See docs/RUNBOOK_migration_recovery.md."
        )


def refuse_too_old(conn: sqlite3.Connection) -> None:
    """Raise if the catalog is older than this build migrates (#822).

    Version 0 is an uninitialized catalog, which ``create_all`` creates.
    """
    version = get_schema_version(conn)
    if 0 < version < MIN_MIGRATABLE_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Catalog schema is v{version}. This LCSAS build migrates "
            f"catalogs from schema v{MIN_MIGRATABLE_SCHEMA_VERSION} on. "
            f"LCSAS {LAST_RELEASE_WITH_PRE_V5_STEPS} is the last release "
            f"that can migrate a v{version} catalog. Nothing was changed.",
            recovery_hint=(
                f"The {LAST_RELEASE_WITH_PRE_V5_STEPS} migration can leave "
                "foreign keys pointing at a dropped table 'volumes_old' "
                "(issue #822). Check the result with: sqlite3 <catalog> "
                "'PRAGMA foreign_key_check'"
            ),
        )


def create_all(conn: sqlite3.Connection) -> None:
    """Create all tables and indices. Idempotent (IF NOT EXISTS).

    Refuses wedged catalogs (leftover ``*_old`` tables) before creating
    anything, so an interrupted pre-FMA-07 migration is never masked by
    recreating empty shadow tables over the renamed originals.  Refuses
    catalogs older than ``MIN_MIGRATABLE_SCHEMA_VERSION`` the same way,
    before any table is added (#822).
    """
    _refuse_wedged(conn)
    refuse_too_old(conn)
    cursor = conn.cursor()

    cursor.execute(SQL_CREATE_SCHEMA_VERSION)
    cursor.execute(SQL_CREATE_VOLUMES)
    cursor.execute(SQL_CREATE_REPOSITORIES)
    cursor.execute(SQL_CREATE_PACKS)
    cursor.execute(SQL_CREATE_VOLUME_PACKS)
    cursor.execute(SQL_CREATE_SNAPSHOTS)
    cursor.execute(SQL_CREATE_LOCATIONS)
    cursor.execute(SQL_CREATE_VOLUME_COPIES)
    cursor.execute(SQL_CREATE_BURN_SESSIONS)
    cursor.execute(SQL_CREATE_SESSION_VOLUMES)
    cursor.execute(SQL_CREATE_VOLUME_EVENTS)
    cursor.execute(SQL_CREATE_KEY_ESCROW)
    cursor.execute(SQL_CREATE_META_DISCS)

    for idx_sql in SQL_CREATE_INDICES:
        cursor.execute(idx_sql)

    # Record schema version (only if table is empty)
    cursor.execute("SELECT COUNT(*) FROM schema_version")
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (CURRENT_SCHEMA_VERSION,),
        )

    conn.commit()

    # Apply pending migrations: production reaches create_all only via
    # ensure_schema (FMA-02), but keep migrate() here too so any direct
    # caller still upgrades long-lived catalogs.
    # No-op on freshly created catalogs (version is already current).
    migrate(conn)
    for idx_sql in SQL_CREATE_INDICES_V11:
        conn.execute(idx_sql)
    conn.commit()


def _is_readonly(conn: sqlite3.Connection) -> bool:
    """True when *conn* cannot write the main database.

    Catches ``PRAGMA query_only`` connections, ``mode=ro`` URI opens,
    and read-only files/mounts (disc catalogs live on ISO9660).  A
    ``BEGIN IMMEDIATE`` alone is not enough — SQLite defers the actual
    write attempt — so a zero-row UPDATE forces the readonly error.

    Only SQLite's "readonly" errors mean read-only.  Any other failure is
    raised (#1093): "database is locked", when another process held the
    write lock past the busy timeout, used to count as read-only, so
    ``ensure_schema`` skipped the migration of a writable catalog and
    later writes to its new columns failed.
    """
    row = conn.execute("PRAGMA query_only").fetchone()
    if row is not None and row[0]:
        return True
    if conn.in_transaction:
        # An open transaction proves a writable connection (and BEGIN
        # would fail with "within a transaction" — not a readonly signal).
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "readonly" in str(exc).lower():
            return True
        raise
    try:
        conn.execute("UPDATE schema_version SET version = version WHERE 0")
    except sqlite3.OperationalError as exc:
        # "no such table" on an uninitialized catalog is not a readonly signal.
        return "readonly" in str(exc).lower()
    finally:
        conn.execute("ROLLBACK")
    return False


def _save_before_upgrade(conn: sqlite3.Connection, version: int) -> None:
    """Copy an older writable catalog beside itself, then say so, before
    it is upgraded (#1203).

    The upgrade is one way: an LCSAS older than this build refuses the
    result (#969).  So the catalog as it was is saved first, under the
    catalog lock the caller holds, and the owner is told where, before
    anything changes.  A catalog this build refuses to migrate (too old,
    wedged, or with rows no upgrade can repair) is refused here first, so
    it gets no copy.  When the copy
    cannot be made, :class:`~lcsas.db.backup.CatalogBackupError` is
    raised and the catalog is not touched.
    """
    from lcsas.db.backup import save_before_upgrade
    from lcsas.db.migrate_v13 import refuse_unusable_rows

    _refuse_wedged(conn)
    refuse_too_old(conn)
    refuse_unusable_rows(conn)
    saved = save_before_upgrade(conn, version, CURRENT_SCHEMA_VERSION)
    kept = (f" A copy of it as it is now is saved at {saved}; an older "
            "LCSAS can still open that copy." if saved is not None else "")
    # #969: the owner learns the catalog moves on, and that an older
    # LCSAS (an older install, an older drill kit) refuses it afterwards.
    _logger.warning(
        "Upgrading the catalog from schema v%d to v%d. An LCSAS older "
        "than this build cannot open it afterwards.%s",
        version, CURRENT_SCHEMA_VERSION, kept,
    )


def ensure_schema(conn: sqlite3.Connection) -> int:
    """Create-or-migrate the catalog schema; refuse future schemas.

    The ONLY schema entry point production code should call (FMA-02).
    Returns the catalog's schema version after the call:
    ``CURRENT_SCHEMA_VERSION`` on writable catalogs (created or migrated
    in place), or the existing older version on read-only catalogs —
    disc catalogs are opened from read-only ISO9660 mounts and must
    never be migrated in place; reader code tolerates
    old shapes (compat mode).

    The caller holds the catalog lock exclusive: an older catalog file is
    copied beside itself before it is migrated
    (``<catalog>.v<old>-before-upgrade``, :func:`_save_before_upgrade`,
    #1203), and is not migrated when that copy fails.
    """
    version = get_schema_version(conn)
    if version > CURRENT_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Catalog schema is v{version}, but this LCSAS build understands "
            f"up to v{CURRENT_SCHEMA_VERSION}. Use a newer LCSAS to open this "
            f"catalog (writing with this build could corrupt it)."
        )
    if _is_readonly(conn):
        if version < CURRENT_SCHEMA_VERSION:
            _logger.warning(
                "Catalog is v%d (read-only) — running in compat mode "
                "without migrating to v%d.",
                version, CURRENT_SCHEMA_VERSION,
            )
        return version
    if 0 < version < CURRENT_SCHEMA_VERSION:
        _save_before_upgrade(conn, version)
    counted = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'"
    ).fetchone() is not None
    create_all(conn)  # runs migrate() on the writable catalog
    if counted and version < CURRENT_SCHEMA_VERSION:
        # Building a table again drops its statistics (#1225).
        from lcsas.db.connection import refresh_statistics
        refresh_statistics(conn)
    # #1094: a catalog from before the label mark (#676) gets one from its
    # labels.  Not a schema change: the header field only.
    from lcsas.db.label_mark import seed_label_high_water
    seed_label_high_water(conn)
    return CURRENT_SCHEMA_VERSION


def migrate(
    conn: sqlite3.Connection, say: Callable[[str], None] | None = None,
) -> int:
    """Apply any pending schema migrations.  Returns the new version.

    *say* gets one sentence for each row the v13 step repairs, and for
    each view, trigger or index of the owner's that no longer fits; None
    logs it as a warning.

    This is safe to call on freshly-created catalogs (``create_all``
    already writes the latest version — nothing to migrate).  It is
    also safe to call on read-only disc catalogs;
    ``ALTER TABLE … ADD COLUMN`` uses ``IF NOT EXISTS``-style safety
    via a column-existence check first.

    Crash-atomicity (FMA-07): the connection is switched to true
    autocommit (``isolation_level = None``) so Python's legacy DML
    handling can never pre-commit mid-step, and every version step runs
    inside an explicit ``BEGIN IMMEDIATE`` … ``COMMIT``.  SQLite DDL is
    fully transactional, so a crash anywhere inside a step rolls the
    whole step back to a consistent pre-step catalog.  New migrations
    MUST follow the same template.  ``executescript`` is forbidden here
    (it implicitly commits any open transaction).

    A step that recreates a table which other tables reference must
    build the new table under another name, copy the rows, drop the old
    table and rename the new one into place.  Renaming the live table
    first makes SQLite point the other tables' foreign keys at the
    renamed copy, which is then dropped (#822).  It also sets aside what
    an owner added to the catalog, and puts it back
    (:mod:`lcsas.db.owner_objects`, #1334).

    Catalogs older than ``MIN_MIGRATABLE_SCHEMA_VERSION`` are refused
    with :class:`SchemaVersionError` before anything is changed (#822),
    and so is one with a row that no step can repair
    (:class:`UnusableRowsError`, #1334).
    """
    from lcsas.db import migrate_v13, owner_objects

    say = say or _logger.warning
    _refuse_wedged(conn)
    refuse_too_old(conn)
    current = get_schema_version(conn)
    if current >= CURRENT_SCHEMA_VERSION:
        return current
    migrate_v13.refuse_unusable_rows(conn)

    prior_isolation = conn.isolation_level
    conn.isolation_level = None  # commits any pending transaction
    cursor = conn.cursor()
    fk_off = False
    try:
        # v5 → v6: widen volume_events.event_type CHECK to include
        # 'BURN_RECEIPT_IMPORTED'. SQLite cannot alter CHECK constraints —
        # the table must be recreated. No data shape changes.  Renaming
        # the live table is safe here only because no table references
        # volume_events (see the docstring, #822).
        if current < 6:
            conn.execute("PRAGMA foreign_keys=OFF")
            fk_off = True
            cursor.execute("BEGIN IMMEDIATE")
            added = owner_objects.set_aside(conn)
            cursor.execute("ALTER TABLE volume_events RENAME TO volume_events_old")
            cursor.execute(SQL_CREATE_VOLUME_EVENTS_V12)
            cursor.execute(
                "INSERT INTO volume_events "
                "(event_id, volume_id, event_type, event_date, location, detail) "
                "SELECT event_id, volume_id, event_type, event_date, location, detail "
                "FROM volume_events_old"
            )
            cursor.execute("DROP TABLE volume_events_old")
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_volume_events_volume "
                "ON volume_events (volume_id);",
                "CREATE INDEX IF NOT EXISTS idx_volume_events_type "
                "ON volume_events (event_type);",
                "CREATE INDEX IF NOT EXISTS idx_volume_events_date "
                "ON volume_events (event_date);",
            ):
                cursor.execute(idx_sql)
            owner_objects.put_back(conn, added, say)
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (6,),
            )
            cursor.execute("COMMIT")
            conn.execute("PRAGMA foreign_keys=ON")
            fk_off = False

        # v6 → v7: session_volumes.iso_size_bytes — the post-ECC ISO byte
        # length, required to device-hash exactly the burned image after the
        # ISO file itself has been cleaned up (BURN-04).  Nullable single
        # ALTER, mirroring the v3→v4 pattern; pre-upgrade rows stay NULL.
        if current < 7:
            cursor.execute("BEGIN IMMEDIATE")
            tables = {
                r[0] for r in cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "session_volumes" not in tables:
                # Partial legacy catalogs (pre-session era): create fresh
                # with the column already present.
                cursor.execute(SQL_CREATE_SESSION_VOLUMES_V12)
            else:
                cols = {
                    r[1] for r in cursor.execute(
                        "PRAGMA table_info(session_volumes)"
                    ).fetchall()
                }
                if "iso_size_bytes" not in cols:
                    cursor.execute(
                        "ALTER TABLE session_volumes ADD COLUMN iso_size_bytes INTEGER"
                    )
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (7,),
            )
            cursor.execute("COMMIT")

        # v7 → v8: volume_copies.iso_size_bytes — the same post-ECC byte
        # length on the per-disc row (one per location), so device
        # verification still has a length after a receipt import or a catalog
        # rebuild from discs (session_volumes is not merged by rebuild)
        # (FMA-03).
        if current < 8:
            cursor.execute("BEGIN IMMEDIATE")
            tables = {
                r[0] for r in cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "volume_copies" not in tables:
                cursor.execute(SQL_CREATE_VOLUME_COPIES_V12)
            else:
                cols = {
                    r[1] for r in cursor.execute(
                        "PRAGMA table_info(volume_copies)"
                    ).fetchall()
                }
                if "iso_size_bytes" not in cols:
                    cursor.execute(
                        "ALTER TABLE volume_copies ADD COLUMN iso_size_bytes INTEGER"
                    )
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (8,),
            )
            cursor.execute("COMMIT")

        # v8 → v9: key_escrow — the durable record of a `lcsas password split`
        # (KEY-08).  Additive bare CREATE TABLE, no data movement; pre-upgrade
        # catalogs simply gain an empty table.  Restore-side readers (the
        # tier-1 C reader, the tier-3 Python reader) never touch it, and
        # rebuild.py probes sqlite_master before merging any table, so v≤8
        # disc catalogs that lack it are unaffected.
        if current < 9:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(SQL_CREATE_KEY_ESCROW_V12)
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (9,),
            )
            cursor.execute("COMMIT")

        # v9 → v10: repositories.status — an explicit 'retired' marker so a
        # catalog row whose mirror is legitimately gone forever can be told
        # apart from one that is merely unmounted right now (#437).  Every
        # pre-upgrade repository becomes 'active', which is exactly today's
        # semantics.  Additive plain ADD COLUMN with a *constant* default
        # (a non-constant default such as CURRENT_TIMESTAMP is rejected by
        # SQLite), no data movement, and no CHECK — see the note above
        # SQL_CREATE_REPOSITORIES.  Restore-side readers (the tier-1 C reader,
        # the tier-3 Python reader) never query `repositories`, so v≤9 disc
        # catalogs are unaffected, and rebuild.py merges the table by
        # explicit column name rather than positionally.
        if current < 10:
            cursor.execute("BEGIN IMMEDIATE")
            tables = {
                r[0] for r in cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "repositories" not in tables:
                # Partial legacy catalogs (and migration-unit fixtures that
                # carry only the tables a given step touches): create fresh
                # with the column already present.
                cursor.execute(SQL_CREATE_REPOSITORIES_V12)
            else:
                cols = {
                    r[1] for r in cursor.execute(
                        "PRAGMA table_info(repositories)"
                    ).fetchall()
                }
                if "status" not in cols:
                    cursor.execute(
                        "ALTER TABLE repositories ADD COLUMN "
                        "status TEXT NOT NULL DEFAULT 'active'"
                    )
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (10,),
            )
            cursor.execute("COMMIT")

        # v10 → v11: a disc has its own row (#969).  volume_copies loses
        # UNIQUE(volume_id, location) and gains ``uuid`` (the disc's name
        # across catalogs) and ``lost``; the table meta_discs is added
        # (#1009).  SQLite cannot drop a constraint, so the table is
        # rebuilt: the new one is made under another name, every row is
        # copied with its id, the old one is dropped and the new one
        # renamed into place (the order #822 requires; no table refers to
        # volume_copies).  The AUTOINCREMENT counter is carried over, so
        # a disc number is never used twice.  ``lost`` is set from the
        # newest per-disc NOTE at the disc's location, which up to v10
        # was the only record of a lost disc (Q38): one row per
        # (volume, location) makes that unambiguous here.  Foreign keys
        # are off for the copy, as in the v5 → v6 step, so a catalog
        # carrying an old dangling reference keeps its rows as they are.
        if current < 11:
            fk_off = True
            _migrate_v10_to_v11(conn, cursor, say)
            fk_off = False

        # v11 → v12: volume_events.disc_id, the disc an event is about
        # (#1183, owner decision 2026-12-14).  Nullable plain ADD COLUMN,
        # no table rebuild and no data movement: every older event keeps
        # NULL, which the readers take as "the disc is not named" and
        # match as before (by location).  No restore tier reads
        # volume_events, so v≤11 disc catalogs are unaffected, and
        # rebuild.py merges the column only from a catalog that has it.
        if current < 12:
            cursor.execute("BEGIN IMMEDIATE")
            tables = {
                r[0] for r in cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "volume_events" not in tables:
                # Partial legacy catalogs and migration-unit fixtures.
                cursor.execute(SQL_CREATE_VOLUME_EVENTS_V12)
            else:
                cols = {
                    r[1] for r in cursor.execute(
                        "PRAGMA table_info(volume_events)"
                    ).fetchall()
                }
                if "disc_id" not in cols:
                    cursor.execute(
                        "ALTER TABLE volume_events ADD COLUMN disc_id INTEGER"
                    )
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (12,),
            )
            cursor.execute("COMMIT")

        # v12 → v13: what the code assumed or read from the text of a note
        # is stored and checked (#1334; #1226; #1302).  One transaction;
        # see db/migrate_v13.py.
        if current < 13:
            conn.execute("PRAGMA foreign_keys=OFF")
            fk_off = True
            cursor.execute("BEGIN IMMEDIATE")
            migrate_v13.step(conn, say)
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (13,),
            )
            cursor.execute("COMMIT")
            conn.execute("PRAGMA foreign_keys=ON")
            fk_off = False
    except BaseException:
        # A failed step must leave the catalog exactly as it was before
        # the step: roll back the open block and restore FK enforcement.
        if conn.in_transaction:
            conn.rollback()
        if fk_off:
            conn.execute("PRAGMA foreign_keys=ON")
        raise
    finally:
        conn.isolation_level = prior_isolation

    return CURRENT_SCHEMA_VERSION


# Sets ``lost`` on a v10 disc row from the per-disc NOTE ``lcsas disc
# destroy --lost`` wrote (db/volume_copies.py, _disc_fate_prefix): the
# newest ``disc at <a location> recorded as <fate>`` at the disc's
# location says ``lost``.  The note is found by its location column, which
# ``location rename`` and ``location merge`` move with the disc.  Its text
# keeps the old name, so a match on the text called a lost disc destroyed
# once its location was renamed (#1216).  Only the v10 -> v11 step uses it.
_V10_LOST_FATE_SQL = """
    UPDATE volume_copies SET lost = 1
    WHERE status = 'DESTROYED' AND (
        SELECT e.detail LIKE 'disc at % recorded as lost%'
        FROM volume_events e
        WHERE e.volume_id = volume_copies.volume_id
          AND e.event_type = 'NOTE'
          AND e.location = volume_copies.location
          AND e.detail LIKE 'disc at % recorded as %'
        ORDER BY julianday(e.event_date) DESC, e.event_id DESC
        LIMIT 1
    ) = 1
"""

# The v10 columns of volume_copies, copied as they are by the v11 step.
_V10_COPY_COLUMNS = (
    "id", "volume_id", "location", "status", "burn_date", "notes",
    "iso_sha256", "iso_size_bytes", "last_verified_at", "media_serial",
)


def _migrate_v10_to_v11(
    conn: sqlite3.Connection, cursor: sqlite3.Cursor,
    say: Callable[[str], None],
) -> None:
    """The v10 → v11 step of :func:`migrate` (see the comment there).

    Turns foreign keys off for the copy and back on after COMMIT; on a
    failure :func:`migrate` rolls back and turns them on again."""
    from lcsas.db import owner_objects

    conn.execute("PRAGMA foreign_keys=OFF")
    cursor.execute("BEGIN IMMEDIATE")
    added = owner_objects.set_aside(conn)
    tables = {
        r[0] for r in cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "volume_copies" not in tables:
        # Partial legacy catalogs and migration-unit fixtures.
        cursor.execute(SQL_CREATE_VOLUME_COPIES_V12)
    else:
        cols = {
            str(r[1]) for r in cursor.execute(
                "PRAGMA table_info(volume_copies)"
            ).fetchall()
        }
        seq_row = (
            cursor.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'volume_copies'"
            ).fetchone()
            if "sqlite_sequence" in tables else None
        )
        cursor.execute(SQL_CREATE_VOLUME_COPIES_V12.replace(
            "volume_copies (", "volume_copies_v11 (", 1))
        # A column an old partial catalog lacks is left to its default.
        names = ", ".join(c for c in _V10_COPY_COLUMNS if c in cols)
        cursor.execute(
            f"INSERT INTO volume_copies_v11 ({names}) "
            f"SELECT {names} FROM volume_copies ORDER BY id"
        )
        cursor.execute("DROP TABLE volume_copies")
        cursor.execute("ALTER TABLE volume_copies_v11 RENAME TO volume_copies")
        if seq_row is not None:
            cursor.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) "
                "WHERE name = 'volume_copies'",
                (int(seq_row[0]),),
            )
        if "volume_events" in tables:
            cursor.execute(_V10_LOST_FATE_SQL)
    cursor.execute(SQL_CREATE_META_DISCS_V12)
    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_volume_copies_volume_id "
        "ON volume_copies (volume_id);",
        "CREATE INDEX IF NOT EXISTS idx_volume_copies_location "
        "ON volume_copies (location);",
        *SQL_CREATE_INDICES_V11,
    ):
        cursor.execute(idx_sql)
    owner_objects.put_back(conn, added, say)
    cursor.execute("INSERT INTO schema_version (version) VALUES (?)", (11,))
    cursor.execute("COMMIT")
    conn.execute("PRAGMA foreign_keys=ON")


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Return the current schema version, or 0 if uninitialized."""
    try:
        cursor = conn.execute(
            "SELECT MAX(version) FROM schema_version"
        )
        row = cursor.fetchone()
        return row[0] if row and row[0] is not None else 0
    except sqlite3.OperationalError:
        return 0
