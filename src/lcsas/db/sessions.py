"""CRUD operations for the burn_sessions and session_volumes tables.

How far a burn session is (:attr:`~lcsas.db.models.BurnSession.status`)
is worked out from its volumes each time it is read
(:func:`_progress_sql`); the catalog stores only that it was staged, or
cleaned (#1216, #1334).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lcsas.constants import (
    SESSION_CLEANED,
    SESSION_COMPLETE,
    SESSION_PARTIAL,
    SESSION_STAGED,
)
from lcsas.db.models import BurnSession, SessionVolume
from lcsas.utils.labels import generate_session_id


def recorded_path(value: str) -> Path | None:
    """A path a catalog row records (a session's ``staging_dir``, a
    volume's ``iso_path``), or None when it is blank.

    A disc copy of the catalog carries none of this computer's paths
    (#958), so a catalog rebuilt from discs has blank ones: the folder
    or the ISO is not on this computer.  Never ``Path('')``, which is the
    current folder.
    """
    return Path(value) if value else None


def _progress_sql(alias: str) -> str:
    """SQL text: the status of a ``burn_sessions`` row *alias*, the one
    rule for it.

    - CLEANED: as stored (``stage --clean``, ``session abort``).
    - COMPLETE: it has volumes, and every one was burned.
    - PARTIAL: a volume of it was never burned (STAGING or BURNING), and
      another one was, or a disc of one of those failed its check.
    - STAGED: else.

    A PARTIAL or COMPLETE that LCSAS v1.0.0-rc17 or older stored counts
    as STAGED: it was written at the end of a burn or an import, and went
    stale when a receipt, a rebuild or a second burn came after it.
    """
    from lcsas.db.pack_copies import disc_failed_sql

    volumes = (f"SELECT 1 FROM session_volumes psv "
               f"JOIN volumes pv ON pv.volume_id = psv.volume_id "
               f"WHERE psv.session_id = {alias}.session_id")
    never = "pv.status IN ('STAGING', 'BURNING')"
    return (
        f"(CASE WHEN {alias}.status = '{SESSION_CLEANED}' "
        f"THEN '{SESSION_CLEANED}' "
        f"WHEN NOT EXISTS ({volumes}) THEN '{SESSION_STAGED}' "
        f"WHEN NOT EXISTS ({volumes} AND {never}) THEN '{SESSION_COMPLETE}' "
        f"WHEN EXISTS ({volumes} AND (NOT {never} "
        f"OR {disc_failed_sql('pv')})) THEN '{SESSION_PARTIAL}' "
        f"ELSE '{SESSION_STAGED}' END)")


def _select_sessions() -> str:
    """The SELECT every reader of ``burn_sessions`` rows starts from."""
    return (f"SELECT bs.session_id, bs.created_at, bs.media_type, "
            f"bs.staging_dir, {_progress_sql('bs')} AS status "
            f"FROM burn_sessions bs")


def _row_to_session(row: sqlite3.Row) -> BurnSession:
    return BurnSession(
        session_id=row["session_id"],
        created_at=row["created_at"],
        media_type=row["media_type"],
        status=row["status"],
        staging_dir=row["staging_dir"],
    )


def _row_to_session_volume(row: sqlite3.Row) -> SessionVolume:
    # iso_size_bytes is absent on catalogs burned before schema v7
    # (disc catalogs are frozen forever).
    try:
        iso_size_bytes = row["iso_size_bytes"]
    except (IndexError, KeyError):
        iso_size_bytes = None
    return SessionVolume(
        session_id=row["session_id"],
        volume_id=row["volume_id"],
        iso_path=row["iso_path"],
        iso_sha256=row["iso_sha256"],
        iso_size_bytes=iso_size_bytes,
    )


def create_session(
    conn: sqlite3.Connection,
    media_type: str,
    staging_dir: str,
    session_id: str | None = None,
    *,
    commit: bool = True,
) -> BurnSession:
    """Create a new burn session."""
    if session_id is None:
        session_id = generate_session_id()
    from lcsas.utils.timestamps import utc_now

    conn.execute(
        """INSERT INTO burn_sessions (session_id, media_type, staging_dir,
                                      created_at)
           VALUES (?, ?, ?, ?)""",
        (session_id, media_type, staging_dir, utc_now()),
    )
    if commit:
        conn.commit()
    return get_session(conn, session_id)


def get_session(conn: sqlite3.Connection, session_id: str) -> BurnSession:
    """Get a session by ID."""
    row = conn.execute(
        f"{_select_sessions()} WHERE bs.session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        from lcsas.exceptions import InputError

        # #968: an InputError (a ValueError) so `burn --session` words it.
        raise InputError(
            f"Session '{session_id}' not found",
            recovery_hint="See 'lcsas session list'.",
        )
    return _row_to_session(row)


def get_latest_session(conn: sqlite3.Connection) -> BurnSession:
    """Get the most recently created session."""
    row = conn.execute(
        f"{_select_sessions()} "
        "ORDER BY julianday(bs.created_at) DESC, bs.rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise ValueError("No sessions exist")
    return _row_to_session(row)


def resolve_session_id(conn: sqlite3.Connection, session_ref: str) -> str:
    """Resolve 'latest' or a session_id string to an actual session_id.

    #1009: a session's staging folder is named after its ID with each
    ``:`` written ``-`` (``2026-12-10T09-30-00.123456+00-00-1a2b3c4d``),
    so that form is accepted too and resolves to the ID as stored, with
    its colons.  IDs stay as they are: catalogs, receipts and printed
    burn commands already carry them.
    """
    if session_ref == "latest":
        return get_latest_session(conn).session_id
    if conn.execute(
        "SELECT 1 FROM burn_sessions WHERE session_id = ?", (session_ref,),
    ).fetchone() is None and ":" not in session_ref:
        matches = [str(r[0]) for r in conn.execute(
            "SELECT session_id FROM burn_sessions "
            "WHERE replace(session_id, ':', '-') = ?",
            (session_ref,),
        )]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            from lcsas.exceptions import InputError

            raise InputError(
                f"Session '{session_ref}' matches several burn sessions: "
                f"{', '.join(matches)}",
                recovery_hint="Name one by its ID, with colons.",
            )
    # Check it exists
    get_session(conn, session_ref)
    return session_ref


def update_session_status(
    conn: sqlite3.Connection,
    session_id: str,
    status: str,
) -> None:
    """Store the session's status: STAGED or CLEANED.  How far a session
    is in between is never stored (:func:`_progress_sql`), so it cannot
    go stale (#1216)."""
    if status not in (SESSION_STAGED, SESSION_CLEANED):
        raise ValueError(f"Session status {status!r} is not stored: it is "
                         "worked out from the session's volumes")
    conn.execute(
        "UPDATE burn_sessions SET status = ? WHERE session_id = ?",
        (status, session_id),
    )
    conn.commit()


def delete_empty_session(conn: sqlite3.Connection, session_id: str) -> None:
    """Delete a burn session that holds no volume (#753).

    For a ``lcsas stage`` that failed before any volume of its session
    was finished.  Refuses a session that still has a volume.
    """
    held = conn.execute(
        "SELECT COUNT(*) FROM session_volumes WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0]
    if held:
        raise ValueError(
            f"Session '{session_id}' still has {held} volume(s); not deleted"
        )
    conn.execute("DELETE FROM burn_sessions WHERE session_id = ?",
                 (session_id,))
    conn.commit()


def list_sessions(
    conn: sqlite3.Connection,
    status_filter: str | None = None,
) -> list[BurnSession]:
    """List all sessions, optionally filtered by status (as shown:
    :func:`_progress_sql`)."""
    rows = conn.execute(
        f"{_select_sessions()} ORDER BY julianday(bs.created_at), bs.rowid"
    ).fetchall()
    sessions = [_row_to_session(r) for r in rows]
    if status_filter:
        return [s for s in sessions if s.status == status_filter]
    return sessions


def add_session_volume(
    conn: sqlite3.Connection,
    session_id: str,
    volume_id: int,
    iso_path: str,
    iso_sha256: str | None = None,
    iso_size_bytes: int | None = None,
    *,
    commit: bool = True,
) -> SessionVolume:
    """Link a volume to a session with its ISO path."""
    conn.execute(
        """INSERT INTO session_volumes
               (session_id, volume_id, iso_path, iso_sha256, iso_size_bytes)
           VALUES (?, ?, ?, ?, ?)""",
        (session_id, volume_id, iso_path, iso_sha256, iso_size_bytes),
    )
    if commit:
        conn.commit()
    return SessionVolume(
        session_id=session_id,
        volume_id=volume_id,
        iso_path=iso_path,
        iso_sha256=iso_sha256,
        iso_size_bytes=iso_size_bytes,
    )


def get_session_volumes(
    conn: sqlite3.Connection,
    session_id: str,
) -> list[SessionVolume]:
    """Get all volumes in a session."""
    rows = conn.execute(
        "SELECT * FROM session_volumes WHERE session_id = ? ORDER BY volume_id",
        (session_id,),
    ).fetchall()
    return [_row_to_session_volume(r) for r in rows]


def sessions_of_volume(
    conn: sqlite3.Connection, volume_id: int,
) -> list[BurnSession]:
    """The burn sessions a volume was staged in, the oldest first (one,
    but for a catalog put together from several)."""
    rows = conn.execute(
        f"""{_select_sessions()}
            JOIN session_volumes ofv ON ofv.session_id = bs.session_id
            WHERE ofv.volume_id = ? ORDER BY bs.created_at""",
        (volume_id,),
    ).fetchall()
    return [_row_to_session(r) for r in rows]


def update_session_volume_iso(
    conn: sqlite3.Connection,
    session_id: str,
    volume_id: int,
    iso_path: str,
    iso_sha256: str,
    iso_size_bytes: int | None = None,
) -> None:
    """Fill in the ISO path/hash/size for a session volume registered pre-ISO.

    Volumes are linked into session_volumes in the same transaction that
    creates them (before the ISO exists, with iso_sha256=''); this records
    the final hash and byte length once the ISO has been mastered.
    """
    conn.execute(
        """UPDATE session_volumes
           SET iso_path = ?, iso_sha256 = ?, iso_size_bytes = ?
           WHERE session_id = ? AND volume_id = ?""",
        (iso_path, iso_sha256, iso_size_bytes, session_id, volume_id),
    )
    conn.commit()


def get_staged_iso_path(
    conn: sqlite3.Connection,
    volume_id: int,
) -> str | None:
    """Return the ISO path recorded for the volume by its most recent burn
    session, or None if no session recorded one (#647)."""
    row = conn.execute(
        """SELECT sv.iso_path
           FROM session_volumes sv
           JOIN burn_sessions bs USING (session_id)
           WHERE sv.volume_id = ? AND sv.iso_path != ''
           ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC
           LIMIT 1""",
        (volume_id,),
    ).fetchone()
    return str(row["iso_path"]) if row is not None else None


def staged_iso_present(conn: sqlite3.Connection, volume_id: int) -> bool:
    """True when the volume's staged ISO still exists on disk: it is waiting
    to be burned (here, or elsewhere via burn-iso), not a ghost (#647)."""
    path = get_staged_iso_path(conn, volume_id)
    return path is not None and Path(path).is_file()


def retained_iso_session(
    conn: sqlite3.Connection,
    volume_id: int,
) -> str | None:
    """The newest burn session whose staged ISO of this volume is still on
    disk, or None (#728).

    While it is there (BURN-06 keeps ISOs until ``stage --clean``), a
    disc of the volume that failed verification is burned again from the
    same session, which keeps the volume and its label.
    """
    for row in conn.execute(
        """SELECT sv.session_id, sv.iso_path
           FROM session_volumes sv
           JOIN burn_sessions bs USING (session_id)
           WHERE sv.volume_id = ? AND sv.iso_path != ''
             AND bs.status != 'CLEANED'
           ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC""",
        (volume_id,),
    ):
        if Path(row["iso_path"]).is_file():
            return str(row["session_id"])
    return None


def get_staged_iso(
    conn: sqlite3.Connection,
    volume_id: int,
) -> tuple[str, int | None] | None:
    """Return ``(iso_sha256, iso_size_bytes)`` recorded when the volume's ISO
    was mastered, from its most recent burn session, or None if no session
    recorded a hash for it (#644)."""
    row = conn.execute(
        """SELECT sv.iso_sha256, sv.iso_size_bytes
           FROM session_volumes sv
           JOIN burn_sessions bs USING (session_id)
           WHERE sv.volume_id = ?
             AND sv.iso_sha256 IS NOT NULL AND sv.iso_sha256 != ''
           ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC
           LIMIT 1""",
        (volume_id,),
    ).fetchone()
    if row is None:
        return None
    size = row["iso_size_bytes"]
    return str(row["iso_sha256"]), (int(size) if size is not None else None)


def staging_incomplete(conn: sqlite3.Connection, volume_id: int) -> bool:
    """True when the volume was staged but its ISO was never finished (#665).

    ``lcsas stage`` records the ISO's hash on the session volume just
    before the ISO gets its final name, after ECC and the size check.  A
    never-burned (STAGING/BURNING) volume whose most recent session row
    still has an empty hash was interrupted part-way: its ISO, if any,
    may lack RS03 data and must not be burned or imported.  The way out
    is ``lcsas session abort`` and a new ``lcsas stage``.

    Burned volumes are never reported: rows from before ISO hashes were
    recorded also have an empty hash.
    """
    row = conn.execute(
        """SELECT v.status, sv.iso_sha256
           FROM volumes v
           JOIN session_volumes sv ON sv.volume_id = v.volume_id
           JOIN burn_sessions bs ON bs.session_id = sv.session_id
           WHERE v.volume_id = ?
           ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC
           LIMIT 1""",
        (volume_id,),
    ).fetchone()
    if row is None:
        return False
    return row["status"] in ("STAGING", "BURNING") and not row["iso_sha256"]
