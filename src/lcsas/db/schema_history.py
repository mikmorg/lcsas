"""The table texts older schema versions had, frozen (#1334).

The older steps of :func:`lcsas.db.schema.migrate` create a table that a
partial catalog lacks, or build one again, with the text the table had
when the step was written.  They use the texts here, not the ``SQL_CREATE_*``
constants of ``schema.py``, so a new schema version never changes what an
older step makes.  Never edit a text here; a new version adds one when it
changes a table that an older step creates.
"""

from __future__ import annotations

# volume_copies up to v10: one row per (volume, location).
SQL_CREATE_VOLUME_COPIES_V10 = """
CREATE TABLE IF NOT EXISTS volume_copies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id       INTEGER NOT NULL,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    notes           TEXT    DEFAULT '',
    iso_sha256      TEXT,
    iso_size_bytes  INTEGER,
    last_verified_at DATETIME,
    media_serial    TEXT    NOT NULL DEFAULT '',
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (location) REFERENCES locations (name),
    UNIQUE(volume_id, location)
);
"""

# volume_copies of v11 and v12.
SQL_CREATE_VOLUME_COPIES_V12 = """
CREATE TABLE IF NOT EXISTS volume_copies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id       INTEGER NOT NULL,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    notes           TEXT    DEFAULT '',
    iso_sha256      TEXT,
    iso_size_bytes  INTEGER,
    last_verified_at DATETIME,
    media_serial    TEXT    NOT NULL DEFAULT '',
    uuid            TEXT    NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    lost            INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (location) REFERENCES locations (name)
);
"""

# meta_discs of v11 and v12.
SQL_CREATE_META_DISCS_V12 = """
CREATE TABLE IF NOT EXISTS meta_discs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    location        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'DEPRECATED', 'DESTROYED')),
    burn_date       TEXT    NOT NULL,
    lcsas_version   TEXT    NOT NULL DEFAULT '',
    notes           TEXT    NOT NULL DEFAULT '',
    uuid            TEXT    NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    lost            INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (location) REFERENCES locations (name)
);
"""

# session_volumes of v7 to v12.
SQL_CREATE_SESSION_VOLUMES_V12 = """
CREATE TABLE IF NOT EXISTS session_volumes (
    session_id  TEXT    NOT NULL,
    volume_id   INTEGER NOT NULL,
    iso_path    TEXT    NOT NULL,
    iso_sha256  TEXT,
    iso_size_bytes INTEGER,
    PRIMARY KEY (session_id, volume_id),
    FOREIGN KEY (session_id) REFERENCES burn_sessions (session_id),
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id)
);
"""

# volume_events of v12.
SQL_CREATE_VOLUME_EVENTS_V12 = """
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
    FOREIGN KEY (volume_id) REFERENCES volumes (volume_id) ON DELETE CASCADE,
    FOREIGN KEY (location)  REFERENCES locations (name)
);
"""

# key_escrow of v9 to v12.
SQL_CREATE_KEY_ESCROW_V12 = """
CREATE TABLE IF NOT EXISTS key_escrow (
    repo_id    TEXT PRIMARY KEY,
    threshold  INTEGER NOT NULL,
    shares     INTEGER NOT NULL,
    slip39_id  INTEGER NOT NULL,
    split_at   DATETIME NOT NULL
);
"""

# repositories of v10 to v12.
SQL_CREATE_REPOSITORIES_V12 = """
CREATE TABLE IF NOT EXISTS repositories (
    repo_id          TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    mirror_path      TEXT NOT NULL,
    encryption_key_id TEXT NOT NULL DEFAULT '',
    created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status           TEXT NOT NULL DEFAULT 'active'
);
"""
