"""CRUD operations for the volume_copies table."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.models import VolumeCopy
from lcsas.utils.timestamps import utc_now


def _volume_name(conn: sqlite3.Connection, volume_id: int) -> str:
    """A volume as messages name it: its label, the name the owner knows
    and writes on the disc, not its catalog row id (#968)."""
    row = conn.execute(
        "SELECT label FROM volumes WHERE volume_id = ?", (volume_id,)
    ).fetchone()
    return str(row[0]) if row is not None else f"volume {volume_id}"


def _row_to_copy(row: sqlite3.Row) -> VolumeCopy:
    # iso_sha256, last_verified_at, media_serial may be absent on v3 catalogs
    try:
        iso_sha256 = row["iso_sha256"]
    except (IndexError, KeyError):
        iso_sha256 = None
    try:
        last_verified_at = row["last_verified_at"]
    except (IndexError, KeyError):
        last_verified_at = None
    try:
        media_serial = row["media_serial"]
    except (IndexError, KeyError):
        media_serial = ""
    try:
        iso_size_bytes = row["iso_size_bytes"]
    except (IndexError, KeyError):
        iso_size_bytes = None
    return VolumeCopy(
        id=row["id"],
        volume_id=row["volume_id"],
        location=row["location"],
        status=row["status"],
        burn_date=row["burn_date"],
        notes=row["notes"],
        iso_sha256=iso_sha256,
        last_verified_at=last_verified_at,
        media_serial=media_serial,
        iso_size_bytes=iso_size_bytes,
    )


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
    """Record a disc of a volume at a location.

    If a disc is already recorded at this location (re-burn), the burn_date,
    notes, and verification evidence are updated in-place: the row
    describes the NEW disc, so a stale ``last_verified_at`` from the
    replaced disc must not survive the re-burn.

    Evidence is never destroyed by an *absent* value (FMA-04): a caller
    that omits ``iso_sha256`` / ``iso_size_bytes`` / ``media_serial``
    must not blank what a previous verified burn recorded — that hash is
    what the portable SHA-256 verify fallback depends on.  Provided
    (non-NULL / non-empty) values still replace, because they describe
    the new disc.

    A lost volume (DEPRECATED because its last in-service disc went)
    that gets a disc recorded here is back in service (#726): VERIFIED
    when the disc was verified, else BURNED
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`).
    *verified* says whether it was; None reads it from *last_verified_at*.
    A volume deprecated by consolidation stays DEPRECATED.
    """
    from lcsas.utils.timestamps import to_utc_iso

    if burn_date is None:
        burn_date = utc_now()
    # #730: one format (UTC ISO-8601) for new values; a receipt's burn
    # date may carry another offset.  Unreadable text is kept as given.
    burn_date = to_utc_iso(burn_date) or burn_date
    if last_verified_at is not None:
        last_verified_at = to_utc_iso(last_verified_at) or last_verified_at
    conn.execute(
        """INSERT INTO volume_copies
               (volume_id, location, burn_date, notes, iso_sha256,
                iso_size_bytes, last_verified_at, media_serial)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(volume_id, location) DO UPDATE SET
               burn_date        = excluded.burn_date,
               notes            = excluded.notes,
               status           = 'ACTIVE',
               iso_sha256       = COALESCE(excluded.iso_sha256,
                                           volume_copies.iso_sha256),
               iso_size_bytes   = COALESCE(excluded.iso_size_bytes,
                                           volume_copies.iso_size_bytes),
               last_verified_at = excluded.last_verified_at,
               media_serial     = CASE WHEN excluded.media_serial != ''
                                       THEN excluded.media_serial
                                       ELSE volume_copies.media_serial END""",
        (volume_id, location, burn_date, notes, iso_sha256,
         iso_size_bytes, last_verified_at, media_serial),
    )
    VolumeLifecycle(conn).disc_back_in_service(
        volume_id, location=location,
        verified=(last_verified_at is not None if verified is None
                  else verified),
    )
    if commit:
        conn.commit()
    # Fetch by (volume_id, location) instead of lastrowid (unreliable after UPSERT on SQLite < 3.35)
    row = conn.execute(
        "SELECT * FROM volume_copies WHERE volume_id = ? AND location = ? AND status = 'ACTIVE'",
        (volume_id, location),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"Failed to insert/update the disc record for "
            f"{_volume_name(conn, volume_id)} at {location}"
        )
    return _row_to_copy(row)


def get_copy_at_location(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> VolumeCopy | None:
    """The disc record of a volume at a location, whatever its status, or None.

    There is at most one per (volume, location): the upsert in
    :func:`add_volume_copy` reuses the row.
    """
    row = conn.execute(
        "SELECT * FROM volume_copies WHERE volume_id = ? AND location = ?",
        (volume_id, location),
    ).fetchone()
    return _row_to_copy(row) if row is not None else None


def has_verified_disc_at(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> bool:
    """True when the volume has a disc in service at *location* that passed
    verification: an ACTIVE row with a ``last_verified_at``.

    ``burn --session`` skips such a volume unless ``--reburn`` (#814).
    """
    copy = get_copy_at_location(conn, volume_id, location)
    return (copy is not None and copy.status == "ACTIVE"
            and copy.last_verified_at is not None)


def get_disc_retired_at(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> str | None:
    """When the disc at *location* was last recorded deprecated, destroyed
    or lost (the event date of the newest NOTE written by
    ``_record_disc_fate``), or None if there is no such record (#666)."""
    prefix = _disc_fate_prefix(location)
    for row in conn.execute(
        """SELECT event_date, detail FROM volume_events
           WHERE volume_id = ? AND event_type = 'NOTE' AND location = ?
           ORDER BY julianday(event_date) DESC, event_id DESC""",
        (volume_id, location),
    ):
        if str(row["detail"]).startswith(prefix):
            return str(row["event_date"])
    return None


def get_copies_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
    active_only: bool = True,
) -> list[VolumeCopy]:
    """Get all discs recorded for a specific volume."""
    if active_only:
        rows = conn.execute(
            "SELECT * FROM volume_copies WHERE volume_id = ? AND status = 'ACTIVE'",
            (volume_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM volume_copies WHERE volume_id = ?",
            (volume_id,),
        ).fetchall()
    return [_row_to_copy(r) for r in rows]


def get_iso_sha256_for_label(
    conn: sqlite3.Connection,
    volume_label: str,
) -> str | None:
    """Return the recorded ISO SHA-256 for a volume label, or None.

    Phase 21.3 helper for the portable verifier.  Looks first at
    ``volume_copies`` (one row per location, written at burn time when
    a disc lands at a location), then falls back to the most recent
    ``session_volumes`` row for the same volume (covers the staged-but-
    not-yet-burned-to-a-location case).

    Returns the first non-null hash found.  Returns ``None`` if the
    volume label is unknown OR none of its records carry a hash
    (older v3 catalogs, or discs recorded before Phase 13).
    """
    from lcsas.db.volumes import get_volume_by_label

    vol = get_volume_by_label(conn, volume_label)
    if vol is None:
        return None

    # Prefer volume_copies — per-location, written at burn-to-disc time.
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


def move_volume_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    from_location: str,
    to_location: str,
) -> None:
    """Record a physical disc moving from one location to another.

    Also emits a LOCATION_MOVE row in ``volume_events`` so the audit trail
    captures every physical move (issue #16). The update and the event
    insert share a single transaction so they commit atomically.

    Raises:
        ValueError: *to_location* is not registered (#823), a disc of the
            volume is already recorded there, or no in-service disc of
            the volume is at *from_location*.
    """
    # #823: an unregistered target trips the foreign key, which used to
    # be reported as "already recorded" (the UNIQUE case).  Say what is
    # wrong and how to fix it.
    registered = conn.execute(
        "SELECT 1 FROM locations WHERE name = ?", (to_location,)
    ).fetchone()
    if registered is None:
        raise ValueError(
            f"Location '{to_location}' is not registered. Add it with "
            f"'lcsas location add {to_location}', then run the move again."
        )
    now = utc_now()
    try:
        result = conn.execute(
            """UPDATE volume_copies
               SET location = ?,
                   notes = COALESCE(notes, '') || 'Moved from ' || ? || ' on ' || ? || char(10)
               WHERE volume_id = ? AND location = ? AND status = 'ACTIVE'""",
            (to_location, from_location, now, volume_id, from_location),
        )
    except sqlite3.IntegrityError:
        raise ValueError(
            f"A disc of {_volume_name(conn, volume_id)} is already recorded "
            f"at '{to_location}'. "
            f"The disc cannot be moved there without first removing that disc record."
        ) from None
    if result.rowcount == 0:
        raise ValueError(
            f"No in-service disc of {_volume_name(conn, volume_id)} at "
            f"'{from_location}'"
        )
    # Audit trail: record the move as a LOCATION_MOVE event. The new location
    # goes in the dedicated `location` column; from/to are also serialised
    # into `detail` so the original location is recoverable from the event row
    # alone. Same connection -> same transaction as the UPDATE above.
    detail = json.dumps(
        {"from_location": from_location, "to_location": to_location}
    )
    conn.execute(
        """INSERT INTO volume_events (volume_id, event_type, event_date, location, detail)
           VALUES (?, ?, ?, ?, ?)""",
        (volume_id, "LOCATION_MOVE", now, to_location, detail),
    )
    conn.commit()


def touch_last_verified(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    *,
    commit: bool = True,
) -> bool:
    """Stamp ``last_verified_at = now`` on the ACTIVE disc at a location.

    Returns True if a row was updated (BURN-04: re-verification evidence
    for the disc-rot re-check cadence).

    A lost volume whose disc was recorded again before #726 is still
    DEPRECATED with this ACTIVE disc; the disc just read puts it back in
    service, VERIFIED, as recording it would now (#752,
    :meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`).
    A volume deprecated by consolidation stays DEPRECATED.
    """
    now = utc_now()
    result = conn.execute(
        """UPDATE volume_copies SET last_verified_at = ?
           WHERE volume_id = ? AND location = ? AND status = 'ACTIVE'""",
        (now, volume_id, location),
    )
    if result.rowcount > 0:
        VolumeLifecycle(conn).disc_back_in_service(
            volume_id, location=location, verified=True,
        )
    if commit:
        conn.commit()
    return result.rowcount > 0


def find_stale_copies(
    conn: sqlite3.Connection,
    older_than_days: int = 365,
    *,
    now: datetime | None = None,
) -> list[tuple[str, str, str | None]]:
    """ACTIVE discs whose ``last_verified_at`` is NULL or too old.

    Disc-rot re-verification cadence (FMA-05): returns
    ``(label, location, last_verified_at)`` tuples, never-verified
    (NULL) first, then oldest first.  Discs of DEPRECATED/DESTROYED
    volumes are excluded — those discs are already out of service.

    ``last_verified_at`` is compared and ordered as an instant
    (``julianday``), not as text: rows written before #730 or imported
    from receipts may carry another text form or offset.
    """
    if now is None:
        now = datetime.now(UTC)
    cutoff = (now - timedelta(days=older_than_days)).isoformat()
    rows = conn.execute(
        """SELECT v.label, vc.location, vc.last_verified_at
           FROM volume_copies vc JOIN volumes v USING (volume_id)
           WHERE vc.status = 'ACTIVE'
             AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
             AND (julianday(vc.last_verified_at) IS NULL
                  OR julianday(vc.last_verified_at) < julianday(?))
           ORDER BY vc.last_verified_at IS NOT NULL,
                    julianday(vc.last_verified_at), v.label, vc.location""",
        (cutoff,),
    ).fetchall()
    return [
        (r["label"], r["location"], r["last_verified_at"]) for r in rows
    ]


def _record_disc_fate(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    fate: str,
) -> None:
    """Write the per-disc NOTE event for ``lcsas disc deprecate/destroy``.

    One event per call, last disc or not, so the volume's events always
    say what happened to each disc.  A lost disc and a destroyed disc
    share the DESTROYED disc status; only this note tells them apart
    (Q38).  Shares the caller's transaction; no commit.
    """
    from lcsas.db.volume_events import add_event
    add_event(
        conn, volume_id, "NOTE",
        location=location,
        detail=f"{_disc_fate_prefix(location)}{fate}",
        commit=False,
    )


def _disc_fate_prefix(location: str) -> str:
    """The start of every per-disc fate NOTE (see get_disc_retired_at)."""
    return f"disc at {location} recorded as "


def deprecate_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> bool:
    """Mark a disc as deprecated (e.g. damaged).

    Raises ValueError if no ACTIVE disc is recorded at the location.
    Returns True when this was the volume's last ACTIVE disc and the volume
    itself was auto-demoted to DEPRECATED (BURN-10).
    """
    result = conn.execute(
        """UPDATE volume_copies SET status = 'DEPRECATED'
           WHERE volume_id = ? AND location = ? AND status = 'ACTIVE'""",
        (volume_id, location),
    )
    if result.rowcount == 0:
        raise ValueError(
            f"No in-service disc of {_volume_name(conn, volume_id)} at "
            f"'{location}'"
        )
    _record_disc_fate(
        conn, volume_id, location, "deprecated (out of service)"
    )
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
) -> bool:
    """Mark a disc as destroyed, or with *lost* as lost.

    Both record the disc status DESTROYED (no schema change, Q38); the
    per-disc NOTE event says "destroyed" or "lost (whereabouts unknown)",
    and so does the volume's auto-deprecation note when this was its last
    in-service disc.

    Raises ValueError if no disc is recorded at the location.  Returns
    True when this was the volume's last ACTIVE disc and the volume
    itself was auto-demoted to DEPRECATED (BURN-10): it is now a lost
    volume.
    """
    result = conn.execute(
        """UPDATE volume_copies SET status = 'DESTROYED'
           WHERE volume_id = ? AND location = ?""",
        (volume_id, location),
    )
    if result.rowcount == 0:
        raise ValueError(
            f"No disc of {_volume_name(conn, volume_id)} recorded at "
            f"'{location}'"
        )
    action = "lost" if lost else "destroyed"
    _record_disc_fate(
        conn, volume_id, location,
        "lost (whereabouts unknown)" if lost else "destroyed",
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
    blanks.  Raises ValueError for an empty name or one with a control
    character (a newline would break every listing)."""
    name = text.strip()
    if not name:
        raise ValueError("--media-batch: give the batch a name, for "
                         "example the lot number on the spindle.")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("--media-batch: the name may not contain a "
                         "control character such as a newline or tab.")
    return name


def set_media_batch(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
    media_batch: str,
) -> bool:
    """Record the media batch of the disc of a volume at *location*,
    whatever its status.  Returns False when no disc of the volume is
    recorded there.  Shares the caller's transaction; no commit."""
    result = conn.execute(
        "UPDATE volume_copies SET media_serial = ? "
        "WHERE volume_id = ? AND location = ?",
        (media_batch, volume_id, location),
    )
    return result.rowcount > 0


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
        row = conn.execute(
            """SELECT v.label FROM volume_copies vc
               JOIN volumes v USING (volume_id)
               WHERE vc.volume_id = ? AND vc.location = ?
                 AND vc.status = 'ACTIVE'
                 AND julianday(vc.burn_date) >= julianday(?)""",
            (vid, location, since),
        ).fetchone()
        if row is not None and set_media_batch(conn, vid, location, media_batch):
            labels.append(str(row["label"]))
    return labels


def discs_from_media_batch(
    conn: sqlite3.Connection, media_batch: str,
) -> list[tuple[str, VolumeCopy]]:
    """Every disc recorded from *media_batch*, any status, as
    ``(label, disc)`` by label then location."""
    rows = conn.execute(
        """SELECT v.label AS vlabel, vc.* FROM volume_copies vc
           JOIN volumes v USING (volume_id)
           WHERE vc.media_serial = ?
           ORDER BY v.label, vc.location""",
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


def disc_status_word(
    conn: sqlite3.Connection, volume_id: int, location: str, status: str,
) -> str:
    """A disc's status as the owner's words say it (CONTEXT.md): "in
    service", "deprecated", "destroyed" or "lost".  A lost and a destroyed
    disc share the DESTROYED status; the newest fate note tells them apart
    (Q38, ADR 0003)."""
    if status == "ACTIVE":
        return "in service"
    if status == "DEPRECATED":
        return "deprecated"
    prefix = _disc_fate_prefix(location)
    for row in conn.execute(
        """SELECT detail FROM volume_events
           WHERE volume_id = ? AND event_type = 'NOTE' AND location = ?
           ORDER BY julianday(event_date) DESC, event_id DESC""",
        (volume_id, location),
    ):
        detail = str(row["detail"])
        if detail.startswith(prefix):
            return "lost" if detail[len(prefix):].startswith("lost") else "destroyed"
    return "destroyed"


def lost_discs(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    """Every disc recorded as lost (``disc destroy --lost``) and not put
    back in service: ``(label, location, volume_id)``, by label then
    location.  A lost disc shares the DESTROYED status with a destroyed
    one; :func:`disc_status_word` tells them apart (#1009)."""
    rows = conn.execute(
        """SELECT v.label, vc.location, vc.volume_id
           FROM volume_copies vc JOIN volumes v USING (volume_id)
           WHERE vc.status = 'DESTROYED'
           ORDER BY v.label, vc.location"""
    ).fetchall()
    return [
        (str(r[0]), str(r[1]), int(r[2])) for r in rows
        if disc_status_word(conn, int(r[2]), str(r[1]), "DESTROYED") == "lost"
    ]


def reinstate_copy(
    conn: sqlite3.Connection,
    volume_id: int,
    location: str,
) -> tuple[str, bool]:
    """Put a deprecated, destroyed or lost disc back in service (#1097):
    a disc found again, or a mistyped ``disc deprecate``/``disc destroy``.

    The reverse of :func:`deprecate_copy` and :func:`destroy_copy`.  The
    disc is ACTIVE again and a NOTE says what it was; the NOTE does not
    start with the fate prefix, so :func:`get_disc_retired_at` and the
    receipt guard (#666) do not read it as a fate.  A lost volume that
    gets its disc back is back in service through the same lifecycle
    event a disc recorded again sends
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.disc_back_in_service`,
    ADR 0003 §6), as BURNED, not VERIFIED: nothing read the disc.  A disc
    that was lost was out of the owner's hands, so its
    ``last_verified_at`` is cleared, and ``status --stale-discs`` lists
    it first until it is read back.  A volume deprecated by consolidation
    stays DEPRECATED.

    Returns the disc's status word before (see :func:`disc_status_word`)
    and whether the volume came back in service.  Raises ValueError when
    no disc of the volume is recorded at *location* or it is already in
    service.  Commits.
    """
    copy = get_copy_at_location(conn, volume_id, location)
    if copy is None:
        raise ValueError(
            f"No disc of {_volume_name(conn, volume_id)} recorded at "
            f"'{location}'"
        )
    if copy.status == "ACTIVE":
        raise ValueError(
            f"The disc of {_volume_name(conn, volume_id)} at '{location}' "
            f"is already in service"
        )
    was = disc_status_word(conn, volume_id, location, copy.status)
    if was == "lost":
        conn.execute(
            "UPDATE volume_copies SET status = 'ACTIVE', last_verified_at = NULL "
            "WHERE volume_id = ? AND location = ?",
            (volume_id, location),
        )
    else:
        conn.execute(
            "UPDATE volume_copies SET status = 'ACTIVE' "
            "WHERE volume_id = ? AND location = ?",
            (volume_id, location),
        )
    from lcsas.db.volume_events import add_event
    add_event(
        conn, volume_id, "NOTE",
        location=location,
        detail=f"disc at {location} put back in service (it was {was})",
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
    disc)`` by label (``lcsas location discs``, #1097)."""
    rows = conn.execute(
        """SELECT v.label AS vlabel, vc.* FROM volume_copies vc
           JOIN volumes v USING (volume_id)
           WHERE vc.location = ?
           ORDER BY v.label""",
        (location,),
    ).fetchall()
    return [(str(r["vlabel"]), _row_to_copy(r)) for r in rows]
