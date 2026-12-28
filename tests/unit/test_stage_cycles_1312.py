"""#1312: three backup cycles of two collections, one with ``media_types``.

Two collections hold the same two backup sets, one per location, as in
the two-media routine.  ``home`` stages everything on one media type.
``offsite`` lists two (``media_types``) and has a minimum fill: its
volumes are planned on the larger, its last volume goes on the smaller
when it fits there, and a last volume below the minimum (measured on
that smaller type) is left out and waits.

The real stage code runs, with the ISO tools and the #657 snapshot walk
stubbed as in ``test_stage_full_copy_1292.py``.  After every stage:

* that left nothing out (no minimum-fill skip, no ``max_volumes``
  trim): the highest-numbered volume of that location lists the newest
  snapshot of every set, and its pack lists name every pack of the set
  and only volumes of that location;
* that left packs out: the message says that the location's discs do
  not restore the newest backup, with the command to run, and the
  volumes list only the snapshots that location restores alone.
"""

from __future__ import annotations

import contextlib
import logging
from collections import namedtuple
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, StageResult
from lcsas.config.media import MediaType
from lcsas.config.restage import use_collections
from lcsas.config.settings import CollectionConfig, LCSASConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.label_mark import label_seq
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.sessions import get_session
from lcsas.db.volumes import list_volumes
from lcsas.packs.snapshot_coverage import SnapshotCoverage
from lcsas.staging.data_disc_contents import PACK_LIST
from lcsas.staging.metadata import read_pack_list
from tests.unit.test_session_pipeline import _make_config, _pack_content

_Usage = namedtuple("_Usage", "total used free")

TINY, SMALL = MediaType.TEST_TINY, MediaType.TEST_SMALL
HOME, OFFSITE = "home", "offsite"
SETS = ("family", "personal")
MIN_FILL = 50.0
#: More packs and volumes than the three cycles make, and room for what
#: the catalog and the mirrors gain meanwhile: the reserve measured with
#: them is an upper bound of every stage's.
_MOST_PACKS, _MOST_VOLUMES, _GROWTH = 16, 12, 48 * 1024


def _snap(cycle: int) -> str:
    """The snapshot of backup cycle *cycle*, in every set."""
    return str(cycle) * 64


@dataclass
class _Archive:
    orch: BurnOrchestrator
    conn: object
    config: LCSASConfig
    #: Bytes of packs a TEST_TINY and a TEST_SMALL volume hold at least.
    tiny: int
    small: int
    #: Per set, per backup cycle: the packs that cycle added.
    packs: dict[str, dict[int, list[str]]] = field(default_factory=dict)
    #: The staged tree of every volume, by label.
    trees: dict[str, Path] = field(default_factory=dict)
    _n: int = 0

    def backup(self, cycle: int, sizes: dict[str, list[int]]) -> None:
        """One backup run: new packs in each set's mirror and catalog,
        and one new snapshot in each set, which needs every pack of the
        set so far."""
        for name, pack_sizes in sizes.items():
            mirror = self.config.repositories[name].mirror_path
            for size in pack_sizes:
                self._n += 1
                sha, content = _pack_content(self._n, size)
                (mirror / "data" / sha).write_bytes(content)
                register_pack(self.conn, sha256=sha, size_bytes=size,
                              repo_id=name)
                self.packs.setdefault(name, {}).setdefault(
                    cycle, []).append(sha)
            (mirror / "snapshots" / _snap(cycle)).write_text("{}")

    def needs(self, name: str, cycle: int) -> frozenset[str]:
        """The packs the snapshot of *cycle* needs in set *name*."""
        return frozenset(sha for c, shas in self.packs[name].items()
                         if c <= cycle for sha in shas)

    def cycles(self, name: str) -> list[int]:
        return sorted(self.packs.get(name, {}))

    def stage(self, collection: str, **flags: object) -> StageResult:
        """``lcsas stage --collection`` as the command passes it on."""
        coll = self.config.collections[collection]
        kwargs: dict[str, object] = {
            "for_location": coll.location,
            "repo_ids": list(coll.repos),
            "min_fill_pct": coll.min_fill_pct,
            "max_volumes": coll.max_volumes,
        }
        if coll.media_types:
            kwargs["media_types"] = list(coll.media_types)
        else:
            kwargs["media_type"] = coll.media_type
        kwargs.update(flags)
        result = self.orch.stage(**kwargs)  # type: ignore[arg-type]
        for manifest in result.manifests:
            self.trees[manifest.volume_label] = manifest.staging_path
        return result

    def burn(self, result: StageResult, location: str) -> None:
        """The session's discs, burned and kept at *location*."""
        self.orch.burn_session(result.session_id, location=location,
                               skip_burn=True, interactive=False)

    def labels_at(self, location: str) -> list[str]:
        """The labels of the volumes staged for *location*, oldest first."""
        labels = [v.label for v in list_volumes(self.conn)
                  if v.location == location]
        return sorted(labels, key=lambda lab: label_seq(lab) or 0)


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Archive]:
    monkeypatch.setattr(
        "lcsas.burn.orchestrator.shutil.disk_usage",
        lambda _p: _Usage(10**13, 0, 10**13),
    )
    config = _make_config(tmp_path, num_repos=len(SETS), media=SMALL)
    pw = tmp_path / "set.pw"
    pw.write_text("synthetic\n")
    config = replace(
        config,
        repositories={name: replace(repo, password_file=pw)
                      for name, repo in config.repositories.items()},
        collections={
            "home": CollectionConfig(
                name="home", location=HOME, repos=SETS, media_type=SMALL),
            "offsite": CollectionConfig(
                name="offsite", location=OFFSITE, repos=SETS,
                media_types=(SMALL, TINY), min_fill_pct=MIN_FILL),
        },
    )
    # A real catalog file: its copy goes on every disc.
    from lcsas.db.connection import get_connection
    on_disk = get_connection(config.db_path)
    create_all(on_disk)
    on_disk.close()
    conn = get_memory_connection()
    create_all(conn)
    for name, repo in config.repositories.items():
        register_repo(conn, name, name.title(), str(repo.mirror_path))
    create_location(conn, HOME)
    create_location(conn, OFFSITE)

    xorriso = MagicMock()

    def _create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 2048)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _create_iso
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            prompt=NullOperatorPrompt())
    reserve = _GROWTH + max(
        orch._measure(media)(_MOST_PACKS, _MOST_VOLUMES).reserve
        for media in (TINY, SMALL))
    made = _Archive(orch, conn, config, tiny=TINY.usable_bytes - reserve,
                    small=SMALL.usable_bytes - reserve)

    def _coverage(mirror, password_file, held):
        """The #657 walk: each cycle's snapshot needs every pack of its
        set up to that cycle."""
        cov = SnapshotCoverage()
        for cycle in made.cycles(mirror.name):
            cov.missing[_snap(cycle)] = frozenset(
                made.needs(mirror.name, cycle) - held)
            cov.times[_snap(cycle)] = f"2026-12-{20 + cycle}T00:00:00Z"
        if made.cycles(mirror.name):
            cov.index_packs = made.needs(mirror.name,
                                         made.cycles(mirror.name)[-1])
        return cov

    monkeypatch.setattr("lcsas.burn.orchestrator.snapshot_coverage",
                        _coverage)
    monkeypatch.setattr(
        "lcsas.burn.format_preflight.check_repo_recoverable",
        lambda *a, **k: None,
    )
    use_collections(config)
    try:
        yield made
    finally:
        use_collections(None)
        conn.close()


@contextlib.contextmanager
def _said() -> Iterator[list[str]]:
    """Every line LCSAS logs meanwhile."""
    lines: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    logger = logging.getLogger("lcsas")
    handler, level = _Keep(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def _disc_snapshots(tree: Path, repo_id: str) -> set[str]:
    snaps = tree / "metadata" / repo_id / "snapshots"
    return {p.name for p in snaps.iterdir()} if snaps.is_dir() else set()


def _pack_list(tree: Path, repo_id: str) -> dict[str, list[str]]:
    path = tree / "metadata" / repo_id / PACK_LIST
    return {sha: labels for sha, (_size, labels)
            in read_pack_list(path).packs.items()}


def _check_whole(a: _Archive, location: str, cycle: int) -> None:
    """After a stage that left nothing out: the highest-numbered volume
    of *location* lists the newest snapshot of every set, and its pack
    lists name every pack of the set, on volumes of *location* only."""
    at_location = set(a.labels_at(location))
    newest = a.trees[a.labels_at(location)[-1]]
    for name in SETS:
        listed = _disc_snapshots(newest, name)
        assert _snap(cycle) in listed, (location, name, cycle, listed)
        packs = _pack_list(newest, name)
        assert set(packs) == a.needs(name, cycle), (location, name)
        for sha, labels in packs.items():
            assert labels, (location, name, sha)
            assert set(labels) <= at_location, (location, name, labels)


def _check_restores_alone(
    a: _Archive, location: str, result: StageResult, held: set[str],
) -> None:
    """After a stage that left packs out: each of its volumes lists
    only snapshots whose packs are all in *held* (the packs on the
    volumes of *location*), and its pack lists name only those volumes."""
    at_location = set(a.labels_at(location))
    for manifest in result.manifests:
        tree = manifest.staging_path
        for name in SETS:
            for cycle in a.cycles(name):
                if _snap(cycle) in _disc_snapshots(tree, name):
                    assert a.needs(name, cycle) <= held, (name, cycle)
            for labels in _pack_list(tree, name).values():
                assert set(labels) <= at_location


def _held_at(a: _Archive, location: str) -> set[str]:
    """The packs on the volumes staged for *location*."""
    return {str(r[0]) for r in a.conn.execute(  # type: ignore[attr-defined]
        "SELECT p.sha256 FROM packs p JOIN volume_packs vp USING (pack_id) "
        "JOIN volumes v USING (volume_id) WHERE v.location = ?", (location,))}


def _media(a: _Archive, result: StageResult) -> list[str]:
    """The catalog's media type of each volume of *result*, in order."""
    by_label = {v.label: v for v in list_volumes(a.conn)}
    return [by_label[m.volume_label].media_type for m in result.manifests]


def test_three_cycles_of_two_collections(archive: _Archive) -> None:
    a = archive
    # Two packs that fill a TEST_SMALL volume, and two small ones that
    # do not fit beside them.
    big = {"family": int(a.small * 0.62), "personal": int(a.small * 0.37)}

    # ── Cycle 1: the first backup ────────────────────────────────────
    # The last volume would hold 44% of a TEST_TINY volume's pack space.
    a.backup(1, {name: [big[name], int(a.tiny * 0.22)] for name in SETS})

    home = a.stage("home")
    a.burn(home, HOME)
    # No minimum: the part-full last volume is staged, on home's type.
    assert _media(a, home) == ["TEST_SMALL", "TEST_SMALL"]
    _check_whole(a, HOME, 1)

    with _said() as said:
        offsite = a.stage("offsite")
    a.burn(offsite, OFFSITE)
    text = "\n".join(said)
    # The full volume is staged; the last one is below the minimum on
    # the type it would go on, the smaller, and waits.
    assert _media(a, offsite) == ["TEST_SMALL"]
    assert offsite.underfilled is not None
    assert offsite.underfilled.media_name == "TEST_TINY"
    assert offsite.underfilled.pack_count == 2
    assert "Not staging the last volume: it would hold 2 pack(s)" in text
    assert "of a TEST_TINY volume's pack space" in text
    assert "below the minimum fill of 50%" in text
    assert ("Until it is staged and burned, the discs at offsite do not "
            "restore the newest backup.") in text
    assert ("Either wait for more data and run 'lcsas stage --collection "
            "offsite' again, or pass --partial to stage it now: lcsas "
            "stage --collection offsite --partial") in text
    # Every set has a pack on the volume left out: no backup at all.
    assert ("the discs at offsite hold no backup at all of backup sets "
            "'Family' and 'Personal'.") in text
    for manifest in offsite.manifests:
        for name in SETS:
            assert _disc_snapshots(manifest.staging_path, name) == set()
    _check_restores_alone(a, OFFSITE, offsite, _held_at(a, OFFSITE))

    # ── Cycle 2: a small backup ──────────────────────────────────────
    a.backup(2, {name: [int(a.tiny * 0.1)] for name in SETS})

    home = a.stage("home")
    a.burn(home, HOME)
    assert _media(a, home) == ["TEST_SMALL"]
    _check_whole(a, HOME, 2)

    with _said() as said:
        offsite = a.stage("offsite")
    a.burn(offsite, OFFSITE)
    # The packs that waited and the new ones: one volume, on the smaller
    # type, where it is above the minimum (on the larger it is not).
    assert _media(a, offsite) == ["TEST_TINY"]
    assert offsite.underfilled is None
    assert "TEST_TINY" in offsite.manifests[0].volume_label
    assert len(offsite.manifests[0].selected_packs) == 4
    assert not [line for line in said if "do not restore" in line
                or "no backup at all" in line]
    _check_whole(a, OFFSITE, 2)

    # ── Cycle 3: a large backup ──────────────────────────────────────
    a.backup(3, {name: [big[name], int(a.tiny * 0.32)] for name in SETS})

    # home in two rounds (max_volumes): the first leaves packs out.
    with _said() as said:
        first = a.stage("home", max_volumes=1)
    a.burn(first, HOME)
    text = "\n".join(said)
    assert _media(a, first) == ["TEST_SMALL"]
    assert "Staging 1 of the 2 planned volumes (--max-volumes 1)." in text
    assert ("Until every round is staged and burned, the discs at home do "
            "not restore the newest backup: burn these discs, then run "
            "'lcsas stage --collection home' again for the next ones."
            ) in text
    # Each set still has the backups of cycles 1 and 2 at home.  The
    # smaller set goes first (#1302), so it has its newest one too.
    assert "no backup at all" not in text
    for name, cycles in (("family", 2), ("personal", 3)):
        listed = _disc_snapshots(first.manifests[0].staging_path, name)
        assert listed == {_snap(n) for n in range(1, cycles + 1)}
    _check_restores_alone(a, HOME, first, _held_at(a, HOME))

    with _said() as said:
        rest = a.stage("home")
    a.burn(rest, HOME)
    assert _media(a, rest) == ["TEST_SMALL"]
    assert not [line for line in said if "do not restore" in line]
    _check_whole(a, HOME, 3)

    # offsite: a full volume, and a last one above the minimum on the
    # smaller type.
    with _said() as said:
        offsite = a.stage("offsite")
    a.burn(offsite, OFFSITE)
    assert _media(a, offsite) == ["TEST_SMALL", "TEST_TINY"]
    labels = [m.volume_label for m in offsite.manifests]
    assert "TEST_SMALL" in labels[0] and "TEST_TINY" in labels[1]
    assert offsite.underfilled is None
    assert offsite.media_type is SMALL
    assert get_session(a.conn, offsite.session_id).media_type == "TEST_SMALL"
    assert not [line for line in said if "do not restore" in line
                or "no backup at all" in line]
    _check_whole(a, OFFSITE, 3)

    # Every pack is on a volume of each location, and the label numbers
    # run across both.
    for name in SETS:
        assert a.needs(name, 3) <= _held_at(a, HOME)
        assert a.needs(name, 3) <= _held_at(a, OFFSITE)
    numbers = sorted(label_seq(v.label) for v in list_volumes(a.conn))
    assert numbers == list(range(1, len(numbers) + 1))


def test_partial_stages_the_tail_on_the_smaller_type(
    archive: _Archive,
) -> None:
    """``--partial`` stages the last volume whatever its fill: on the
    smallest listed type that holds it, and the location's newest disc
    then restores the newest backup."""
    a = archive
    a.backup(1, {
        "family": [int(a.small * 0.62), int(a.tiny * 0.22)],
        "personal": [int(a.small * 0.37), int(a.tiny * 0.22)],
    })
    with _said() as said:
        offsite = a.stage("offsite", partial=True)
    a.burn(offsite, OFFSITE)
    assert _media(a, offsite) == ["TEST_SMALL", "TEST_TINY"]
    assert offsite.underfilled is None
    assert not [line for line in said if "do not restore" in line]
    _check_whole(a, OFFSITE, 1)


def test_one_volume_below_the_minimum_stages_nothing_and_says_so(
    archive: _Archive,
) -> None:
    """A first backup that is one small volume: nothing is staged for
    the location with a minimum fill, measured on the smaller type, and
    the message names both ways on and the sets with no backup there."""
    a = archive
    a.backup(1, {name: [int(a.tiny * 0.2)] for name in SETS})
    for dry_run in (True, False):
        with _said() as said:
            result = a.stage("offsite", dry_run=dry_run)
        text = "\n".join(said)
        tag = "[DRY RUN] " if dry_run else ""
        assert result.manifests == []
        assert result.underfilled is not None
        assert result.underfilled.media_name == "TEST_TINY"
        assert f"{tag}Nothing staged: the only volume would hold" in text
        assert "of a TEST_TINY volume's pack space" in text
        assert ("the discs at offsite do not restore the newest backup. "
                "Either wait for more data and run 'lcsas stage "
                "--collection offsite' again, or pass --partial to stage "
                "it now: lcsas stage --collection offsite --partial"
                ) in text
        assert (f"{tag}WARNING: until those packs are staged and burned "
                "too, the discs at offsite hold no backup at all of backup "
                "sets 'Family' and 'Personal'.") in text
    assert list_volumes(a.conn) == []
