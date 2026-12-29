"""The views, triggers and indexes an owner added to the catalog (#1334, c).

LCSAS makes no view and no trigger.  An owner who looks at the catalog with
sqlite3 may have made some, and indexes too.  A step of
:func:`lcsas.db.schema.migrate` that builds a table again drops it, and the
table's indexes and triggers go with it; a view on it makes SQLite refuse
to rename the new table into place.

So such a step calls :func:`set_aside` first and :func:`put_back` last, in
its own transaction: on a failure the catalog has them as before.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import NamedTuple


class OwnerObject(NamedTuple):
    """A view, trigger or index that LCSAS did not make."""

    #: ``view``, ``trigger`` or ``index``.
    kind: str
    name: str
    #: What a trigger or index is on.
    table: str
    #: The statement that makes it, as ``sqlite_master`` has it.
    sql: str


#: Indexes an older LCSAS made and this one does not.  They go with their
#: table without a word.
_RETIRED_INDEXES = frozenset({"idx_packs_sha256", "idx_volume_packs_volume_id"})


def quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _own_indexes() -> frozenset[str]:
    from lcsas.db import schema

    return _RETIRED_INDEXES | {
        text.split(" ON ")[0].split()[-1]
        for text in (*schema.SQL_CREATE_INDICES,
                     *schema.SQL_CREATE_INDICES_V11)}


def set_aside(conn: sqlite3.Connection) -> list[OwnerObject]:
    """Drop every view and trigger of the catalog; return them, with the
    indexes the owner added.  An index stays until its table goes."""
    own = _own_indexes()
    found = [
        OwnerObject(*(str(value) for value in row)) for row in conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE type IN ('view', 'trigger', 'index') "
            "AND sql IS NOT NULL ORDER BY rowid").fetchall()]
    for o in found:
        if o.kind != "index":
            # IF EXISTS: a trigger on a view goes with the view.
            conn.execute(f"DROP {o.kind} IF EXISTS {quoted(o.name)}")
    return [o for o in found if o.kind != "index" or o.name not in own]


def put_back(
    conn: sqlite3.Connection, found: list[OwnerObject],
    say: Callable[[str], None],
) -> None:
    """Make each of *found* again that is not there.  What no longer fits
    the tables is said in one sentence with its statement: an index that
    cannot be made and a trigger that would stop LCSAS from writing are
    left out; a view that cannot be read is put back all the same, because
    it stops nothing."""
    views = {o.name for o in found if o.kind == "view"}
    indexes = {str(r[0]) for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    # A trigger may write to a view, through a trigger of that view.
    for o in sorted(found, key=lambda o: (
            ("index", "view", "trigger").index(o.kind), o.table not in views)):
        if o.name in indexes and o.kind == "index":
            continue
        wrong = _try(conn, o.sql)
        if wrong is None and o.kind == "trigger" and o.table not in views:
            wrong = _writing_fails(conn, o.table)
            if wrong is not None:
                conn.execute(f"DROP TRIGGER {quoted(o.name)}")
        if wrong is not None:
            say(f"The {o.kind} {o.name}, which LCSAS did not make, no longer "
                f"fits the catalog ({wrong}) and was left out. It was: "
                f"{o.sql}")
    for o in found:
        if o.kind == "view":
            wrong = _try(conn, f"SELECT * FROM {quoted(o.name)} LIMIT 0")
            if wrong is not None:
                say(f"The view {o.name}, which LCSAS did not make, cannot be "
                    f"read ({wrong}). It was kept; change it or drop it. It "
                    f"is: {o.sql}")


def _writing_fails(conn: sqlite3.Connection, table: str) -> str | None:
    """Why SQLite cannot add, change or delete a row of *table* with the
    triggers it has now; None when it can.  Each statement is run on no
    row, so it writes nothing.  (EXPLAIN would not do: Python keeps the
    statement of the trigger before, and SQLite explains that one.)"""
    name = quoted(table)
    every = ", ".join(
        f"{quoted(str(r[1]))} = {quoted(str(r[1]))}"
        for r in conn.execute(f"PRAGMA table_info({name})").fetchall())
    for statement in (f"INSERT INTO {name} SELECT * FROM {name} WHERE 0",
                      f"UPDATE {name} SET {every} WHERE 0",
                      f"DELETE FROM {name} WHERE 0"):
        wrong = _try(conn, statement)
        if wrong is not None:
            return wrong
    return None


def _try(conn: sqlite3.Connection, sql: str) -> str | None:
    """Run *sql*; what SQLite says against it, or None.  Anything but an
    error of the statement itself (a full disk, a lock) is raised."""
    try:
        conn.execute(sql).fetchall()
    except sqlite3.DatabaseError as exc:
        if exc.sqlite_errorcode & 0xFF not in (
                sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CONSTRAINT):
            raise
        return str(exc)
    return None
