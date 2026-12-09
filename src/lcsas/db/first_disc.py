"""The checks before a volume's first disc is recorded (#669, #1080, #1090).

A volume with no verified disc yet (STAGING, BURNING or BURNED, #670)
gets its first disc recorded by ``lcsas burn``, ``catalog
import-receipts``, ``verify --mark-verified`` and ``verify --disc
--location``.  Each command words its own refusal; the facts they check
are here, so the commands cannot drift apart.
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


def staged_elsewhere(vol: Volume, location: str) -> bool:
    """True when *vol*'s first disc would be recorded at *location* though
    the volume was staged for another location (#669, #1090).

    A volume that already has a verified disc takes more discs anywhere
    (the multi-copy path), and an older volume may record no location:
    neither is checked.
    """
    return needs_first_disc(vol) and bool(vol.location) and vol.location != location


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
