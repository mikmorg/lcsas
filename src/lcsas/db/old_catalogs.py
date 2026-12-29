"""What catalogs of schema v12 and older say only in a note (#1334).

Up to v12 several facts were kept only as the English text of a volume's
NOTE events: why a volume is deprecated, that nobody knows whether it was
burned, which burn session consolidates it, the statuses a status change
went between, and when a disc was retired or put back in service.  The ISO
image's hash and size were kept once for each burn session and again on
each disc.  Schema v13 gives each fact a column of its own, and nothing
reads the text any more.

An old catalog is still read in two ways, and both use this module, the
only one that reads the text of a note:

- the v12 -> v13 step (``migrate_v13.py``) fills the columns from it;
- a command that only reads runs on an older catalog as it is (#1096),
  and a disc catalog is never migrated.  The readers of these facts ask
  :func:`keeps_facts_in_notes` and take them from here when it is so.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import NamedTuple

from lcsas.constants import (
    AUTO_DEPRECATED_NOTE_PREFIX,
    REBUILD_UNKNOWN_NOTE_PREFIX,
    STATUS_BURNING,
    STATUS_DEPRECATED,
    STATUS_STAGING,
)


def columns(
    conn: sqlite3.Connection, table: str, schema: str = "main",
) -> frozenset[str]:
    """The columns of *table*; none when the catalog lacks the table."""
    return frozenset(
        str(r[1]) for r in conn.execute(f"PRAGMA {schema}.table_info({table})"))


def keeps_facts_in_notes(conn: sqlite3.Connection) -> bool:
    """True for a catalog older than schema v13."""
    return "deprecated_cause" not in columns(conn, "volumes")


_STATUS_CHANGE = re.compile(r"Status changed: ([A-Z]+) → ([A-Z]+)")
_CONSOLIDATION = "consolidation: packs staged into burn session "
_FATE = re.compile(r"disc at .* recorded as \w+", re.DOTALL)
_BACK = re.compile(r"disc at .* put back in service", re.DOTALL)
_DISC_NUMBER = re.compile(r"; disc number (\d+)$")


@dataclass
class NoteFacts:
    """The facts the notes of a catalog state (:func:`note_facts`)."""

    #: Volumes whose newest deprecation was the loss of their last disc in
    #: service, whatever their status now.
    deprecated_by_loss: set[int] = field(default_factory=set)
    #: Volumes a catalog rebuild marked "burn state unknown".
    burn_unknown: set[int] = field(default_factory=set)
    #: Volume -> the burn session of its newest consolidation.
    consolidation_session: dict[int, str] = field(default_factory=dict)
    #: Event -> the statuses its change went from and to.
    status_change: dict[int, tuple[str, str]] = field(default_factory=dict)
    #: Volume -> its status changes, oldest first.
    changes_of: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    #: Disc number -> when the disc was last retired (recorded deprecated,
    #: destroyed or lost), and last put back in service.
    retired_at: dict[int, str] = field(default_factory=dict)
    reinstated_at: dict[int, str] = field(default_factory=dict)


@dataclass
class _Disc:
    """A disc and where it was: ``(location, until)``, *until* None for
    where it is now, else the day it was moved from there (as a Julian
    day: the dates do not share one text format, #730)."""

    number: int
    places: list[tuple[str, float | None]]


def note_facts(
    conn: sqlite3.Connection, volume_id: int | None = None,
) -> NoteFacts:
    """What the notes say, of every volume or of *volume_id*.

    The newest note of a kind decides, by its date and then its number.  A
    note is matched to a disc by the disc it names (v12), else by its
    location column, never by the location in its text: ``location
    rename`` and ``location merge`` move the column and leave the text.
    A note put to no one disc counts for each disc it could be about: a
    disc is then read back once more, and none is called checked on doubt.
    """
    facts = NoteFacts()
    if not columns(conn, "volume_events"):
        return facts
    only = "" if volume_id is None else " AND volume_id = ?"
    args = () if volume_id is None else (volume_id,)
    disc_id = ("disc_id" if "disc_id" in columns(conn, "volume_events")
               else "NULL")
    discs = _discs_and_places(conn, only, args)
    for event_id, vid, date, day, location, named, detail in conn.execute(
        f"""SELECT event_id, volume_id, event_date, julianday(event_date),
                   location, {disc_id}, COALESCE(detail, '')
            FROM volume_events WHERE event_type = 'NOTE'{only}
            ORDER BY julianday(event_date), event_id""", args,
    ).fetchall():
        change = _STATUS_CHANGE.match(detail)
        if change is not None:
            old, new = change.groups()
            facts.status_change[event_id] = (old, new)
            facts.changes_of.setdefault(vid, []).append((old, new))
            if new == STATUS_DEPRECATED:
                facts.deprecated_by_loss.discard(vid)
        elif detail.startswith(AUTO_DEPRECATED_NOTE_PREFIX):
            facts.deprecated_by_loss.add(vid)
        elif detail.startswith(REBUILD_UNKNOWN_NOTE_PREFIX):
            facts.burn_unknown.add(vid)
        elif detail.startswith(_CONSOLIDATION):
            facts.consolidation_session[vid] = detail[len(_CONSOLIDATION):]
        elif _FATE.match(detail):
            for disc in _about(discs.get(vid, []), day, location, named,
                               detail):
                facts.retired_at[disc.number] = date
        elif _BACK.match(detail):
            found = discs.get(vid, [])
            for disc in (_about(found, day, location, named, detail)
                         or found):
                facts.reinstated_at[disc.number] = date
    return facts


def _discs_and_places(
    conn: sqlite3.Connection, only: str, args: tuple[int, ...],
) -> dict[int, list[_Disc]]:
    """Each volume's discs, with every place each was at."""
    found: dict[int, list[_Disc]] = {}
    if not columns(conn, "volume_copies"):
        return found
    for number, vid, location in conn.execute(
        f"SELECT id, volume_id, location FROM volume_copies "
        f"WHERE 1 = 1{only} ORDER BY id", args,
    ).fetchall():
        found.setdefault(vid, []).append(_Disc(number, [(location, None)]))
    for vid, day, detail in conn.execute(
        f"""SELECT volume_id, julianday(event_date), detail
            FROM volume_events WHERE event_type = 'LOCATION_MOVE'{only}""", args,
    ).fetchall():
        move = parse_move(detail)
        for disc in found.get(vid, []):
            if move is not None and move.disc_number in (None, disc.number):
                disc.places.append((move.from_location, day))
    return found


class Move(NamedTuple):
    """Where a LOCATION_MOVE's detail says the disc was before."""

    from_location: str
    #: None for a move from before v11, when discs had no numbers.
    disc_number: int | None


def parse_move(detail: str | None) -> Move | None:
    """What the detail of a LOCATION_MOVE event says, or None."""
    try:
        move = json.loads(detail or "")
    except ValueError:
        return None
    if not isinstance(move, dict) or not move.get("from_location"):
        return None
    number = move.get("disc_number")
    return Move(str(move["from_location"]),
                number if isinstance(number, int) else None)


def _about(
    discs: list[_Disc], day: float | None, location: str | None, named: int | None,
    detail: str,
) -> list[_Disc]:
    """The discs a fate or reinstatement note is about."""
    tag = _DISC_NUMBER.search(detail)
    number = named if named is not None else int(tag.group(1)) if tag else None
    of_number = [d for d in discs if d.number == number]
    if of_number:
        return of_number
    return [d for d in discs
            if any(place == location and (until is None or day is None or day <= until)
                   for place, until in d.places)]


# ---------------------------------------------------------------------
# The ISO image's hash and size
# ---------------------------------------------------------------------


class OldIso(NamedTuple):
    """The ISO of a volume as an old catalog states it."""

    sha256: str
    size_bytes: int | None
    #: Other hashes the catalog states for it (none, unless damaged).
    others: tuple[str, ...] = ()


def old_isos(
    conn: sqlite3.Connection, volume_id: int | None = None,
) -> dict[int, OldIso]:
    """The ISO hash and size of every volume, or of *volume_id*, from the
    rows of a catalog older than v13.

    The newest burn session with a hash decides, else a disc's row (one
    with a size first, then the newest).  A size missing there is taken
    from another row with the same hash.  A volume never burned whose
    newest session has no hash gets none, whatever else is stated: its
    stage did not finish (#665), and its ISO must not be burned.
    """
    only = "" if volume_id is None else " AND r.volume_id = ?"
    args = () if volume_id is None else (volume_id,)
    rows: dict[int, list[tuple[str, int | None]]] = {}
    unfinished: set[int] = set()
    sessions = columns(conn, "session_volumes")
    if "iso_sha256" in sessions:
        size = "r.iso_size_bytes" if "iso_size_bytes" in sessions else "NULL"
        newest: dict[int, bool] = {}
        for vid, sha, length in conn.execute(
            f"""SELECT r.volume_id, COALESCE(r.iso_sha256, ''), {size}
                FROM session_volumes r
                LEFT JOIN burn_sessions bs ON bs.session_id = r.session_id
                WHERE 1 = 1{only}
                ORDER BY julianday(bs.created_at) DESC, r.rowid DESC""", args,
        ).fetchall():
            newest.setdefault(vid, bool(sha))
            if sha:
                rows.setdefault(vid, []).append((str(sha), length))
        unfinished = {vid for vid, hashed in newest.items() if not hashed}
    discs = columns(conn, "volume_copies")
    if discs:
        with_disc = {int(r[0]) for r in conn.execute(
            f"SELECT DISTINCT r.volume_id FROM volume_copies r "
            f"WHERE 1 = 1{only}", args).fetchall()}
        unfinished -= with_disc
    if "iso_sha256" in discs:
        size = "r.iso_size_bytes" if "iso_size_bytes" in discs else "NULL"
        for vid, sha, length in conn.execute(
            f"""SELECT r.volume_id, r.iso_sha256, {size}
                FROM volume_copies r
                WHERE COALESCE(r.iso_sha256, '') != ''{only}
                ORDER BY ({size} IS NULL), r.id DESC""", args,
        ).fetchall():
            rows.setdefault(vid, []).append((str(sha), length))
    if unfinished:
        never = {int(r[0]) for r in conn.execute(
            "SELECT volume_id FROM volumes WHERE status IN (?, ?)",
            (STATUS_STAGING, STATUS_BURNING)).fetchall()}
        unfinished &= never
    found = {}
    for vid, stated in rows.items():
        if vid in unfinished:
            continue
        sha = stated[0][0]
        found[vid] = OldIso(
            sha,
            next((int(n) for s, n in stated if s == sha and n is not None),
                 None),
            tuple(sorted({s for s, _n in stated} - {sha})))
    return found


# ---------------------------------------------------------------------
# A lost disc before schema v11
# ---------------------------------------------------------------------


def told_lost(conn: sqlite3.Connection, volume_id: int, location: str) -> bool:
    """True when the newest fate note of the volume at *location* says
    "lost".  Before v11 (no ``lost`` column) the note alone told a lost
    disc from a destroyed one (Q38)."""
    for (detail,) in conn.execute(
        """SELECT COALESCE(detail, '') FROM volume_events
           WHERE volume_id = ? AND event_type = 'NOTE' AND location = ?
           ORDER BY julianday(event_date) DESC, event_id DESC""",
        (volume_id, location),
    ):
        if _FATE.match(detail):
            return str(detail).split(" recorded as ")[-1].startswith("lost")
    return False


# ---------------------------------------------------------------------
# A split record under a repository's name (#571, #1220)
# ---------------------------------------------------------------------


class SplitsByName(NamedTuple):
    """The split records whose key is no repository's ``repo_id``."""

    #: key -> the ``repo_id`` of the one repository it is the name of.
    of_repo: dict[str, str]
    #: key -> why it is put to no repository.
    of_none: dict[str, str]


def splits_by_name(conn: sqlite3.Connection) -> SplitsByName:
    """Whose the split records are that a build before v1.0.0-rc3 kept
    under the repository's name.

    A name is not one repository's: a retired one may share it.  So a
    record is a repository's only when no other repository has the name
    and that one has no record under its ``repo_id``."""
    found = SplitsByName({}, {})
    if (not columns(conn, "key_escrow")
            or not {"repo_id", "name"} <= columns(conn, "repositories")):
        return found
    ids = {str(r[0]) for r in conn.execute("SELECT repo_id FROM repositories")}
    recorded = {str(r[0]) for r in conn.execute(
        "SELECT repo_id FROM key_escrow")}
    for key in sorted(recorded - ids):
        named = [str(r[0]) for r in conn.execute(
            "SELECT repo_id FROM repositories WHERE name = ?", (key,))]
        if len(named) == 1 and named[0] not in recorded:
            found.of_repo[key] = named[0]
        elif not named:
            found.of_none[key] = "no repository has that name"
        elif len(named) == 1:
            found.of_none[key] = "that repository has a record of its own"
        else:
            found.of_none[key] = f"{len(named)} repositories have that name"
    return found
