"""#1334 (a), #1225: the set-based copy queries answer as the old ones did.

"Which discs at a location hold this pack" was asked of every pack in
turn, which cost packs times discs.  ``lcsas.db.pack_copies`` now works
it out once, as a set.  The old SQL is kept here as the oracle: on random
small catalogs both must give the same packs.
"""

from __future__ import annotations

import random
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

import lcsas
from lcsas.db.connection import get_memory_connection
from lcsas.db.pack_copies import single_disc_packs
from lcsas.db.queries import (
    archived_pack_labels,
    get_archive_status_summary,
    get_archived_pack_ids,
    get_live_volumes_for_packs,
    get_location_summary,
    get_packs_at_location,
    get_packs_missing_at_location,
    get_redundancy_report,
    get_unarchived_or_missing_at_location,
    get_unarchived_packs,
    retired_packs_missing,
    volume_packs_missing_at,
    waiting_volumes_for_location,
)
from lcsas.db.schema import create_all

from .hypothesis_profile import examples

PLACES = ("Attic", "Bank", "Cellar", "Desk")
STATUSES = ("STAGING", "BURNING", "BURNED", "VERIFIED", "CONSOLIDATING",
            "DEPRECATED", "DESTROYED")

# The rules as db/queries.py had them before #1334.
_DURABLE = "('BURNED', 'VERIFIED', 'CONSOLIDATING')"
_OLD_ARCHIVED = f"""EXISTS (
    SELECT 1 FROM volume_packs vp
    JOIN volumes v ON v.volume_id = vp.volume_id
    WHERE vp.pack_id = p.pack_id AND v.status IN {_DURABLE})"""
_OLD_DISC_AT = f"""(hv.status IN {_DURABLE} AND EXISTS (
    SELECT 1 FROM volume_copies hvc
    WHERE hvc.volume_id = hv.volume_id AND hvc.location = ?
      AND hvc.status = 'ACTIVE'))"""
_OLD_ON_DISC_AT = f"""EXISTS (
    SELECT 1 FROM volume_packs hvp
    JOIN volumes hv ON hv.volume_id = hvp.volume_id
    WHERE hvp.pack_id = p.pack_id AND {_OLD_DISC_AT})"""
_OLD_HELD = f"(p.is_pruned = 0 AND {_OLD_ON_DISC_AT})"


def _catalog(rnd: random.Random) -> sqlite3.Connection:
    """A small catalog with every volume and disc status, volumes with no
    disc record, pruned packs and retired repositories."""
    conn = get_memory_connection()
    create_all(conn)
    conn.executemany("INSERT INTO locations (name) VALUES (?)",
                     [(place,) for place in PLACES])
    conn.executemany(
        "INSERT INTO repositories (repo_id, name, mirror_path, status) "
        "VALUES (?, ?, '/m', ?)",
        [(f"r{i}", f"set{i}", rnd.choice(("active", "retired")))
         for i in range(3)])
    packs = rnd.randint(1, 10)
    conn.executemany(
        "INSERT INTO packs (sha256, size_bytes, repo_id, is_pruned, "
        "created_at) VALUES (?, ?, ?, ?, ?)",
        [(f"{rnd.randrange(16**6):06x}{i:02d}", rnd.randint(1, 99),
          f"r{rnd.randrange(3)}", int(rnd.random() < 0.2),
          f"2026-01-{rnd.randint(1, 28):02d}T00:00:00.000+00:00")
         for i in range(packs)])
    for vid in range(1, rnd.randint(1, 7) + 1):
        conn.execute(
            "INSERT INTO volumes (volume_id, label, uuid, media_type, "
            "capacity_bytes, location, status, created_at) VALUES "
            "(?, ?, ?, 'BD25', 1, ?, ?, '2026-02-01T00:00:00.000+00:00')",
            (vid, f"V{rnd.randrange(100):02d}_{vid}", f"u{vid}",
             rnd.choice(PLACES), rnd.choice(STATUSES)))
        conn.executemany(
            "INSERT INTO volume_packs (volume_id, pack_id) VALUES (?, ?)",
            [(vid, p) for p in range(1, packs + 1) if rnd.random() < 0.4])
        # Desk never gets a disc.
        conn.executemany(
            "INSERT INTO volume_copies (volume_id, location, status, "
            "burn_date) VALUES (?, ?, ?, '2026-02-02T00:00:00.000+00:00')",
            [(vid, rnd.choice(PLACES[:3]),
              rnd.choice(("ACTIVE", "ACTIVE", "DEPRECATED", "DESTROYED")))
             for _ in range(rnd.choice((0, 1, 1, 2, 3)))])
        if rnd.random() < 0.3:
            conn.execute(
                "INSERT INTO volume_events (volume_id, event_type, location, "
                "detail) VALUES (?, 'VERIFY_FAIL', ?, ?)",
                (vid, *rnd.choice(((PLACES[0], ""), (None, ""),
                                   (None, "ISO verify: /x.iso")))))
    return conn


def _ids(conn: sqlite3.Connection, where: str, *args: object) -> list[int]:
    return [int(r[0]) for r in conn.execute(
        f"SELECT p.pack_id FROM packs p WHERE {where} "
        f"ORDER BY julianday(p.created_at), p.pack_id", args)]


@examples(100)
@given(st.randoms(use_true_random=False))
def test_held_at_a_location_as_before(rnd: random.Random) -> None:
    conn = _catalog(rnd)
    try:
        archived = _ids(conn, f"p.is_pruned = 0 AND {_OLD_ARCHIVED}")
        assert [p.pack_id for p in get_unarchived_packs(conn)] == _ids(
            conn, f"p.is_pruned = 0 AND NOT {_OLD_ARCHIVED}")
        summary = {s["location"]: s for s in get_location_summary(conn)}
        assert set(summary) == set(PLACES)
        gaps = {(g.location, g.repo_id): (g.missing, g.held)
                for g in retired_packs_missing(conn)}
        retired = [r[0] for r in conn.execute(
            "SELECT repo_id FROM repositories WHERE status = 'retired'")]
        for place in PLACES:
            held = _ids(conn, _OLD_HELD, place)
            assert get_packs_at_location(conn, place) == set(held)
            missing = [p for p in archived if p not in held]
            assert [p.pack_id for p in
                    get_packs_missing_at_location(conn, place)] == missing
            assert (summary[place]["packs"], summary[place]["missing"]) == (
                len(held), len(missing))
            assert summary[place]["volumes"] == conn.execute(
                f"SELECT COUNT(*) FROM volumes hv WHERE {_OLD_DISC_AT}",
                (place,)).fetchone()[0]
            on_volumes = _ids(
                conn, f"p.is_pruned = 0 AND NOT {_OLD_HELD} AND p.pack_id IN "
                "(SELECT pack_id FROM volume_packs WHERE volume_id <= 2)",
                place)
            assert volume_packs_missing_at(
                conn, [1, 2], place) == len(on_volumes)
            for repo in ("r0", "r1", "r2"):
                here = {r[0]: (int(r[1]), []) for r in conn.execute(
                    f"SELECT p.sha256, p.size_bytes FROM packs p "
                    f"WHERE p.repo_id = ? AND {_OLD_ON_DISC_AT}",
                    (repo, place))}
                for sha, label in conn.execute(
                        f"SELECT p.sha256, hv.label FROM packs p "
                        f"JOIN volume_packs vp USING (pack_id) "
                        f"JOIN volumes hv USING (volume_id) "
                        f"WHERE p.repo_id = ? AND {_OLD_DISC_AT} "
                        f"ORDER BY hv.label", (repo, place)):
                    here[sha][1].append(label)
                assert get_archived_pack_ids(conn, repo, place) == set(here)
                assert archived_pack_labels(conn, repo, place) == here
                if repo in retired:
                    mine = [_ids(conn, f"p.repo_id = '{repo}' AND "
                                 f"p.is_pruned = 0 AND {rule}", *args)
                            for rule, args in ((_OLD_ARCHIVED, ()),
                                               (_OLD_HELD, (place,)))]
                    lacks = len(mine[0]) - len(mine[1])
                    assert gaps.get((place, repo)) == (
                        (lacks, len(mine[1])) if lacks else None)
    finally:
        conn.close()


# No burn session here, so no ISO is kept: a volume whose disc failed its
# check holds nothing back, as before.
_OLD_WAITS = """v.status IN ('STAGING', 'BURNING') AND NOT EXISTS (
    SELECT 1 FROM volume_events e
    WHERE e.volume_id = v.volume_id AND e.event_type = 'VERIFY_FAIL'
      AND NOT (e.location IS NULL AND e.detail LIKE 'ISO verify:%'))"""


@examples(100)
@given(st.randoms(use_true_random=False))
def test_a_location_stage_takes_what_it_took(rnd: random.Random) -> None:
    conn = _catalog(rnd)
    try:
        for place in PLACES:
            assert [p.pack_id for p in get_unarchived_or_missing_at_location(
                conn, place)] == _ids(
                conn, f"p.is_pruned = 0 AND NOT {_OLD_HELD} AND p.pack_id "
                f"NOT IN (SELECT vp.pack_id FROM volume_packs vp "
                f"JOIN volumes v ON v.volume_id = vp.volume_id "
                f"WHERE v.location = ? AND {_OLD_WAITS})", place, place)
            assert waiting_volumes_for_location(conn, place) == [
                (r[0], "", r[1]) for r in conn.execute(
                    f"SELECT v.label, COUNT(*) FROM volumes v "
                    f"JOIN volume_packs vp ON vp.volume_id = v.volume_id "
                    f"JOIN packs p ON p.pack_id = vp.pack_id "
                    f"WHERE v.location = ? AND {_OLD_WAITS} "
                    f"AND p.is_pruned = 0 AND NOT {_OLD_HELD} "
                    f"GROUP BY v.volume_id ORDER BY v.label",
                    (place, place))]
    finally:
        conn.close()


_OLD_COPIES = f"""SELECT p.pack_id, p.sha256, COALESCE(SUM(
        CASE WHEN v.volume_id IS NULL THEN 0
             WHEN NOT EXISTS (SELECT 1 FROM volume_copies vc
                              WHERE vc.volume_id = v.volume_id) THEN 1
             ELSE (SELECT COUNT(*) FROM volume_copies vc
                   WHERE vc.volume_id = v.volume_id
                     AND vc.status = 'ACTIVE') END), 0) AS copies
    FROM packs p
    LEFT JOIN volume_packs vp ON p.pack_id = vp.pack_id
    LEFT JOIN volumes v ON vp.volume_id = v.volume_id
        AND v.status IN {_DURABLE}
    WHERE p.is_pruned = 0
    GROUP BY p.pack_id"""


def _old_summary(conn: sqlite3.Connection) -> dict[str, int]:
    def on(statuses: str) -> str:
        return ("EXISTS (SELECT 1 FROM volume_packs vp JOIN volumes v "
                "USING (volume_id) WHERE vp.pack_id = p.pack_id "
                f"AND v.status {statuses})")

    never = "IN ('STAGING', 'BURNING')"
    gone = "NOT IN ('DEPRECATED', 'DESTROYED')"
    return {
        "total": len(_ids(conn, "1")),
        "pruned": len(_ids(conn, "p.is_pruned = 1")),
        "archived": len(_ids(
            conn, f"p.is_pruned = 0 AND {on('IN ' + _DURABLE)}")),
        "staged": len(_ids(
            conn, f"p.is_pruned = 0 AND {on(never)} "
            f"AND NOT {on('IN ' + _DURABLE)}")),
        "unarchived": len(_ids(conn, f"p.is_pruned = 0 AND NOT {on(gone)}")),
    }


@examples(100)
@given(st.randoms(use_true_random=False))
def test_the_figures_of_status_as_before(rnd: random.Random) -> None:
    conn = _catalog(rnd)
    try:
        assert get_archive_status_summary(conn) == _old_summary(conn)
        copies = {int(r[0]): (int(r[2]), str(r[1]))
                  for r in conn.execute(_OLD_COPIES)}
        for at_least in (0, 1, 2, 3):
            assert [p.pack_id for p in
                    get_redundancy_report(conn, at_least)] == sorted(
                (p for p, (n, _sha) in copies.items() if n < at_least),
                key=copies.__getitem__)
        every = _ids(conn, "1")
        holders: dict[int, list[str]] = {}
        for pack_id, label in conn.execute(
            f"""SELECT vp.pack_id, v.label FROM volume_packs vp
                JOIN volumes v ON v.volume_id = vp.volume_id
                WHERE v.status IN {_DURABLE} AND (
                    EXISTS (SELECT 1 FROM volume_copies vc
                            WHERE vc.volume_id = v.volume_id
                              AND vc.status = 'ACTIVE')
                    OR NOT EXISTS (SELECT 1 FROM volume_copies vc
                                   WHERE vc.volume_id = v.volume_id))
                ORDER BY v.label"""):
            holders.setdefault(int(pack_id), []).append(str(label))
        assert {p: [v.label for v in found] for p, found in
                get_live_volumes_for_packs(conn, every).items()} == holders
        # What status adds up of the packs on one disc.
        one = [p for p in get_redundancy_report(conn, 2)
               if holders.get(p.pack_id)]
        retired = {r[0] for r in conn.execute(
            "SELECT repo_id FROM repositories WHERE status = 'retired'")}
        found = single_disc_packs(conn)
        assert (found.packs, found.size_bytes, found.retired) == (
            len(one), sum(p.size_bytes for p in one),
            sum(1 for p in one if p.repo_id in retired))
        assert found.oldest == min((p.created_at for p in one), default=None)
        assert found.labels == {
            label for p in one for label in holders[p.pack_id]}
    finally:
        conn.close()


# --- the cost --------------------------------------------------------------


def _large(volumes: int, packs_each: int = 40) -> sqlite3.Connection:
    """*volumes* volumes of *packs_each* packs, one disc of each, all at
    Attic: an archive before its second copies.  No planner statistics."""
    conn = get_memory_connection()
    create_all(conn)
    conn.executemany("INSERT INTO locations (name) VALUES (?)",
                     [(place,) for place in PLACES])
    conn.execute("INSERT INTO repositories (repo_id, name, mirror_path) "
                 "VALUES ('r', 'r', '/m')")
    conn.executemany(
        "INSERT INTO volumes (volume_id, label, uuid, media_type, "
        "capacity_bytes, status) VALUES (?, ?, ?, 'BD25', 1, 'VERIFIED')",
        [(v, f"V{v:04d}", f"u{v}") for v in range(1, volumes + 1)])
    conn.executemany(
        "INSERT INTO volume_copies (volume_id, location, burn_date) "
        "VALUES (?, 'Attic', '2026-01-01')",
        [(v,) for v in range(1, volumes + 1)])
    packs = range(1, volumes * packs_each + 1)
    conn.executemany(
        "INSERT INTO packs (pack_id, sha256, size_bytes, repo_id) "
        "VALUES (?, ?, 1, 'r')", [(p, f"{p:064x}") for p in packs])
    conn.executemany(
        "INSERT INTO volume_packs (volume_id, pack_id) VALUES (?, ?)",
        [((p - 1) // packs_each + 1, p) for p in packs])
    conn.commit()
    return conn


def _steps(conn: sqlite3.Connection, ask: Callable[[], object]) -> int:
    """How many hundreds of SQLite steps *ask* takes: no clock, so the
    same on a busy machine."""
    ticks = 0

    def tick() -> int:
        nonlocal ticks
        ticks += 1
        return 0

    conn.set_progress_handler(tick, 100)
    try:
        ask()
    finally:
        conn.set_progress_handler(None, 0)
    return ticks


_ASKED: dict[str, Callable[[sqlite3.Connection], object]] = {
    "location list": get_location_summary,
    "held": lambda c: get_packs_at_location(c, "Attic"),
    "missing": lambda c: get_packs_missing_at_location(c, "Attic"),
    "stage --for-location":
        lambda c: get_unarchived_or_missing_at_location(c, "Attic"),
    "status: on one disc": single_disc_packs,
    "holders": lambda c: get_live_volumes_for_packs(
        c, [int(r[0]) for r in c.execute("SELECT pack_id FROM packs")]),
}


@pytest.mark.parametrize("name", _ASKED)
def test_the_cost_grows_with_the_packs(name: str) -> None:
    """Four times the archive (packs and discs) takes about four times
    the steps: it was up to ten (#1225)."""
    small, large = _large(15), _large(60)
    try:
        few = _steps(small, lambda: _ASKED[name](small))
        many = _steps(large, lambda: _ASKED[name](large))
    finally:
        small.close()
        large.close()
    assert few > 5, "too few steps to compare"
    assert many < 5.5 * few, (few, many)


# --- one owner -------------------------------------------------------------


def test_only_pack_copies_lists_the_burned_statuses() -> None:
    """A module that spells the list by hand drifts from the rule.  The
    CHECK in schema.py names every status, so it is left out."""
    src = Path(lcsas.__file__).parent
    listed = re.compile(r"""(['"])BURNED\1\s*,\s*(['"])VERIFIED\2""")
    found = {str(path.relative_to(src)) for path in src.rglob("*.py")
             if listed.search(path.read_text(encoding="utf-8"))}
    assert found == {"db/pack_copies.py", "db/schema.py"}
