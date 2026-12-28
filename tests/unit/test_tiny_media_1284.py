"""#1284: TEST_TINY fixtures size their packs from the disc metadata.

The disc metadata on every disc keeps growing, mostly with the Python
reader.  Fixtures that sized their packs by hand against TEST_TINY broke
each time it grew (four times before this), in tests that have nothing
to do with it.  They now size them with :mod:`tests.unit.tiny_media`,
from the measurement stage itself makes.

Each test here makes the reader 64 KB larger, as a release might, and
checks that the fixtures still make what they say.  With the hand-sized
packs, two 400,000-byte packs no longer fit a volume (three volumes, not
two), and two 740,000-byte packs left the full volume's staged disc over
TEST_TINY's usable bytes (it had about 19 KB to spare).
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.staging import metadata
from lcsas.staging.metadata import pack_disc_bytes
from tests.unit import tiny_media
from tests.unit.tiny_media import (
    smallest_measurement,
    tiny_fill_size,
    tiny_pack_size,
    tiny_pack_space,
)

#: What the reader grows by here: more than any release has added.
GROWTH = 64 * 1024


@pytest.fixture
def larger_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """The Python reader copied onto every disc, *GROWTH* bytes larger, in
    the measurement and on the staged disc alike.  Yields the reserve of
    the smallest archive before it grew."""
    tiny_media.reset()
    before = tiny_media.tiny_reserve()
    real = metadata.build_standalone
    padding = "# " + "x" * (GROWTH - 3) + "\n"
    monkeypatch.setattr(metadata, "build_standalone",
                        lambda: real() + padding)
    tiny_media.reset()
    yield before
    tiny_media.reset()


def test_the_measurement_follows_the_reader(larger_reader: int) -> None:
    assert tiny_media.tiny_reserve() >= larger_reader + GROWTH


@pytest.mark.parametrize("per_volume", [1, 2, 3])
def test_sizes_sit_in_the_middle_of_their_window(per_volume: int) -> None:
    """*per_volume* packs fit the smallest archive's pack space and one
    more does not, with a third of a pack to spare either way."""
    space = tiny_pack_space()
    one = pack_disc_bytes(tiny_pack_size(per_volume))
    assert per_volume * one <= space - one // 3
    assert (per_volume + 1) * one >= space + one // 3


@pytest.mark.parametrize("per_volume", [1, 2])
def test_the_volume_fixtures_still_make_their_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, larger_reader: int,
    per_volume: int,
) -> None:
    """The fixture of test_burn_keeps_status (and the dozen test files
    that share it): three packs, *per_volume* a volume."""
    from tests.unit.test_burn_keeps_status import _setup

    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(per_volume))
    try:
        assert len(env["manifests"]) == -(-3 // per_volume)
    finally:
        env["conn"].close()


def test_the_full_volume_still_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, larger_reader: int,
) -> None:
    """test_collections' TestMinFill pins the disc metadata; the staged
    disc must still fit, so the pinned reserve is the real measurement
    and the packs are sized from it."""
    from tests.unit.test_collections import (
        _min_fill_space,
        _setup,
        _stage,
        _volumes,
    )

    measured = smallest_measurement()
    monkeypatch.setattr("lcsas.burn.orchestrator.measure_disc_metadata",
                        lambda *a, **k: measured)
    full = tiny_fill_size(0.47, space=_min_fill_space())
    assert 2 * pack_disc_bytes(full) <= _min_fill_space()
    cfg, db = _setup(tmp_path, sizes={"fam": [full, full], "work": []})
    assert _stage(cfg, "--media-type", "TEST_TINY", "--min-fill", "90") == 0
    assert len(_volumes(db)) == 1
