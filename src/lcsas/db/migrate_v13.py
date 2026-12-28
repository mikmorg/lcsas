"""The schema v12 -> v13 step (#1334, #1226).

v13 stores what the code read from the text of a note, keeps one ISO hash
and size per volume, and gives the tables the checks the code relied on.
:func:`step` runs inside one transaction of
:func:`lcsas.db.schema.migrate`: it repairs what a check would refuse, adds
the columns of ``volumes`` and ``volume_events``, fills every new column
from the old rows (``old_catalogs.py``), then builds each table that gets a
check again.  What it repairs, and where an old note and an old column
disagree, it says in one sentence each, naming the table and the row.

A row no step can repair stops the upgrade before anything is changed and
before the catalog is copied (:func:`refuse_unusable_rows`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import NamedTuple

from lcsas.constants import (
    CAUSE_CONSOLIDATED,
    CAUSE_LAST_DISC_LOST,
    STATUS_CONSOLIDATING,
    STATUS_DEPRECATED,
)
from lcsas.db.old_catalogs import columns, note_facts, old_isos, parse_move

#: Says one sentence about a row (``_logger.warning``, or a list's append).
Say = Callable[[str], None]


class UnusableRow(NamedTuple):
    """A row schema v13 cannot take."""

    table: str
    rowid: int
    why: str


#: (table, its key, SQL true for a row v13 cannot take, why).
_UNUSABLE: tuple[tuple[str, str, str], ...] = (
    ("repositories", "repo_id IS NULL", "it has no repo_id"),
    ("snapshots", "snapshot_id IS NULL", "it has no snapshot_id"),
    ("locations", "name IS NULL", "it has no name"),
    ("burn_sessions", "session_id IS NULL", "it has no session_id"),
    ("key_escrow", "repo_id IS NULL", "it has no repo_id"),
    ("key_escrow",
     "NOT (typeof(threshold) = 'integer' AND typeof(shares) = 'integer' "
     "AND threshold BETWEEN 1 AND shares)",
     "no password was ever split into that many cards"),
    ("repositories", "status NOT IN ('active', 'retired')",
     "its status is neither 'active' nor 'retired'"),
)


def unusable_rows(conn: sqlite3.Connection) -> list[UnusableRow]:
    """Every row of an older catalog that v13 cannot take and that this
    step cannot repair: what it should say is not known."""
    found = []
    for table, bad, why in _UNUSABLE:
        have = columns(conn, table)
        if not have or bad.split()[0] == "status" and "status" not in have:
            continue
        for (rowid,) in conn.execute(
            f"SELECT rowid FROM {table} WHERE {bad} ORDER BY rowid"
        ).fetchall():
            if table == "key_escrow" and "typeof" in bad:
                k, n = conn.execute(
                    "SELECT threshold, shares FROM key_escrow "
                    "WHERE rowid = ?", (rowid,)).fetchone()
                found.append(UnusableRow(
                    table, rowid, f"it says {k!r} of {n!r} cards, and {why}"))
            else:
                found.append(UnusableRow(table, rowid, why))
    return found


def refuse_unusable_rows(conn: sqlite3.Connection) -> None:
    """Raise :class:`~lcsas.db.schema.UnusableRowsError` when the catalog
    holds a row :func:`unusable_rows` names.  Only reads."""
    from lcsas.db.schema import UnusableRowsError

    found = unusable_rows(conn)
    if not found:
        return
    rows = "; ".join(f"table {r.table}, row {r.rowid}: {r.why}" for r in found)
    raise UnusableRowsError(
        f"The catalog cannot be upgraded to schema v13: it holds "
        f"{len(found)} row(s) that no LCSAS writes ({rows}). Nothing was "
        f"changed, and the LCSAS that used this catalog before still opens "
        f"it.",
        recovery_hint=(
            "Copy the catalog file first. Then look at each row with "
            "sqlite3 (SELECT rowid, * FROM <table> WHERE rowid = <row>) and "
            "correct it, or delete it when it says nothing. A wrong split "
            "record (key_escrow) may be deleted: record the split again "
            "from a share card with 'lcsas password split "
            "--record-existing'."
        ),
    )


def drop_unusable_rows(conn: sqlite3.Connection) -> list[str]:
    """Delete the rows :func:`unusable_rows` names and say which.  For the
    copy a catalog rebuild migrates: the disc keeps them, and the rest of
    its catalog is still read."""
    found = unusable_rows(conn)
    for row in found:
        conn.execute(f"DELETE FROM {row.table} WHERE rowid = ?", (row.rowid,))
    conn.commit()
    return [f"table {r.table}, row {r.rowid} was left out: {r.why}"
            for r in found]


def step(conn: sqlite3.Connection, say: Say) -> None:
    """Make the v12 catalog *conn* a v13 one, but for the version row.  In
    the caller's transaction, with foreign keys off."""
    from lcsas.db import schema

    _repair(conn, say)
    _add_columns(conn, "volumes", schema.V13_VOLUME_COLUMNS)
    _add_columns(conn, "volume_events", schema.V13_EVENT_COLUMNS)
    if columns(conn, "volumes"):
        _fill_volumes(conn, say)
    if columns(conn, "volume_events"):
        conn.executemany(
            "UPDATE volume_events SET from_status = ?, to_status = ? "
            "WHERE event_id = ?",
            [(*change, event_id) for event_id, change
             in note_facts(conn).status_change.items()])
        moves = [(parse_move(r[1]), int(r[0])) for r in conn.execute(
            "SELECT event_id, detail FROM volume_events "
            "WHERE event_type = 'LOCATION_MOVE'")]
        conn.executemany(
            "UPDATE volume_events SET from_location = ? WHERE event_id = ?",
            [(move.from_location, event_id) for move, event_id in moves
             if move is not None])
    _name_splits_by_id(conn, say)
    for table, text in (
        ("repositories", schema.SQL_CREATE_REPOSITORIES),
        ("packs", schema.SQL_CREATE_PACKS),
        ("snapshots", schema.SQL_CREATE_SNAPSHOTS),
        ("locations", schema.SQL_CREATE_LOCATIONS),
        ("burn_sessions", schema.SQL_CREATE_BURN_SESSIONS),
        ("session_volumes", schema.SQL_CREATE_SESSION_VOLUMES),
        ("volume_copies", schema.SQL_CREATE_VOLUME_COPIES),
        ("meta_discs", schema.SQL_CREATE_META_DISCS),
        ("key_escrow", schema.SQL_CREATE_KEY_ESCROW),
    ):
        if columns(conn, table):
            _build_again(conn, table, text)
    have = {str(r[0]) for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    for text in (*schema.SQL_CREATE_INDICES, *schema.SQL_CREATE_INDICES_V11):
        if text.split(" ON ")[1].split()[0] in have:
            conn.execute(text)


def _repair(conn: sqlite3.Connection, say: Say) -> None:
    """Give the rows a v13 check would refuse a value it takes, keeping
    what every reader of v12 made of them."""
    if columns(conn, "packs"):
        # Every query of v12 asks for is_pruned = 0: anything else is pruned.
        for rowid, value in conn.execute(
            "SELECT rowid, is_pruned FROM packs "
            "WHERE is_pruned IS NOT 0 AND is_pruned IS NOT 1").fetchall():
            say(f"Table packs, row {rowid}: is_pruned was {value!r}; it "
                f"counted as pruned and is now 1.")
        conn.execute("UPDATE packs SET is_pruned = 1 "
                     "WHERE is_pruned IS NOT 0 AND is_pruned IS NOT 1")
    for table in ("volume_copies", "meta_discs"):
        have = columns(conn, table)
        if "lost" in have:
            _repair_lost(conn, table, say)
        if "notes" in have:
            conn.execute(
                f"UPDATE {table} SET notes = '' WHERE notes IS NULL")
    if columns(conn, "snapshots"):
        for (rowid,) in conn.execute(
            "SELECT rowid FROM snapshots WHERE snapshot_id = ''").fetchall():
            say(f"Table snapshots, row {rowid}: it had an empty snapshot_id "
                f"and names no snapshot; it was deleted. The next 'lcsas "
                f"scan' records every snapshot of the mirror.")
        conn.execute("DELETE FROM snapshots WHERE snapshot_id = ''")
    if columns(conn, "burn_sessions"):
        # How far a session is, is worked out since v1.0.0-rc18.
        conn.execute("UPDATE burn_sessions SET status = 'STAGED' "
                     "WHERE status IN ('PARTIAL', 'COMPLETE')")


def _repair_lost(conn: sqlite3.Connection, table: str, say: Say) -> None:
    """``lost`` is 0 or 1, and 1 only on a disc that is DESTROYED."""
    for number, status, value in conn.execute(
        f"SELECT id, status, lost FROM {table} WHERE lost IS NOT 0 "
        f"AND (lost IS NOT 1 OR status != 'DESTROYED')").fetchall():
        lost = (isinstance(value, (int, float)) and value > 0
                and status == "DESTROYED")
        say(f"Table {table}, row {number} (disc number {number}): lost was "
            f"{value!r} on a disc whose status is {status}; it is now "
            f"{int(lost)}." + ("" if status == "DESTROYED" else
                               " Check that you still have that disc."))
        conn.execute(f"UPDATE {table} SET lost = ? WHERE id = ?",
                     (int(lost), number))


def _add_columns(
    conn: sqlite3.Connection, table: str,
    added: tuple[tuple[str, str], ...],
) -> None:
    have = columns(conn, table)
    if not have:
        return
    for name, declared in added:
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declared}")


def _fill_volumes(conn: sqlite3.Connection, say: Say) -> None:
    """Fill the v13 columns of ``volumes``: the ISO from the burn session
    and disc rows, the rest from the notes."""
    labels = {int(r[0]): str(r[1]) for r in conn.execute(
        "SELECT volume_id, label FROM volumes")}
    for vid, iso in old_isos(conn).items():
        if vid not in labels:
            continue
        if iso.others:
            say(f"Table volumes, row {vid} ({labels[vid]}): the catalog "
                f"held more than one ISO hash for it. Kept {iso.sha256}; "
                f"dropped {', '.join(iso.others)}. Check a disc of it with "
                f"'lcsas verify {labels[vid]} --disc'.")
        conn.execute(
            "UPDATE volumes SET iso_sha256 = ?, iso_size_bytes = ? "
            "WHERE volume_id = ?", (iso.sha256, iso.size_bytes, vid))
    facts = note_facts(conn)
    conn.execute(
        "UPDATE volumes SET deprecated_cause = ? WHERE status = ?",
        (CAUSE_CONSOLIDATED, STATUS_DEPRECATED))
    conn.executemany(
        "UPDATE volumes SET deprecated_cause = ? "
        "WHERE volume_id = ? AND status = ?",
        [(CAUSE_LAST_DISC_LOST, vid, STATUS_DEPRECATED)
         for vid in sorted(facts.deprecated_by_loss)])
    conn.executemany(
        "UPDATE volumes SET burn_unknown = 1 WHERE volume_id = ? "
        "AND status IN ('STAGING', 'BURNING')",
        [(vid,) for vid in sorted(facts.burn_unknown)])
    conn.executemany(
        "UPDATE volumes SET consolidation_session = ? "
        "WHERE volume_id = ? AND status = ?",
        [(session, vid, STATUS_CONSOLIDATING)
         for vid, session in sorted(facts.consolidation_session.items())])
    for vid, label, cause in conn.execute(
        """SELECT v.volume_id, v.label, v.deprecated_cause FROM volumes v
           WHERE v.deprecated_cause = ?
             AND EXISTS (SELECT 1 FROM volume_copies d
                         WHERE d.volume_id = v.volume_id
                           AND d.status = 'ACTIVE')""",
        (CAUSE_LAST_DISC_LOST,),
    ).fetchall() if columns(conn, "volume_copies") else []:
        say(f"Table volumes, row {vid} ({label}): its notes say its last "
            f"disc in service went, but a disc of it is recorded in "
            f"service. It stays out of service ({cause}) until that disc is "
            f"read: 'lcsas verify {label} --disc'.")
    if columns(conn, "volume_copies"):
        _add_columns(conn, "volume_copies", (
            ("retired_at", "DATETIME"), ("reinstated_at", "DATETIME")))
        for column, dates in (("retired_at", facts.retired_at),
                              ("reinstated_at", facts.reinstated_at)):
            conn.executemany(
                f"UPDATE volume_copies SET {column} = ? WHERE id = ?",
                [(date, number) for number, date in sorted(dates.items())])


def _name_splits_by_id(conn: sqlite3.Connection, say: Say) -> None:
    """Key each split record by its repository's ``repo_id`` (#1220).

    Builds before v1.0.0-rc3 keyed it by the repository's name.  A name is
    not one repository's: a retired one may share it.  So the record moves
    only when exactly one repository has the name and no record of its own;
    else it stays under the name, where nothing reads it, and is said."""
    if not columns(conn, "key_escrow") or not columns(conn, "repositories"):
        return
    ids = {str(r[0]) for r in conn.execute("SELECT repo_id FROM repositories")}
    recorded = {str(r[0]) for r in conn.execute(
        "SELECT repo_id FROM key_escrow")}
    for key in sorted(recorded - ids):
        named = [str(r[0]) for r in conn.execute(
            "SELECT repo_id FROM repositories WHERE name = ?", (key,))]
        if len(named) == 1 and named[0] not in recorded:
            conn.execute("UPDATE key_escrow SET repo_id = ? "
                         "WHERE repo_id = ?", (named[0], key))
            continue
        why = ("no repository has that name" if not named else
               "that repository has a record of its own" if len(named) == 1
               else f"{len(named)} repositories have that name")
        say(f"Table key_escrow, row '{key}': a password split is recorded "
            f"under a name, and {why}. It was kept, but nothing uses it. If "
            f"a repository's split is missing, record it from a share card: "
            f"'lcsas password split --record-existing'.")


def _build_again(conn: sqlite3.Connection, table: str, text: str) -> None:
    """Build *table* again as *text* says, with every row, its number and
    the counter of the numbers: the new one under another name, the rows
    copied, the old one dropped, the new one renamed (never the live table
    first: SQLite would point the other tables at the old one, #822).  A
    column the new table does not have is dropped, a new one gets its
    default."""
    new = f"{table}_v13"
    made = text.replace(f"{table} (", f"{new} (", 1)
    old = columns(conn, table)
    conn.execute(made)
    shared = ", ".join(
        str(r[1]) for r in conn.execute(f"PRAGMA table_info({new})").fetchall()
        if str(r[1]) in old)
    counter = None
    if "AUTOINCREMENT" in text:
        counter = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
        ).fetchone()
    conn.execute(f"INSERT INTO {new} ({shared}) SELECT {shared} "
                 f"FROM {table} ORDER BY rowid")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {new} RENAME TO {table}")
    if counter is not None:
        highest = max(int(counter[0]), int(conn.execute(
            f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0]))
        conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                     (table, highest))
