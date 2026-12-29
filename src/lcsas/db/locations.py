"""CRUD operations for the locations table."""

from __future__ import annotations

import difflib
import sqlite3

from lcsas.db.models import Location
from lcsas.exceptions import InputError


class UnknownLocationError(InputError):
    """Raised when a location name does not match any registered row.

    Carries the offending name and an optional list of close matches so
    the CLI can render a helpful "did you mean …?" suggestion without
    re-implementing the similarity heuristic at each call site.
    """

    def __init__(self, name: str, suggestions: list[str] | None = None) -> None:
        self.name = name
        self.suggestions = suggestions or []
        msg = f"Unknown location '{name}'"
        if self.suggestions:
            msg += f" (did you mean: {', '.join(self.suggestions)}?)"
        msg += (
            ". Register it first with `lcsas location add <name>`, or pass "
            "`--create-location` to create it during burn."
        )
        super().__init__(msg)


def _row_to_location(row: sqlite3.Row) -> Location:
    return Location(
        name=row["name"],
        created_at=row["created_at"],
        description=row["description"],
    )


def create_location(
    conn: sqlite3.Connection,
    name: str,
    description: str = "",
) -> Location:
    """Register a new location."""
    from lcsas.exceptions import InputError
    from lcsas.utils.timestamps import utc_now

    if conn.execute(
        "SELECT 1 FROM locations WHERE name = ?", (name,)
    ).fetchone() is not None:
        # #968: worded, not the UNIQUE constraint's "Unexpected error".
        raise InputError(
            f"Location '{name}' already exists.",
            recovery_hint="See 'lcsas location list'.",
        )
    _refuse_other_case(conn, name)
    conn.execute(
        "INSERT INTO locations (name, description, created_at) "
        "VALUES (?, ?, ?)",
        (name, description, utc_now()),
    )
    conn.commit()
    return get_location(conn, name)


def get_location(conn: sqlite3.Connection, name: str) -> Location:
    """Get a location by name."""
    row = conn.execute(
        "SELECT * FROM locations WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        raise InputError(f"Location '{name}' not found")
    return _row_to_location(row)


def check_new_location_name(name: str) -> str:
    """*name* when it may name a new location, else raise InputError (#1086).

    The same rule as ``lcsas location add`` (:func:`sanitize_name`): no
    path separators, ``..`` or NUL, at most 128 characters.  Receipt file
    names carry the location's name, so ``Bank/Box`` would break the burn
    after its first disc.  A name with leading or trailing spaces is
    refused too: ``location add`` would store it stripped, and the
    caller goes on using the name it gave.
    """
    from lcsas.exceptions import InputError
    from lcsas.utils.labels import sanitize_name

    clean = sanitize_name(name, "location name")
    if clean != name:
        raise InputError(
            f"location name {name!r} has leading or trailing spaces; "
            f"use {clean!r}."
        )
    return name


def _refuse_other_case(conn: sqlite3.Connection, name: str) -> None:
    """Refuse a new location whose name is a registered one's but for
    upper and lower case: discs would be counted at two places."""
    for row in conn.execute("SELECT name FROM locations ORDER BY name"):
        if str(row[0]).casefold() == name.casefold():
            raise InputError(
                f"Location '{row[0]}' is already registered; use that name, "
                f"not '{name}'.",
                recovery_hint=f"To spell it another way: 'lcsas location "
                              f"rename {row[0]} {name}'.")


def ensure_location(
    conn: sqlite3.Connection,
    name: str,
    description: str = "",
    *,
    commit: bool = True,
) -> Location:
    """Get or create a location (race-safe via INSERT OR IGNORE).

    ``commit=False`` leaves the insert in the caller's transaction, so a
    later failure rolls it back with everything else.  A name that is not
    registered yet must pass :func:`check_new_location_name` (#1086); a
    registered one is returned as it is.
    """
    from lcsas.utils.timestamps import utc_now

    if conn.execute(
        "SELECT 1 FROM locations WHERE name = ?", (name,)
    ).fetchone() is None:
        check_new_location_name(name)
        _refuse_other_case(conn, name)
    conn.execute(
        "INSERT OR IGNORE INTO locations (name, description, created_at) "
        "VALUES (?, ?, ?)",
        (name, description, utc_now()),
    )
    if commit:
        conn.commit()
    return get_location(conn, name)


def resolve_location(
    conn: sqlite3.Connection,
    name: str,
    *,
    create: bool = False,
    description: str = "",
) -> Location:
    """Strictly resolve a location name, optionally creating it.

    Default behaviour rejects unknown names (preventing the silent
    auto-create bug where a typo like ``home-safe`` vs the real
    ``home_safe`` produces a phantom location row, see issue #19).

    Args:
        conn: open sqlite3 connection.
        name: the location name to look up.
        create: if True, create the location when missing (mirrors the
            ``ensure_location`` semantics but only when callers opt in);
            the new name must pass :func:`check_new_location_name`.
        description: description used when ``create`` is True.

    Raises:
        UnknownLocationError: when the name is not registered and
            ``create`` is False. The exception carries up to three
            close-match suggestions computed via stdlib ``difflib``.
        InputError: when ``create`` is True and the name may not name a
            location (#1086).
    """
    row = conn.execute(
        "SELECT * FROM locations WHERE name = ?", (name,)
    ).fetchone()
    if row is not None:
        return _row_to_location(row)

    if create:
        return ensure_location(conn, name, description)

    existing = [r["name"] for r in conn.execute(
        "SELECT name FROM locations ORDER BY name"
    ).fetchall()]
    suggestions = difflib.get_close_matches(name, existing, n=3, cutoff=0.6)
    raise UnknownLocationError(name, suggestions)


def list_locations(conn: sqlite3.Connection) -> list[Location]:
    """List all registered locations."""
    rows = conn.execute(
        "SELECT * FROM locations ORDER BY name"
    ).fetchall()
    return [_row_to_location(r) for r in rows]


def _repoint(conn: sqlite3.Connection, old: str, new: str) -> int:
    """Make every row that names location *old* name *new*, the place a
    disc was moved from included (schema v13, #1334: that was only in the
    event's text, and a disc's checks there no longer counted after a
    rename).  Returns the number of rows; in the caller's transaction."""
    rows = 0
    for table in _location_tables(conn):
        rows += conn.execute(
            f"UPDATE {table} SET location = ? WHERE location = ?",
            (new, old),
        ).rowcount
    conn.execute("UPDATE volume_events SET from_location = ? "
                 "WHERE from_location = ?", (new, old))
    return rows


def _location_tables(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The tables whose ``location`` column names a location: disc
    records, audit events, volumes, and (schema v11) meta discs."""
    from lcsas.db.meta_discs import has_meta_discs_table

    tables = ("volume_copies", "volume_events", "volumes")
    return (*tables, "meta_discs") if has_meta_discs_table(conn) else tables


def location_references(conn: sqlite3.Connection, name: str) -> dict[str, int]:
    """Rows that name location *name*: disc records (data and meta
    discs) and audit events."""
    from lcsas.db.meta_discs import has_meta_discs_table

    discs = conn.execute(
        "SELECT COUNT(*) FROM volume_copies WHERE location = ?", (name,)
    ).fetchone()[0]
    if has_meta_discs_table(conn):
        discs += conn.execute(
            "SELECT COUNT(*) FROM meta_discs WHERE location = ?", (name,)
        ).fetchone()[0]
    return {
        "discs": discs,
        "events": conn.execute(
            "SELECT COUNT(*) FROM volume_events WHERE location = ?", (name,)
        ).fetchone()[0],
    }


def delete_location(conn: sqlite3.Connection, name: str) -> None:
    """Delete location *name*.

    Raises ValueError if it doesn't exist, or if any disc record or audit
    event still names it: those rows are history, and deleting them to
    free the name would lose it (#491).  Move the discs with
    ``location move``, or rename the location instead.  Refused too while
    a volume staged for it waits for its first disc (#1227), which goes
    there.
    """
    get_location(conn, name)
    refs = location_references(conn, name)
    if refs["discs"] or refs["events"]:
        raise InputError(
            f"Location '{name}' is still named by {refs['discs']} disc "
            f"record(s) and {refs['events']} audit event(s); move the discs "
            "with `lcsas location move`, or rename the location instead."
        )
    # FIRST_DISC_STATUSES; a BURNED one with a disc elsewhere
    # (--allow-other-location) waits for none here.
    staged = [str(r[0]) for r in conn.execute(
        "SELECT label FROM volumes v WHERE location = ? "
        "AND (status IN ('STAGING', 'BURNING') OR (status = 'BURNED' "
        "AND NOT EXISTS (SELECT 1 FROM volume_copies c "
        "WHERE c.volume_id = v.volume_id))) ORDER BY label", (name,))]
    if staged:
        raise InputError(
            f"{len(staged)} volume(s) staged for location '{name}' wait for "
            f"their first disc ({', '.join(staged)}); 'lcsas status' says "
            "what each one needs. To remove the location, abort them first "
            "with 'lcsas session abort --volume LABEL' (once one is burned, "
            "its history keeps the location). Or keep them, and use "
            "'lcsas location rename', or 'lcsas location merge' into "
            "another location."
        )
    conn.execute("DELETE FROM locations WHERE name = ?", (name,))
    conn.commit()


def rename_location(conn: sqlite3.Connection, old: str, new: str) -> int:
    """Rename location *old* to *new*, carrying every reference along (#491).

    ``volume_copies`` and ``volume_events`` refer to a location by name with
    no ON UPDATE CASCADE, so in one transaction with the foreign-key check
    deferred to commit: add *new* (keeping the description and creation
    time), repoint every reference, then drop *old*.  ``volumes.location``
    has no foreign key but the restore planner prefers volumes by it, so it
    is repointed too.  Returns the number of
    rows repointed.  Raises ValueError if *old* is missing or *new* exists.
    """
    loc = get_location(conn, old)
    if conn.execute(
        "SELECT 1 FROM locations WHERE name = ?", (new,)
    ).fetchone() is not None:
        raise InputError(f"Location '{new}' already exists")
    conn.commit()  # start from a clean transaction boundary
    try:
        # Explicit BEGIN: the deferral lasts until the transaction ends.
        conn.execute("BEGIN")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute(
            "INSERT INTO locations (name, description, created_at) "
            "VALUES (?, ?, ?)",
            (new, loc.description, loc.created_at),
        )
        moved = _repoint(conn, old, new)
        conn.execute("DELETE FROM locations WHERE name = ?", (old,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return moved


def merge_location(conn: sqlite3.Connection, old: str, into: str) -> int:
    """Merge location *old* into *into*, which exists (#969, #1009).

    Every disc record (data and meta discs), audit event and volume that
    names *old* names *into* instead, in one transaction, and *old* is
    removed.  Since schema v11 a location may hold any number of discs
    of one volume, so discs of the same volumes at both places are kept
    side by side, each with its own disc number.  Each disc in service
    that moves gets a LOCATION_MOVE event, as ``location move`` writes.
    Returns the number of rows repointed.  Raises ValueError if either
    location is missing or they are the same.
    """
    import json

    from lcsas.db.volume_events import add_event, event_now

    if old == into:
        raise InputError("A location cannot be merged into itself")
    get_location(conn, old)
    get_location(conn, into)
    conn.commit()  # start from a clean transaction boundary
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT id, volume_id FROM volume_copies "
            "WHERE location = ? AND status = 'ACTIVE' ORDER BY id",
            (old,),
        ).fetchall()
        moved = _repoint(conn, old, into)
        for disc_id, volume_id in rows:
            # Never before the volume's older records (#1216), as
            # 'location move' dates it.
            now = event_now(conn, volume_id)
            conn.execute(
                "UPDATE volume_copies SET notes = COALESCE(notes, '') || "
                "'Moved from ' || ? || ' on ' || ? || ' (locations merged)' "
                "|| char(10) WHERE id = ?",
                (old, now, disc_id),
            )
            add_event(
                conn, volume_id, "LOCATION_MOVE", location=into,
                detail=json.dumps({
                    "from_location": old, "to_location": into,
                    "disc_number": disc_id, "merged": True}),
                event_date=now, disc_id=disc_id, from_location=into,
                commit=False,
            )
        conn.execute("DELETE FROM locations WHERE name = ?", (old,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return moved
