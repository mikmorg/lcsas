"""CRUD operations for the volume_events table."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from typing import NamedTuple

from lcsas.db.models import VolumeEvent
from lcsas.db.old_catalogs import (
    columns,
    keeps_facts_in_notes,
    note_facts,
    parse_move,
)
from lcsas.utils.timestamps import parse_utc, utc_now

_logger = logging.getLogger(__name__)

#: A clock this far behind a record is said, once per run.  Less is the
#: usual difference between two computers, and is corrected without a word.
_CLOCK_SLACK = timedelta(minutes=1)

_clock_warned = False


def _row_to_event(row: sqlite3.Row) -> VolumeEvent:
    # disc_id is absent on catalogs older than v12 (a read-only command
    # never migrates, #1096).
    try:
        disc_id = row["disc_id"]
    except (IndexError, KeyError):
        disc_id = None
    return VolumeEvent(
        event_id=row["event_id"],
        volume_id=row["volume_id"],
        event_type=row["event_type"],
        event_date=row["event_date"],
        location=row["location"],
        detail=row["detail"],
        disc_id=int(disc_id) if disc_id is not None else None,
    )


def has_disc_column(conn: sqlite3.Connection, schema: str = "main") -> bool:
    """True when the catalog's volume_events has ``disc_id`` (schema v12,
    #1183).  A read-only command (``status``, ``volume impact``) runs on
    an older catalog as it is, so every reader of the column asks first."""
    return "disc_id" in columns(conn, "volume_events", schema)


# Valid event types — must match the CHECK constraint in schema.py.
# ECC_REPAIR is written by no command and read by none: it stays valid so
# a catalog that holds it is still read (dropping it would rebuild the
# table).  CONDITION_CHECK is an ISO image check (``verify --iso``) since
# schema v12 (#1183); it is never a disc's verify result.
VALID_EVENT_TYPES = frozenset({
    "VERIFY_PASS",
    "VERIFY_FAIL",
    "VERIFY_FAIL_REBURN",
    "ECC_REPAIR",
    "LOCATION_MOVE",
    "CONDITION_CHECK",
    "NOTE",
    "BURN_RECEIPT_IMPORTED",
})


def event_now(conn: sqlite3.Connection, volume_id: int) -> str:
    """The time a record made now of *volume_id* or of a disc of it
    carries: :func:`utc_now`, or just after the volume's newest event and
    disc check when this computer's clock is behind them (#1216).

    What happened last is read from these dates, not from the order of
    the rows: a receipt imported late carries the date of its own check,
    so its row is newer than what it says.  With a clock set back (an
    empty battery, no network), a failed check was dated before the older
    pass, and ``status`` said nothing of the disc.  Whatever is dated
    "now" for a volume or a disc is dated here, but the time of a disc's
    last passed check (:func:`check_time`)."""
    global _clock_warned
    text = utc_now()
    newest = max(
        (when for when in (parse_utc(r[0]) for r in conn.execute(
            """SELECT event_date FROM (
                   SELECT event_date FROM volume_events
                   WHERE volume_id = :vid
                   ORDER BY julianday(event_date) DESC LIMIT 1)
               UNION ALL
               SELECT last_verified_at FROM volume_copies
               WHERE volume_id = :vid AND last_verified_at IS NOT NULL""",
            {"vid": volume_id})) if when is not None),
        default=None)
    now = parse_utc(text)
    if (now is not None and newest is not None
            and newest - now > _CLOCK_SLACK and not _clock_warned):
        _clock_warned = True
        _logger.warning(
            "This computer's clock says %s, but the catalog holds a record "
            "of %s. Check the clock (the command 'date'). If it is behind, "
            "set it. If it is right, that record was made while a clock was "
            "ahead. What is recorded now is dated just after that record, "
            "so that the newest result still counts.",
            text[:19].replace("T", " "),
            newest.isoformat()[:19].replace("T", " "))
    return _just_after(newest, text)


def _just_after(newest: datetime | None, text: str) -> str:
    """The time *text*, or a millisecond after *newest* when that is
    later."""
    now = parse_utc(text)
    if now is None or newest is None or newest <= now:
        return text
    return (newest + timedelta(milliseconds=1)).isoformat(
        timespec="milliseconds")


def newest_doubt(conn: sqlite3.Connection, volume_id: int) -> datetime | None:
    """The date of the newest thing recorded of the volume that a passed
    disc check has to be later than to count: a failed check, or a disc put
    back in service (:func:`~lcsas.db.volume_copies.why_disc_not_passed`)."""
    if keeps_facts_in_notes(conn):
        back = list(note_facts(conn, volume_id).reinstated_at.values())
    else:
        back = [str(r[0]) for r in conn.execute(
            "SELECT reinstated_at FROM volume_copies "
            "WHERE volume_id = ? AND reinstated_at IS NOT NULL",
            (volume_id,))]
    failed = conn.execute(
        """SELECT event_date FROM volume_events
           WHERE volume_id = ?
             AND event_type IN ('VERIFY_FAIL', 'VERIFY_FAIL_REBURN')
           ORDER BY julianday(event_date) DESC LIMIT 1""",
        (volume_id,)).fetchone()
    if failed is not None:
        back.append(str(failed[0]))
    return max((when for when in map(parse_utc, back) if when is not None),
               default=None)


def check_time(conn: sqlite3.Connection, volume_id: int) -> str:
    """The ``last_verified_at`` of a disc of *volume_id* that passed its
    check now: :func:`utc_now`, or just after the failure or
    reinstatement this pass has to clear (:func:`newest_doubt`), when
    the clock is behind it (#1216).

    Not :func:`event_now`: this date also says when the disc has to be
    read again (``status --stale-discs``).  One record dated in 2036 by a
    clock that was ahead would date every later check of the volume in
    2036, and no reminder would come until then."""
    return _just_after(newest_doubt(conn, volume_id), utc_now())


def add_event(
    conn: sqlite3.Connection,
    volume_id: int,
    event_type: str,
    location: str | None = None,
    detail: str = "",
    *,
    event_date: str | None = None,
    disc_id: int | None = None,
    status_change: tuple[str, str] | None = None,
    from_location: str | None = None,
    commit: bool = True,
) -> VolumeEvent:
    """Record a lifecycle event for a volume.

    Parameters
    ----------
    volume_id:
        The volume this event pertains to.
    event_type:
        One of VERIFY_PASS, VERIFY_FAIL, VERIFY_FAIL_REBURN, ECC_REPAIR,
        LOCATION_MOVE, CONDITION_CHECK, NOTE, BURN_RECEIPT_IMPORTED.
    location:
        Optional location associated with this event.
    detail:
        Free-text detail (e.g. JSON with failed pack list).  No path of
        this computer goes in it: the events are copied onto every disc
        (#958, #1202).
    event_date:
        ISO datetime string; defaults to :func:`event_now`.  Stored in UTC ISO-8601
        (#730): a value with another offset or none (a receipt's burn
        date) is rewritten; one that does not parse is kept as given.
    disc_id:
        The disc number of the disc the event is about, when one is
        known (schema v12, #1183).  Given wherever the disc is known: a
        disc check, a disc's fate note, a move.  Not written on a
        catalog older than v12 (a unit-test fixture; every command that
        writes migrates the catalog first).
    status_change:
        The statuses the volume went from and to, on the NOTE of a status
        change (schema v13).  Only ``db/lifecycle.py`` gives it.
    from_location:
        Where the disc was before, on a LOCATION_MOVE (schema v13).
    """
    if event_type not in VALID_EVENT_TYPES:
        raise ValueError(
            f"Invalid event_type {event_type!r}; "
            f"must be one of {sorted(VALID_EVENT_TYPES)}"
        )
    if event_date is None:
        event_date = event_now(conn, volume_id)
    else:
        from lcsas.utils.timestamps import to_utc_iso

        event_date = to_utc_iso(event_date) or event_date

    values: dict[str, object] = {
        "volume_id": volume_id, "event_type": event_type,
        "event_date": event_date, "location": location, "detail": detail}
    if disc_id is not None and has_disc_column(conn):
        values["disc_id"] = disc_id
    if status_change is not None:
        values["from_status"], values["to_status"] = status_change
    if from_location is not None:
        values["from_location"] = from_location
    cursor = conn.execute(
        f"INSERT INTO volume_events ({', '.join(values)}) "
        f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
    if commit:
        conn.commit()
    return get_event(conn, cursor.lastrowid)  # type: ignore[arg-type]


class DiscMove(NamedTuple):
    """One LOCATION_MOVE, as :func:`moves_of_volume` lists it."""

    event_date: str
    #: The place the disc came from, under its name of today.
    from_location: str
    #: The name it had when the disc was moved.
    named_then: str
    #: None for a move from before discs had numbers (schema v11).
    disc_id: int | None


def moves_of_volume(
    conn: sqlite3.Connection, volume_id: int,
) -> list[DiscMove]:
    """Every move of a disc of the volume on record, the oldest first."""
    have = columns(conn, "volume_events")
    disc = "disc_id" if "disc_id" in have else "NULL"
    came = "from_location" if "from_location" in have else "NULL"
    found = []
    for date, detail, disc_id, from_location in conn.execute(
        f"""SELECT event_date, detail, {disc}, {came} FROM volume_events
            WHERE volume_id = ? AND event_type = 'LOCATION_MOVE'
            ORDER BY julianday(event_date), event_id""", (volume_id,),
    ):
        said = parse_move(detail)
        then = said.from_location if said is not None else from_location
        if then is None:
            continue
        found.append(DiscMove(
            str(date), str(from_location or then), str(then),
            disc_id if disc_id is not None
            else said.disc_number if said is not None else None))
    return found


def name_the_disc(
    conn: sqlite3.Connection, event_id: int, disc_id: int,
) -> None:
    """Name the disc of an event written before its disc was recorded: a
    burn's or a receipt's read-back, written before the disc row that
    its pass makes (#1183).  Shares the caller's transaction."""
    if has_disc_column(conn):
        conn.execute(
            "UPDATE volume_events SET disc_id = ? WHERE event_id = ?",
            (disc_id, event_id),
        )


# ---------------------------------------------------------------------
# ISO image checks (#1183, #1202)
# ---------------------------------------------------------------------
#
# A check of an ISO image in the staging area (``verify --iso``, ``verify
# --all --iso``) says nothing about a disc (#906, #1005).  Since schema
# v12 it is a CONDITION_CHECK event, whose detail says whether it passed
# and names the ISO file by its name only (#1202: the events go onto
# every disc).  Before v12 it was a VERIFY_PASS or VERIFY_FAIL with no
# location and one of these details, the full path after it; the readers
# of disc results leave those out.

#: The details an ISO image check wrote before schema v12.
LEGACY_ISO_CHECK_DETAILS = ("ISO verify:", "Batch ISO verify:",
                            "Batch SHA-256 verify:")


def legacy_iso_check_sql(alias: str) -> str:
    """SQL true for an event of *alias* that is an ISO image check
    written before schema v12 (:data:`LEGACY_ISO_CHECK_DETAILS`)."""
    likes = " OR ".join(
        f"COALESCE({alias}.detail, '') LIKE '{d}%'"
        for d in LEGACY_ISO_CHECK_DETAILS)
    return f"({alias}.location IS NULL AND ({likes}))"


def failed_replacement_sql(alias: str) -> str:
    """SQL true for an event of *alias* (one naming no disc) about a new
    disc that failed its read-back and was not recorded, while the
    volume already had a disc recorded (#1207): a ``VERIFY_FAIL_REBURN``,
    or the read-back's ``VERIFY_FAIL`` the burn wrote with it (same
    volume, location and date).  It says nothing about a disc that is
    recorded."""
    return (
        f"({alias}.event_type = 'VERIFY_FAIL_REBURN' OR EXISTS ("
        f"SELECT 1 FROM volume_events r "
        f"WHERE r.volume_id = {alias}.volume_id "
        f"AND r.event_type = 'VERIFY_FAIL_REBURN' "
        f"AND r.location IS {alias}.location "
        f"AND julianday(r.event_date) = julianday({alias}.event_date)))"
    )


def is_legacy_iso_check(location: str | None, detail: str | None) -> bool:
    """Python twin of :func:`legacy_iso_check_sql`."""
    return location is None and (detail or "").startswith(
        LEGACY_ISO_CHECK_DETAILS)


def iso_check_detail(passed: bool, how: str, iso_name: str) -> str:
    """The detail of a CONDITION_CHECK for an ISO image check: whether it
    passed, how it was checked (*how*), and the ISO's file name."""
    return (f"ISO image check {'passed' if passed else 'FAILED'} ({how}): "
            f"{iso_name}; no disc was read")


def get_event(conn: sqlite3.Connection, event_id: int) -> VolumeEvent:
    """Fetch a single event by ID."""
    row = conn.execute(
        "SELECT * FROM volume_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Volume event {event_id} not found")
    return _row_to_event(row)


def get_events_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
    event_type: str | None = None,
) -> list[VolumeEvent]:
    """Return all events for a volume, optionally filtered by type.

    Results are ordered newest-first.
    """
    if event_type:
        rows = conn.execute(
            """SELECT * FROM volume_events
               WHERE volume_id = ? AND event_type = ?
               ORDER BY julianday(event_date) DESC, event_id DESC""",
            (volume_id, event_type),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM volume_events
               WHERE volume_id = ?
               ORDER BY julianday(event_date) DESC, event_id DESC""",
            (volume_id,),
        ).fetchall()
    return [_row_to_event(r) for r in rows]
