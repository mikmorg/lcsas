"""Complex cross-table queries for the LCSAS catalog."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from typing import Any, NamedTuple

from lcsas.constants import AUTO_DEPRECATED_NOTE_PREFIX, DISPLAY_STATUS_LOST
from lcsas.db.models import Pack, Volume
from lcsas.db.packs import _row_to_pack
from lcsas.db.volumes import _row_to_volume

# Conservative batch limit – stays below SQLite's 999-variable limit on old builds.
_SQLITE_BATCH = 900

# FMA-01: a pack is "archived" only when it is linked to a volume in one of
# these statuses — i.e. a volume with a disc that physically exists.
# STAGING/BURNING volumes are an intent, not a disc.  CONSOLIDATING is
# durable because it is only entered from VERIFIED (the disc exists).
DURABLE_VOLUME_STATUSES = ("BURNED", "VERIFIED", "CONSOLIDATING")

# SQL literal list built once from the single source of truth above.
_DURABLE_SQL = "(" + ", ".join(f"'{s}'" for s in DURABLE_VOLUME_STATUSES) + ")"

# EXISTS-condition shared by the archived/unarchived queries below.
_HAS_DURABLE_LINK = f"""EXISTS (
    SELECT 1 FROM volume_packs vp
    JOIN volumes v ON v.volume_id = vp.volume_id
    WHERE vp.pack_id = p.pack_id
      AND v.status IN {_DURABLE_SQL}
)"""

# #1292: "an ACTIVE disc at location L belongs to durable volume hv".
# Boolean SQL over a ``volumes`` row aliased ``hv``; it takes one
# positional ``?``, the location name.  The one test of "at L" that
# _HELD_AT_LOCATION and the #657 snapshot filter of a location stage
# (get_archived_pack_ids, archived_pack_labels with a location) share,
# so the packs a location stage counts as held are exactly those its
# pool leaves out.
_DISC_AT_LOCATION = f"""(hv.status IN {_DURABLE_SQL} AND EXISTS (
    SELECT 1 FROM volume_copies hvc
    WHERE hvc.volume_id = hv.volume_id
      AND hvc.location = ?
      AND hvc.status = 'ACTIVE'
))"""

# #680: the ONE definition of "pack p is held at location L".  Boolean
# SQL over a ``packs`` row aliased ``p``; it takes one positional ``?``,
# the location name.  Held = p is not pruned and an ACTIVE disc at L
# belongs to a durable volume that links p.  A DEPRECATED volume (one
# superseded by consolidation) and a never-burned STAGING/BURNING volume
# hold nothing, whatever disc records they still have.  Every per-location
# query (location list, location status, stage --for-location) uses it.
_HELD_AT_LOCATION = f"""(p.is_pruned = 0 AND EXISTS (
    SELECT 1 FROM volume_packs hvp
    JOIN volumes hv ON hv.volume_id = hvp.volume_id
    WHERE hvp.pack_id = p.pack_id
      AND {_DISC_AT_LOCATION}
))"""

# Q33 / ADR 0003: the ONE definition of a lost volume, "a burned volume
# with no disc left in service".  Boolean SQL over a ``volumes`` row
# aliased ``v``; every owner display goes through get_lost_volume_ids().
#
# Lost = the volume has disc records, none of them ACTIVE, and either
#   (a) its recorded status still claims a disc (BURNED/VERIFIED/
#       CONSOLIDATING: a catalog from before BURN-10, or status/disc
#       drift), or
#   (b) it is DEPRECATED because its last in-service disc went
#       (_DEPRECATED_BY_LOSS_SQL).
# Zero disc records is a legacy volume that counts by status alone, so
# it is never lost; nor is a DESTROYED or never-burned STAGING/BURNING one.
#
# Deprecated by loss = the newest NOTE that deprecated the volume is the
# auto-deprecation note written by lcsas.db.lifecycle (last_disc_lost)
# when its last in-service disc went.  A volume deprecated by
# consolidation gets a "Status changed: ... → DEPRECATED" note instead,
# so it stays DEPRECATED even after its discs are later recorded
# deprecated or destroyed.  The NEWEST one decides (#726): a lost volume
# that got a disc back is VERIFIED or BURNED again, and if it is later
# consolidated its "Status changed" note is newer than the old
# auto-deprecation note.
_DEPRECATED_BY_LOSS_SQL = f"""(
    v.status = 'DEPRECATED' AND (
        SELECT substr(le.detail, 1, {len(AUTO_DEPRECATED_NOTE_PREFIX)})
               = '{AUTO_DEPRECATED_NOTE_PREFIX}'
        FROM volume_events le
        WHERE le.volume_id = v.volume_id
          AND le.event_type = 'NOTE'
          AND (substr(le.detail, 1, {len(AUTO_DEPRECATED_NOTE_PREFIX)})
                   = '{AUTO_DEPRECATED_NOTE_PREFIX}'
               OR le.detail LIKE 'Status changed: % → DEPRECATED')
        ORDER BY julianday(le.event_date) DESC, le.event_id DESC
        LIMIT 1
    ) = 1
)"""

_LOST_VOLUME_SQL = f"""(
    EXISTS (SELECT 1 FROM volume_copies lc
            WHERE lc.volume_id = v.volume_id)
    AND NOT EXISTS (SELECT 1 FROM volume_copies lc
                    WHERE lc.volume_id = v.volume_id
                      AND lc.status = 'ACTIVE')
    AND (v.status IN {_DURABLE_SQL} OR {_DEPRECATED_BY_LOSS_SQL})
)"""


def deprecated_by_loss(conn: sqlite3.Connection, volume_id: int) -> bool:
    """True when the volume is DEPRECATED because its last in-service disc
    went (lost), not because consolidation superseded it (ADR 0003).

    Only such a volume comes back into service when a disc of it is
    recorded again (#726)."""
    row = conn.execute(
        f"SELECT 1 FROM volumes v WHERE v.volume_id = ? "
        f"AND {_DEPRECATED_BY_LOSS_SQL}",
        (volume_id,),
    ).fetchone()
    return row is not None


def get_lost_volume_ids(conn: sqlite3.Connection) -> frozenset[int]:
    """Return the ids of every lost volume (Q33, ADR 0003).

    A lost volume is a burned volume with no disc left in service.  The
    catalog has no LOST status: see ``_LOST_VOLUME_SQL`` for how one is
    told apart from a volume deprecated by consolidation.  One query for
    the whole catalog, so list displays avoid a query per volume.
    """
    rows = conn.execute(
        f"SELECT v.volume_id FROM volumes v WHERE {_LOST_VOLUME_SQL}"
    ).fetchall()
    return frozenset(int(r[0]) for r in rows)


def volume_display_status(volume: Volume, lost_ids: Collection[int]) -> str:
    """Return the status word an owner display shows for *volume*.

    ``LOST`` for a lost volume (its recorded status is usually DEPRECATED),
    otherwise the recorded status unchanged.  *lost_ids* comes from
    :func:`get_lost_volume_ids`.
    """
    if volume.volume_id in lost_ids:
        return DISPLAY_STATUS_LOST
    return volume.status


class LostVolumePacks(NamedTuple):
    """The packs a lost volume leaves on no disc (see get_lost_volume_packs)."""

    # Still in the mirror: the next ``lcsas stage`` burns them again.
    mirror_only: list[Pack]
    # Pruned from the mirror too: no disc and no mirror holds them.
    gone: list[Pack]


def get_unarchived_packs(
    conn: sqlite3.Connection,
    repo_id: str | None = None,
) -> list[Pack]:
    """Return non-pruned packs with no link to a durable (burned) volume.

    These are packs sitting on the mirror that need to be burned.
    Packs linked only to STAGING/BURNING volumes count as unarchived:
    a volume that was never burned has no disc, so its packs must
    reappear in the default ``lcsas stage`` pool (FMA-01).  A pack with
    at least one durable link stays archived (no double-burning).
    """
    if repo_id:
        rows = conn.execute(
            f"""SELECT p.* FROM packs p
               WHERE p.is_pruned = 0
                 AND p.repo_id = ?
                 AND NOT {_HAS_DURABLE_LINK}
               ORDER BY julianday(p.created_at), p.pack_id""",
            (repo_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT p.* FROM packs p
               WHERE p.is_pruned = 0
                 AND NOT {_HAS_DURABLE_LINK}
               ORDER BY julianday(p.created_at), p.pack_id"""
        ).fetchall()
    return [_row_to_pack(r) for r in rows]


def get_total_unarchived_bytes(
    conn: sqlite3.Connection,
    repo_id: str | None = None,
) -> int:
    """Return total bytes of unarchived, non-pruned packs.

    Uses the same durable-volume semantics as :func:`get_unarchived_packs`.
    """
    if repo_id:
        row = conn.execute(
            f"""SELECT COALESCE(SUM(p.size_bytes), 0) as total
               FROM packs p
               WHERE p.is_pruned = 0
                 AND p.repo_id = ?
                 AND NOT {_HAS_DURABLE_LINK}""",
            (repo_id,),
        ).fetchone()
    else:
        row = conn.execute(
            f"""SELECT COALESCE(SUM(p.size_bytes), 0) as total
               FROM packs p
               WHERE p.is_pruned = 0
                 AND NOT {_HAS_DURABLE_LINK}"""
        ).fetchone()
    if row is None:
        raise RuntimeError("get_total_unarchived_bytes: aggregate query returned no row")
    return int(row[0])


def get_packs_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
) -> list[Pack]:
    """Return all packs on a specific volume."""
    rows = conn.execute(
        """SELECT p.* FROM packs p
           JOIN volume_packs vp ON p.pack_id = vp.pack_id
           WHERE vp.volume_id = ?
           ORDER BY p.sha256""",
        (volume_id,),
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def get_volumes_for_pack(
    conn: sqlite3.Connection,
    pack_id: int,
) -> list[Volume]:
    """Return all volumes containing a specific pack (redundancy check)."""
    rows = conn.execute(
        """SELECT v.* FROM volumes v
           JOIN volume_packs vp ON v.volume_id = vp.volume_id
           WHERE vp.pack_id = ?
           ORDER BY v.label""",
        (pack_id,),
    ).fetchall()
    return [_row_to_volume(r) for r in rows]


class _Holder(NamedTuple):
    """A volume a pick list may take a pack from."""

    label: str
    volume_id: int
    durable: bool


def _holder(row: sqlite3.Row) -> _Holder:
    return _Holder(str(row["vol_label"]), int(row["volume_id"]),
                   row["vol_status"] in DURABLE_VOLUME_STATUSES)


def _assign_volumes(
    holders: dict[str, list[_Holder]],
) -> dict[str, _Holder]:
    """The volume to take each pack from, for a pick list.

    *holders* lists, per pack ID, the volumes that hold it, the preferred
    one first.  #1322: with extra copies a pack is on several discs of
    one location, and the preferred volume of each pack alone could name
    more discs than the packs need: a verified disc of extra copies, say,
    beside the disc that has them all.  So two assignments are compared,
    the preferred volume of each pack and the oldest (the lowest volume
    ID, where a pack was before it had an extra copy), each without the
    volumes it does not need; the one that names fewer discs is taken,
    the first when they are even.  Extra copies thus never make a pick
    list longer.  A never-burned volume is named only for a pack no
    durable volume holds.
    """
    preferred = {sha: found[0] for sha, found in holders.items()}
    oldest = {
        sha: min(found, key=lambda h: (not h.durable, h.volume_id))
        for sha, found in holders.items()
    }
    first, second = (_without_needless(a, holders)
                     for a in (preferred, oldest))
    fewer = len(set(second.values())) < len(set(first.values()))
    return second if fewer else first


def _without_needless(
    assigned: dict[str, _Holder], holders: dict[str, list[_Holder]],
) -> dict[str, _Holder]:
    """*assigned* without each volume whose packs the other volumes named
    hold too, the one with the fewest packs tried first."""
    groups: dict[_Holder, list[str]] = {}
    for sha, holder in assigned.items():
        groups.setdefault(holder, []).append(sha)
    order = sorted(groups, key=lambda h: h.volume_id, reverse=True)
    for holder in sorted(order, key=lambda h: len(groups[h])):
        moved: dict[str, _Holder] = {}
        for sha in groups[holder]:
            other = next(
                (h for h in holders[sha] if h != holder and h in groups
                 and (h.durable or not holder.durable)), None)
            if other is None:
                break
            moved[sha] = other
        else:
            del groups[holder]
            for sha, other in moved.items():
                groups[other].append(sha)
    where = {sha: holder for holder, shas in groups.items() for sha in shas}
    return {sha: where[sha] for sha in assigned}


def get_pick_list(
    conn: sqlite3.Connection,
    pack_sha256_list: list[str],
) -> dict[str, list[Pack]]:
    """Generate a restore 'pick list': map volume labels to needed packs.

    Given a list of required pack IDs (from a restore dry-run),
    returns a dict of {volume_label: [Pack, ...]} saying which discs to
    fetch.

    Prefers non-DEPRECATED/DESTROYED volumes. If a pack exists on multiple
    volumes, prefers durable (BURNED/VERIFIED/CONSOLIDATING) volumes over
    never-burned STAGING/BURNING ones, then alphabetical order, unless
    fewer discs do (:func:`_assign_volumes`).

    STAGING/BURNING volumes are deliberately NOT excluded: every disc
    catalog lists its own volume as STAGING (the catalog is
    copied at staging time), so excluding them would break every restore
    that runs against a disc-rebuilt catalog (FMA-01/FMA-10).  Use
    :func:`get_unconfirmed_volume_labels` to warn about selected volumes
    that have no record of ever being burned.

    Args:
        conn: catalog connection.
        pack_sha256_list: SHA-256 hashes of required packs.
    """
    if not pack_sha256_list:
        return {}

    # Process in batches to avoid SQLite variable limit.
    packs: dict[str, Pack] = {}
    holders: dict[str, list[_Holder]] = {}

    for batch_start in range(0, len(pack_sha256_list), _SQLITE_BATCH):
        batch = pack_sha256_list[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)

        # Order by: durable volumes first (a disc that exists always beats
        # a never-burned STAGING claim), then alphabetically.
        rows = conn.execute(
            f"""SELECT p.*, v.volume_id, v.label as vol_label,
                       v.status as vol_status
                FROM packs p
                JOIN volume_packs vp ON p.pack_id = vp.pack_id
                JOIN volumes v ON vp.volume_id = v.volume_id
                WHERE p.sha256 IN ({placeholders})
                  AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
                ORDER BY (CASE WHEN v.status IN {_DURABLE_SQL}
                               THEN 0 ELSE 1 END),
                         v.label""",
            batch,
        ).fetchall()

        for row in rows:
            pack = _row_to_pack(row)
            packs.setdefault(pack.sha256, pack)
            holders.setdefault(pack.sha256, []).append(_holder(row))

    # Each pack is assigned to one volume only.
    result: dict[str, list[Pack]] = {}
    for sha, holder in _assign_volumes(holders).items():
        result.setdefault(holder.label, []).append(packs[sha])
    return result


def get_pick_list_with_alternates(
    conn: sqlite3.Connection,
    pack_sha256_list: list[str],
) -> dict[str, dict[str, Any]]:
    """Generate a pick list with alternate volumes for each pack.

    Returns a dict keyed by pack ID:
        {sha256: {"pack": Pack, "primary_label": str,
                  "primary_volume_id": int, "alternates": [str, ...]}}

    The primary volume is chosen by: durable (BURNED/VERIFIED/
    CONSOLIDATING) before never-burned STAGING/BURNING, then VERIFIED
    before BURNED, then alphabetical label, unless fewer discs do
    (:func:`_assign_volumes`).
    Alternates are the remaining volumes that also hold the pack.

    STAGING volumes are kept as last-resort candidates rather than
    excluded — see :func:`get_pick_list` for why (FMA-01/FMA-10).
    """
    if not pack_sha256_list:
        return {}

    # Process in batches to avoid SQLite variable limit.
    packs: dict[str, Pack] = {}
    holders: dict[str, list[_Holder]] = {}

    for batch_start in range(0, len(pack_sha256_list), _SQLITE_BATCH):
        batch = pack_sha256_list[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)

        rows = conn.execute(
            f"""SELECT p.*, v.volume_id, v.label AS vol_label,
                       v.status AS vol_status
                FROM packs p
                JOIN volume_packs vp ON p.pack_id = vp.pack_id
                JOIN volumes v ON vp.volume_id = v.volume_id
                WHERE p.sha256 IN ({placeholders})
                  AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
                ORDER BY (CASE WHEN v.status IN {_DURABLE_SQL}
                               THEN 0 ELSE 1 END),
                         (CASE WHEN v.status = 'VERIFIED' THEN 0
                               WHEN v.status = 'BURNED' THEN 1
                               ELSE 2 END),
                         v.label""",
            batch,
        ).fetchall()

        for row in rows:
            pack = _row_to_pack(row)
            packs.setdefault(pack.sha256, pack)
            holders.setdefault(pack.sha256, []).append(_holder(row))

    return {
        sha: {
            "pack": packs[sha],
            "primary_label": primary.label,
            "primary_volume_id": primary.volume_id,
            "alternates": [h.label for h in holders[sha] if h != primary],
        }
        for sha, primary in _assign_volumes(holders).items()
    }


def get_unconfirmed_volume_labels(
    conn: sqlite3.Connection,
    labels: list[str],
) -> set[str]:
    """Return the subset of *labels* with no record of ever being burned.

    A volume is "unconfirmed" when its status is STAGING/BURNING and it
    has zero ``volume_copies`` rows: the catalog has no evidence the disc
    was ever written.  Pick lists still offer such volumes (a disc
    catalog always lists its own volume as STAGING), but the
    restore planner must warn that the disc may never have existed
    (FMA-01).
    """
    if not labels:
        return set()

    unconfirmed: set[str] = set()
    for batch_start in range(0, len(labels), _SQLITE_BATCH):
        batch = labels[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""SELECT v.label FROM volumes v
                WHERE v.label IN ({placeholders})
                  AND v.status IN ('STAGING', 'BURNING')
                  AND NOT EXISTS (
                      SELECT 1 FROM volume_copies vc
                      WHERE vc.volume_id = v.volume_id
                  )""",
            batch,
        ).fetchall()
        unconfirmed.update(row["label"] for row in rows)
    return unconfirmed


def get_missing_packs(
    conn: sqlite3.Connection,
    pack_sha256_list: list[str],
) -> list[str]:
    """Return SHA-256 hashes from the input list that have no accessible volume.

    A pack is considered missing if:
    - It is not in the catalog at all, or
    - It has no volume assignment, or
    - All of its volumes are DEPRECATED or DESTROYED (out of service).

    Packs that exist only on DEPRECATED/DESTROYED volumes are included here
    so callers treat them as unrestorable from in-service discs.  Use
    :func:`get_deprecated_only_packs` to identify which deprecated discs
    might still exist and be readable.
    """
    if not pack_sha256_list:
        return []

    missing: list[str] = []

    for batch_start in range(0, len(pack_sha256_list), _SQLITE_BATCH):
        batch = pack_sha256_list[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)

        # Packs that exist in the catalog
        archived = {r["sha256"] for r in conn.execute(
            f"SELECT sha256 FROM packs WHERE sha256 IN ({placeholders})",
            batch,
        ).fetchall()}

        # Packs not even in the catalog
        for h in batch:
            if h not in archived:
                missing.append(h)

        # Packs in the catalog but with no active (non-DEPRECATED/DESTROYED) volume
        no_active_volume = conn.execute(
            f"""SELECT p.sha256 FROM packs p
                WHERE p.sha256 IN ({placeholders})
                  AND NOT EXISTS (
                      SELECT 1 FROM volume_packs vp
                      JOIN volumes v ON v.volume_id = vp.volume_id
                      WHERE vp.pack_id = p.pack_id
                        AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
                  )""",
            batch,
        ).fetchall()
        for row in no_active_volume:
            if row["sha256"] not in missing:
                missing.append(row["sha256"])

    return missing


def get_deprecated_only_packs(
    conn: sqlite3.Connection,
    pack_sha256_list: list[str],
) -> dict[str, list[str]]:
    """Return deprecated/destroyed volume labels that hold packs from the list.

    These are packs that cannot be restored from in-service discs, but whose
    discs *may* still be retrievable if the owner has kept them.

    Returns:
        ``{volume_label: [sha256, ...]}`` — deprecated/destroyed volumes
        mapped to the packs they hold that are required for the restore.
        Only includes packs on NO active (non-DEPRECATED/DESTROYED) volume.
    """
    if not pack_sha256_list:
        return {}

    result: dict[str, list[str]] = {}

    for batch_start in range(0, len(pack_sha256_list), _SQLITE_BATCH):
        batch = pack_sha256_list[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)

        rows = conn.execute(
            f"""SELECT p.sha256, v.label AS vol_label, v.status AS vol_status
                FROM packs p
                JOIN volume_packs vp ON vp.pack_id = p.pack_id
                JOIN volumes v ON v.volume_id = vp.volume_id
                WHERE p.sha256 IN ({placeholders})
                  AND v.status IN ('DEPRECATED', 'DESTROYED')
                  AND NOT EXISTS (
                      SELECT 1 FROM volume_packs vp2
                      JOIN volumes v2 ON v2.volume_id = vp2.volume_id
                      WHERE vp2.pack_id = p.pack_id
                        AND v2.status NOT IN ('DEPRECATED', 'DESTROYED')
                  )
                ORDER BY v.label""",
            batch,
        ).fetchall()

        for row in rows:
            label = row["vol_label"]
            result.setdefault(label, []).append(row["sha256"])

    return result


def get_packs_on_volumes(
    conn: sqlite3.Connection,
    volume_ids: list[int],
    *,
    pruned: bool = False,
) -> list[Pack]:
    """Return the packs present on any of the given volumes, by SHA-256.

    ``pruned=False`` (default) returns the active packs: consolidation
    migrates these to the new volume(s).  ``pruned=True`` returns the
    pruned packs instead: consolidation leaves them behind, and lists
    them in the plan report so a mis-pruned pack is caught (and
    unpruned) before its only discs are deprecated (BURN-09).
    """
    if not volume_ids:
        return []

    # Process in batches to avoid SQLite variable limit.
    pack_map: dict[int, Pack] = {}
    for batch_start in range(0, len(volume_ids), _SQLITE_BATCH):
        batch = volume_ids[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""SELECT DISTINCT p.* FROM packs p
                JOIN volume_packs vp ON p.pack_id = vp.pack_id
                WHERE vp.volume_id IN ({placeholders})
                  AND p.is_pruned = ?
                ORDER BY p.sha256""",
            [*batch, 1 if pruned else 0],
        ).fetchall()
        for r in rows:
            p = _row_to_pack(r)
            pack_map[p.pack_id] = p
    return sorted(pack_map.values(), key=lambda p: p.sha256)


def get_redundancy_report(
    conn: sqlite3.Connection,
    min_copies: int = 2,
) -> list[Pack]:
    """Return non-pruned packs on fewer than min_copies in-service discs.

    Useful for ensuring every pack is stored on at least N discs.

    Replica truth (BURN-10/FMA-08): redundancy is counted in ACTIVE
    ``volume_copies`` rows, not volume rows — two ACTIVE rows for one
    volume are two discs, and a volume whose every disc is
    DEPRECATED/DESTROYED contributes nothing.  Only durable volumes
    (BURNED/VERIFIED/CONSOLIDATING) count (#679): a STAGING or BURNING
    volume has no disc yet.  A durable volume with zero ``volume_copies``
    rows counts as one disc by status alone (legacy: volumes burned before
    discs were recorded, skip_burn fixtures, catalogs rebuilt from old
    discs).
    """
    rows = conn.execute(
        f"""SELECT p.*, COALESCE(SUM(
               CASE
                   WHEN v.volume_id IS NULL THEN 0
                   WHEN NOT EXISTS (SELECT 1 FROM volume_copies vc
                                    WHERE vc.volume_id = v.volume_id)
                       THEN 1
                   ELSE (SELECT COUNT(*) FROM volume_copies vc
                         WHERE vc.volume_id = v.volume_id
                           AND vc.status = 'ACTIVE')
               END), 0) as copy_count
           FROM packs p
           LEFT JOIN volume_packs vp ON p.pack_id = vp.pack_id
           LEFT JOIN volumes v ON vp.volume_id = v.volume_id
               AND v.status IN {_DURABLE_SQL}
           WHERE p.is_pruned = 0
           GROUP BY p.pack_id
           HAVING copy_count < ?
           ORDER BY copy_count, p.sha256""",
        (min_copies,),
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def get_one_location_packs(conn: sqlite3.Connection) -> list[Pack]:
    """The packs of active repositories on two or more discs in service
    that are all at one location.

    :func:`get_redundancy_report` counts discs, wherever they are: since
    a stage fills its last disc with extra copies (#1322), a pack can be
    on two discs of one location, which one fire takes together.  A
    durable volume with no disc record is at no known location, so a
    pack on one is left out.
    """
    rows = conn.execute(
        f"""SELECT p.* FROM packs p
           JOIN repositories r ON r.repo_id = p.repo_id
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           JOIN volumes v ON v.volume_id = vp.volume_id
               AND v.status IN {_DURABLE_SQL}
           LEFT JOIN volume_copies vc ON vc.volume_id = v.volume_id
           WHERE p.is_pruned = 0 AND r.status = 'active'
             AND (vc.status = 'ACTIVE' OR vc.id IS NULL)
           GROUP BY p.pack_id
           HAVING COUNT(vc.id) >= 2 AND COUNT(vc.id) = COUNT(*)
              AND COUNT(DISTINCT vc.location) = 1
           ORDER BY p.sha256""",
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def get_live_volumes_for_packs(
    conn: sqlite3.Connection,
    pack_ids: list[int],
) -> dict[int, list[Volume]]:
    """Map pack_id → volumes that count as live replicas of it (FMA-08).

    Live replica truth matches :func:`get_redundancy_report`: the volume
    is durable (BURNED/VERIFIED/CONSOLIDATING, #679) and has >=1 ACTIVE
    ``volume_copies`` row (or zero ``volume_copies`` rows at all — legacy).  Companion to the
    redundancy report: groups its under-replicated packs by the volume(s)
    actually holding them.
    """
    result: dict[int, list[Volume]] = {}
    for batch_start in range(0, len(pack_ids), _SQLITE_BATCH):
        batch = pack_ids[batch_start : batch_start + _SQLITE_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""SELECT vp.pack_id AS vp_pack_id, v.*
                FROM volume_packs vp
                JOIN volumes v ON v.volume_id = vp.volume_id
                WHERE vp.pack_id IN ({placeholders})
                  AND v.status IN {_DURABLE_SQL}
                  AND (
                      EXISTS (SELECT 1 FROM volume_copies vc
                              WHERE vc.volume_id = v.volume_id
                                AND vc.status = 'ACTIVE')
                      OR NOT EXISTS (SELECT 1 FROM volume_copies vc2
                                     WHERE vc2.volume_id = v.volume_id)
                  )
                ORDER BY v.label""",
            batch,
        ).fetchall()
        for r in rows:
            result.setdefault(int(r["vp_pack_id"]), []).append(_row_to_volume(r))
    return result


def get_at_risk_packs_for_volume(
    conn: sqlite3.Connection,
    volume_id: int,
    *,
    pruned: bool = False,
) -> list[Pack]:
    """Return packs whose ONLY live replica is the given volume (FMA-08).

    The blast radius of a volume: lose every disc of this volume and
    these packs are gone.  Replica truth matches
    ``check_deprecation_safe`` (``db/volumes.py``): another volume counts
    iff it is BURNED/VERIFIED and has >=1 ACTIVE ``volume_copies`` row
    (or zero ``volume_copies`` rows at all — legacy).

    With *pruned*, the same for the packs pruned from the mirror: no live
    snapshot needs them, but an older one kept only in older disc
    catalogs may (#968; ``disc destroy`` calls losing them DATA LOSS).
    """
    rows = conn.execute(
        """SELECT p.*
           FROM volume_packs vp
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE vp.volume_id = ?
             AND p.is_pruned = ?
             AND NOT EXISTS (
                 SELECT 1 FROM volume_packs vp2
                 JOIN volumes v2 ON v2.volume_id = vp2.volume_id
                 WHERE vp2.pack_id = vp.pack_id
                   AND vp2.volume_id != ?
                   AND v2.status IN ('BURNED', 'VERIFIED')
                   AND (
                       EXISTS (SELECT 1 FROM volume_copies vc
                               WHERE vc.volume_id = v2.volume_id
                                 AND vc.status = 'ACTIVE')
                       OR NOT EXISTS (SELECT 1 FROM volume_copies vc2
                                      WHERE vc2.volume_id = v2.volume_id)
                   )
             )
           ORDER BY p.repo_id, p.sha256""",
        (volume_id, int(pruned), volume_id),
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def get_ghost_volumes(
    conn: sqlite3.Connection,
    older_than_hours: int = 24,
) -> list[Volume]:
    """Return stale never-burned volumes: STAGING/BURNING with zero discs.

    A ghost volume claims packs in the catalog but corresponds to no
    disc (no ``volume_copies`` row was ever recorded).  The age cutoff
    (default 24 h) avoids flagging burn sessions that are simply
    mid-pipeline.  ``lcsas catalog reconcile --fix`` deletes these.
    """
    modifier = f"-{int(older_than_hours)} hours"
    rows = conn.execute(
        """SELECT v.* FROM volumes v
           WHERE v.status IN ('STAGING', 'BURNING')
             AND NOT EXISTS (
                 SELECT 1 FROM volume_copies vc
                 WHERE vc.volume_id = v.volume_id
             )
             AND julianday(v.created_at) <= julianday('now', ?)
           ORDER BY v.label""",
        (modifier,),
    ).fetchall()
    return [_row_to_volume(r) for r in rows]


def get_durable_volumes_without_active_copies(
    conn: sqlite3.Connection,
) -> list[Volume]:
    """Return volumes whose durable status disagrees with their disc records.

    A volume marked BURNED/VERIFIED/CONSOLIDATING should have at least one
    ACTIVE ``volume_copies`` row; one without is either a partially
    recorded burn or a disc-tracking bug (feeds the FMA-04/BURN-10
    volume-status/disc-record reconciliation).  Report-only — never
    auto-fixed.
    """
    rows = conn.execute(
        f"""SELECT v.* FROM volumes v
           WHERE v.status IN {_DURABLE_SQL}
             AND NOT EXISTS (
                 SELECT 1 FROM volume_copies vc
                 WHERE vc.volume_id = v.volume_id
                   AND vc.status = 'ACTIVE'
             )
           ORDER BY v.label"""
    ).fetchall()
    return [_row_to_volume(r) for r in rows]


def get_lost_volume_packs(
    conn: sqlite3.Connection,
    volume_id: int,
) -> LostVolumePacks:
    """Return the packs of a volume that no durable volume holds any more.

    Called when a volume's last in-service disc is recorded gone (Q33).
    Uses the stage pool's own rule (``_HAS_DURABLE_LINK``, the one in
    :func:`get_unarchived_packs`), so ``mirror_only`` is exactly what the
    next ``lcsas stage`` burns again.  ``gone`` holds the pruned packs
    with no durable holder: no disc and no mirror has them any more, so
    any snapshot that still needs one (an older one that survives only
    in older disc catalogs) can no longer be fully restored.

    The volume itself counts as a holder while its recorded status is
    still BURNED/VERIFIED/CONSOLIDATING (status/disc drift; ``lcsas
    catalog reconcile`` reports it), so both lists are then empty: the
    stage pool does not pick those packs up either.
    """
    rows = conn.execute(
        f"""SELECT p.* FROM packs p
            JOIN volume_packs vpl ON vpl.pack_id = p.pack_id
            WHERE vpl.volume_id = ?
              AND NOT {_HAS_DURABLE_LINK}
            ORDER BY p.repo_id, p.sha256""",
        (volume_id,),
    ).fetchall()
    packs = [_row_to_pack(r) for r in rows]
    return LostVolumePacks(
        mirror_only=[p for p in packs if not p.is_pruned],
        gone=[p for p in packs if p.is_pruned],
    )


def get_volume_pack_stats_by_repo(
    conn: sqlite3.Connection,
    volume_id: int,
) -> list[tuple[str, int, int]]:
    """Return ``(repo_id, pack_count, total_bytes)`` per repository for a volume."""
    rows = conn.execute(
        """SELECT p.repo_id, COUNT(*), COALESCE(SUM(p.size_bytes), 0)
           FROM packs p
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           WHERE vp.volume_id = ?
           GROUP BY p.repo_id
           ORDER BY p.repo_id""",
        (volume_id,),
    ).fetchall()
    return [(str(r[0]), int(r[1]), int(r[2])) for r in rows]


def get_archive_status_summary(
    conn: sqlite3.Connection,
) -> dict[str, int]:
    """Return a summary of archive status by pack bucket.

    Buckets partition the non-pruned packs (FMA-01 semantics):

    - ``archived``   — linked to at least one durable (BURNED/VERIFIED/
      CONSOLIDATING) volume: the pack is on a disc that exists.
    - ``staged``     — no durable link, but linked to a STAGING/BURNING
      volume: claimed by a burn-in-progress (or a ghost volume), NOT yet
      on any disc.
    - ``unarchived`` — on no volume, or only on volumes out of service
      (deprecated, lost or destroyed).  The next ``lcsas stage`` picks
      these up, the same rule as :func:`get_unarchived_packs`.  A lost
      volume's packs land here, not in ``staged`` (Q33).
    """
    row = conn.execute(
        f"""SELECT
               COUNT(*) as total,
               SUM(CASE WHEN is_pruned = 1 THEN 1 ELSE 0 END) as pruned,
               SUM(CASE WHEN is_pruned = 0 AND EXISTS (
                   SELECT 1 FROM volume_packs vp
                   JOIN volumes v ON v.volume_id = vp.volume_id
                   WHERE vp.pack_id = packs.pack_id
                     AND v.status IN {_DURABLE_SQL}
               ) THEN 1 ELSE 0 END) as archived,
               SUM(CASE WHEN is_pruned = 0 AND EXISTS (
                   SELECT 1 FROM volume_packs vp
                   JOIN volumes v ON v.volume_id = vp.volume_id
                   WHERE vp.pack_id = packs.pack_id
                     AND v.status IN ('STAGING', 'BURNING')
               ) AND NOT EXISTS (
                   SELECT 1 FROM volume_packs vp
                   JOIN volumes v ON v.volume_id = vp.volume_id
                   WHERE vp.pack_id = packs.pack_id
                     AND v.status IN {_DURABLE_SQL}
               ) THEN 1 ELSE 0 END) as staged,
               SUM(CASE WHEN is_pruned = 0 AND NOT EXISTS (
                   SELECT 1 FROM volume_packs vp
                   JOIN volumes v ON v.volume_id = vp.volume_id
                   WHERE vp.pack_id = packs.pack_id
                     AND v.status NOT IN ('DEPRECATED', 'DESTROYED')
               ) THEN 1 ELSE 0 END) as unarchived
           FROM packs"""
    ).fetchone()
    if row is None:
        raise RuntimeError("get_archive_status_summary: aggregate query returned no row")
    return {
        "total": int(row[0]),
        "pruned": int(row[1] or 0),
        "archived": int(row[2] or 0),
        "staged": int(row[3] or 0),
        "unarchived": int(row[4] or 0),
    }


def get_unarchived_or_missing_at_location(
    conn: sqlite3.Connection,
    location: str,
) -> list[Pack]:
    """Return packs that either have no volume at all OR are not held at
    the specified location (``_HELD_AT_LOCATION``, #680). This is the full
    set needed to bring a location completely up to date.

    Packs already on a never-burned (STAGING/BURNING) volume staged FOR
    this location are left out (#642): their disc is on its way (an ISO
    waiting to be burned, or burned elsewhere with its receipt not yet
    imported), and staging them again would master a second disc of the
    same data.  ``session abort`` or ``catalog reconcile --fix`` releases
    them.  A volume whose disc failed verification (a VERIFY_FAIL event)
    does not hold them back: as before, its packs are staged again
    (BURN-05, #483).  A failed check of its ISO image is no disc failure
    and keeps holding them (#1183; since schema v12 such a check is a
    CONDITION_CHECK, before it was a VERIFY_FAIL with an ``ISO verify:``
    detail).  A volume staged by LCSAS v1.0.0-rc7 or older is staged for
    no known location (#1204), so it holds nothing back here; ``stage``
    then refuses its packs (``_refuse_staged_for_unknown``).
    """
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL
    from lcsas.db.volume_events import legacy_iso_check_sql

    rows = conn.execute(
        f"""SELECT p.* FROM packs p
           WHERE p.is_pruned = 0
             AND NOT {_HELD_AT_LOCATION}
             AND p.pack_id NOT IN (
                 SELECT DISTINCT vp.pack_id
                 FROM volume_packs vp
                 JOIN volumes v ON v.volume_id = vp.volume_id
                 WHERE v.location = ?
                   AND v.status IN ('STAGING', 'BURNING')
                   AND NOT {STAGED_FOR_UNKNOWN_SQL}
                   AND NOT EXISTS (
                       SELECT 1 FROM volume_events e
                       WHERE e.volume_id = v.volume_id
                         AND e.event_type = 'VERIFY_FAIL'
                         AND NOT {legacy_iso_check_sql("e")}
                   )
             )
           ORDER BY julianday(p.created_at), p.pack_id""",
        (location, location),
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def _waiting_for_location_sql(
    location: str, repo_ids: Collection[str] | None,
) -> tuple[str, list[str]]:
    """The FROM and WHERE of the never-burned volumes ``v`` staged for
    *location* and their packs ``p`` that it lacks, and the parameters."""
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL
    from lcsas.db.volume_events import legacy_iso_check_sql

    repo_sql, repo_args = "", []
    if repo_ids is not None:
        repo_sql = f" AND p.repo_id IN ({','.join('?' * len(repo_ids))})"
        repo_args = list(repo_ids)
    return f"""FROM volumes v
           JOIN volume_packs vp ON vp.volume_id = v.volume_id
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE v.location = ?
             AND v.status IN ('STAGING', 'BURNING')
             AND NOT {STAGED_FOR_UNKNOWN_SQL}
             AND NOT EXISTS (
                 SELECT 1 FROM volume_events e
                 WHERE e.volume_id = v.volume_id
                   AND e.event_type = 'VERIFY_FAIL'
                   AND NOT {legacy_iso_check_sql("e")}
             )
             AND p.is_pruned = 0
             AND NOT {_HELD_AT_LOCATION}{repo_sql}""", [
        location, location, *repo_args]


def waiting_pack_count(
    conn: sqlite3.Connection,
    location: str,
    repo_ids: Collection[str] | None = None,
) -> int:
    """How many packs *location* lacks are on the volumes of
    :func:`waiting_volumes_for_location`, each counted once: two of them
    may hold the same pack (#1322)."""
    where, args = _waiting_for_location_sql(location, repo_ids)
    return int(conn.execute(
        f"SELECT COUNT(DISTINCT p.pack_id) {where}", args).fetchone()[0])


def waiting_packs_of(
    conn: sqlite3.Connection,
    volume_ids: Collection[int] | None,
    location: str | None,
) -> tuple[set[int], dict[str, list[str]]]:
    """The packs of the volumes *volume_ids* that *location* lacks and a
    never-burned volume staged for it holds (#1215), by ``pack_id``, and
    those waiting volumes: burn session -> labels, "" for no session, as
    :func:`~lcsas.burn.next_step.on_their_way_steps` takes them.

    A stage for *location* leaves these packs out
    (:func:`get_unarchived_or_missing_at_location`, #642), so a message
    about *volume_ids*' lost discs must not say that it burns them again.

    *volume_ids* None: whatever volume holds them.  *location* None: on a
    never-burned volume staged for any location, held somewhere or not (a
    plain stage leaves them out while its ISO waits, #672).
    """
    from lcsas.db.volume_events import legacy_iso_check_sql

    if volume_ids is not None and not volume_ids:
        return set(), {}
    if location is not None:
        where, args = _waiting_for_location_sql(location, None)
    else:
        where, args = f"""FROM volumes v
           JOIN volume_packs vp ON vp.volume_id = v.volume_id
           JOIN packs p ON p.pack_id = vp.pack_id
           WHERE v.status IN ('STAGING', 'BURNING')
             AND NOT EXISTS (
                 SELECT 1 FROM volume_events e
                 WHERE e.volume_id = v.volume_id
                   AND e.event_type = 'VERIFY_FAIL'
                   AND NOT {legacy_iso_check_sql("e")}
             )
             AND p.is_pruned = 0""", []
    only = ""
    if volume_ids is not None:
        marks = ",".join("?" * len(volume_ids))
        only = f"""
              AND p.pack_id IN (SELECT lp.pack_id FROM volume_packs lp
                                WHERE lp.volume_id IN ({marks}))"""
    packs: set[int] = set()
    labels: dict[str, set[str]] = {}
    for row in conn.execute(
        f"""SELECT p.pack_id, v.label,
                   COALESCE((SELECT sv.session_id FROM session_volumes sv
                             JOIN burn_sessions bs USING (session_id)
                             WHERE sv.volume_id = v.volume_id
                             ORDER BY julianday(bs.created_at) DESC,
                                      sv.rowid DESC
                             LIMIT 1), '')
            {where}{only}""",
        [*args, *(volume_ids or ())],
    ):
        packs.add(int(row[0]))
        labels.setdefault(str(row[2]), set()).add(str(row[1]))
    return packs, {sid: sorted(found) for sid, found in labels.items()}


def waiting_volumes_for_location(
    conn: sqlite3.Connection,
    location: str,
    repo_ids: Collection[str] | None = None,
) -> list[tuple[str, str, int]]:
    """The never-burned volumes staged for *location* that hold packs it
    lacks (#1318): ``(label, burn session, packs)``, by label.

    They are the volumes whose packs
    :func:`get_unarchived_or_missing_at_location` leaves out of a stage
    for *location* (#642): their disc is on its way, or was burned on
    another computer and its receipt is not imported (or was refused),
    or their stage was killed, or their ISO is gone.  Until a disc of
    them is recorded, *location* is behind by those packs, and a stage
    for it takes none of them.  With *repo_ids*, only packs of those
    repositories count.  The burn session is the volume's newest; ""
    when it has none.
    """
    where, args = _waiting_for_location_sql(location, repo_ids)
    rows = conn.execute(
        f"""SELECT v.label,
                  COALESCE((SELECT sv.session_id FROM session_volumes sv
                            JOIN burn_sessions bs USING (session_id)
                            WHERE sv.volume_id = v.volume_id
                            ORDER BY julianday(bs.created_at) DESC,
                                     sv.rowid DESC
                            LIMIT 1), '') AS session_id,
                  COUNT(DISTINCT p.pack_id) AS packs
           {where}
           GROUP BY v.volume_id
           ORDER BY v.label""",
        args,
    ).fetchall()
    return [(str(r[0]), str(r[1]), int(r[2])) for r in rows]


# ---------------------------------------------------------------------------
# Location-aware queries
# ---------------------------------------------------------------------------


def get_packs_at_location(
    conn: sqlite3.Connection,
    location: str,
) -> set[int]:
    """Return the ``pack_id`` row ids of packs held at *location* (#680)."""
    rows = conn.execute(
        f"SELECT p.pack_id FROM packs p WHERE {_HELD_AT_LOCATION}",
        (location,),
    ).fetchall()
    return {row["pack_id"] for row in rows}


def get_packs_missing_at_location(
    conn: sqlite3.Connection,
    location: str,
) -> list[Pack]:
    """Return archived packs that are not held at *location* (#680).

    Archived = not pruned and linked to a durable volume.  A pack linked
    only to a never-burned STAGING/BURNING volume is not archived, so it
    is not "missing" here: it is unarchived, and the next ``lcsas stage``
    picks it up anyway.
    """
    rows = conn.execute(
        f"""SELECT p.* FROM packs p
           WHERE p.is_pruned = 0
             AND {_HAS_DURABLE_LINK}
             AND NOT {_HELD_AT_LOCATION}
           ORDER BY julianday(p.created_at), p.pack_id""",
        (location,),
    ).fetchall()
    return [_row_to_pack(r) for r in rows]


def volume_packs_missing_at(
    conn: sqlite3.Connection, volume_ids: Collection[int], location: str,
    *, live_only: bool = False, leave_out: Collection[int] = (),
) -> int:
    """How many packs of the volumes *volume_ids* (not pruned) no
    in-service disc at *location* holds (#1009): what *location* lacks of
    them since their discs there went out of service, whether or not
    another location has them.  With *live_only*, a retired repository's
    packs are not counted (#1318): no stage burns them again, so they
    are not what a new volume gives back.  Nor are the packs
    *leave_out* (``pack_id``): those of :func:`waiting_packs_of`."""
    if not volume_ids:
        return 0
    marks = ",".join("?" * len(volume_ids))
    live = ("" if not live_only else
            " AND p.repo_id NOT IN (SELECT repo_id FROM repositories "
            "WHERE status = 'retired')")
    rows = conn.execute(
        f"""SELECT DISTINCT p.pack_id FROM packs p
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           WHERE vp.volume_id IN ({marks}) AND p.is_pruned = 0
             AND NOT {_HELD_AT_LOCATION}{live}""",
        (*volume_ids, location),
    ).fetchall()
    return len({int(r[0]) for r in rows} - set(leave_out))


def get_location_summary(
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """Summary of each location: volume count, pack count, packs behind.

    One row for every registered location, and for any location a disc
    record names that is not registered.  "packs" counts the packs held
    there and "missing" the archived packs that are not
    (:func:`get_packs_missing_at_location`), so a location with no disc
    in service shows every archived pack as missing (#680).
    """
    total_archived = conn.execute(
        f"""SELECT COUNT(*) FROM packs p
           WHERE p.is_pruned = 0 AND {_HAS_DURABLE_LINK}"""
    ).fetchone()[0]

    names = [
        r[0] for r in conn.execute(
            """SELECT name FROM locations
               UNION
               SELECT location FROM volume_copies
               ORDER BY 1"""
        ).fetchall()
    ]
    out: list[dict[str, Any]] = []
    for name in names:
        volume_count = conn.execute(
            f"""SELECT COUNT(DISTINCT vc.volume_id)
               FROM volume_copies vc
               JOIN volumes v ON v.volume_id = vc.volume_id
               WHERE vc.location = ?
                 AND vc.status = 'ACTIVE'
                 AND v.status IN {_DURABLE_SQL}""",
            (name,),
        ).fetchone()[0]
        held = conn.execute(
            f"SELECT COUNT(*) FROM packs p WHERE {_HELD_AT_LOCATION}",
            (name,),
        ).fetchone()[0]
        out.append({
            "location": name,
            "volumes": int(volume_count),
            "packs": int(held),
            # Held packs are archived by definition, so this is exact.
            "missing": int(total_archived) - int(held),
        })
    return out


class RetiredMissing(NamedTuple):
    """#1318: the archived packs of one retired repository that one
    location does not hold (:func:`retired_packs_missing`)."""

    location: str
    #: The retired repository's name and catalog ID.
    name: str
    repo_id: str
    #: Its archived packs not held at the location, and those held.
    missing: int
    held: int
    #: The locations that hold every archived pack of it, sorted.
    complete_at: tuple[str, ...]

    @property
    def restore_from(self) -> str:
        """Where an heir restores it from: "A", "A or B", or every
        location's discs together when none holds all of it."""
        if not self.complete_at:
            return "every location's discs together"
        if len(self.complete_at) == 1:
            return self.complete_at[0]
        return (", ".join(self.complete_at[:-1])
                + f" or {self.complete_at[-1]}")

    def sentence(self, quote: str = "'") -> str:
        """"X lacks N pack(s) of the retired set 'S': restore it from
        Y." for the owner; the estate card passes no *quote*."""
        packs = "pack" if self.missing == 1 else "packs"
        return (f"{self.location} lacks {self.missing} {packs} of the "
                f"retired set {quote}{self.name}{quote}: restore it from "
                f"{self.restore_from}.")


def retired_packs_missing(conn: sqlite3.Connection) -> list[RetiredMissing]:
    """Each location that lacks archived packs of a retired repository,
    by location, then repository name (#1318).

    A stage never burns a retired repository again (#1020), so these
    packs stay missing there whatever is staged: a disc that held them
    was lost or deprecated, or the location never had a disc of the
    set.  They are counted apart from the packs a stage for the location
    takes, so that a location that holds every live set does not read as
    behind for good.  A location is any registered one or one a disc
    record names; "archived" and "held" are as in
    :func:`get_location_summary`.  Empty on a catalog with no retired
    repository.
    """
    retired = conn.execute(
        "SELECT repo_id, name FROM repositories WHERE status = 'retired' "
        "ORDER BY name, repo_id").fetchall()
    if not retired:
        return []
    names = [str(r[0]) for r in conn.execute(
        """SELECT name FROM locations
           UNION
           SELECT location FROM volume_copies
           ORDER BY 1""")]
    found: list[RetiredMissing] = []
    per_repo: dict[str, dict[str, tuple[int, int]]] = {}
    for repo_id, _name in retired:
        total = int(conn.execute(
            f"""SELECT COUNT(*) FROM packs p
               WHERE p.repo_id = ? AND p.is_pruned = 0
                 AND {_HAS_DURABLE_LINK}""", (repo_id,)).fetchone()[0])
        if not total:
            continue
        counts: dict[str, tuple[int, int]] = {}
        for location in names:
            held = int(conn.execute(
                f"""SELECT COUNT(*) FROM packs p
                   WHERE p.repo_id = ? AND {_HELD_AT_LOCATION}""",
                (repo_id, location)).fetchone()[0])
            counts[location] = (total - held, held)
        per_repo[str(repo_id)] = counts
    for location in names:
        for repo_id, name in retired:
            counts = per_repo.get(str(repo_id), {})
            missing, held = counts.get(location, (0, 0))
            if not missing:
                continue
            complete = tuple(sorted(
                loc for loc, (m, h) in counts.items() if m == 0 and h > 0))
            found.append(RetiredMissing(
                location, str(name), str(repo_id), missing, held, complete))
    return found


# ---------------------------------------------------------------------------
# Snapshot JSON helpers  (requires SQLite 3.9+ for json_each)
# ---------------------------------------------------------------------------


def get_archived_pack_ids(
    conn: sqlite3.Connection, repo_id: str, location: str | None = None,
) -> set[str]:
    """Pack IDs (file names) of a repository that are on a durable volume.

    #657: ``lcsas stage`` puts a snapshot on a disc only when every pack
    it needs is on a durable volume or in the session being staged.
    Pruned packs are included: a pack on a burned disc is still there.

    #1292: with *location*, only the durable volumes with a disc in
    service (ACTIVE) at *location* count (``_DISC_AT_LOCATION``), so a
    stage for one location (``--collection``, ``--for-location``) puts
    on its discs only the snapshots that location's discs restore alone.
    """
    if location is None:
        rows = conn.execute(
            f"""SELECT p.sha256 FROM packs p
               WHERE p.repo_id = ?
                 AND {_HAS_DURABLE_LINK}""",
            (repo_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT p.sha256 FROM packs p
               WHERE p.repo_id = ?
                 AND EXISTS (
                     SELECT 1 FROM volume_packs hvp
                     JOIN volumes hv ON hv.volume_id = hvp.volume_id
                     WHERE hvp.pack_id = p.pack_id
                       AND {_DISC_AT_LOCATION})""",
            (repo_id, location),
        ).fetchall()
    return {r[0] for r in rows}


def archived_pack_labels(
    conn: sqlite3.Connection, repo_id: str | None,
    location: str | None = None,
) -> dict[str, tuple[int, list[str]]]:
    """#1231: each pack of a repository that is on a durable volume, with
    its size and the labels of those volumes; with *repo_id* None, of
    every repository (a pack two repositories share is filed under the
    first that had it, packs.sha256 being unique).

    ``{sha256: (size_bytes, labels)}``, the labels sorted.  The packs are
    those of :func:`get_archived_pack_ids` (the packs #657 counts as on
    discs); the labels are those of the durable volumes that link each
    one.  A STAGING or BURNING volume is not a disc yet, a DEPRECATED one
    was replaced by consolidation (or lost), and a DESTROYED one is gone:
    none of them is named.  Pruned packs are included, as there; the
    caller leaves out those the set's index no longer lists.

    #1292: with *location*, as :func:`get_archived_pack_ids` with it:
    only the durable volumes with a disc in service at *location*, for
    the packs and for the labels.  A pack list on a disc of a location
    stage then names only discs that location has: tiers 2 and 2b of
    restore.sh gather every pack a list names, and would ask the heir
    for discs kept at another location.
    """
    at_location = "" if location is None else f"AND {_DISC_AT_LOCATION}"
    params: tuple[str | None, ...] = (repo_id, repo_id)
    if location is not None:
        params += (location,)
    rows = conn.execute(
        f"""SELECT p.sha256, p.size_bytes, hv.label
           FROM packs p
           JOIN volume_packs vp ON vp.pack_id = p.pack_id
           JOIN volumes hv ON hv.volume_id = vp.volume_id
           WHERE (? IS NULL OR p.repo_id = ?)
             AND hv.status IN {_DURABLE_SQL}
             {at_location}""",
        params,
    ).fetchall()
    found: dict[str, tuple[int, list[str]]] = {}
    for sha256, size, label in rows:
        _size, labels = found.setdefault(sha256, (int(size), []))
        if label not in labels:
            labels.append(label)
    for _size, labels in found.values():
        labels.sort()
    return found
