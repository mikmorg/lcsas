"""#1312: a collection lists the disc types there are blanks for.

``[collections.<name>]`` takes ``media_types = ["MDISC100", "MDISC50",
"MDISC25"]``.  A stage plans its volumes on the largest listed type and
puts its LAST volume on the smallest listed type that holds it, so a
small remainder does not spend a 100 GB disc.  The minimum fill
(``min_fill_pct``, ``--min-fill``) is measured on that type: with no
minimum the last volume is staged however full; with one, a last volume
below it is left out and waits, as before.

Everything downstream follows each volume's own type: the label, the
catalog row, the pages on the disc, the session manifest, the
``.iso.staged`` file, the plan a dry run prints and the blanks a burn
asks for.  The burn session records the largest type.

A stage for a location that leaves packs out now says what that means
for the location's discs, with the command to run next.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.burn.iso_sidecar import read_sidecar
from lcsas.burn.planning import (
    MediaSpace,
    VolumePlan,
    plan_volumes,
    tail_media,
)
from lcsas.cli.main import main
from lcsas.config.media import MediaType, largest_media_type
from lcsas.config.settings import CollectionConfig, LCSASConfig, load_config
from lcsas.db.connection import get_connection
from lcsas.db.models import Pack
from lcsas.db.sessions import get_latest_session
from lcsas.db.volumes import list_volumes
from lcsas.staging.metadata import DiscMetadataSize, pack_disc_bytes
from tests.unit.test_collections import (
    _BANK,
    _setup,
    _stage,
    _unstaged,
    _volumes,
)
from tests.unit.test_disc_pages_media_type_1293 import (
    SOME_WARNING,
    WARNING,
    _pages,
)
from tests.unit.tiny_media import smallest_measurement
from tests.unit.unverified_stage import with_password_files

GB = 10**9
#: The reserve kept on every volume in the planning tests.
RESERVE = 100 * 2**20
_NO_METADATA = DiscMetadataSize(
    catalog=0, repositories=0, tools=0, texts=0, iso_overhead=0)

M100, M50, M25 = MediaType.MDISC100, MediaType.MDISC50, MediaType.MDISC25
TINY, SMALL = MediaType.TEST_TINY, MediaType.TEST_SMALL


# --- planning: pure, invented pack sizes on the real media types ----------


def _packs(*sizes: int) -> list[Pack]:
    return [
        Pack(pack_id=i, sha256=f"{i:064x}", size_bytes=size, repo_id="r",
             is_pruned=False, created_at="")
        for i, size in enumerate(sizes, 1)
    ]


def _plan(
    packs: list[Pack], listed: list[MediaType], *,
    min_fill_pct: float = 0.0, partial: bool = False,
    reserves: dict[MediaType, int] | None = None,
) -> VolumePlan:
    """The plan of a stage whose collection lists *listed*, as
    ``BurnOrchestrator.stage`` asks for it."""
    reserves = reserves or {}
    main_type = largest_media_type(listed)
    return plan_volumes(
        packs, main_type, reserve=reserves.get(main_type, RESERVE),
        measured=_NO_METADATA, configured_bytes=RESERVE,
        min_fill_pct=min_fill_pct, partial=partial,
        smaller=[MediaSpace(m, reserves.get(m, RESERVE))
                 for m in listed if m is not main_type],
    )


def _space(media: MediaType) -> int:
    return media.usable_bytes - RESERVE


#: 21 packs of 4 GB fill one MDISC100 volume (84 GB of its 84.98 GB).
_FULL = [4 * GB] * 21


def test_the_sizes_these_tests_assume() -> None:
    assert sum(pack_disc_bytes(s) for s in _FULL) <= _space(M100)
    assert sum(pack_disc_bytes(s) for s in [*_FULL, 4 * GB]) > _space(M100)
    assert _space(M25) < 22 * GB < 28 * GB < _space(M50) < 44 * GB


@pytest.mark.parametrize(("tail_packs", "on"), [
    pytest.param(4, M25, id="16-GB-on-the-25"),
    pytest.param(7, M50, id="28-GB-on-the-50"),
    pytest.param(11, None, id="44-GB-fits-no-smaller-type"),
])
def test_the_last_volume_goes_on_the_smallest_type_that_holds_it(
    tail_packs: int, on: MediaType | None,
) -> None:
    plan = _plan(_packs(*_FULL, *([4 * GB] * tail_packs)), [M100, M50, M25])
    assert [len(p) for p, _b in plan.volumes] == [21, tail_packs]
    assert plan.underfilled is None
    assert (plan.tail.media_type if plan.tail else None) is on
    main = MediaSpace(M100, RESERVE)
    assert [m.media_type for m in plan.media(main)] == [M100, on or M100]


def test_the_order_listed_does_not_change_the_choice() -> None:
    """Largest and smallest are by size, wherever they stand in the list."""
    packs = _packs(*_FULL, *([4 * GB] * 4))
    for listed in ([M25, M100, M50], [M50, M25, M100]):
        plan = _plan(packs, listed)
        assert plan.tail is not None and plan.tail.media_type is M25


def test_of_two_types_of_one_size_the_first_listed_is_taken() -> None:
    packs = _packs(*_FULL, *([4 * GB] * 4))
    bd25 = MediaType.BD25
    assert _plan(packs, [M100, bd25, M25]).tail == MediaSpace(bd25, RESERVE)
    assert _plan(packs, [M100, M25, bd25]).tail == MediaSpace(M25, RESERVE)
    # The largest too: the first listed of the two 100 GB types is the
    # one the volumes are planned on, and a last volume that needs 100
    # GB stays on it.
    bdxl = MediaType.BDXL100
    assert largest_media_type([M25, bdxl, M100]) is bdxl
    assert largest_media_type([M100, bdxl]) is M100
    big_tail = _packs(*_FULL, *([4 * GB] * 11))
    assert _plan(big_tail, [M100, bdxl]).tail is None
    assert _plan(big_tail, [bdxl, M100]).tail is None


def test_one_type_listed_is_a_stage_on_that_type() -> None:
    packs = _packs(*_FULL, 4 * GB)
    plan = _plan(packs, [M100])
    assert [len(p) for p, _b in plan.volumes] == [21, 1]
    assert plan.tail is None
    # As before #1312.
    assert plan == plan_volumes(
        packs, M100, reserve=RESERVE, measured=_NO_METADATA,
        configured_bytes=RESERVE)


def test_only_the_last_volume_changes_type() -> None:
    """Three full volumes and a remainder: the full ones stay on the
    largest type."""
    plan = _plan(_packs(*(_FULL * 3), 4 * GB), [M100, M50, M25])
    media = plan.media(MediaSpace(M100, RESERVE))
    assert [m.media_type for m in media] == [M100, M100, M100, M25]


def test_a_single_small_volume_goes_on_the_smallest_type() -> None:
    plan = _plan(_packs(4 * GB, 4 * GB), [M100, M50, M25])
    assert len(plan.volumes) == 1
    assert plan.tail == MediaSpace(M25, RESERVE)


def test_the_reserve_of_the_smaller_type_counts() -> None:
    """The last volume must fit beside the metadata reserve of the type
    it goes on: 20 GB of packs fit a 25 GB disc's pack space, but not
    when that disc keeps 2 GB for the metadata."""
    packs = _packs(*_FULL, *([4 * GB] * 5))
    assert _plan(packs, [M100, M50, M25]).tail == MediaSpace(M25, RESERVE)
    tight = {M25: 2 * GB}
    assert _plan(packs, [M100, M50, M25], reserves=tight).tail == (
        MediaSpace(M50, RESERVE))


def test_a_type_larger_than_the_plans_is_never_taken() -> None:
    packs = _packs(4 * GB)
    main = MediaSpace(M25, RESERVE)
    assert tail_media(packs, main, [MediaSpace(M100, RESERVE)]) is main
    assert tail_media(packs, main, []) is main


def test_with_no_minimum_the_part_full_last_volume_is_staged() -> None:
    """The default: N full volumes and a small remainder make N + 1."""
    plan = _plan(_packs(*_FULL, 4 * GB), [M100, M50, M25])
    assert [len(p) for p, _b in plan.volumes] == [21, 1]
    assert plan.underfilled is None
    assert plan.tail is not None and plan.tail.media_type is M25


def test_the_minimum_fill_is_measured_on_the_chosen_type() -> None:
    """16 GB is 75.6% of a 25 GB disc's pack space and 18.8% of a 100
    GB disc's.  A minimum of 70% is met on the 25 GB disc the volume
    goes on; with only the 100 GB type listed it is not."""
    packs = _packs(*_FULL, *([4 * GB] * 4))
    mixed = _plan(packs, [M100, M50, M25], min_fill_pct=70)
    assert len(mixed.volumes) == 2 and mixed.underfilled is None
    assert mixed.tail is not None and mixed.tail.media_type is M25

    single = _plan(packs, [M100], min_fill_pct=70)
    assert len(single.volumes) == 1
    assert single.underfilled is not None
    assert single.underfilled.media_name == "MDISC100"
    assert round(single.underfilled.fill_pct, 1) == 18.8


def test_a_last_volume_below_the_minimum_on_the_chosen_type_waits() -> None:
    """N full volumes are staged; the remainder, below the minimum on
    the smallest type that holds it, is left out and described on that
    type."""
    packs = _packs(*_FULL, *([4 * GB] * 4))
    plan = _plan(packs, [M100, M50, M25], min_fill_pct=80)
    assert [len(p) for p, _b in plan.volumes] == [21]
    assert plan.tail is None
    short = plan.underfilled
    assert short is not None
    assert short.media_name == "MDISC25"
    assert short.pack_count == 4 and short.data_bytes == 16 * GB
    assert short.pack_space_bytes == _space(M25)
    assert round(short.fill_pct, 1) == 75.6
    assert short.describe() == (
        f"4 pack(s), 16,000,000,000 bytes: 75.6% of a MDISC25 volume's "
        f"pack space ({_space(M25):,} bytes), below the minimum fill of 80%"
    )


def test_one_volume_below_the_minimum_stages_nothing() -> None:
    plan = _plan(_packs(4 * GB, 4 * GB), [M100, M50, M25], min_fill_pct=50)
    assert plan.volumes == []
    assert plan.underfilled is not None
    assert plan.underfilled.media_name == "MDISC25"
    assert round(plan.underfilled.fill_pct, 1) == 37.8


def test_partial_stages_the_last_volume_whatever_its_fill() -> None:
    packs = _packs(*_FULL, *([4 * GB] * 4))
    plan = _plan(packs, [M100, M50, M25], min_fill_pct=80, partial=True)
    assert [len(p) for p, _b in plan.volumes] == [21, 4]
    assert plan.underfilled is None
    assert plan.tail is not None and plan.tail.media_type is M25
    one = _plan(_packs(4 * GB), [M100, M25], min_fill_pct=90, partial=True)
    assert len(one.volumes) == 1 and one.tail == MediaSpace(M25, RESERVE)


def test_largest_media_type_needs_a_type() -> None:
    with pytest.raises(ValueError, match="no media type"):
        largest_media_type([])


# --- config ----------------------------------------------------------------


_MIXED = """
    [collections.bank]
    location = "Bank_Box"
    media_types = ["TEST_SMALL", "TEST_TINY"]
    repos = ["fam"]
    """


class TestConfig:
    def test_media_types_load_in_the_order_written(self, tmp_path):
        cfg, _db = _setup(tmp_path, """
            [collections.bank]
            location = "Bank_Box"
            media_types = ["MDISC25", "mdisc100", "MDISC50"]
            repos = ["fam"]
            """)
        bank = load_config(cfg).collections["bank"]
        assert bank.media_types == (M25, M100, M50)
        # The type its volumes are planned on: the largest.
        assert bank.media_type is M100
        assert bank.media_for(MediaType.CD700) == (M25, M100, M50)

    def test_media_type_alone_is_as_before(self, tmp_path):
        cfg, _db = _setup(tmp_path, _BANK + "min_fill_pct = 90\n")
        bank = load_config(cfg).collections["bank"]
        assert bank.media_type is TINY
        assert bank.media_types == ()
        assert bank.media_for(MediaType.CD700) == (TINY,)
        assert bank == CollectionConfig(
            name="bank", location="Bank_Box", repos=("fam",),
            media_type=TINY, min_fill_pct=90.0)

    def test_neither_key_is_the_default_media_type(self, tmp_path):
        cfg, _db = _setup(tmp_path, """
            [collections.home]
            location = "Bank_Box"
            repos = ["fam"]
            """)
        home = load_config(cfg).collections["home"]
        assert home.media_type is None and home.media_types == ()
        assert home.media_for(MediaType.CD700) == (MediaType.CD700,)

    def test_a_list_of_one_is_that_media_type(self, tmp_path):
        cfg, _db = _setup(tmp_path, _BANK.replace(
            'media_type = "TEST_TINY"', 'media_types = ["TEST_TINY"]'))
        bank = load_config(cfg).collections["bank"]
        assert bank.media_type is TINY
        assert bank.media_for(MediaType.CD700) == (TINY,)

    def test_a_collection_built_in_code_takes_the_largest(self):
        made = CollectionConfig(name="x", location="y", repos=("fam",),
                                media_types=(M25, M100))
        assert made.media_type is M100

    @pytest.mark.parametrize(("body", "named"), [
        pytest.param('media_types = ["BD25"]\nmedia_type = "BD25"\n',
                     "has both media_type and media_types: keep one",
                     id="both-keys"),
        pytest.param("media_types = []\n", "media_types is empty",
                     id="empty-list"),
        pytest.param('media_types = ["MDISC100", "BD26"]\n',
                     "media_types 'BD26' is unknown. Valid: CD700, BD25",
                     id="unknown-name"),
        pytest.param('media_types = ["MDISC25", "MDISC100", "mdisc25"]\n',
                     "media_types names MDISC25 more than once",
                     id="duplicate"),
        pytest.param('media_types = "MDISC100"\n',
                     "media_types must be a list of quoted strings",
                     id="a-string"),
        pytest.param("media_types = [100, 25]\n",
                     "media_types must be a list of quoted strings",
                     id="numbers"),
        # The last volume of a real archive never lands on a disc type
        # with no error correction.
        pytest.param('media_types = ["MDISC100", "TEST_SMALL"]\n',
                     "media_types lists TEST_SMALL beside real disc "
                     "types: a test type gets no error correction",
                     id="test-type-beside-real"),
    ])
    def test_a_bad_list_fails_config_check_naming_it(
        self, tmp_path, capsys, body, named,
    ):
        cfg, _db = _setup(
            tmp_path,
            '[collections.bank]\nlocation = "Bank_Box"\nrepos = ["fam"]\n'
            + body)
        rc = main(["--config", str(cfg), "config", "check"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "[collections.bank]" in err
        assert named in err
        assert "Unexpected error" not in err
        assert "Unknown [collections.bank] keys" not in err

    def test_a_good_list_passes_config_check(self, tmp_path, capsys):
        cfg, _db = _setup(tmp_path, _MIXED + "min_fill_pct = 60\n")
        with_password_files(cfg, tmp_path)
        rc = main(["--config", str(cfg), "config", "check"])
        assert rc == 0, capsys.readouterr().out

    def test_defaults_takes_no_list(self, tmp_path, capsys):
        """A list is a collection's: [defaults] keeps its one type."""
        cfg, _db = _setup(tmp_path,
                          extra='media_types = ["BD25", "BD50"]\n')
        rc = main(["--config", str(cfg), "config", "check"])
        assert rc == 1
        assert "Unknown [defaults] keys: ['media_types']" in (
            capsys.readouterr().err)

    def test_the_meta_disc_warns_for_any_listed_100_gb_type(self, tmp_path):
        """The META disc speaks for every disc: a collection that lists a
        100 GB type among smaller ones needs a BDXL drive for some of
        its discs (#1313: the warning for a mixed archive)."""
        def config(*listed: MediaType) -> LCSASConfig:
            return LCSASConfig(
                mirror_base_path=tmp_path / "mirror",
                staging_path=tmp_path / "staging",
                db_path=tmp_path / "catalog.db",
                default_media_type=MediaType.BD25,
                collections={"offsite": CollectionConfig(
                    name="offsite", location="offsite", repos=("photos",),
                    media_types=listed)},
            )
        _summary, care = _pages(tmp_path / "a", config(M25, M100), None)
        assert SOME_WARNING in care
        assert WARNING not in care
        _summary, care = _pages(tmp_path / "b", config(M50, M25), None)
        assert WARNING not in care
        assert SOME_WARNING not in care


# --- lcsas stage: each volume's own type ----------------------------------


def _spaces() -> tuple[int, int]:
    """(TEST_TINY, TEST_SMALL) pack space with the pinned disc metadata
    of :class:`TestStage` (as test_collections' ``_min_fill_space``)."""
    reserve = max(524_288, smallest_measurement().reserve)
    return TINY.usable_bytes - reserve, SMALL.usable_bytes - reserve


def _big() -> int:
    """Two fill a TEST_SMALL volume to 89%; a third goes on the next,
    and is too large for a TEST_TINY volume."""
    tiny, small = _spaces()
    size = round(small * 0.445)
    assert pack_disc_bytes(size) > tiny
    return size


def _half_tiny() -> int:
    """Half a TEST_TINY volume's pack space: about 15% of a TEST_SMALL
    one's, and more than two :func:`_big` leave free on theirs."""
    tiny, small = _spaces()
    size = round(tiny * 0.5)
    assert 2 * pack_disc_bytes(_big()) + pack_disc_bytes(size) > small
    return size


def _session_dir(db: Path) -> tuple[str, Path]:
    conn = get_connection(db)
    try:
        session = get_latest_session(conn)
        return session.media_type, Path(session.staging_dir)
    finally:
        conn.close()


class TestStage:
    @pytest.fixture(autouse=True)
    def _small_measurement(self, monkeypatch):
        """The disc metadata pinned to the smallest archive's real
        measurement, as in test_collections' TestMinFill (#1284)."""
        measured = smallest_measurement()
        monkeypatch.setattr(
            "lcsas.burn.orchestrator.measure_disc_metadata",
            lambda *a, **k: measured,
        )

    @staticmethod
    def _sizes(*fam: int) -> dict[str, list[int]]:
        return {"fam": list(fam), "work": []}

    def test_the_last_volume_is_on_the_smaller_type_everywhere(
        self, tmp_path, capsys,
    ):
        cfg, db = _setup(tmp_path, _MIXED,
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank") == 0
        got = capsys.readouterr()

        # The label and the catalog row.
        (first, first_media, _l1, _r1), (last, last_media, _l2, _r2) = (
            _volumes(db))
        assert (first_media, last_media) == ("TEST_SMALL", "TEST_TINY")
        assert "TEST_SMALL" in first and "TEST_TINY" in last
        conn = get_connection(db)
        try:
            capacities = [v.capacity_bytes for v in list_volumes(conn)]
        finally:
            conn.close()
        assert capacities == [SMALL.capacity_bytes, TINY.capacity_bytes]
        assert _unstaged(db) == 0

        # The burn session keeps the type the volumes were planned on.
        session_media, session_dir = _session_dir(db)
        assert session_media == "TEST_SMALL"
        manifest = json.loads((session_dir / "session.json").read_text())
        assert manifest["media_type"] == "TEST_SMALL"
        assert [(v["label"], v["media_type"]) for v in manifest["volumes"]] == [
            (first, "TEST_SMALL"), (last, "TEST_TINY")]

        # The file that travels with each ISO, and the pages on the disc.
        for label, media in ((first, "TEST_SMALL"), (last, "TEST_TINY")):
            staged = read_sidecar(session_dir / f"{label}.iso")
            assert staged is not None and staged.media_type == media
            tree = session_dir / label
            assert f"Media type:      {media}\n" in (
                tree / "CONFIG_SUMMARY.txt").read_text()
            assert f"Media type:    {media} (" in (
                tree / "VOLUME_INFO.txt").read_text()
            info = json.loads((tree / "volume_info.json").read_text())
            assert media in json.dumps(info)

        # What the command prints.
        assert "Staged 2 volume(s):" in got.out
        assert f"{first}.iso  (" in got.out and "packs) on TEST_SMALL" in got.out
        assert "1 packs) on TEST_TINY" in got.out
        assert "Not staging" not in got.err and "do not restore" not in got.err

    def test_a_last_volume_too_large_for_the_smaller_type_stays(
        self, tmp_path,
    ):
        cfg, db = _setup(tmp_path, _MIXED,
                         sizes=self._sizes(_big(), _big(), _big()))
        assert _stage(cfg, "--collection", "bank") == 0
        assert [media for _lab, media, _loc, _r in _volumes(db)] == [
            "TEST_SMALL", "TEST_SMALL"]

    def test_media_type_alone_stages_one_type(self, tmp_path):
        """``media_type = "X"`` is a list of one: the small last volume
        stays on it."""
        cfg, db = _setup(
            tmp_path,
            _MIXED.replace('media_types = ["TEST_SMALL", "TEST_TINY"]',
                           'media_type = "TEST_SMALL"'),
            sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank") == 0
        assert [media for _lab, media, _loc, _r in _volumes(db)] == [
            "TEST_SMALL", "TEST_SMALL"]

    def test_plain_stage_media_is_one_type(self, tmp_path):
        cfg, db = _setup(tmp_path, _MIXED,
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--media-type", "TEST_SMALL", "--repo", "fam") == 0
        assert [media for _lab, media, _loc, _r in _volumes(db)] == [
            "TEST_SMALL", "TEST_SMALL"]

    def test_the_collection_still_refuses_media(self, tmp_path, capsys):
        cfg, db = _setup(tmp_path, _MIXED)
        assert _stage(cfg, "--collection", "bank", "--media-type", "BD25") == 2
        assert "do not also pass --media-type" in capsys.readouterr().err
        assert _volumes(db) == []

    def test_the_dry_run_names_each_volumes_type(self, tmp_path, capsys):
        cfg, db = _setup(tmp_path, _MIXED,
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank", "--dry-run") == 0
        out = capsys.readouterr().out
        assert ("[DRY RUN] 2 volume(s) planned on TEST_SMALL, the last on "
                "TEST_TINY") in out
        assert f"Volume 1: 2 packs, {2 * _big():,} bytes on TEST_SMALL (" in out
        assert f"Volume 2: 1 packs, {_half_tiny():,} bytes on TEST_TINY (" in out
        assert "89.0% of its pack space" in out
        assert "50.0% of its pack space" in out
        assert _volumes(db) == []

    def test_the_dry_run_of_one_type_names_it_once(self, tmp_path, capsys):
        cfg, _db = _setup(tmp_path, _MIXED,
                          sizes=self._sizes(_big(), _big(), _big()))
        assert _stage(cfg, "--collection", "bank", "--dry-run") == 0
        out = capsys.readouterr().out
        assert "[DRY RUN] 2 volume(s) planned on TEST_SMALL\n" in out
        assert "the last on" not in out
        assert "bytes on TEST_SMALL (" in out

    def test_the_minimum_fill_is_measured_on_the_smaller_type(
        self, tmp_path, capsys,
    ):
        """The last volume is 50% of a TEST_TINY volume's pack space and
        about 15% of a TEST_SMALL one's: a minimum of 40% stages it."""
        cfg, db = _setup(tmp_path, _MIXED + "min_fill_pct = 40\n",
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank") == 0
        assert [media for _lab, media, _loc, _r in _volumes(db)] == [
            "TEST_SMALL", "TEST_TINY"]
        assert "Not staging" not in capsys.readouterr().err

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_a_last_volume_left_out_says_what_it_means_for_the_location(
        self, tmp_path, capsys, dry_run,
    ):
        cfg, db = _setup(tmp_path, _MIXED + "min_fill_pct = 60\n",
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        flags = ["--dry-run"] if dry_run else []
        assert _stage(cfg, "--collection", "bank", *flags) == 0
        got = capsys.readouterr()
        tag = "[DRY RUN] " if dry_run else ""
        assert f"{tag}Not staging the last volume: it would hold 1 pack(s)" in got.err
        assert "50.0% of a TEST_TINY volume's pack space" in got.err
        assert "below the minimum fill of 60%" in got.err
        assert ("Until it is staged and burned, the discs at Bank_Box do "
                "not restore the newest backup.") in got.err
        assert ("Either wait for more data and run 'lcsas stage "
                "--collection bank' again, or pass --partial to stage it "
                "now: lcsas stage --collection bank --partial") in got.err
        if dry_run:
            assert "[DRY RUN] 1 volume(s) planned on TEST_SMALL\n" in got.out
            assert _volumes(db) == []
        else:
            # The full volume is staged; the last one waits.
            assert [media for _lab, media, _loc, _r in _volumes(db)] == [
                "TEST_SMALL"]
            assert _unstaged(db) == 1

    def test_the_command_named_repeats_the_flags_typed(
        self, tmp_path, capsys,
    ):
        """``--min-fill`` on the command, not in the table: the next
        command needs it too."""
        cfg, _db = _setup(tmp_path, _MIXED,
                          sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank", "--min-fill", "60",
                      "--dry-run") == 0
        assert ("run 'lcsas stage --collection bank --min-fill 60' again, "
                "or pass --partial to stage it now: lcsas stage "
                "--collection bank --min-fill 60 --partial"
                ) in capsys.readouterr().err

    def test_a_stage_with_no_location_keeps_its_short_message(
        self, tmp_path, capsys,
    ):
        cfg, _db = _setup(tmp_path,
                          sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--media-type", "TEST_SMALL", "--min-fill", "60",
                      "--dry-run") == 0
        err = capsys.readouterr().err
        assert ("Its packs wait for a later stage; pass --partial to stage "
                "it now.") in err
        assert "do not restore the newest backup" not in err

    def test_partial_stages_it_on_the_smaller_type(self, tmp_path):
        cfg, db = _setup(tmp_path, _MIXED + "min_fill_pct = 60\n",
                         sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank", "--partial") == 0
        assert [media for _lab, media, _loc, _r in _volumes(db)] == [
            "TEST_SMALL", "TEST_TINY"]

    def test_one_small_volume_below_the_minimum_stages_nothing(
        self, tmp_path, capsys,
    ):
        cfg, db = _setup(tmp_path, _MIXED + "min_fill_pct = 60\n",
                         sizes=self._sizes(_half_tiny()))
        assert _stage(cfg, "--collection", "bank") == 0
        out = capsys.readouterr().out
        assert "Nothing staged: the only volume would hold 1 pack(s)" in out
        assert "50.0% of a TEST_TINY volume's pack space" in out
        assert "lcsas stage --collection bank --partial" in out
        assert _volumes(db) == []

    @pytest.mark.parametrize(("table", "flags", "command"), [
        pytest.param("max_volumes = 1\n", [],
                     "lcsas stage --collection bank", id="in-the-table"),
        pytest.param("", ["--max-volumes", "1"],
                     "lcsas stage --collection bank --max-volumes 1",
                     id="on-the-command"),
    ])
    def test_a_max_volumes_round_names_the_collections_command(
        self, tmp_path, capsys, table, flags, command,
    ):
        cfg, db = _setup(tmp_path, _MIXED + table,
                         sizes=self._sizes(_big(), _big(), _big()))
        assert _stage(cfg, "--collection", "bank", *flags) == 0
        out = capsys.readouterr().out
        assert "Staging 1 of the 2 planned volumes (--max-volumes 1)." in out
        assert ("Until every round is staged and burned, the discs at "
                "Bank_Box do not restore the newest backup: burn these "
                f"discs, then run '{command}' again for the next ones."
                ) in out
        assert len(_volumes(db)) == 1

    def test_a_max_volumes_round_with_no_collection(self, tmp_path, capsys):
        cfg, _db = _setup(tmp_path,
                          sizes=self._sizes(_big(), _big(), _big()))
        assert _stage(cfg, "--media-type", "TEST_SMALL", "--repo", "fam",
                      "--max-volumes", "1") == 0
        assert ("Until every round is staged and burned, the discs do not "
                "restore the newest backup: burn these discs, then run "
                "'lcsas stage --repo fam --media-type TEST_SMALL --max-volumes "
                "1' again for the next ones.") in capsys.readouterr().out

    def test_status_and_the_burn_plan_follow_each_volume(
        self, tmp_path, capsys,
    ):
        cfg, _db = _setup(tmp_path, _MIXED,
                          sizes=self._sizes(_big(), _big(), _half_tiny()))
        assert _stage(cfg, "--collection", "bank") == 0
        capsys.readouterr()

        assert main(["--config", str(cfg), "status", "--json"]) == 0
        doc = json.loads(capsys.readouterr().out)
        waiting = doc["locations"]["Bank_Box"]["waiting"]
        assert [w["media_type"] for w in waiting] == [
            "TEST_SMALL", "TEST_TINY"]

        assert main(["--config", str(cfg), "burn", "--session", "latest",
                     "--location", "Bank_Box", "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert ("Blank discs needed: 1 x TEST_SMALL (TEST), 1 x TEST_TINY "
                "(TEST)") in out
