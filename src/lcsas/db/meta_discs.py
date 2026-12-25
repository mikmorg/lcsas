"""The meta discs the owner has burned, and where each is kept (#1009).

A meta disc is not a volume (CONTEXT.md): it carries the recovery tools,
no catalog and no packs, and every one is labelled ``LCSAS_META``.  It is
burned with ``lcsas burn-iso``, which never opens a catalog, so the owner
records it with ``lcsas meta record --location NAME``.  Its fate is
recorded with the same ``lcsas disc`` and ``lcsas location move``
commands as a data disc's, with ``LCSAS_META`` for the label.

Schema v11 holds them in ``meta_discs``.  A catalog older than v11 has
no such table: the read paths here then see no meta disc.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from lcsas.db.models import MetaDisc
from lcsas.exceptions import InputError
from lcsas.utils.timestamps import utc_now

#: The label of every meta disc: its ISO volume ID, and what the owner
#: writes on it (docs/guides/getting-started.md, step 12).
META_LABEL = "LCSAS_META"


def has_meta_discs_table(conn: sqlite3.Connection) -> bool:
    """True on a catalog of schema v11 or later."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'meta_discs'"
    ).fetchone() is not None


def _row(row: sqlite3.Row) -> MetaDisc:
    return MetaDisc(
        id=int(row["id"]),
        location=str(row["location"]),
        status=str(row["status"]),
        burn_date=str(row["burn_date"]),
        lcsas_version=str(row["lcsas_version"] or ""),
        notes=str(row["notes"] or ""),
        lost=bool(row["lost"]),
    )


def list_meta_discs(
    conn: sqlite3.Connection,
    *,
    location: str | None = None,
    statuses: Sequence[str] | None = None,
) -> list[MetaDisc]:
    """Meta discs recorded (at *location*, with one of *statuses*), by
    location, then in service first, then newest first."""
    if not has_meta_discs_table(conn):
        return []
    sql = "SELECT * FROM meta_discs WHERE 1"
    params: list[object] = []
    if location is not None:
        sql += " AND location = ?"
        params.append(location)
    if statuses is not None:
        sql += f" AND status IN ({', '.join('?' for _ in statuses)})"
        params.extend(statuses)
    sql += (" ORDER BY location, (status = 'ACTIVE') DESC, "
            "julianday(burn_date) DESC, id DESC")
    return [_row(r) for r in conn.execute(sql, params).fetchall()]


def meta_disc_status_word(disc: MetaDisc) -> str:
    """A meta disc's status in the owner's words, as for a data disc."""
    if disc.status == "ACTIVE":
        return "in service"
    if disc.status == "DEPRECATED":
        return "deprecated"
    return "lost" if disc.lost else "destroyed"


def describe_meta_disc(disc: MetaDisc) -> str:
    """One line naming a meta disc for a list the owner picks from."""
    made = f", LCSAS {disc.lcsas_version}" if disc.lcsas_version else ""
    return (f"disc number {disc.id}: {meta_disc_status_word(disc)}, burned "
            f"{disc.burn_date[:10]}{made}")


def record_meta_disc(
    conn: sqlite3.Connection,
    location: str,
    *,
    burn_date: str | None = None,
    lcsas_version: str = "",
    notes: str = "",
) -> MetaDisc:
    """Record one meta disc burned and kept at *location*.  The location
    must be registered (``ValueError`` otherwise).  Commits."""
    from lcsas.utils.timestamps import to_utc_iso

    if conn.execute("SELECT 1 FROM locations WHERE name = ?",
                    (location,)).fetchone() is None:
        raise InputError(
            f"Location '{location}' is not registered. Add it with "
            f"'lcsas location add {location}', or name a registered one "
            f"('lcsas location list')."
        )
    when = burn_date or utc_now()
    when = to_utc_iso(when) or when
    cur = conn.execute(
        "INSERT INTO meta_discs (location, burn_date, lcsas_version, notes) "
        "VALUES (?, ?, ?, ?)",
        (location, when, lcsas_version, notes),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM meta_discs WHERE id = ?",
                       (cur.lastrowid,)).fetchone()
    return _row(row)


def select_meta_disc(
    conn: sqlite3.Connection,
    location: str,
    disc_number: int | None,
    *,
    prefer: Sequence[Sequence[str]],
    none_message: str,
) -> MetaDisc:
    """The one meta disc at *location* a command means: the rule of
    :func:`lcsas.db.volume_copies.select_disc`, for meta discs."""
    from lcsas.db.volume_copies import DiscChoiceError

    allowed = {s for group in prefer for s in group}
    if disc_number is not None:
        found = [d for d in list_meta_discs(conn, location=location)
                 if d.id == disc_number]
        if not found:
            raise DiscChoiceError(
                f"Disc number {disc_number} is not a meta disc at "
                f"'{location}'. 'lcsas location discs {location}' lists "
                f"the discs there."
            )
        if found[0].status not in allowed:
            raise DiscChoiceError(
                f"Meta disc number {disc_number} at '{location}' is "
                f"{meta_disc_status_word(found[0])}: {none_message}"
            )
        return found[0]
    for group in prefer:
        found = list_meta_discs(conn, location=location, statuses=group)
        if len(found) == 1:
            return found[0]
        if found:
            lines = "; ".join(describe_meta_disc(d) for d in found)
            raise DiscChoiceError(
                f"{len(found)} meta discs are recorded at '{location}' "
                f"({lines}). Say which one with --disc-number."
            )
    raise DiscChoiceError(none_message)


def _note(conn: sqlite3.Connection, disc_id: int, text: str) -> None:
    """Append a dated line to a meta disc's notes: its history (a meta
    disc has no volume, so no volume events)."""
    conn.execute(
        "UPDATE meta_discs SET notes = COALESCE(notes, '') || ? || "
        "char(10) WHERE id = ?",
        (f"{utc_now()[:10]} {text}", disc_id),
    )


def set_meta_disc_status(
    conn: sqlite3.Connection,
    disc: MetaDisc,
    status: str,
    *,
    lost: bool = False,
) -> None:
    """Record a meta disc's fate: deprecated, destroyed, lost, or back in
    service (``ACTIVE``).  Commits."""
    word = {"ACTIVE": "in service", "DEPRECATED": "deprecated"}.get(
        status, "lost" if lost else "destroyed")
    conn.execute(
        "UPDATE meta_discs SET status = ?, lost = ? WHERE id = ?",
        (status, int(lost and status == "DESTROYED"), disc.id),
    )
    was = meta_disc_status_word(disc)
    _note(conn, disc.id, f"recorded as {word} (it was {was})")
    conn.commit()


def move_meta_disc(
    conn: sqlite3.Connection, disc: MetaDisc, to_location: str,
) -> None:
    """Record a meta disc moving to *to_location* (registered).
    Commits."""
    if conn.execute("SELECT 1 FROM locations WHERE name = ?",
                    (to_location,)).fetchone() is None:
        raise InputError(
            f"Location '{to_location}' is not registered. Add it with "
            f"'lcsas location add {to_location}', then run the move again."
        )
    conn.execute("UPDATE meta_discs SET location = ? WHERE id = ?",
                 (to_location, disc.id))
    _note(conn, disc.id, f"moved from {disc.location} to {to_location}")
    conn.commit()


def meta_disc_summary(conn: sqlite3.Connection) -> str | None:
    """``2 (Home_Shelf, Offsite_Safe)``: how many meta discs are in
    service and where, for ``lcsas status``; None when the catalog has
    no meta disc table (older than v11)."""
    if not has_meta_discs_table(conn):
        return None
    kept = list_meta_discs(conn, statuses=("ACTIVE",))
    if not kept:
        return "none recorded"
    counts: dict[str, int] = {}
    for d in kept:
        counts[d.location] = counts.get(d.location, 0) + 1
    where = ", ".join(f"{loc}" if n == 1 else f"{loc} x{n}"
                      for loc, n in sorted(counts.items()))
    newest = max(kept, key=lambda d: (d.burn_date, d.id))
    made = (f"; newest burned {newest.burn_date[:10]} by LCSAS "
            f"{newest.lcsas_version}" if newest.lcsas_version else "")
    return f"{len(kept)} ({where}){made}"


def meta_disc_warnings(conn: sqlite3.Connection, version: str) -> list[str]:
    """What ``lcsas status`` says of the META discs beyond their count
    (#1318), for the release *version* in use:

    - a location that keeps data discs in service (of a durable volume:
      :func:`~lcsas.db.repos.locations_keeping_discs`, the locations the
      estate card names) has no META disc in service: a restore from its
      discs starts with a META disc, and the heir who goes to that
      location finds none;
    - the newest META disc in service at a location was recorded with
      another release.  ``lcsas_version`` is the release that ran ``meta
      record``, which is taken to be the one that made the disc: the
      catalog cannot read a META disc.  So the warning says "recorded
      with", names the routine (a new META disc for each location after
      an upgrade), and says how to end it when the disc there already is
      this release's: record it again.  Either way one ``meta record``
      by the release in use ends it.

    Empty when the catalog has no META disc table or records none in
    service: ``status`` then asks for the first record instead.
    """
    from lcsas.db.repos import locations_keeping_discs

    if not has_meta_discs_table(conn):
        return []
    kept = list_meta_discs(conn, statuses=("ACTIVE",))
    if not kept:
        return []
    newest: dict[str, MetaDisc] = {}
    for d in kept:
        best = newest.get(d.location)
        if best is None or (d.burn_date, d.id) > (best.burn_date, best.id):
            newest[d.location] = d
    lines = [
        f"WARNING: {loc} keeps data discs, but no META disc in service is "
        f"recorded there. A restore from the discs at {loc} starts with a "
        f"META disc (it holds the restore tools). Keep one there; when one "
        f"is there, record it with 'lcsas meta record --location {loc}'."
        for loc in locations_keeping_discs(conn)
        if loc not in newest
    ]
    for loc, disc in sorted(newest.items()):
        if disc.lcsas_version and disc.lcsas_version != version:
            day = disc.burn_date[:10]
            lines.append(
                f"WARNING: the newest META disc at {loc} (burned {day}) "
                f"was recorded with LCSAS {disc.lcsas_version}; the "
                f"release in use is {version}. A META disc holds the "
                f"restore tools of the release that made it. Make a new "
                f"one for {loc} with this release, keep the old one beside "
                f"it, and record the new one with 'lcsas meta record "
                f"--location {loc}'. If the disc there was already made "
                f"with LCSAS {version}, record it again with that command "
                f"and --burn-date {day}, then take the old record out of "
                f"service with 'lcsas disc deprecate {META_LABEL} {loc} "
                f"--disc-number {disc.id}'.")
    return lines
