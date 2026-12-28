"""#1292: a stage for one location makes discs that location restores alone.

Two collections hold every backup set, one per location: each is a full
copy on its own.  The #657 snapshot filter counted a pack as on discs
when a durable volume held it at ANY location, so a stage for the second
location put on its discs snapshots that need packs only the first
location's discs hold: a ``--min-fill`` tail or a ``--max-volumes`` trim
kept those packs off the new discs, and an heir with only the second
location's discs restored "latest" and was asked for discs kept
elsewhere.

With a location (``stage --collection`` or ``--for-location``) a pack now
counts only when a disc in service at that location holds it (or the
session does); the discs' pack lists name only that location's discs;
and a volume waiting to be burned for another location no longer
refuses the stage (#946), since its packs are in this location's pool
and the next stage for it takes them.  A stage with no location is
unchanged.
"""

from __future__ import annotations

import logging
import re
from collections import namedtuple
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, WaitingSessionGapError
from lcsas.config.media import MediaType
from lcsas.db.connection import get_memory_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.queries import (
    archived_pack_labels,
    get_archived_pack_ids,
    get_unarchived_or_missing_at_location,
    get_unarchived_packs,
)
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.packs.snapshot_coverage import SnapshotCoverage
from lcsas.staging.data_disc_contents import PACK_LIST
from lcsas.staging.metadata import read_pack_list
from lcsas.utils.labels import generate_volume_label
from tests.unit.test_session_pipeline import _make_config, _seed_packs

_Usage = namedtuple("_Usage", "total used free")

HOME, BANK = "Home_Shelf", "Bank_Box"
#: Of each backup set: OLD needs no pack; FIRST the set's pack on the
#: first planned volume that has one; LAST its pack on the last; ALL
#: every pack of the set.
OLD, FIRST, LAST, ALL = "a" * 64, "b" * 64, "c" * 64, "d" * 64


def _env(tmp_path, monkeypatch, *, home_burned: int = 0, sets: int = 1):
    """Three packs, one per TEST_TINY volume, of one set ("family"), or
    of two (*sets* 2: "family" has the first and third, "personal" the
    second), and the four snapshots above in each set.  The first
    *home_burned* packs of the plan are on a VERIFIED volume with a disc
    in service at HOME only (the home collection, burned)."""
    monkeypatch.setattr(
        "lcsas.burn.orchestrator.shutil.disk_usage",
        lambda _p: _Usage(10**13, 0, 10**13),
    )
    config = _make_config(tmp_path, num_repos=sets)
    pw = tmp_path / "set.pw"
    pw.write_text("synthetic\n")
    config = replace(config, repositories={
        name: replace(repo, password_file=pw)
        for name, repo in config.repositories.items()})
    conn = get_memory_connection()
    create_all(conn)
    for name, repo in config.repositories.items():
        for sid in (OLD, FIRST, LAST, ALL):
            (repo.mirror_path / "snapshots" / sid).write_text("{}")
        register_repo(conn, name, name.title(), str(repo.mirror_path))
    create_location(conn, HOME)
    create_location(conn, BANK)
    owner = {p.sha256: p.repo_id for p in _seed_packs(
        conn, config, num_packs=3, pack_size=600_000)}

    xorriso = MagicMock()

    def _create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 2048)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _create_iso
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            prompt=NullOperatorPrompt())

    plans = orch.plan_volumes(get_unarchived_packs(conn),
                              MediaType.TEST_TINY)
    assert [len(p) for p, _b in plans] == [1, 1, 1]
    order = [p[0].sha256 for p, _b in plans]

    home_label = ""
    if home_burned:
        home_label = generate_volume_label(
            "TEST", MediaType.TEST_TINY.label_name, 1)
        vol = create_volume(
            conn, label=home_label, uuid="uuid-home",
            media_type=MediaType.TEST_TINY.name,
            capacity_bytes=MediaType.TEST_TINY.capacity_bytes,
            status="VERIFIED")
        bulk_link_packs(conn, vol.volume_id, [
            p.pack_id for packs, _b in plans[:home_burned] for p in packs])
        add_volume_copy(conn, vol.volume_id, HOME)

    def _coverage(mirror, password_file, held):
        mine = [sha for sha in order if owner[sha] == mirror.name]
        need = {OLD: frozenset(), FIRST: frozenset(mine[:1]),
                LAST: frozenset(mine[-1:]), ALL: frozenset(mine)}
        cov = SnapshotCoverage()
        for sid, packs in need.items():
            cov.missing[sid] = frozenset(packs - held)
            cov.times[sid] = "2026-12-21T00:00:00Z"
        return cov

    monkeypatch.setattr("lcsas.burn.orchestrator.snapshot_coverage",
                        _coverage)
    monkeypatch.setattr(
        "lcsas.burn.format_preflight.check_repo_recoverable",
        lambda *a, **k: None,
    )
    return orch, conn, order, home_label


def _disc_snapshots(staging_root: Path, repo_id: str = "family") -> set[str]:
    snaps = staging_root / "metadata" / repo_id / "snapshots"
    return {p.name for p in snaps.iterdir()}


def _pack_list_labels(
    staging_root: Path, repo_id: str = "family",
) -> dict[str, list[str]]:
    path = staging_root / "metadata" / repo_id / PACK_LIST
    return {sha: labels for sha, (_size, labels)
            in read_pack_list(path).packs.items()}


def _left_out(result) -> set[str]:
    return {s.snapshot_id for snaps in result.snapshots_left_out.values()
            for s in snaps}


# ── The issue's scenarios ────────────────────────────────────────────


def test_min_fill_tail_held_back_at_the_second_location(
    tmp_path, monkeypatch,
):
    """Every pack is on the home discs.  The bank stage holds back its
    last volume (min fill): the bank discs must not name the snapshots
    that need its pack, though the home discs hold it."""
    orch, _conn, order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=3)
    result = orch.stage(for_location=BANK, min_fill_pct=99.0)
    trees = [m.staging_path for m in result.manifests]
    assert len(trees) == 2
    for tree in trees:
        assert _disc_snapshots(tree) == {OLD, FIRST}
    assert _left_out(result) == {LAST, ALL}
    # The pack lists name only bank discs: no home label, and not the
    # held-back pack, which only the home discs hold.
    for tree in trees:
        labels = _pack_list_labels(tree)
        assert set(labels) == set(order[:2])
        assert not any(home_label in on for on in labels.values())


def test_max_volumes_trim_at_the_second_location(tmp_path, monkeypatch):
    orch, _conn, order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=3)
    result = orch.stage(for_location=BANK, max_volumes=1)
    [manifest] = result.manifests
    assert _disc_snapshots(manifest.staging_path) == {OLD, FIRST}
    assert _left_out(result) == {LAST, ALL}
    labels = _pack_list_labels(manifest.staging_path)
    assert set(labels) == set(order[:1])
    assert not any(home_label in on for on in labels.values())


def test_the_locations_own_discs_still_count(tmp_path, monkeypatch):
    """A pack on a disc at the stage's own location counts as on discs:
    the home stage carries ALL, whose first pack only the home disc
    holds, and its pack list names that disc."""
    orch, _conn, order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=1)
    result = orch.stage(for_location=HOME)
    trees = [m.staging_path for m in result.manifests]
    assert len(trees) == 2
    for tree in trees:
        assert _disc_snapshots(tree) == {OLD, FIRST, LAST, ALL}
        assert _pack_list_labels(tree)[order[0]] == [home_label]
    assert _left_out(result) == set()


def test_a_stage_with_no_location_is_unchanged(tmp_path, monkeypatch):
    """No location: a pack on a durable volume anywhere counts, and the
    pack list names that volume, as before #1292."""
    orch, _conn, order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=1)
    result = orch.stage(max_volumes=1)
    [manifest] = result.manifests
    # FIRST's pack is only on the home disc, and counts; ALL needs the
    # pack --max-volumes kept off.
    on_disc = _disc_snapshots(manifest.staging_path)
    assert {OLD, FIRST} <= on_disc
    assert ALL not in on_disc
    labels = _pack_list_labels(manifest.staging_path)
    assert labels[order[0]] == [home_label]


def test_a_whole_bank_stage_carries_every_snapshot(tmp_path, monkeypatch):
    """Every pack on the home discs only: the bank stage takes them all
    (its pool), so its discs carry every snapshot and list only bank
    discs."""
    orch, conn, order, _home = _env(tmp_path, monkeypatch, home_burned=3)
    assert get_unarchived_packs(conn) == []
    result = orch.stage(for_location=BANK)
    trees = [m.staging_path for m in result.manifests]
    assert len(trees) == 3
    for tree in trees:
        assert _disc_snapshots(tree) == {OLD, FIRST, LAST, ALL}
        assert set(_pack_list_labels(tree)) == set(order)


def test_a_set_the_stage_does_not_stage_keeps_discs_anywhere(
    tmp_path, monkeypatch,
):
    """A collection that holds "family" only: its discs carry the
    metadata of "personal" too, but cannot restore it alone whatever
    they carry.  For that set a disc anywhere still counts, as before,
    so the newest disc keeps carrying its newest snapshot on discs."""
    orch, conn, _order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=3, sets=2)
    result = orch.stage(for_location=BANK, repo_ids=["family"],
                        max_volumes=1)
    [manifest] = result.manifests
    tree = manifest.staging_path
    # family: one of its two packs was trimmed, and the home disc does
    # not count for it at the bank.
    family = _disc_snapshots(tree, "family")
    assert OLD in family and ALL not in family
    assert home_label not in {
        lab for on in _pack_list_labels(tree, "family").values()
        for lab in on}
    # personal: its pack is only on the home disc, which counts.
    [personal_pack] = [str(r[0]) for r in conn.execute(
        "SELECT sha256 FROM packs WHERE repo_id = 'personal'")]
    assert _disc_snapshots(tree, "personal") == {OLD, FIRST, LAST, ALL}
    assert _pack_list_labels(tree, "personal") == {
        personal_pack: [home_label]}
    assert result.snapshots_left_out_at == {"Family": BANK}


def test_a_stage_names_the_left_out_sets_that_are_retired(
    tmp_path, monkeypatch,
):
    """#1217: a backup went into a retired set.  The stage of the other
    set walks its mirror too, and leaves its new snapshots out."""
    from lcsas.db.repos import set_repo_status

    orch, conn, _order, _home = _env(tmp_path, monkeypatch, sets=2)
    set_repo_status(conn, "personal", "retired")
    result = orch.stage(for_location=BANK, repo_ids=["family"],
                        max_volumes=1)
    assert set(result.snapshots_left_out) == {"Family", "Personal"}
    assert result.snapshots_left_out_retired == {"Personal"}


def test_the_left_out_warning_promises_nothing_for_a_retired_set(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#1217: "a later 'lcsas stage' stages them" was said of a retired
    repository too, and no stage ever takes its packs."""
    from lcsas.cli.commands.stage import _report_snapshot_coverage
    from lcsas.packs.snapshot_coverage import LeftOutSnapshot

    class _Result:
        snapshots_left_out = {
            "Old": [LeftOutSnapshot(LAST, "2026-12-20T00:00:00Z", 2)]}
        snapshots_left_out_retired = frozenset({"Old"})
        snapshots_unchecked: dict[str, str] = {}
        snapshot_source_gaps: dict[str, object] = {}

    with caplog.at_level(logging.WARNING, logger="lcsas"):
        _report_snapshot_coverage(_Result())
    assert [r.getMessage() for r in caplog.records][-1] == (
        "  'Old' is retired: no stage takes its packs, so no later disc "
        "carries these snapshots either. To burn them, run 'lcsas repo "
        "activate Old', stage and burn, then run 'lcsas repo retire Old' "
        "again.")
    assert "a later 'lcsas stage'" not in caplog.text


def test_the_left_out_warning_names_the_location(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from lcsas.cli.commands.stage import _report_snapshot_coverage
    from lcsas.packs.snapshot_coverage import LeftOutSnapshot

    class _Result:
        snapshots_left_out = {
            "Family": [LeftOutSnapshot(ALL, "2026-12-21T00:00:00Z", 1)],
            "Personal": [LeftOutSnapshot(LAST, "2026-12-20T00:00:00Z", 2)],
        }
        snapshots_left_out_at = {"Family": BANK}
        snapshots_unchecked: dict[str, str] = {}
        snapshot_source_gaps: dict[str, object] = {}

    with caplog.at_level(logging.WARNING, logger="lcsas"):
        _report_snapshot_coverage(_Result())
    assert [r.getMessage() for r in caplog.records] == [
        "Repository 'Family': 1 snapshot(s) are NOT on these discs, "
        "because some of their packs are not on any disc at Bank_Box yet:",
        f"  {ALL[:8]}  2026-12-21T00:00:00Z  (1 pack(s) not on a disc at "
        "Bank_Box)",
        "  Their packs are not staged for Bank_Box yet (held back by "
        "--min-fill or --max-volumes); a later stage for Bank_Box stages "
        "them, and its discs carry these snapshots. Discs kept at another "
        "location do not count: the discs at Bank_Box restore every "
        "snapshot they carry without them.",
        # A set judged by discs anywhere: as before #1292.
        "Repository 'Personal': 1 snapshot(s) are NOT on these discs, "
        "because some of their packs are not on any disc yet:",
        f"  {LAST[:8]}  2026-12-20T00:00:00Z  (2 pack(s) not on a disc)",
        "  Their packs are not staged yet (held back by --min-fill or "
        "--max-volumes, or not selected by --repo); a later 'lcsas "
        "stage' stages them, and its discs carry these snapshots.",
    ]


# ── #946 with a location ─────────────────────────────────────────────


def test_a_volume_waiting_for_another_location_does_not_refuse(
    tmp_path, monkeypatch,
):
    """The home stage waits to be burned.  The bank stage takes every
    pack (#642 holds back only the bank's own waiting packs) and
    --max-volumes trims the last: LAST needs only that pack, which waits
    only for HOME.  Not a gap for good: the next bank stage takes it.
    Before #1292 this was refused."""
    orch, _conn, order, _home = _env(tmp_path, monkeypatch)
    home = orch.stage(for_location=HOME)
    assert len(home.manifests) == 3
    result = orch.stage(for_location=BANK, max_volumes=2)
    assert len(result.manifests) == 2
    for m in result.manifests:
        assert _disc_snapshots(m.staging_path) == {OLD, FIRST}
    assert _left_out(result) == {LAST, ALL}


def test_a_volume_waiting_for_the_same_location_still_refuses(
    tmp_path, monkeypatch,
):
    """#946 as before at one location: the first home stage (two
    volumes) waits; the second takes only the third pack, so ALL would
    be left off the home discs for good."""
    orch, conn, _order, _home = _env(tmp_path, monkeypatch)
    first = orch.stage(for_location=HOME, max_volumes=2)
    with pytest.raises(WaitingSessionGapError,
                       match=re.escape(f"Session {first.session_id}")):
        orch.stage(for_location=HOME)
    assert conn.execute(
        "SELECT COUNT(*) FROM burn_sessions").fetchone()[0] == 1


# ── The catalog queries ──────────────────────────────────────────────


def test_held_at_a_location_is_what_its_pool_leaves_out() -> None:
    """With a location, a pack counts when a durable volume with a disc
    in service there links it, pruned or not, and the labels are only
    those volumes'.  The packs it counts are exactly those
    ``--for-location`` does not stage (pruned aside: the pool never
    takes a pruned pack)."""
    a, b, c, d = "1" * 64, "2" * 64, "3" * 64, "4" * 64
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "family", "Family", "/m/family")
    create_location(conn, HOME)
    create_location(conn, BANK)
    pa, pb, pc, pd = (register_pack(conn, sha, n, "family")
                      for n, sha in enumerate((a, b, c, d), 1))

    def volume(label, status, packs, at):
        vol = create_volume(conn, label=label, uuid=f"uuid-{label}",
                            media_type="BD25", capacity_bytes=25 * 10**9,
                            status=status)
        bulk_link_packs(conn, vol.volume_id, [p.pack_id for p in packs])
        for location in at:
            add_volume_copy(conn, vol.volume_id, location)

    volume("L_0001", "VERIFIED", [pa, pb], [HOME, BANK])
    volume("L_0002", "BURNED", [pb, pc], [HOME])
    volume("L_0003", "STAGING", [pd], [])
    conn.execute("UPDATE packs SET is_pruned = 1 WHERE sha256 = ?", (a,))

    assert get_archived_pack_ids(conn, "family") == {a, b, c}
    assert get_archived_pack_ids(conn, "family", HOME) == {a, b, c}
    assert get_archived_pack_ids(conn, "family", BANK) == {a, b}
    assert archived_pack_labels(conn, "family", BANK) == {
        a: (1, ["L_0001"]), b: (2, ["L_0001"])}
    assert archived_pack_labels(conn, None, HOME) == {
        a: (1, ["L_0001"]), b: (2, ["L_0001", "L_0002"]),
        c: (3, ["L_0002"])}
    # No location: as before #1292.
    assert archived_pack_labels(conn, "family") == archived_pack_labels(
        conn, None, HOME)
    pool = {p.sha256 for p in get_unarchived_or_missing_at_location(
        conn, BANK)}
    assert pool == {c, d}
    assert pool.isdisjoint(get_archived_pack_ids(conn, "family", BANK))
