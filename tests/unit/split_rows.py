"""Raw ``key_escrow`` rows for tests (#1160 C2).

``lcsas.db.password_state.set_split`` records only under a catalog
repo_id.  Tests that set up a catalog as an earlier build left it (a
record keyed by the repository's name, #571) or read one row by its exact
key use these instead.
"""

from __future__ import annotations

import sqlite3

from lcsas.db.password_state import Split, SplitDate
from lcsas.utils.timestamps import utc_now


def write_split_row(
    conn: sqlite3.Connection, key: str, k: int, n: int, split_id: int,
    *, split_at: str | None = None,
) -> None:
    """Write (or replace) the ``key_escrow`` row under *key* (a repo_id,
    or a name as builds before #571 did), and commit."""
    conn.execute(
        """INSERT INTO key_escrow
               (repo_id, threshold, shares, slip39_id, split_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(repo_id) DO UPDATE SET
               threshold = excluded.threshold,
               shares    = excluded.shares,
               slip39_id = excluded.slip39_id,
               split_at  = excluded.split_at""",
        (key, k, n, split_id, split_at if split_at is not None else utc_now()),
    )
    conn.commit()


def read_split_row(conn: sqlite3.Connection, key: str) -> Split | None:
    """The ``key_escrow`` row under exactly *key*, or None (no table:
    None)."""
    try:
        row = conn.execute(
            "SELECT threshold, shares, slip39_id, split_at FROM key_escrow "
            "WHERE repo_id = ?", (key,)).fetchone()
    except sqlite3.OperationalError:  # no key_escrow table (before v9)
        return None
    if row is None:
        return None
    return Split(int(row[0]), int(row[1]), int(row[2]), SplitDate(str(row[3])))


def upgrade_split_rows(conn: sqlite3.Connection) -> list[str]:
    """Do with the rows keyed by a repository's name what the upgrade to
    schema v13 does (#1220), and commit.  Returns what it says."""
    from lcsas.db.migrate_v13 import name_splits_by_id

    said: list[str] = []
    name_splits_by_id(conn, said.append)
    conn.commit()
    return said
