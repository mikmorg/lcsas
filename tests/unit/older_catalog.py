"""Catalogs of an older schema, for tests of what an owner's old catalog
or an old disc holds.

The shapes come from the catalogs kept in ``tests/fixtures/catalogs/``
(``schema-v10/``, ``schema-v12/``), not from this LCSAS's code: they are
what an older LCSAS really wrote.
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

from lcsas.db.volume_events import add_event

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"


def _kept_schema(version: int) -> list[tuple[str, str]]:
    """(table or index name, its SQL) of the kept catalog, tables first."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(gzip.decompress(
            (FIXTURES / f"schema-v{version}" / "catalog.db.gz").read_bytes()))
        return [(str(r[0]), str(r[1])) for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type = 'index'")]
    finally:
        conn.close()


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")]


def as_older(conn: sqlite3.Connection, version: int) -> None:
    """Rebuild the catalog *conn* (written by this LCSAS) in the shape of
    schema v8 to v12, rows kept.  What the older schema has no column for
    is gone; its events keep their text, as an older LCSAS wrote it, and
    the ISO hash and size go back to the rows that carried them."""
    assert 8 <= version <= 12
    kept = _kept_schema(12 if version > 10 else 10)
    conn.commit()
    (checked,) = conn.execute("PRAGMA foreign_keys").fetchone()
    conn.execute("PRAGMA foreign_keys = OFF")
    tables = [str(r[0]) for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%'")]
    rows = {t: (_columns(conn, t), [tuple(r) for r in conn.execute(
        f"SELECT * FROM {t}")]) for t in tables}
    isos = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT volume_id, iso_sha256, iso_size_bytes FROM volumes")}
    marks = conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
    for table in tables:
        conn.execute(f"DROP TABLE {table}")
    for _name, sql in kept:
        conn.execute(sql)
    for table, (names, held) in rows.items():
        have = _columns(conn, table)
        if table == "schema_version" or not have:
            continue
        keep = [i for i, name in enumerate(names) if name in have]
        conn.executemany(
            f"INSERT INTO {table} ({', '.join(names[i] for i in keep)}) "
            f"VALUES ({', '.join('?' * len(keep))})",
            [[row[i] for i in keep] for row in held])
    for volume_id, (sha, size) in isos.items():
        conn.execute("UPDATE session_volumes SET iso_sha256 = ?, "
                     "iso_size_bytes = ? WHERE volume_id = ?",
                     (sha or "", size, volume_id))
        conn.execute("UPDATE volume_copies SET iso_sha256 = ?, "
                     "iso_size_bytes = ? WHERE volume_id = ?",
                     (sha, size, volume_id))
    for name, seq in marks:
        conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (name,))
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                     (name, seq))
    if version == 11:
        conn.execute("ALTER TABLE volume_events DROP COLUMN disc_id")
    if version < 10:
        conn.execute("ALTER TABLE repositories DROP COLUMN status")
    if version < 9:
        conn.execute("DROP TABLE key_escrow")
    conn.execute("INSERT INTO schema_version (version) VALUES (?)",
                 (version,))
    conn.commit()
    conn.execute(f"PRAGMA foreign_keys = {checked}")


def add_history(
    conn: sqlite3.Connection, volume_id: int, event_type: str,
    location: str | None = None, detail: str = "",
    event_date: str | None = None,
) -> None:
    """An event as this LCSAS writes it: the NOTE of a status change
    carries the two statuses in their columns too."""
    change = None
    if event_type == "NOTE" and detail.startswith("Status changed: "):
        old, new = detail.removeprefix("Status changed: ").split(" → ")
        change = (old, new)
    add_event(conn, volume_id, event_type, location=location, detail=detail,
              event_date=event_date, status_change=change)
