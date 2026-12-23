"""How many copies of each pack a location has, and on which discs (#1322).

A copy of a pack at a location is one disc in service there that holds
it: an ACTIVE ``volume_copies`` row at that location of a durable volume
(BURNED, VERIFIED or CONSOLIDATING), the rule of ``location list`` and
``stage --for-location`` (``_HELD_AT_LOCATION`` in db/queries.py).  Two
discs of one volume there are two copies.  With no location, every disc
in service counts, and a durable volume with no disc record at all
counts as one disc, as in :func:`~lcsas.db.queries.get_redundancy_report`.

Nothing is stored: the counts are worked out from ``volume_packs`` and
``volume_copies``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from lcsas.db.models import Pack
from lcsas.db.packs import _row_to_pack
from lcsas.db.queries import DURABLE_VOLUME_STATUSES
from lcsas.db.volume_events import legacy_iso_check_sql

_DURABLE_SQL = "(" + ", ".join(f"'{s}'" for s in DURABLE_VOLUME_STATUSES) + ")"


def _on_its_way_sql(alias: str) -> str:
    """Boolean SQL over a ``volumes`` row *alias*: never burned, and a
    disc of it may still come, as get_unarchived_or_missing_at_location
    has it (#642): no disc of it failed verification."""
    return f"""({alias}.status IN ('STAGING', 'BURNING') AND NOT EXISTS (
        SELECT 1 FROM volume_events e
        WHERE e.volume_id = {alias}.volume_id
          AND e.event_type = 'VERIFY_FAIL'
          AND NOT {legacy_iso_check_sql("e")}))"""


def _discs_sql(location: str | None, more: str = "") -> tuple[str, list[str]]:
    """A SELECT of ``(volume_id, discs)``, one row for each durable volume
    with a disc in service at *location* (anywhere: None), and its
    parameters.  *more* is an aggregate over its ``volume_copies`` rows,
    a third column (NULL for a volume with no disc record)."""
    extra = f", {more}" if more else ""
    where = "" if location is None else " AND vc.location = ?"
    sql = f"""SELECT vc.volume_id AS volume_id, COUNT(*) AS discs{extra}
              FROM volume_copies vc
              JOIN volumes hv ON hv.volume_id = vc.volume_id
              WHERE vc.status = 'ACTIVE' AND hv.status IN {_DURABLE_SQL}{where}
              GROUP BY vc.volume_id"""
    if location is not None:
        return sql, [location]
    return sql + f"""
              UNION ALL
              SELECT hv.volume_id, 1{", NULL" if more else ""}
              FROM volumes hv
              WHERE hv.status IN {_DURABLE_SQL} AND NOT EXISTS (
                  SELECT 1 FROM volume_copies vc
                  WHERE vc.volume_id = hv.volume_id)""", []


@dataclass(frozen=True)
class PackCopies:
    """One pack in the mirror and its copies at one location."""

    pack: Pack
    #: Discs in service there that hold it.
    discs: int
    #: Never-burned volumes staged for there that hold it: a disc of
    #: each may still come.
    waiting: int
    #: When the best of those discs was last read back, or burned if it
    #: never was, as a Julian day.  None: no disc, or no readable date.
    checked: float | None
    #: Volumes that hold it, at any location, in any status but
    #: DESTROYED: how many labels a disc prompt may name.
    volumes: int


def pack_copies(
    conn: sqlite3.Connection, location: str | None,
) -> dict[int, PackCopies]:
    """The packs (not pruned) that are on any volume, by ``pack_id``, with
    their copies at *location*: ``discs`` is 0 for one that only other
    locations hold, or no disc yet.

    ``checked`` is the newest date among the pack's discs there: the
    disc a restore can best count on.  A volume staged by LCSAS
    v1.0.0-rc7 or older waits for no known location (#1204), so it is
    counted only with no *location*.
    """
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL

    discs_sql, params = _discs_sql(
        location,
        "MAX(julianday(COALESCE(vc.last_verified_at, vc.burn_date))) "
        "AS checked")
    discs: dict[int, tuple[int, float | None]] = {
        int(r[0]): (int(r[1]), None if r[2] is None else float(r[2]))
        for r in conn.execute(
            f"""SELECT vp.pack_id, SUM(h.discs), MAX(h.checked)
                FROM ({discs_sql}) h
                JOIN volume_packs vp ON vp.volume_id = h.volume_id
                GROUP BY vp.pack_id""", params)
    }
    at = ""
    if location is not None:
        at = f" AND v.location = ? AND NOT {STAGED_FOR_UNKNOWN_SQL}"
    waiting = {
        int(r[0]): int(r[1]) for r in conn.execute(
            f"""SELECT vp.pack_id, COUNT(*) FROM volumes v
                JOIN volume_packs vp ON vp.volume_id = v.volume_id
                WHERE {_on_its_way_sql("v")}{at}
                GROUP BY vp.pack_id""", params)
    }
    found: dict[int, PackCopies] = {}
    for row in conn.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM volume_packs vp
                            JOIN volumes v ON v.volume_id = vp.volume_id
                            WHERE vp.pack_id = p.pack_id
                              AND v.status != 'DESTROYED') AS on_volumes
               FROM packs p WHERE p.is_pruned = 0"""):
        pack = _row_to_pack(row)
        on_volumes = int(row["on_volumes"])
        if on_volumes:
            n, checked = discs.get(pack.pack_id, (0, None))
            found[pack.pack_id] = PackCopies(
                pack, n, waiting.get(pack.pack_id, 0), checked, on_volumes)
    return found


def copies_histogram(
    conn: sqlite3.Connection, location: str | None,
    repo_ids: Collection[str] | None = None,
) -> dict[int, tuple[int, int]]:
    """``{copies: (packs, bytes)}``, the fewest copies first: the packs
    (not pruned) held at *location* by the number of discs in service
    there that hold each.  With *repo_ids*, only those repositories'."""
    discs_sql, params = _discs_sql(location)
    repos, repo_params = _repo_filter(repo_ids)
    return {
        int(r[0]): (int(r[1]), int(r[2])) for r in conn.execute(
            f"""SELECT copies, COUNT(*), SUM(size_bytes) FROM (
                    SELECT p.size_bytes, SUM(h.discs) AS copies
                    FROM ({discs_sql}) h
                    JOIN volume_packs vp ON vp.volume_id = h.volume_id
                    JOIN packs p ON p.pack_id = vp.pack_id
                    WHERE p.is_pruned = 0{repos}
                    GROUP BY p.pack_id)
                GROUP BY copies ORDER BY copies""",
            [*params, *repo_params])
    }


def _repo_filter(
    repo_ids: Collection[str] | None,
) -> tuple[str, list[str]]:
    if repo_ids is None:
        return "", []
    return (f" AND p.repo_id IN ({','.join('?' * len(repo_ids))})",
            list(repo_ids))


def copies_text(histogram: Mapping[int, tuple[int, int]]) -> str:
    """"120 packs on 1 disc, 30 on 2, 4 on 3 or more"."""
    one = histogram.get(1, (0, 0))[0]
    two = histogram.get(2, (0, 0))[0]
    more = sum(n for copies, (n, _b) in histogram.items() if copies > 2)
    return (f"{one} pack{'' if one == 1 else 's'} on 1 disc, "
            f"{two} on 2, {more} on 3 or more")


@dataclass(frozen=True)
class PackDiscs:
    """One pack at a location and the volumes whose discs there hold it."""

    pack: Pack
    copies: int
    #: ``(label, discs of that volume there)``, by label.
    volumes: tuple[tuple[str, int], ...]

    @property
    def labels_text(self) -> str:
        """"A, B (2 discs)"."""
        return ", ".join(label if n == 1 else f"{label} ({n} discs)"
                         for label, n in self.volumes)


def pack_discs(
    conn: sqlite3.Connection, location: str,
    repo_ids: Collection[str] | None = None,
) -> list[PackDiscs]:
    """The packs (not pruned) held at *location*, each with the labels of
    the discs in service there that hold it: fewest copies first, then by
    pack ID."""
    discs_sql, params = _discs_sql(location)
    repos, repo_params = _repo_filter(repo_ids)
    packs: dict[int, Pack] = {}
    volumes: dict[int, list[tuple[str, int]]] = {}
    for row in conn.execute(
            f"""SELECT p.*, v.label AS on_label, h.discs AS on_discs
                FROM ({discs_sql}) h
                JOIN volumes v ON v.volume_id = h.volume_id
                JOIN volume_packs vp ON vp.volume_id = h.volume_id
                JOIN packs p ON p.pack_id = vp.pack_id
                WHERE p.is_pruned = 0{repos}
                ORDER BY v.label""", [*params, *repo_params]):
        pack = _row_to_pack(row)
        packs.setdefault(pack.pack_id, pack)
        volumes.setdefault(pack.pack_id, []).append(
            (str(row["on_label"]), int(row["on_discs"])))
    found = [
        PackDiscs(pack, sum(n for _l, n in volumes[pid]),
                  tuple(volumes[pid]))
        for pid, pack in packs.items()
    ]
    return sorted(found, key=lambda d: (d.copies, d.pack.sha256))


def packs_released(
    conn: sqlite3.Connection, volume_ids: Sequence[int],
) -> tuple[int, int]:
    """How many packs, and their bytes, the never-burned volumes
    *volume_ids* give back when they are deleted together: the next stage
    takes them again.

    Not a pack that another volume holds where the deleted one was
    staged for: on a disc in service there, or on a volume waiting to be
    burned for there.  Such a pack was an extra copy (#1322), or, on a
    volume of a consolidation, is still on its source.
    """
    if not volume_ids:
        return 0, 0
    ids = ",".join("?" * len(volume_ids))
    row = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM (
                SELECT DISTINCT p.pack_id, p.size_bytes
                FROM volumes v
                JOIN volume_packs vp ON vp.volume_id = v.volume_id
                JOIN packs p ON p.pack_id = vp.pack_id
                WHERE v.volume_id IN ({ids}) AND NOT EXISTS (
                    SELECT 1 FROM volume_packs op
                    JOIN volumes w ON w.volume_id = op.volume_id
                    WHERE op.pack_id = p.pack_id
                      AND w.volume_id NOT IN ({ids})
                      AND ((w.status IN {_DURABLE_SQL} AND EXISTS (
                                SELECT 1 FROM volume_copies vc
                                WHERE vc.volume_id = w.volume_id
                                  AND vc.location = v.location
                                  AND vc.status = 'ACTIVE'))
                           OR (w.location = v.location
                               AND {_on_its_way_sql("w")}))))""",
        [*volume_ids, *volume_ids],
    ).fetchone()
    return int(row[0]), int(row[1])
