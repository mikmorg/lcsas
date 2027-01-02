"""SQLite schema definitions for the LCSAS archive catalog."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from lcsas.exceptions import LcsasError

_logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 13

#: The tables ``ANALYZE`` writes
#: (:func:`~lcsas.db.connection.refresh_statistics`).  They hold no record of the archive: a
#: disc catalog is written without them, and a catalog that holds nothing
#: else is empty.
STATISTICS_TABLES = ("sqlite_stat1", "sqlite_stat4")

# The oldest catalog schema this build opens (#822, #1356): that of the
# oldest release it supports.  That release upgrades every older catalog,
# so the steps for those are not kept here (they were, up to that release:
# 'git show v1.0.0-rc18:src/lcsas/db/schema.py').
MIN_MIGRATABLE_SCHEMA_VERSION = 13
OLDEST_SUPPORTED_RELEASE = "v1.0.0-rc18"


class SchemaVersionError(LcsasError, RuntimeError):
    """Catalog schema is newer than this LCSAS build understands, or
    older than the oldest it opens (#822)."""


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
# How a new version is made and rolled out: CURRENT_SCHEMA_VERSION goes up
# by one, the new DDL goes into create_all(), and a step that changes an
# older catalog goes into MIGRATION_STEPS, by migrate(); the frozen surface
# stays as it is, and that release's disc catalog joins
# tests/fixtures/catalogs/.  Old META discs keep reading the new data discs,
# because nothing they read has changed: a new column comes last in its
# table, and a table built again keeps its columns in their order.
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

# Of volumes:
# - iso_sha256, iso_size_bytes: the volume's ISO image, once per volume (a
#   volume has one ISO).  NULL while its stage is not finished (#665).
# - deprecated_cause: why a DEPRECATED volume is deprecated (ADR 0003 as
#   amended).  NULL: not known, read as consolidated.
# - burn_unknown: a catalog rebuild could not tell whether the volume was
#   burned (#758).
# - consolidation_session: the burn session the volume is consolidated into,
#   while it is CONSOLIDATING (#677).
#
# Only db/lifecycle.py and db/volume_iso.py write these.

# ``key_changed_at`` (#1302) is when a changed key file was first recorded
# for the repository (its password was changed): discs of volumes made
# before it may open only with the old password.  NULL while no change is
# recorded.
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

# One row per disc (#969): ``id`` is the disc number the owner sees, and
# ``uuid`` names the disc across catalogs, so ``catalog rebuild`` merges a
# disc carried by many disc catalogs once.  Any number of discs of one
# volume may be recorded at one location, and a row is never overwritten by
# another disc.  ``lost`` tells a lost disc (status DESTROYED, whereabouts
# unknown) from one the owner destroyed: the status is DESTROYED for both
# (ADR 0003, Q38).
#
# ``retired_at`` and ``reinstated_at`` (#1334): when the disc was last
# recorded deprecated, destroyed or lost, and last put back in service, as
# its NOTE events say to people.  Both stay when the other is written.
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

# The meta discs the owner has burned and where each is kept (#1009).
# A meta disc is not a volume (CONTEXT.md), so it has no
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
# between is worked out from its volumes (db/sessions.py, #1216).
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

# ``disc_id`` (#1183): the disc number (``volume_copies.id``) of the disc an
# event is about, when one is known: a disc check (burn, ``verify``, a
# receipt), a disc's fate note, a move.  NULL on a check of a disc that was
# not recorded (a burn whose read-back failed).  It has no FOREIGN KEY: a
# table that refers to volume_copies would make a rebuild of volume_copies
# point it at the renamed copy (#822), and ``catalog rebuild`` maps it
# through each disc's uuid itself.
#
# ``from_status``, ``to_status``: the statuses a status change went between,
# on the NOTE that records it.  ``from_location``: where the disc of a
# LOCATION_MOVE was before, under that place's name of today ('location
# rename' and 'location merge' change it as they change every other
# location; the detail keeps the old name).
#
# Event types no command writes: ``ECC_REPAIR`` (meant for a repair of a
# disc's sectors, which no command records) stays a valid value, as
# dropping it would rebuild the table and refuse catalogs that hold it.
# ``CONDITION_CHECK`` is an ISO image check (``verify --iso``): it never
# counts as a disc's verify result.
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
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_volume_copies_uuid ON volume_copies (uuid);",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_meta_discs_uuid ON meta_discs (uuid);",
    "CREATE INDEX IF NOT EXISTS idx_meta_discs_location ON meta_discs (location);",
]


def too_old_text(version: int, what: str = "The catalog") -> str:
    """Why a catalog of schema *version* is refused: this LCSAS has no step
    that upgrades it."""
    return (
        f"{what} is schema v{version}. This LCSAS opens catalogs made by "
        f"LCSAS {OLDEST_SUPPORTED_RELEASE} or newer (schema "
        f"v{MIN_MIGRATABLE_SCHEMA_VERSION} on)."
    )


def refuse_too_old(conn: sqlite3.Connection) -> None:
    """Raise if the catalog is older than this build opens (#822).

    Version 0 is an uninitialized catalog, which ``create_all`` creates.
    """
    version = get_schema_version(conn)
    if 0 < version < MIN_MIGRATABLE_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"{too_old_text(version)} Nothing was changed.",
            recovery_hint=(
                f"LCSAS {OLDEST_SUPPORTED_RELEASE} upgrades older catalogs. "
                "Run 'lcsas scan' with that release once, then use this "
                "LCSAS. A restore from discs needs none of this: "
                "restore.sh on the meta disc reads their catalogs too."
            ),
        )


def create_all(conn: sqlite3.Connection) -> None:
    """Create all tables and indices. Idempotent (IF NOT EXISTS).

    Refuses a catalog older than ``MIN_MIGRATABLE_SCHEMA_VERSION`` before
    any table is added (#822).
    """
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
    # The indices come after it: one may be on a column a step adds.
    migrate(conn)
    for idx_sql in SQL_CREATE_INDICES:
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
    anything changes.  When the copy cannot be made, :class:`~lcsas.db.backup.CatalogBackupError` is
    raised and the catalog is not touched.
    """
    from lcsas.db.backup import save_before_upgrade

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
    """Create-or-migrate the catalog schema; refuse a newer schema, and
    one too old (:func:`refuse_too_old`).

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
    refuse_too_old(conn)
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
    # #1094: a catalog that has labels but no label mark gets one from
    # them.  Not a schema change: the header field only.
    from lcsas.db.label_mark import seed_label_high_water
    seed_label_high_water(conn)
    return CURRENT_SCHEMA_VERSION


#: What brings a catalog to each schema version: version N's function
#: changes a catalog of version N-1.  Empty while
#: ``MIN_MIGRATABLE_SCHEMA_VERSION`` is the current version.  v14's goes
#: here, as ``{14: _to_v14}`` (see :func:`migrate` for what a step may do).
MIGRATION_STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {}


def migrate(conn: sqlite3.Connection) -> int:
    """Apply any pending schema migrations.  Returns the new version.

    This is safe to call on freshly-created catalogs (``create_all``
    already writes the latest version — nothing to migrate).

    Crash-atomicity (FMA-07): the connection is switched to true
    autocommit (``isolation_level = None``) so Python's legacy DML
    handling can never pre-commit mid-step, and every step of
    ``MIGRATION_STEPS`` runs with the row it adds to ``schema_version``
    inside one explicit ``BEGIN IMMEDIATE`` … ``COMMIT``.  SQLite DDL is
    fully transactional, so a crash anywhere inside a step rolls the
    whole step back to a consistent pre-step catalog.  A step must not
    commit, and ``executescript`` is forbidden in it (it implicitly
    commits any open transaction).  Foreign keys are off while it runs.

    A step that recreates a table which other tables reference must
    build the new table under another name, copy the rows, drop the old
    table and rename the new one into place.  Renaming the live table
    first makes SQLite point the other tables' foreign keys at the
    renamed copy, which is then dropped (#822).  It must also set aside
    the views, triggers and indices an owner added to the catalog, and
    put them back (#1334): the v13 step did both, in
    ``src/lcsas/db/migrate_v13.py`` and ``owner_objects.py`` of
    v1.0.0-rc18.

    Catalogs older than ``MIN_MIGRATABLE_SCHEMA_VERSION`` are refused
    with :class:`SchemaVersionError` before anything is changed (#822).
    """
    refuse_too_old(conn)
    current = get_schema_version(conn)
    if current >= CURRENT_SCHEMA_VERSION:
        return current

    prior_isolation = conn.isolation_level
    conn.isolation_level = None  # commits any pending transaction
    foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        for version in range(current + 1, CURRENT_SCHEMA_VERSION + 1):
            conn.execute("BEGIN IMMEDIATE")
            MIGRATION_STEPS[version](conn)
            conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
        conn.isolation_level = prior_isolation
    return CURRENT_SCHEMA_VERSION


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
