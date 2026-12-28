"""CRUD operations for the volume_copies table: one row per disc.

Since schema v11 (#969) a disc has its own row, and its id is the disc
number the owner sees (CONTEXT.md, "Disc number").  Any number of discs
of one volume may be recorded at one location, and a row is never
overwritten by another disc: a disc burned to replace one in service
gets a new row, and the one it replaces is recorded deprecated.

A command names a disc by its volume's label and its location; when
several discs of the volume there could be meant, by its disc number
too (:func:`select_disc`).  Catalogs older than v11 have no ``uuid`` or
``lost`` column: the read paths here work on them as they are (the
read-only owner commands never migrate, #1096).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.models import VolumeCopy
from lcsas.exceptions import InputError, UsageError
from lcsas.utils.timestamps import AHEAD_SLACK, is_ahead, parse_utc, utc_now


def _volume_name(conn: sqlite3.Connection, volume_id: int) -> str:
    """A volume as messages name it: its label, the name the owner knows
    and writes on the disc, not its catalog row id (#968)."""
    row = conn.execute(
        "SELECT label FROM volumes WHERE volume_id = ?", (volume_id,)
    ).fetchone()
    return str(row[0]) if row is not None else f"volume {volume_id}"


def _get(row: sqlite3.Row, name: str, default: object) -> object:
    try:
        return row[name]
    except (IndexError, KeyError):
        return default


def _row_to_copy(row: sqlite3.Row) -> VolumeCopy:
    # iso_sha256, last_verified_at, media_serial may be absent on v3
    # catalogs; uuid and lost on catalogs older than v11.
    size = _get(row, "iso_size_bytes", None)
    return VolumeCopy(
        id=row["id"],
        volume_id=row["volume_id"],
        location=row["location"],
        status=row["status"],
        burn_date=row["burn_date"],
        notes=row["notes"],
        iso_sha256=_get(row, "iso_sha256", None),  # type: ignore[arg-type]
        last_verified_at=_get(row, "last_verified_at", None),  # type: ignore[arg-type]
        media_serial=str(_get(row, "media_serial", "") or ""),
        iso_size_bytes=int(size) if isinstance(size, int) else None,
        uuid=str(_get(row, "uuid", "") or ""),
        lost=bool(_get(row, "lost", 0)),
    )


# Newest first: in service before out of service, then by burn date and
# disc number.  Every listing of the discs at one place uses it.
_NEWEST_FIRST = (
    "(status = 'ACTIVE') DESC, julianday(burn_date) DESC, id DESC"
)


def discs_of_volume_at(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    statuses: Sequence[str] | None = None,
) -> list[VolumeCopy]:
    """Every disc of a volume recorded at *location* (with one of
    *statuses*, when given), in service first, then newest first."""
    sql = "SELECT * FROM volume_copies WHERE volume_id = ? AND location = ?"
    params: list[object] = [volume_id, location]
    if statuses is not None:
        sql += f" AND status IN ({', '.join('?' for _ in statuses)})"
        params.extend(statuses)
    rows = conn.execute(f"{sql} ORDER BY {_NEWEST_FIRST}", params).fetchall()
    return [_row_to_copy(r) for r in rows]


def get_disc(conn: sqlite3.Connection, disc_number: int) -> VolumeCopy | None:
    """The disc with this disc number, or None."""
    row = conn.execute(
        "SELECT * FROM volume_copies WHERE id = ?", (disc_number,)
    ).fetchone()
    return _row_to_copy(row) if row is not None else None


def describe_disc(conn: sqlite3.Connection, disc: VolumeCopy) -> str:
    """One line naming a disc for a list the owner picks from: its disc
    number, status, burn date and media batch."""
    batch = f", media batch {disc.media_serial}" if disc.media_serial else ""
    return (f"disc number {disc.number}: {disc_status_word(conn, disc)}, "
            f"burned {(disc.burn_date or '?')[:10]}{batch}")


class DiscChoiceError(InputError):
    """No disc, or more than one, fits what the owner named."""


def select_disc(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    disc_number: int | None,
    *,
    prefer: Sequence[Sequence[str]],
    none_message: str,
) -> VolumeCopy:
    """The one disc of a volume at *location* a command means.

    With *disc_number* it is that disc, which must be of this volume, at
    this location and in one of the statuses in *prefer*.  Without it,
    the first group of statuses in *prefer* with any disc there decides:
    one disc in it is the one meant; two or more need a disc number, and
    the error lists them (``--disc-number``).  Raises
    :class:`DiscChoiceError` with *none_message* when no disc fits.
    """
    label = _volume_name(conn, volume_id)
    allowed = {s for group in prefer for s in group}
    if disc_number is not None:
        disc = get_disc(conn, disc_number)
        if (disc is None or disc.volume_id != volume_id
                or disc.location != location):
            raise DiscChoiceError(
                f"Disc number {disc_number} is not a disc of {label} at "
                f"'{location}'. 'lcsas location discs {location}' lists "
                f"the discs there."
            )
        if disc.status not in allowed:
            raise DiscChoiceError(
                f"Disc number {disc_number} ({label} at '{location}') is "
                f"{disc_status_word(conn, disc)}: {none_message}"
            )
        return disc
    for group in prefer:
        found = discs_of_volume_at(conn, volume_id, location, group)
        if len(found) == 1:
            return found[0]
        if found:
            lines = "; ".join(describe_disc(conn, d) for d in found)
            raise DiscChoiceError(
                f"{len(found)} discs of {label} are recorded at "
                f"'{location}' ({lines}). Say which one with "
                f"--disc-number."
            )
    raise DiscChoiceError(none_message)


def add_volume_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    burn_date: str | None = None,
    notes: str = "",
    *,
    iso_sha256: str | None = None,
    iso_size_bytes: int | None = None,
    last_verified_at: str | None = None,
    media_serial: str = "",
    verified: bool | None = None,
    commit: bool = True,
) -> VolumeCopy:
    """Record a new disc of a volume at a location, as a new row.

    A disc already recorded there is never overwritten (schema v11,
    #969).  When exactly one disc of the volume is in service at
    *location*, the new disc replaces it (a re-burn there, ``burn
    --reburn`` or a newer receipt): that disc is recorded deprecated,
    with a NOTE naming the disc that replaced it, and the new disc
    takes its ISO hash and size when none is given (FMA-04: they are the
    volume's, and the portable SHA-256 verify depends on them).  With two
    or more in service there, none is replaced: the owner says which
    one went with ``lcsas disc deprecate``.  A deprecated, destroyed or
    lost disc there stays as it is.  The same disc recorded again (one
    in service there with this *burn_date*, given, and no other ISO hash:
    a re-run of the step that recorded it) is filled in, not doubled.

    A lost volume (DEPRECATED because its last in-service disc went)
    that gets a disc recorded here is back in service (#726): VERIFIED
    when the disc was verified, else BURNED
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`).
    *verified* says whether it was; None reads it from *last_verified_at*.
    A volume deprecated by consolidation stays DEPRECATED.
    """
    from lcsas.utils.timestamps import same_instant, to_utc_iso

    given_date = burn_date is not None
    if burn_date is None:
        burn_date = utc_now()
    # #730: one format (UTC ISO-8601) for new values; a receipt's burn
    # date may carry another offset.  Unreadable text is kept as given.
    burn_date = to_utc_iso(burn_date) or burn_date
    if last_verified_at is not None:
        last_verified_at = to_utc_iso(last_verified_at) or last_verified_at
    in_service = discs_of_volume_at(conn, volume_id, location, ("ACTIVE",))
    # The same disc recorded again (a re-run of the step that recorded
    # it): a disc in service there burned at the same instant, with no
    # other ISO hash.  It is filled in, never doubled.
    same = next((d for d in in_service
                 if given_date and same_instant(d.burn_date, burn_date)
                 and (iso_sha256 is None or not d.iso_sha256
                      or d.iso_sha256 == iso_sha256)), None)
    if same is not None:
        conn.execute(
            "UPDATE volume_copies SET "
            "iso_sha256 = COALESCE(NULLIF(iso_sha256, ''), ?), "
            "iso_size_bytes = COALESCE(iso_size_bytes, ?), "
            "last_verified_at = CASE WHEN ? IS NOT NULL AND "
            "(last_verified_at IS NULL OR julianday(?) > "
            "julianday(last_verified_at)) THEN ? ELSE last_verified_at END, "
            "media_serial = CASE WHEN ? != '' THEN ? ELSE media_serial END "
            "WHERE id = ?",
            (iso_sha256, iso_size_bytes, last_verified_at, last_verified_at,
             last_verified_at, media_serial, media_serial, same.id),
        )
        new_id = same.id
    else:
        new_id = _insert_disc(
            conn, volume_id, location, burn_date, notes,
            iso_sha256=iso_sha256, iso_size_bytes=iso_size_bytes,
            last_verified_at=last_verified_at, media_serial=media_serial,
            in_service=in_service,
        )
    VolumeLifecycle(conn).disc_back_in_service(
        volume_id, location=location,
        verified=(last_verified_at is not None if verified is None
                  else verified),
    )
    if commit:
        conn.commit()
    disc = get_disc(conn, new_id)
    if disc is None:
        raise RuntimeError(
            f"Failed to record the disc of {_volume_name(conn, volume_id)} "
            f"at {location}"
        )
    return disc


def _insert_disc(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    burn_date: str,
    notes: str,
    *,
    iso_sha256: str | None,
    iso_size_bytes: int | None,
    last_verified_at: str | None,
    media_serial: str,
    in_service: list[VolumeCopy],
) -> int:
    """Insert a new disc row for :func:`add_volume_copy`; when exactly
    one disc of the volume is in service at *location* (*in_service*),
    record it deprecated as the disc replaced.  Returns the new disc
    number."""
    replaced = in_service[0] if len(in_service) == 1 else None
    if replaced is not None:
        if iso_sha256 is None:
            iso_sha256 = replaced.iso_sha256
        if iso_size_bytes is None:
            iso_size_bytes = replaced.iso_size_bytes
    cur = conn.execute(
        """INSERT INTO volume_copies
               (volume_id, location, burn_date, notes, iso_sha256,
                iso_size_bytes, last_verified_at, media_serial)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (volume_id, location, burn_date, notes, iso_sha256,
         iso_size_bytes, last_verified_at, media_serial),
    )
    new_id = int(cur.lastrowid or 0)
    if replaced is not None:
        conn.execute(
            "UPDATE volume_copies SET status = 'DEPRECATED' WHERE id = ?",
            (replaced.id,),
        )
        _record_disc_fate(
            conn, replaced,
            f"deprecated (replaced by disc number {new_id}, burned "
            f"{burn_date[:10]})",
        )
    return new_id


def get_copy_at_location(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> VolumeCopy | None:
    """The disc of a volume at a location that stands for it there, or
    None: the newest disc in service there, else the newest disc recorded
    there whatever its status.  :func:`discs_of_volume_at` lists them all.
    """
    found = discs_of_volume_at(conn, volume_id, location)
    return found[0] if found else None


def has_verified_disc_at(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> bool:
    """True when the volume has a disc in service at *location* that passed
    verification: an ACTIVE row with a ``last_verified_at``.

    ``burn --session`` skips such a volume unless ``--reburn`` (#814).
    """
    return any(
        d.last_verified_at is not None
        for d in discs_of_volume_at(conn, volume_id, location, ("ACTIVE",))
    )


def why_disc_not_passed(
    conn: sqlite3.Connection, disc: VolumeCopy,
) -> str | None:
    """Why *disc* does not count as a disc that passed its check, as a
    few words for the owner; None when it does.  The one place that
    answers "has this disc passed?" (#1178, #1179).

    A disc has passed when it was read back after it was burned and no
    check since failed:

    - Its ``last_verified_at`` is set.  Only a read of that disc writes
      it: the burn's own read-back, a receipt whose disc was read back,
      ``verify --disc`` (alone or batch).  ``verify --mark-verified``,
      ``burn-iso --no-verify`` and a disc recorded with no read leave it
      NULL, and a new disc row never takes the stamp of the disc it
      replaces, so the stamp on the row is a read of this disc after
      its burn.  It is not compared with ``burn_date``: the
      ``verify --disc --location`` that records a disc stamps it a few
      milliseconds before the recorded burn date.
    - No ``VERIFY_FAIL`` or ``VERIFY_FAIL_REBURN`` of the volume newer
      than that stamp could be about this disc.  An event that names a
      disc (``disc_id``, schema v12, #1183) is about that disc alone.
      One that names none (every event written before v12, and a burn
      whose read-back failed, whose disc was not recorded) could be
      about this disc when it is at the disc's location, or has no
      location and is not an ISO image check (before v12, ``verify
      --disc`` and ``--mark-failed`` recorded none): the rule ``lcsas
      status`` uses for "needs re-burn", made strict because the caller
      cannot be undone.  A burn whose new disc failed while a disc was
      already recorded (``VERIFY_FAIL_REBURN``, and the read-back's
      ``VERIFY_FAIL`` of the same date) is about that new disc, never
      recorded, and does not count (#1207).  A pass after the failure stamps the disc
      again, so ``lcsas verify <label> --disc`` clears it.
    - It was not put back in service (``disc reinstate``) since that
      stamp: a deprecated or destroyed disc keeps its stamp when it is
      reinstated, but nothing read it then (#1178).  The note names the
      disc since v12; before, its location and text did.

    A disc moved since its stamp (``lcsas location move``, a
    ``LOCATION_MOVE`` event naming this disc number, or none) carries
    the failures and reinstatements of the place it came from, dated
    before the move, as well as those of where it is now (#1233).  An
    event that names the disc counts wherever it was.
    """
    from lcsas.db.volume_events import (
        LEGACY_ISO_CHECK_DETAILS,
        failed_replacement_sql,
        has_disc_column,
    )

    if disc.last_verified_at is None:
        return "never read back"
    stamp = disc.last_verified_at
    if conn.execute("SELECT julianday(?) IS NULL", (stamp,)).fetchone()[0]:
        return "the date of its last check cannot be read"
    # Where the disc was since the stamp: where it is now, and where each
    # move since took it from, until that move (#1233: 'location move'
    # keeps the row and its stamp, so a failure or a reinstatement at the
    # place it came from is about it too).
    windows: list[tuple[str, str | None]] = [(disc.location, None)]
    for event_date, detail in conn.execute(
        """SELECT event_date, detail FROM volume_events
           WHERE volume_id = ? AND event_type = 'LOCATION_MOVE'
             AND julianday(event_date) > julianday(?)""",
        (disc.volume_id, stamp),
    ):
        try:
            move = json.loads(detail or "")
        except ValueError:
            continue
        if not isinstance(move, dict) or not move.get("from_location"):
            continue
        number = move.get("disc_number")
        if number is not None and number != disc.id:
            continue  # another disc of the volume moved
        windows.append((str(move["from_location"]), str(event_date)))
    # NULL on a catalog older than v12: every event names no disc.
    named = "e.disc_id" if has_disc_column(conn) else "NULL"
    failed = reinstated = False
    for location, until in windows:
        note = f"disc at {location} put back in service"
        row = conn.execute(
            f"""SELECT EXISTS (
                      SELECT 1 FROM volume_events e
                      WHERE e.volume_id = ?
                        AND e.event_type IN ('VERIFY_FAIL',
                                             'VERIFY_FAIL_REBURN')
                        AND julianday(e.event_date) > julianday(?)
                        AND (? IS NULL
                             OR julianday(e.event_date) <= julianday(?))
                        AND ({named} = ?
                             OR ({named} IS NULL
                                 AND NOT {failed_replacement_sql("e")}
                                 AND (e.location = ?
                                      OR (e.location IS NULL
                                          AND COALESCE(e.detail, '')
                                              NOT LIKE ?
                                          AND COALESCE(e.detail, '')
                                              NOT LIKE ?
                                          AND COALESCE(e.detail, '')
                                              NOT LIKE ?))))),
                  EXISTS (
                      SELECT 1 FROM volume_events e
                      WHERE e.volume_id = ? AND e.event_type = 'NOTE'
                        AND (({named} = ?
                               AND e.detail LIKE 'disc at % put back in service%')
                             OR ({named} IS NULL
                                 AND e.location = ?
                                 AND substr(e.detail, 1, ?) = ?
                                 AND (instr(e.detail, '; disc number ') = 0
                                      OR e.detail LIKE ?)))
                        AND julianday(e.event_date) > julianday(?)
                        AND (? IS NULL
                             OR julianday(e.event_date) <= julianday(?)))""",
            (disc.volume_id, stamp, until, until, disc.id, location,
             *(f"{d}%" for d in LEGACY_ISO_CHECK_DETAILS),
             disc.volume_id, disc.id, location, len(note), note,
             f"%; disc number {disc.id}", stamp, until, until),
        ).fetchone()
        failed = failed or bool(row[0])
        reinstated = reinstated or bool(row[1])
    if failed:
        return "its last check failed"
    if reinstated:
        return "put back in service since its last check"
    return None


def disc_has_passed(conn: sqlite3.Connection, disc: VolumeCopy) -> bool:
    """True when *disc* was read back after its burn and no check since
    failed, nor was it put back in service since
    (:func:`why_disc_not_passed`)."""
    return why_disc_not_passed(conn, disc) is None


def get_disc_retired_at(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> str | None:
    """When a disc of the volume at *location* was last recorded
    deprecated, destroyed or lost (the event date of the newest NOTE
    written by ``_record_disc_fate``), or None if there is no such
    record (#666)."""
    # 'location rename' and 'location merge' change an event's location,
    # not its text: the name in the text can be an older one.
    for row in conn.execute(
        """SELECT event_date, detail FROM volume_events
           WHERE volume_id = ? AND event_type = 'NOTE' AND location = ?
           ORDER BY julianday(event_date) DESC, event_id DESC""",
        (volume_id, location),
    ):
        if _FATE_NOTE.match(str(row["detail"])):
            return str(row["event_date"])
    return None


def get_copies_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
    active_only: bool = True,
) -> list[VolumeCopy]:
    """Get all discs recorded for a specific volume, by disc number."""
    if active_only:
        rows = conn.execute(
            "SELECT * FROM volume_copies WHERE volume_id = ? "
            "AND status = 'ACTIVE' ORDER BY id",
            (volume_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM volume_copies WHERE volume_id = ? ORDER BY id",
            (volume_id,),
        ).fetchall()
    return [_row_to_copy(r) for r in rows]


def get_iso_sha256_for_label(
    conn: sqlite3.Connection,
    volume_label: str,
) -> str | None:
    """Return the recorded ISO SHA-256 for a volume label, or None.

    Phase 21.3 helper for the portable verifier.  Looks first at
    ``volume_copies`` (one row per disc, written when a disc is
    recorded), then falls back to the most recent ``session_volumes``
    row for the same volume (covers the staged-but-not-yet-burned case).

    Returns the first non-null hash found.  Returns ``None`` if the
    volume label is unknown OR none of its records carry a hash
    (older v3 catalogs, or discs recorded before Phase 13).
    """
    from lcsas.db.volumes import get_volume_by_label

    vol = get_volume_by_label(conn, volume_label)
    if vol is None:
        return None

    # Prefer volume_copies — written when a disc is recorded.
    for copy in get_copies_for_volume(conn, vol.volume_id, active_only=False):
        if copy.iso_sha256:
            return copy.iso_sha256

    # Fallback: session_volumes — written at ISO mastering time.  Pick
    # the latest session for this volume to favor the most recent burn.
    row = conn.execute(
        """SELECT sv.iso_sha256
           FROM session_volumes sv
           JOIN burn_sessions bs USING (session_id)
           WHERE sv.volume_id = ?
             AND sv.iso_sha256 IS NOT NULL
           ORDER BY julianday(bs.created_at) DESC
           LIMIT 1""",
        (vol.volume_id,),
    ).fetchone()
    if row and row["iso_sha256"]:
        return str(row["iso_sha256"])
    return None


def _require_location(conn: sqlite3.Connection, location: str) -> None:
    """#823: an unregistered target trips the foreign key; say what is
    wrong and how to fix it instead."""
    registered = conn.execute(
        "SELECT 1 FROM locations WHERE name = ?", (location,)
    ).fetchone()
    if registered is None:
        raise InputError(
            f"Location '{location}' is not registered. Add it with "
            f"'lcsas location add {location}', then run the move again."
        )


def move_volume_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    from_location: str,
    to_location: str,
    *,
    disc_number: int | None = None,
) -> VolumeCopy:
    """Record a disc in service moving from one location to another.

    The disc is the volume's one disc in service at *from_location*, or
    the one with *disc_number* when there are several.  Other discs of
    the volume may already be recorded at *to_location* (#969).  Also
    emits a LOCATION_MOVE row in ``volume_events`` so the audit trail
    captures every physical move (issue #16); the update and the event
    commit together.  Returns the disc as it was before the move.

    Raises:
        ValueError: *to_location* is not registered (#823), or no disc,
            or more than one, fits (:class:`DiscChoiceError`).
    """
    _require_location(conn, to_location)
    disc = select_disc(
        conn, volume_id, from_location, disc_number,
        prefer=(("ACTIVE",),),
        none_message=(f"No in-service disc of {_volume_name(conn, volume_id)}"
                      f" at '{from_location}'"),
    )
    from lcsas.db.volume_events import add_event, event_now

    # After every older record, a clock that is behind or not (#1216):
    # why_disc_not_passed ties a failure at the old place to this disc
    # only when it is dated before the move, and the move after the pass.
    now = event_now(conn, volume_id)
    conn.execute(
        """UPDATE volume_copies
           SET location = ?,
               notes = COALESCE(notes, '') || 'Moved from ' || ? || ' on ' || ? || char(10)
           WHERE id = ?""",
        (to_location, from_location, now, disc.id),
    )
    # Audit trail: record the move as a LOCATION_MOVE event. The new location
    # goes in the dedicated `location` column; from/to are also serialised
    # into `detail` so the original location is recoverable from the event row
    # alone. Same connection -> same transaction as the UPDATE above.
    detail = json.dumps(
        {"from_location": from_location, "to_location": to_location,
         "disc_number": disc.id}
    )
    add_event(conn, volume_id, "LOCATION_MOVE", location=to_location,
              detail=detail, event_date=now, disc_id=disc.id, commit=False)
    conn.commit()
    return disc


def discs_moved_away(
    conn: sqlite3.Connection, volume_id: int, location: str,
) -> list[VolumeCopy]:
    """The volume's discs in service that ``location move`` (or a merge)
    took from *location* and that are at another place now, by disc
    number (#1216): the receipt of such a disc's burn still names
    *location*."""
    moved: set[int | None] = set()
    for (detail,) in conn.execute(
        "SELECT detail FROM volume_events "
        "WHERE volume_id = ? AND event_type = 'LOCATION_MOVE'", (volume_id,),
    ):
        try:
            move = json.loads(detail or "")
        except ValueError:
            continue
        if isinstance(move, dict) and move.get("from_location") == location:
            # None: a move recorded before discs had numbers.
            moved.add(move.get("disc_number"))
    return [d for d in get_copies_for_volume(conn, volume_id)
            if d.location != location and (d.id in moved or None in moved)]


def touch_last_verified(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    *,
    disc_number: int | None = None,
    commit: bool = True,
) -> bool:
    """Stamp ``last_verified_at = now`` on the disc in service at a
    location: the one with *disc_number*, or the only one there.

    Returns True if a row was updated (BURN-04: re-verification evidence
    for the disc-rot re-check cadence).  With two or more in service
    there and no *disc_number*, nothing is stamped: the caller asks the
    owner which disc was read (:func:`select_disc`) before reading it.

    A lost volume whose disc was recorded again before #726 is still
    DEPRECATED with this ACTIVE disc; the disc just read puts it back in
    service, VERIFIED, as recording it would now (#752,
    :meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`).
    A volume deprecated by consolidation stays DEPRECATED.
    """
    try:
        disc = select_disc(
            conn, volume_id, location, disc_number,
            prefer=(("ACTIVE",),), none_message="no disc in service there",
        )
    except DiscChoiceError:
        return False
    from lcsas.db.volume_events import check_time

    now = check_time(conn, volume_id)
    conn.execute(
        "UPDATE volume_copies SET last_verified_at = ? WHERE id = ?",
        (now, disc.id),
    )
    VolumeLifecycle(conn).disc_back_in_service(
        volume_id, location=location, verified=True,
    )
    if commit:
        conn.commit()
    return True


def stamp_disc_read(
    conn: sqlite3.Connection, disc: VolumeCopy, read_at: str,
    media_batch: str = "",
) -> None:
    """*disc* was read back and passed at *read_at* (UTC ISO-8601), on
    another computer: stamp it unless a later read is on record.  A
    *media_batch* given is recorded too.  In the caller's transaction.

    A recorded read dated in the future (a clock that was ahead) is no
    later read: it is replaced, unless a failure or a reinstatement since
    *read_at* is on record, which it may have cleared."""
    from lcsas.db.volume_events import newest_doubt

    read, doubt = parse_utc(read_at), newest_doubt(conn, disc.volume_id)
    if (is_ahead(disc.last_verified_at) and read is not None
            and (doubt is None or doubt < read)):
        conn.execute(
            "UPDATE volume_copies SET last_verified_at = NULL WHERE id = ?",
            (disc.id,))
    conn.execute(
        "UPDATE volume_copies SET last_verified_at = CASE "
        "WHEN last_verified_at IS NULL OR julianday(?) > "
        "julianday(last_verified_at) THEN ? ELSE last_verified_at END, "
        "media_serial = CASE WHEN ? != '' THEN ? ELSE media_serial END "
        "WHERE id = ?",
        (read_at, read_at, media_batch, media_batch, disc.id),
    )


def fill_missing_iso(
    conn: sqlite3.Connection,
    disc: VolumeCopy,
    iso_sha256: str | None,
    iso_size_bytes: int | None,
) -> None:
    """Give *disc* the ISO hash and size it lacks, keeping any it has.

    A disc recorded by ``verify --disc --location`` after a rebuild has
    neither; a receipt of that disc fills them in (#754).  Writes in the
    caller's transaction.
    """
    conn.execute(
        "UPDATE volume_copies SET "
        "iso_sha256 = CASE WHEN COALESCE(iso_sha256, '') "
        "= '' THEN ? ELSE iso_sha256 END, "
        "iso_size_bytes = COALESCE(iso_size_bytes, ?) "
        "WHERE id = ?",
        (iso_sha256, iso_size_bytes, disc.id),
    )


def find_stale_copies(
    conn: sqlite3.Connection,
    older_than_days: int = 365,
    *,
    days_at: Mapping[str, int] | None = None,
    now: datetime | None = None,
) -> list[tuple[str, str, str | None]]:
    """ACTIVE discs whose ``last_verified_at`` is NULL or too old.

    Disc-rot re-verification cadence (FMA-05): returns
    ``(label, location, last_verified_at)`` tuples, never-verified
    (NULL) first, then oldest first.  Discs of DEPRECATED/DESTROYED
    volumes are excluded — those discs are already out of service.
    *days_at* gives a location its own number of days in place of
    *older_than_days* (#1302: offsite discs are read less often).

    A date in the future counts as too old (#1216): one of the clocks was
    wrong, so nobody can tell from it when the disc was read.  Reading
    the disc again gives it a true date (``check_time``).

    ``last_verified_at`` is compared and ordered as an instant
    (``julianday``), not as text: rows written before #730 or imported
    from receipts may carry another text form or offset.
    """
    if now is None:
        now = datetime.now(UTC)

    def cutoff(days: int) -> str:
        return (now - timedelta(days=days)).isoformat()

    own = sorted((days_at or {}).items())
    since = (f"CASE vc.location {'WHEN ? THEN ? ' * len(own)}ELSE ? END"
             if own else "?")
    ahead = (now + AHEAD_SLACK).isoformat()
    rows = conn.execute(
        f"""SELECT v.label, vc.location, vc.last_verified_at
           FROM volume_copies vc JOIN volumes v USING (volume_id)
           WHERE vc.status = 'ACTIVE'
             AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
             AND (julianday(vc.last_verified_at) IS NULL
                  OR julianday(vc.last_verified_at) < julianday({since})
                  OR julianday(vc.last_verified_at) > julianday(?))
           ORDER BY vc.last_verified_at IS NOT NULL,
                    julianday(vc.last_verified_at), v.label, vc.location,
                    vc.id""",
        (*(x for place, days in own for x in (place, cutoff(days))),
         cutoff(older_than_days), ahead),
    ).fetchall()
    return [
        (r["label"], r["location"], r["last_verified_at"]) for r in rows
    ]


def _has_lost_column(conn: sqlite3.Connection) -> bool:
    """True on a catalog of schema v11 or later (``volume_copies.lost``)."""
    return any(
        str(r[1]) == "lost"
        for r in conn.execute("PRAGMA table_info(volume_copies)").fetchall()
    )


def _record_disc_fate(
    conn: sqlite3.Connection,
    disc: VolumeCopy,
    fate: str,
) -> None:
    """Write the per-disc NOTE for a disc going out of service.

    One event per disc, last disc or not, so the volume's events always
    say what happened to each disc (by its disc number when the volume
    has more than one disc recorded there, :func:`_disc_number_tag`).
    The disc row's status (and ``lost``) is what the catalog relies on;
    up to v10 the note alone told a lost disc from a destroyed one
    (Q38).  Shares the caller's transaction; no commit.
    """
    from lcsas.db.volume_events import add_event
    add_event(
        conn, disc.volume_id, "NOTE",
        location=disc.location,
        detail=(f"{_disc_fate_prefix(disc.location)}{fate}"
                f"{_disc_number_tag(conn, disc)}"),
        disc_id=disc.id,
        commit=False,
    )


def _disc_number_tag(conn: sqlite3.Connection, disc: VolumeCopy) -> str:
    """``; disc number N`` for a NOTE about *disc*, when another disc of
    its volume is recorded at its location too; else "" (one disc there
    is named by its location alone, as before v11)."""
    others = conn.execute(
        "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ? "
        "AND location = ? AND id != ?",
        (disc.volume_id, disc.location, disc.id),
    ).fetchone()[0]
    return f"; disc number {disc.id}" if others else ""


#: A per-disc fate NOTE, whatever its location was called then.
_FATE_NOTE = re.compile(r"disc at .* recorded as (\w+)", re.DOTALL)


def _disc_fate_prefix(location: str) -> str:
    """The start of every per-disc fate NOTE (see get_disc_retired_at)."""
    return f"disc at {location} recorded as "


def _none_in_service(conn: sqlite3.Connection, volume_id: int,
                     location: str) -> str:
    return (f"No in-service disc of {_volume_name(conn, volume_id)} at "
            f"'{location}'")


def _none_recorded(conn: sqlite3.Connection, volume_id: int,
                   location: str) -> str:
    return (f"No disc of {_volume_name(conn, volume_id)} recorded at "
            f"'{location}'")


def disc_to_deprecate(
    conn: sqlite3.Connection, volume_id: int, location: str,
    disc_number: int | None = None,
) -> VolumeCopy:
    """The disc ``disc deprecate`` means (:func:`select_disc`)."""
    return select_disc(
        conn, volume_id, location, disc_number, prefer=(("ACTIVE",),),
        none_message=_none_in_service(conn, volume_id, location),
    )


def disc_to_destroy(
    conn: sqlite3.Connection, volume_id: int, location: str,
    disc_number: int | None = None,
) -> VolumeCopy:
    """The disc ``disc destroy`` means: the one in service or deprecated
    there, before one already destroyed or lost (its record is then
    corrected, e.g. from destroyed to lost).

    With one in service and a deprecated one, the owner says which: after
    a re-burn it is mostly the old, deprecated disc that is thrown away,
    and taking the one in service recorded the good disc as destroyed."""
    return select_disc(
        conn, volume_id, location, disc_number,
        prefer=(("ACTIVE", "DEPRECATED"), ("DESTROYED",)),
        none_message=_none_recorded(conn, volume_id, location),
    )


def disc_to_reinstate(
    conn: sqlite3.Connection, volume_id: int, location: str,
    disc_number: int | None = None,
) -> VolumeCopy:
    """The disc ``disc reinstate`` means: one out of service there."""
    if disc_number is None and not discs_of_volume_at(
        conn, volume_id, location, ("DEPRECATED", "DESTROYED"),
    ) and discs_of_volume_at(conn, volume_id, location, ("ACTIVE",)):
        raise DiscChoiceError(
            f"The disc of {_volume_name(conn, volume_id)} at '{location}' "
            f"is already in service"
        )
    return select_disc(
        conn, volume_id, location, disc_number,
        prefer=(("DEPRECATED", "DESTROYED"),),
        none_message=_none_recorded(conn, volume_id, location),
    )


def deprecate_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    *,
    disc_number: int | None = None,
) -> bool:
    """Mark a disc as deprecated (e.g. damaged): the volume's one disc
    in service at *location*, or the one with *disc_number*.

    Raises ValueError if no such disc is in service there.  Returns True
    when this was the volume's last ACTIVE disc and the volume itself
    was auto-demoted to DEPRECATED (BURN-10).
    """
    disc = disc_to_deprecate(conn, volume_id, location, disc_number)
    conn.execute(
        "UPDATE volume_copies SET status = 'DEPRECATED' WHERE id = ?",
        (disc.id,),
    )
    _record_disc_fate(conn, disc, "deprecated (out of service)")
    demoted = VolumeLifecycle(conn).last_disc_lost(
        volume_id, location=location, action="deprecated",
    ) is not None
    conn.commit()
    return demoted


def destroy_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    *,
    lost: bool = False,
    disc_number: int | None = None,
) -> bool:
    """Mark a disc as destroyed, or with *lost* as lost
    (:func:`disc_to_destroy` says which disc).

    Both record the disc status DESTROYED (Q38); since schema v11 the
    row's ``lost`` tells them apart, and the per-disc NOTE event says
    "destroyed" or "lost (whereabouts unknown)", as does the volume's
    auto-deprecation note when this was its last in-service disc.

    Raises ValueError if no disc is recorded at the location.  Returns
    True when this was the volume's last ACTIVE disc and the volume
    itself was auto-demoted to DEPRECATED (BURN-10): it is now a lost
    volume.
    """
    disc = disc_to_destroy(conn, volume_id, location, disc_number)
    if _has_lost_column(conn):
        conn.execute(
            "UPDATE volume_copies SET status = 'DESTROYED', lost = ? "
            "WHERE id = ?",
            (int(lost), disc.id),
        )
    else:
        conn.execute(
            "UPDATE volume_copies SET status = 'DESTROYED' WHERE id = ?",
            (disc.id,),
        )
    action = "lost" if lost else "destroyed"
    _record_disc_fate(
        conn, disc, "lost (whereabouts unknown)" if lost else "destroyed",
    )
    demoted = VolumeLifecycle(conn).last_disc_lost(
        volume_id, location=location, action=action,
    ) is not None
    conn.commit()
    return demoted


# ---------------------------------------------------------------------
# Media batches (#1097)
# ---------------------------------------------------------------------
#
# A media batch is blank discs from one manufacturing lot, which may age
# and fail together (CONTEXT.md).  It is kept in volume_copies.media_serial
# (schema v4), as free text the owner chooses: the lot number printed on
# the spindle, or any name for one box of blanks.


def clean_media_batch(text: str) -> str:
    """The media batch name *text* as stored: stripped of surrounding
    blanks.  Raises UsageError for an empty name or one with a control
    character (a newline would break every listing)."""
    name = text.strip()
    if not name:
        raise UsageError("--media-batch: give the batch a name, for "
                         "example the lot number on the spindle.")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise UsageError("--media-batch: the name may not contain a "
                         "control character such as a newline or tab.")
    return name


def set_media_batch(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    media_batch: str,
    *,
    disc_number: int | None = None,
) -> bool:
    """Record the media batch of a disc of a volume at *location*,
    whatever its status: the one with *disc_number*, else the one
    :func:`get_copy_at_location` names.  Returns False when no disc of
    the volume is recorded there.  Shares the caller's transaction; no
    commit."""
    if disc_number is not None:
        disc = get_disc(conn, disc_number)
        if disc is None or (disc.volume_id, disc.location) != (volume_id,
                                                               location):
            return False
    else:
        found = get_copy_at_location(conn, volume_id, location)
        if found is None:
            return False
        disc = found
    conn.execute(
        "UPDATE volume_copies SET media_serial = ? WHERE id = ?",
        (media_batch, disc.id),
    )
    return True


def stamp_media_batch_since(
    conn: sqlite3.Connection,
    volume_ids: list[int],
    location: str,
    media_batch: str,
    since: str,
) -> list[str]:
    """Record *media_batch* on the in-service discs of *volume_ids* at
    *location* that were recorded (burned) at or after *since*: the discs
    one ``lcsas burn`` run made.  A disc the run skipped keeps its older
    burn date and is left alone.  Returns their labels.  No commit."""
    labels: list[str] = []
    for vid in volume_ids:
        rows = conn.execute(
            """SELECT vc.id, v.label FROM volume_copies vc
               JOIN volumes v USING (volume_id)
               WHERE vc.volume_id = ? AND vc.location = ?
                 AND vc.status = 'ACTIVE'
                 AND julianday(vc.burn_date) >= julianday(?)""",
            (vid, location, since),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE volume_copies SET media_serial = ? WHERE id = ?",
                (media_batch, row["id"]),
            )
        if rows:
            labels.append(str(rows[0]["label"]))
    return labels


def discs_from_media_batch(
    conn: sqlite3.Connection, media_batch: str,
) -> list[tuple[str, VolumeCopy]]:
    """Every disc recorded from *media_batch*, any status, as
    ``(label, disc)`` by label, location and disc number."""
    rows = conn.execute(
        """SELECT v.label AS vlabel, vc.* FROM volume_copies vc
           JOIN volumes v USING (volume_id)
           WHERE vc.media_serial = ?
           ORDER BY v.label, vc.location, vc.id""",
        (media_batch,),
    ).fetchall()
    return [(str(r["vlabel"]), _row_to_copy(r)) for r in rows]


def media_batches(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every media batch recorded on some disc, with its disc count."""
    return [
        (str(r[0]), int(r[1])) for r in conn.execute(
            "SELECT media_serial, COUNT(*) FROM volume_copies "
            "WHERE media_serial != '' GROUP BY media_serial "
            "ORDER BY media_serial")
    ]


def disc_status_word(conn: sqlite3.Connection, disc: VolumeCopy) -> str:
    """A disc's status as the owner's words say it (CONTEXT.md): "in
    service", "deprecated", "destroyed" or "lost".  A lost and a destroyed
    disc share the DESTROYED status (Q38, ADR 0003); since schema v11 the
    row's ``lost`` tells them apart.  On an older catalog the newest fate
    note at the disc's location does, as it did then."""
    if disc.status == "ACTIVE":
        return "in service"
    if disc.status == "DEPRECATED":
        return "deprecated"
    if disc.uuid:
        return "lost" if disc.lost else "destroyed"
    for row in conn.execute(
        """SELECT detail FROM volume_events
           WHERE volume_id = ? AND event_type = 'NOTE' AND location = ?
           ORDER BY julianday(event_date) DESC, event_id DESC""",
        (disc.volume_id, disc.location),
    ):
        fate = _FATE_NOTE.match(str(row["detail"]))
        if fate is not None:
            return "lost" if fate.group(1) == "lost" else "destroyed"
    return "destroyed"


class LostDisc(NamedTuple):
    """A disc recorded as lost, as :func:`lost_discs` lists it."""

    label: str
    location: str
    volume_id: int
    #: The disc number (``volume_copies.id``).
    disc_number: int
    #: True when another disc of the volume is recorded at the same
    #: place, so the owner needs the disc number to name this one.
    needs_number: bool


def lost_discs(conn: sqlite3.Connection) -> list[LostDisc]:
    """Every disc recorded as lost (``disc destroy --lost``) and not put
    back in service, by label, location and disc number.  A lost disc
    shares the DESTROYED status with a destroyed one;
    :func:`disc_status_word` tells them apart (#1009).  Since schema v11
    one entry per lost disc, so two lost discs of one volume at one place
    are two entries."""
    rows = conn.execute(
        """SELECT v.label AS vlabel, vc.* FROM volume_copies vc
           JOIN volumes v USING (volume_id)
           WHERE vc.status = 'DESTROYED'
           ORDER BY v.label, vc.location, vc.id"""
    ).fetchall()
    found = [(str(r["vlabel"]), _row_to_copy(r)) for r in rows]
    return [
        LostDisc(label, d.location, d.volume_id, d.id,
                 bool(_disc_number_tag(conn, d)))
        for label, d in found
        if disc_status_word(conn, d) == "lost"
    ]


def reinstate_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    *,
    disc_number: int | None = None,
) -> tuple[str, bool]:
    """Put a deprecated, destroyed or lost disc back in service (#1097):
    a disc found again, or a mistyped ``disc deprecate``/``disc destroy``
    (:func:`disc_to_reinstate` says which disc).

    The reverse of :func:`deprecate_copy` and :func:`destroy_copy`.  The
    same disc row is ACTIVE again (and no longer lost), and a NOTE names
    the disc and says what it was, so the volume's events keep its whole
    history; the NOTE does not start with the fate prefix, so
    :func:`get_disc_retired_at` and the receipt guard (#666) do not read
    it as a fate.  A lost volume that gets its disc back is back in
    service through the same lifecycle event a disc recorded again sends
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`,
    ADR 0003 §6), as BURNED, not VERIFIED: nothing read the disc.  A disc
    that was lost was out of the owner's hands, so its
    ``last_verified_at`` is cleared, and ``status --stale-discs`` lists
    it first until it is read back.  A volume deprecated by consolidation
    stays DEPRECATED.

    Returns the disc's status word before (see :func:`disc_status_word`)
    and whether the volume came back in service.  Raises ValueError when
    no such disc of the volume is recorded at *location* or it is already
    in service.  Commits.
    """
    disc = disc_to_reinstate(conn, volume_id, location, disc_number)
    was = disc_status_word(conn, disc)
    lost_col = ", lost = 0" if _has_lost_column(conn) else ""
    if was == "lost":
        conn.execute(
            f"UPDATE volume_copies SET status = 'ACTIVE', "
            f"last_verified_at = NULL{lost_col} WHERE id = ?",
            (disc.id,),
        )
    else:
        conn.execute(
            f"UPDATE volume_copies SET status = 'ACTIVE'{lost_col} "
            f"WHERE id = ?",
            (disc.id,),
        )
    from lcsas.db.volume_events import add_event
    add_event(
        conn, volume_id, "NOTE",
        location=location,
        detail=(f"disc at {location} put back in service (it was {was})"
                f"{_disc_number_tag(conn, disc)}"),
        disc_id=disc.id,
        commit=False,
    )
    revived = VolumeLifecycle(conn).disc_back_in_service(
        volume_id, location=location, verified=False,
    ) is not None
    conn.commit()
    return was, revived


def discs_at_location(
    conn: sqlite3.Connection, location: str,
) -> list[tuple[str, VolumeCopy]]:
    """Every disc recorded at *location*, any status, as ``(label,
    disc)`` by label and disc number (``lcsas location discs``, #1097)."""
    rows = conn.execute(
        """SELECT v.label AS vlabel, vc.* FROM volume_copies vc
           JOIN volumes v USING (volume_id)
           WHERE vc.location = ?
           ORDER BY v.label, vc.id""",
        (location,),
    ).fetchall()
    return [(str(r["vlabel"]), _row_to_copy(r)) for r in rows]
