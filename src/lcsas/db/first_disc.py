"""The checks before a volume's first disc is recorded (#669, #1080, #1090).

A volume with no verified disc yet (STAGING, BURNING or BURNED, #670)
gets its first disc recorded by ``lcsas burn``, ``catalog
import-receipts``, ``verify --mark-verified`` and ``verify --disc
--location``.  Each command words its own refusal; the facts they check
are here, so the commands cannot drift apart.

The location a volume was staged for is ``volumes.location``, with one
exception (#1204): LCSAS v1.0.0-rc7 and older recorded the ``[defaults]``
location on every volume it staged, also on one staged with ``stage
--for-location``, and kept the location named nowhere.  For such a volume,
still waiting for its first disc, the location it is for is not known:
:func:`staged_for` gives None, and the commands ask the owner to name it.
"""

from __future__ import annotations

import sqlite3

from lcsas.constants import STATUS_BURNED, STATUS_BURNING, STATUS_STAGING
from lcsas.db.models import Volume

#: A volume in one of these statuses has no verified disc yet: the disc
#: recorded now is its first (#670).
FIRST_DISC_STATUSES = (STATUS_STAGING, STATUS_BURNING, STATUS_BURNED)


def needs_first_disc(vol: Volume) -> bool:
    """True when *vol* has no verified disc yet."""
    return vol.status in FIRST_DISC_STATUSES


# #1204: a volume staged by LCSAS v1.0.0-rc7 or older that still waits
# for its first disc.  Boolean SQL over a ``volumes`` row aliased ``v``.
# Up to rc7 the volume row and its burn session row took their
# ``created_at`` from SQLite's CURRENT_TIMESTAMP (``2026-11-09 10:00:00``);
# from v1.0.0-rc8 on (#730) every new row is written by utc_now()
# (``2026-11-12T10:00:00.000+00:00``), and rc8 is also the first release
# that records the location ``stage --for-location`` names (#642).  Both
# rows in the old form, then, is a stage by rc7 or older, and nothing in
# the catalog says which location it was for.  A volume with no burn
# session is not one (no release stages a volume outside a session).
_STAGED_BY_RC7_SQL = """(instr(v.created_at, 'T') = 0
    AND EXISTS (
        SELECT 1 FROM session_volumes usv
        JOIN burn_sessions ubs ON ubs.session_id = usv.session_id
        WHERE usv.volume_id = v.volume_id
          AND instr(ubs.created_at, 'T') = 0
    ))"""
STAGED_FOR_UNKNOWN_SQL = (
    f"(v.status IN ('STAGING', 'BURNING') AND {_STAGED_BY_RC7_SQL})")

#: The newest release whose stage did not record the location
#: ``--for-location`` named (#1204), as owner text names it.
LAST_RELEASE_WITHOUT_STAGED_FOR = "v1.0.0-rc7"


def staged_for_unknown_ids(conn: sqlite3.Connection) -> set[int]:
    """The volumes waiting for their first disc whose location is not
    known: staged by LCSAS v1.0.0-rc7 or older (#1204)."""
    try:
        return {int(r[0]) for r in conn.execute(
            f"SELECT v.volume_id FROM volumes v WHERE {STAGED_FOR_UNKNOWN_SQL}"
        )}
    except sqlite3.OperationalError:
        # A catalog from before burn sessions: none was staged in one.
        return set()


def staged_for_unknown(conn: sqlite3.Connection, vol: Volume) -> bool:
    """True when *vol* waits for its first disc and was staged by LCSAS
    v1.0.0-rc7 or older, so the location it is for is not known (#1204)."""
    if vol.status not in (STATUS_STAGING, STATUS_BURNING):
        return False
    return vol.volume_id in staged_for_unknown_ids(conn)


def staged_for(conn: sqlite3.Connection, vol: Volume) -> str | None:
    """The location *vol*'s first disc belongs at: the one it was staged
    for (#669, #1090).  None when it already has a verified disc (it
    takes more discs anywhere: the multi-copy path), when it records no
    location, or when the location is not known (#1204): staged by rc7
    or older, waiting or BURNED with no verified disc yet."""
    return staged_first_for(conn, vol) if needs_first_disc(vol) else None


def staged_first_for(conn: sqlite3.Connection, vol: Volume) -> str | None:
    """The location *vol* was staged for, whatever discs it has by now;
    None when it records none, or it is not known (staged by rc7 or
    older, #1204)."""
    if not vol.location:
        return None
    try:
        by_rc7 = conn.execute(
            f"SELECT 1 FROM volumes v WHERE v.volume_id = ? "
            f"AND {_STAGED_BY_RC7_SQL}", (vol.volume_id,)).fetchone()
    except sqlite3.OperationalError:
        by_rc7 = None  # a catalog from before burn sessions
    return None if by_rc7 is not None else vol.location


def staged_elsewhere(conn: sqlite3.Connection, vol: Volume, location: str) -> bool:
    """True when *vol*'s first disc would be recorded at *location* though
    the volume was staged for another location (#669, #1090).

    Only a volume with a known :func:`staged_for` is checked: a volume
    that already has a verified disc takes more discs anywhere, and one
    whose location is not recorded or not known (#1204) takes its first
    disc where the owner, or the receipt, names.
    """
    where = staged_for(conn, vol)
    return where is not None and where != location


def stage_unfinished(conn: sqlite3.Connection, vol: Volume) -> bool:
    """True when *vol* has no disc yet and its stage did not finish (#665):
    no ISO hash was recorded, so its ISO may lack RS03 data."""
    from lcsas.db.sessions import staging_incomplete

    return needs_first_disc(vol) and staging_incomplete(conn, vol.volume_id)


def iso_hash_known(conn: sqlite3.Connection, vol: Volume) -> bool:
    """True when an ISO hash of *vol* is on record: the one recorded at its
    stage (#644), or one a disc record of it carries (a catalog rebuilt
    from discs or filled in from receipts, FMA-03).  Without one, nothing
    ties a disc to the ISO that was staged."""
    from lcsas.db.sessions import get_staged_iso

    if get_staged_iso(conn, vol.volume_id) is not None:
        return True
    return conn.execute(
        "SELECT 1 FROM volume_copies WHERE volume_id = ? "
        "AND iso_sha256 IS NOT NULL AND iso_sha256 != '' LIMIT 1",
        (vol.volume_id,),
    ).fetchone() is not None


def first_disc_refusal(
    conn: sqlite3.Connection,
    vol: Volume,
    location: str | None,
    *,
    check_hash: bool,
    allow_other_location: bool = False,
    allow_incomplete_staging: bool = False,
    allow_unhashed: bool = False,
) -> str | None:
    """Why a disc check or ``verify --mark-verified`` may not give *vol*
    its first disc, or None (#1080), in the words of ``lcsas verify``.

    The checks ``catalog import-receipts`` makes before it records a
    volume's first disc, with its flag names: the disc belongs at the
    location the volume was staged for (#669, ``--allow-other-location``;
    only checked when *location* records a disc), the volume's stage
    finished (#665, ``--allow-incomplete-staging``), and with
    *check_hash* an ISO hash is on record to tie a disc to the staged ISO
    (#669, ``--allow-unhashed``).  A volume that already has a verified
    disc is not checked.
    """
    if not needs_first_disc(vol):
        return None
    if (location is not None and staged_elsewhere(conn, vol, location)
            and not allow_other_location):
        return (
            f"Volume {vol.label} was staged for location {vol.location}, "
            f"not {location}: a volume's first disc is recorded at the "
            f"location it was staged for.  If its disc really is kept at "
            f"{location}, run again with --allow-other-location."
        )
    if stage_unfinished(conn, vol) and not allow_incomplete_staging:
        return (
            f"The staging of {vol.label} did not finish (no ISO hash was "
            f"recorded), so its ISO may lack RS03 error correction.  Abort "
            f"that burn session ('lcsas session abort <session>') and stage "
            f"again.  If you have checked the disc and want it recorded "
            f"anyway, run again with --allow-incomplete-staging."
        )
    if check_hash and not iso_hash_known(conn, vol) and not allow_unhashed:
        return (
            f"No ISO hash was recorded when {vol.label} was staged, so its "
            f"disc cannot be matched to the ISO staged for it.  Check the "
            f"disc against the staged ISO (sha256sum), then run again with "
            f"--allow-unhashed."
        )
    return None
