"""Which discs hold a pack, and how many copies of it a location has.

The one owner of these rules (#1322, #1334); every other module asks
here, in SQL or in Python:

- A **durable** volume (:data:`DURABLE_VOLUME_STATUSES`): one with a disc
  that exists.  A pack linked to one is archived
  (:data:`ON_DURABLE_VOLUME`).
- The discs **in service** (:data:`DISCS_IN_SERVICE`): the ACTIVE discs of
  durable volumes.  A location holds a volume, and its packs, when one of
  them is there (:data:`VOLUMES_AT`, :data:`PACKS_AT`,
  :data:`HELD_AT_LOCATION`).
- A never-burned volume that **still holds its packs**
  (:func:`holds_its_packs_sql`): a disc of it may still come.  One whose
  disc failed its check holds them while its ISO is kept to burn it
  again (:func:`released_after_failure`, #1216).

The held-at-a-location rule is a set, worked out once in a query, not a
question asked of every pack: that cost packs times discs (#1225).

A copy of a pack at a location is one disc in service there that holds
it.  Two discs of one volume there are two copies.  With no location,
every disc in service counts, and a durable volume with no disc record
at all counts as one disc, as in
:func:`~lcsas.db.queries.get_redundancy_report`.

A disc whose newest check failed stays in service until the owner says
otherwise, so it is among these discs; how many of them failed is
counted apart (:func:`~lcsas.db.disc_failures.failed_discs`).

Nothing is stored: the counts are worked out from ``volume_packs`` and
``volume_copies``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from lcsas.db.disc_failures import failed_discs
from lcsas.db.models import Pack
from lcsas.db.packs import _row_to_pack
from lcsas.db.volume_events import legacy_iso_check_sql


def _sql_list(statuses: Sequence[str]) -> str:
    return "(" + ", ".join(f"'{s}'" for s in statuses) + ")"


#: FMA-01: a pack is "archived" only when it is linked to a volume in one
#: of these statuses, i.e. a volume with a disc that physically exists.
#: STAGING/BURNING volumes are an intent, not a disc.  CONSOLIDATING is
#: durable because it is only entered from VERIFIED (the disc exists).
DURABLE_VOLUME_STATUSES = ("BURNED", "VERIFIED", "CONSOLIDATING")
#: The same, as a SQL list.
DURABLE_SQL = _sql_list(DURABLE_VOLUME_STATUSES)

#: A durable volume no consolidation is about to replace.  What asks
#: whether another volume may take a volume's place, or which volumes the
#: owner has to look after, leaves out the CONSOLIDATING ones.
STAYING_VOLUME_STATUSES = ("BURNED", "VERIFIED")
#: The same, as a SQL list.
STAYING_SQL = _sql_list(STAYING_VOLUME_STATUSES)

#: Boolean SQL over a ``packs`` row ``p``: it is archived, linked to a
#: durable volume.
ON_DURABLE_VOLUME = f"""(p.pack_id IN (
    SELECT dvp.pack_id FROM volume_packs dvp
    WHERE dvp.volume_id IN (
        SELECT dv.volume_id FROM volumes dv
        WHERE dv.status IN {DURABLE_SQL})
))"""

#: The FROM and WHERE that give every disc in service: the ACTIVE
#: ``volume_copies`` rows ``vc`` of a durable volume ``hv``.  An "AND ..."
#: may follow.
DISCS_IN_SERVICE = f"""FROM volume_copies vc
    JOIN volumes hv ON hv.volume_id = vc.volume_id
    WHERE vc.status = 'ACTIVE' AND hv.status IN {DURABLE_SQL}"""

#: A SELECT of the ``volume_id`` of every volume with a disc in service at
#: one location.  It takes one ``?``, the location's name.
VOLUMES_AT = f"SELECT vc.volume_id {DISCS_IN_SERVICE} AND vc.location = ?"

#: A SELECT of the ``pack_id`` of every pack on those volumes, pruned ones
#: too.  It takes one ``?``, the location's name.
PACKS_AT = f"""SELECT hvp.pack_id FROM volume_packs hvp
    WHERE hvp.volume_id IN ({VOLUMES_AT})"""

#: #680: the ONE definition of "pack p is held at location L".  Boolean
#: SQL over a ``packs`` row ``p``: p is not pruned and a disc in service at
#: L holds it.  A DEPRECATED volume (one superseded by consolidation) and
#: a never-burned STAGING/BURNING volume hold nothing, whatever disc
#: records they still have.  It takes one ``?``, the location's name.
HELD_AT_LOCATION = f"(p.is_pruned = 0 AND p.pack_id IN ({PACKS_AT}))"


def disc_failed_sql(alias: str) -> str:
    """Boolean SQL over a ``volumes`` row *alias*: a disc of it failed its
    check (BURN-05).  A check of its ISO image is no disc check (#1183):
    a CONDITION_CHECK since schema v12, before it a VERIFY_FAIL that
    :func:`~lcsas.db.volume_events.legacy_iso_check_sql` tells apart."""
    return f"""EXISTS (
        SELECT 1 FROM volume_events e
        WHERE e.volume_id = {alias}.volume_id
          AND e.event_type = 'VERIFY_FAIL'
          AND NOT {legacy_iso_check_sql("e")})"""


def released_after_failure(
    conn: sqlite3.Connection, *, iso_kept_too: bool = False,
) -> list[int]:
    """The never-burned volumes that gave their packs back because a disc
    of them failed its check (BURN-05, #483): those whose ISO is no
    longer in the staging area.

    While a burn session keeps the ISO
    (:func:`~lcsas.db.sessions.retained_iso_session`) the next step is to
    burn it again (#728), so the volume still holds its packs: a stage
    that took them made a second volume of the same data (#1216).  With
    *iso_kept_too*, every such volume with a failed disc: for the
    question whether the failure still needs a remedy, which the failed
    volume itself does not answer."""
    from lcsas.db.sessions import retained_iso_session

    failed = [int(r[0]) for r in conn.execute(
        f"""SELECT v.volume_id FROM volumes v
            WHERE v.status IN ('STAGING', 'BURNING')
              AND {disc_failed_sql("v")}
            ORDER BY v.volume_id""")]
    if iso_kept_too:
        return failed
    return [vid for vid in failed if retained_iso_session(conn, vid) is None]


def holds_its_packs_sql(
    conn: sqlite3.Connection, alias: str, *, failed_too: bool = True,
) -> str:
    """Boolean SQL over a ``volumes`` row *alias*: never burned, and a
    disc of it may still come, so a stage leaves its packs out (#642,
    #672).  Not one of :func:`released_after_failure`; without
    *failed_too*, no volume with a failed disc at all."""
    ids = ",".join(map(str, released_after_failure(
        conn, iso_kept_too=not failed_too)))
    return (f"({alias}.status IN ('STAGING', 'BURNING') "
            f"AND {alias}.volume_id NOT IN ({ids}))")


def _failed_sql(conn: sqlite3.Connection) -> str:
    """Boolean SQL over a ``volume_copies`` row ``vc``: it is a disc whose
    newest check failed."""
    ids = ",".join(str(n) for n in sorted(failed_discs(conn)))
    return f"(vc.id IN ({ids}))"


def _discs_sql(location: str | None, *more: str) -> tuple[str, list[str]]:
    """A SELECT of ``(volume_id, discs)``, one row for each durable volume
    with a disc in service at *location* (anywhere: None), and its
    parameters.  Each of *more* is an aggregate over its
    ``volume_copies`` rows, a further column (NULL for a volume with no
    disc record)."""
    extra = "".join(f", {column}" for column in more)
    where = "" if location is None else " AND vc.location = ?"
    sql = f"""SELECT vc.volume_id AS volume_id, COUNT(*) AS discs{extra}
              {DISCS_IN_SERVICE}{where}
              GROUP BY vc.volume_id"""
    if location is not None:
        return sql, [location]
    return sql + f"""
              UNION ALL
              SELECT hv.volume_id, 1{", NULL" * len(more)}
              FROM volumes hv
              WHERE hv.status IN {DURABLE_SQL} AND NOT EXISTS (
                  SELECT 1 FROM volume_copies vc
                  WHERE vc.volume_id = hv.volume_id)""", []


def copies_sql() -> str:
    """A SELECT of ``(pack_id, copies, holder)``, one row for each pack a
    disc in service holds: how many such discs, at any location, and one
    of the volumes (the only one, when ``copies`` is 1).  A disc belongs
    to a volume, so the discs are counted for each volume, not for each
    pack (#1225)."""
    discs, _params = _discs_sql(None)
    return f"""SELECT vp.pack_id AS pack_id, SUM(h.discs) AS copies,
                      MIN(h.volume_id) AS holder
               FROM ({discs}) h
               CROSS JOIN volume_packs vp ON vp.volume_id = h.volume_id
               GROUP BY vp.pack_id"""


def live_volume_ids(conn: sqlite3.Connection) -> set[int]:
    """The volumes that hold their packs on a disc in service, or are
    durable with no disc record at all."""
    discs, _params = _discs_sql(None)
    return {int(r[0]) for r in conn.execute(
        f"SELECT volume_id FROM ({discs})")}


@dataclass(frozen=True)
class SingleDiscPacks:
    """The packs (not pruned) that exactly one disc in service holds."""

    packs: int
    size_bytes: int
    #: Those of them of a retired repository.
    retired: int
    #: When the oldest of them was registered, as the catalog has it;
    #: None when no date of them can be read.
    oldest: str | None
    #: The volumes that hold them, by label.
    labels: frozenset[str]


def single_disc_packs(conn: sqlite3.Connection) -> SingleDiscPacks:
    """The packs on only one disc, added up in the catalog: ``status``
    needs no list of them, which on a one-copy archive is every pack
    (#1225)."""
    count = size = retired = 0
    oldest: tuple[float, str] | None = None
    labels: set[str] = set()
    for row in conn.execute(
        f"""SELECT v.label, COUNT(*) AS packs, SUM(p.size_bytes) AS bytes,
                   SUM(EXISTS (SELECT 1 FROM repositories r
                               WHERE r.repo_id = p.repo_id
                                 AND r.status = 'retired')) AS retired,
                   MIN(julianday(p.created_at)) AS day, p.created_at
            FROM ({copies_sql()}) c
            JOIN packs p ON p.pack_id = c.pack_id
            JOIN volumes v ON v.volume_id = c.holder
            WHERE c.copies = 1 AND p.is_pruned = 0
            GROUP BY c.holder"""
    ):
        # SQLite gives a bare column of the row that has the MIN.
        count += int(row["packs"])
        size += int(row["bytes"])
        retired += int(row["retired"])
        labels.add(str(row["label"]))
        if row["day"] is not None:
            first = (float(row["day"]), str(row["created_at"]))
            oldest = first if oldest is None else min(oldest, first)
    return SingleDiscPacks(count, size, retired,
                           None if oldest is None else oldest[1],
                           frozenset(labels))


@dataclass(frozen=True)
class PackCopies:
    """One pack in the mirror and its copies at one location."""

    pack: Pack
    #: Discs in service there that hold it.
    discs: int
    #: Those of them whose newest check failed.
    failed: int
    #: Never-burned volumes staged for there that hold it: a disc of
    #: each may still come.
    waiting: int
    #: When the best of those discs was last read back, or burned if it
    #: never was, as a Julian day; not a disc whose newest check failed.
    #: None: no such disc, or no readable date.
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

    failed = _failed_sql(conn)
    discs_sql, params = _discs_sql(
        location,
        f"SUM({failed}) AS failed",
        f"MAX(CASE WHEN NOT {failed} THEN julianday("
        f"COALESCE(vc.last_verified_at, vc.burn_date)) END) AS checked")
    discs: dict[int, tuple[int, int, float | None]] = {
        int(r[0]): (int(r[1]), int(r[2]),
                    None if r[3] is None else float(r[3]))
        for r in conn.execute(
            f"""SELECT vp.pack_id, SUM(h.discs),
                       COALESCE(SUM(h.failed), 0), MAX(h.checked)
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
                WHERE {holds_its_packs_sql(conn, "v")}{at}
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
            n, bad, checked = discs.get(pack.pack_id, (0, 0, None))
            found[pack.pack_id] = PackCopies(
                pack, n, bad, waiting.get(pack.pack_id, 0), checked,
                on_volumes)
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


def packs_only_on_failed(conn: sqlite3.Connection, location: str) -> int:
    """How many packs (not pruned) held at *location* are only on discs
    whose newest check failed."""
    discs_sql, params = _discs_sql(
        location, f"SUM({_failed_sql(conn)}) AS failed")
    return int(conn.execute(
        f"""SELECT COUNT(*) FROM (
                SELECT p.pack_id FROM ({discs_sql}) h
                JOIN volume_packs vp ON vp.volume_id = h.volume_id
                JOIN packs p ON p.pack_id = vp.pack_id
                WHERE p.is_pruned = 0
                GROUP BY p.pack_id HAVING SUM(h.discs) = SUM(h.failed))""",
        params).fetchone()[0])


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
    #: ``(label, discs of that volume there, those of them whose newest
    #: check failed)``, by label.
    volumes: tuple[tuple[str, int, int], ...]

    @property
    def only_on_failed(self) -> bool:
        """No disc there that holds it is good, as far as is known."""
        return all(n == bad for _label, n, bad in self.volumes)

    @property
    def labels_text(self) -> str:
        """"A, B (2 discs), C (last check failed)"."""
        def text(label: str, n: int, bad: int) -> str:
            notes = [f"{n} discs"] if n > 1 else []
            if bad:
                notes.append("last check failed" if bad == n
                             else f"last check of {bad} failed")
            return f"{label} ({', '.join(notes)})" if notes else label

        return ", ".join(text(*volume) for volume in self.volumes)


def pack_discs(
    conn: sqlite3.Connection, location: str,
    repo_ids: Collection[str] | None = None,
) -> list[PackDiscs]:
    """The packs (not pruned) held at *location*, each with the labels of
    the discs in service there that hold it: fewest copies first, then by
    pack ID."""
    discs_sql, params = _discs_sql(
        location, f"SUM({_failed_sql(conn)}) AS failed")
    repos, repo_params = _repo_filter(repo_ids)
    packs: dict[int, Pack] = {}
    volumes: dict[int, list[tuple[str, int, int]]] = {}
    for row in conn.execute(
            f"""SELECT p.*, v.label AS on_label, h.discs AS on_discs,
                       h.failed AS on_failed
                FROM ({discs_sql}) h
                JOIN volumes v ON v.volume_id = h.volume_id
                JOIN volume_packs vp ON vp.volume_id = h.volume_id
                JOIN packs p ON p.pack_id = vp.pack_id
                WHERE p.is_pruned = 0{repos}
                ORDER BY v.label""", [*params, *repo_params]):
        pack = _row_to_pack(row)
        packs.setdefault(pack.pack_id, pack)
        volumes.setdefault(pack.pack_id, []).append(
            (str(row["on_label"]), int(row["on_discs"]),
             int(row["on_failed"])))
    found = [
        PackDiscs(pack, sum(n for _l, n, _bad in volumes[pid]),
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
                      AND (EXISTS (
                                SELECT 1 {DISCS_IN_SERVICE}
                                  AND vc.volume_id = w.volume_id
                                  AND vc.location = v.location)
                           OR (w.location = v.location
                               AND {holds_its_packs_sql(conn, "w")}))))""",
        [*volume_ids, *volume_ids],
    ).fetchone()
    return int(row[0]), int(row[1])
