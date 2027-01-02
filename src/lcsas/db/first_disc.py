"""The checks before a volume's first disc is recorded (#669, #1080, #1090).

A volume with no verified disc yet (STAGING, BURNING or BURNED, #670)
gets its first disc recorded by ``lcsas burn``, ``catalog
import-receipts``, ``verify --mark-verified`` and ``verify --disc
--location``.  Each command words its own refusal; the facts they check
are here, so the commands cannot drift apart.

The location a volume was staged for is ``volumes.location``.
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


def staged_for(vol: Volume) -> str | None:
    """The location *vol*'s first disc belongs at: the one it was staged
    for (#669, #1090).  None when it already has a verified disc (it
    takes more discs anywhere: the multi-copy path), or when it records
    no location."""
    return staged_first_for(vol) if needs_first_disc(vol) else None


def staged_first_for(vol: Volume) -> str | None:
    """The location *vol* was staged for, whatever discs it has by now;
    None when it records none."""
    return vol.location or None


def staged_elsewhere(vol: Volume, location: str) -> bool:
    """True when *vol*'s first disc would be recorded at *location* though
    the volume was staged for another location (#669, #1090).

    Only a volume with a :func:`staged_for` is checked: a volume that
    already has a verified disc takes more discs anywhere, and one whose
    location is not recorded takes its first disc where the owner, or the
    receipt, names.
    """
    where = staged_for(vol)
    return where is not None and where != location


def stage_unfinished(conn: sqlite3.Connection, vol: Volume) -> bool:
    """True when *vol* has no disc yet and its stage did not finish (#665):
    no ISO hash was recorded, so its ISO may lack RS03 data."""
    from lcsas.db.sessions import staging_incomplete

    return needs_first_disc(vol) and staging_incomplete(conn, vol.volume_id)


def iso_hash_known(conn: sqlite3.Connection, vol: Volume) -> bool:
    """True when the hash of *vol*'s ISO is on record: from its stage
    (#644), or from a receipt (FMA-03).  Without one, nothing ties a disc
    to the ISO that was staged."""
    from lcsas.db.volume_iso import volume_iso

    return volume_iso(conn, vol.volume_id) is not None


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
    if (location is not None and staged_elsewhere(vol, location)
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
