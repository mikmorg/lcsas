"""#1322: the last volume of a stage is filled with extra copies.

``lcsas stage`` used to leave the rest of its last disc blank.  It now
fills it with further copies of packs that the stage's location already
has, those with the fewest copies there first.  The extra copies are no
new data: the plan, the minimum fill and "is there anything to stage"
are those of a stage without them.

The counts behind it are shown by ``lcsas location list`` and ``lcsas
location copies``, and nothing new is stored: they are worked out from
``volume_packs`` and ``volume_copies``.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from collections import namedtuple
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

from lcsas.burn.extra_copies import (
    MAX_VOLUMES_OF_A_PACK,
    ExtraCopies,
    ExtraCopyChooser,
)
from lcsas.burn.planning import MediaSpace, extra_copies
from lcsas.cli.main import main
from lcsas.config.media import MediaType
from lcsas.config.settings import load_config
from lcsas.db.connection import get_connection
from lcsas.db.disc_failures import failed_discs
from lcsas.db.locations import create_location
from lcsas.db.models import Pack, Volume
from lcsas.db.pack_copies import (
    copies_histogram,
    copies_text,
    pack_copies,
    pack_discs,
    packs_only_on_failed,
    packs_released,
)
from lcsas.db.packs import mark_pruned, register_pack
from lcsas.db.queries import (
    get_pick_list_with_alternates,
    get_redundancy_report,
    waiting_pack_count,
    waiting_volumes_for_location,
)
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_events import add_event
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume, list_volumes
from lcsas.staging.metadata import (
    EXTRA_COPY_METADATA_BYTES,
    measure_disc_metadata,
    pack_disc_bytes,
)
from lcsas.utils.labels import generate_uuid
from tests.unit.test_collections import _pack as _mirror_pack
from tests.unit.test_collections import _setup, _stage
from tests.unit.tiny_media import tiny_pack_space
from tests.unit.volume_status import force_status

TINY = MediaType.TEST_TINY
HOME, BANK = "Home", "Bank"
_Usage = namedtuple("_Usage", "total used free")

# --- what fits: pure ------------------------------------------------------


def _packs(*sizes: int, start: int = 1) -> list[Pack]:
    return [
        Pack(pack_id=i, sha256=f"{i:064x}", size_bytes=size, repo_id="r",
             is_pruned=False, created_at="")
        for i, size in enumerate(sizes, start)
    ]


def _space(*, room_for: list[Pack], new: list[Pack], spare: int = 0) -> MediaSpace:
    """A TEST_TINY volume with room for *new*, *room_for* as extra copies
    and *spare* bytes."""
    need = (sum(pack_disc_bytes(p.size_bytes) for p in [*new, *room_for])
            + len(room_for) * EXTRA_COPY_METADATA_BYTES + spare)
    return MediaSpace(TINY, TINY.usable_bytes - need)


class TestWhatFits:
    def test_the_candidates_are_taken_in_their_order(self) -> None:
        new, others = _packs(5000), _packs(9000, 9000, 9000, start=10)
        space = _space(room_for=others[:2], new=new)
        assert extra_copies(new, space, others) == others[:2]
        assert extra_copies(new, space, others[::-1]) == [others[2], others[1]]

    def test_one_too_large_is_passed_over(self) -> None:
        new, others = _packs(5000), _packs(90_000, 4000, start=10)
        space = _space(room_for=others[1:], new=new)
        assert extra_copies(new, space, others) == [others[1]]

    def test_each_extra_copy_is_counted_with_its_metadata(self) -> None:
        """Room for the pack's file alone is not enough: its catalog row
        and its lines in the lists are on the disc too."""
        new, others = _packs(5000), _packs(9000, start=10)
        assert extra_copies(new, _space(room_for=others, new=new),
                            others) == others
        assert extra_copies(new, _space(room_for=others, new=new, spare=-1),
                            others) == []

    def test_a_full_volume_gets_none(self) -> None:
        new = _packs(5000)
        asked: list[Pack] = []
        found = extra_copies(
            new, _space(room_for=[], new=new), _packs(1, 2, start=10),
            usable=lambda p: asked.append(p) is None)
        assert found == [] and asked == []

    def test_never_a_pack_that_is_on_the_volume_nor_one_twice(self) -> None:
        new, others = _packs(5000), _packs(4000, start=10)
        space = MediaSpace(TINY, 0)
        assert extra_copies(new, space, [*new, *others, *others]) == others

    def test_only_one_that_fits_is_looked_up_in_the_mirror(self) -> None:
        new, others = _packs(5000), _packs(90_000, 4000, 4000, start=10)
        asked: list[int] = []

        def usable(pack: Pack) -> bool:
            asked.append(pack.pack_id)
            return pack.pack_id != 11

        space = _space(room_for=others[1:2], new=new)
        assert extra_copies(new, space, others, usable=usable) == [others[2]]
        assert asked == [11, 12]

    def test_the_new_packs_and_the_extra_copies_stay_in_the_budget(self) -> None:
        new = _packs(100_000)
        others = _packs(*(1000 + 777 * i for i in range(200)), start=10)
        space = MediaSpace(TINY, 700_000)
        got = extra_copies(new, space, others)
        used = (sum(pack_disc_bytes(p.size_bytes) for p in [*new, *got])
                + len(got) * EXTRA_COPY_METADATA_BYTES)
        assert got
        assert used + space.reserve <= TINY.usable_bytes


# --- the counts -----------------------------------------------------------


@pytest.fixture
def cat(conn: sqlite3.Connection) -> sqlite3.Connection:
    register_repo(conn, "r", "r", "/mnt/r")
    create_location(conn, HOME)
    create_location(conn, BANK)
    return conn


def _reg(conn: sqlite3.Connection, *letters: str, size: int = 100) -> list[Pack]:
    return [register_pack(conn, c * 64, size, "r") for c in letters]


def _vol(
    conn: sqlite3.Connection, label: str, packs: list[Pack],
    *discs: tuple[str, str | None], status: str = "VERIFIED",
    location: str = HOME,
) -> Volume:
    """A volume holding *packs*, with a disc burned on a date at each
    place of *discs*."""
    vol = create_volume(conn, label, generate_uuid(), "TEST_TINY", 1_000_000,
                        status=status, location=location)
    bulk_link_packs(conn, vol.volume_id, [p.pack_id for p in packs])
    for place, date in discs:
        add_volume_copy(conn, vol.volume_id, place, date)
    return vol


def _check(
    conn: sqlite3.Connection, vol: Volume, passed: bool, date: str,
    location: str = HOME, disc_id: int | None = None,
) -> None:
    """A check of a disc of *vol* on *date*, as ``verify`` records it."""
    add_event(conn, vol.volume_id, "VERIFY_PASS" if passed else "VERIFY_FAIL",
              location=location, event_date=f"{date}T10:00:00.000+00:00",
              disc_id=disc_id)


def _disc_ids(conn: sqlite3.Connection, vol: Volume) -> list[int]:
    return [int(r[0]) for r in conn.execute(
        "SELECT id FROM volume_copies WHERE volume_id = ? ORDER BY id",
        (vol.volume_id,))]


def _second_disc(conn: sqlite3.Connection, vol: Volume, date: str) -> int:
    """A second disc of *vol* in service at Home, and its number
    (``add_volume_copy`` would replace the first)."""
    return int(conn.execute(
        "INSERT INTO volume_copies (volume_id, location, status, burn_date) "
        "VALUES (?, ?, 'ACTIVE', ?)", (vol.volume_id, HOME, date),
    ).lastrowid or 0)


def _counts(conn: sqlite3.Connection, location: str | None) -> dict[str, tuple[int, int]]:
    """``{first letter of the pack: (discs, waiting)}``."""
    return {c.pack.sha256[0]: (c.discs, c.waiting)
            for c in pack_copies(conn, location).values()}


class TestCounts:
    def test_two_locations_are_counted_apart(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"), (BANK, "2026-01-02"))
        _vol(cat, "V2", [a], (HOME, "2026-02-01"))
        assert _counts(cat, HOME) == {"a": (2, 0), "b": (1, 0)}
        assert _counts(cat, BANK) == {"a": (1, 0), "b": (1, 0)}
        # With no location, every disc in service counts.
        assert _counts(cat, None) == {"a": (3, 0), "b": (2, 0)}

    def test_a_pack_only_another_location_holds_has_none_here(self, cat) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], (BANK, "2026-01-01"))
        assert _counts(cat, HOME) == {"a": (0, 0)}
        assert copies_histogram(cat, HOME) == {}

    @pytest.mark.parametrize("status", ["DESTROYED", "DEPRECATED"])
    def test_a_disc_out_of_service_is_no_copy(self, cat, status: str) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        gone = _vol(cat, "V2", [a], (HOME, "2026-01-02"))
        cat.execute("UPDATE volume_copies SET status = ? WHERE volume_id = ?",
                    (status, gone.volume_id))
        assert _counts(cat, HOME) == {"a": (1, 0)}

    def test_a_disc_of_a_deprecated_volume_is_no_copy(self, cat) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], (HOME, "2026-01-01"), status="DEPRECATED")
        _vol(cat, "V2", [a], (HOME, "2026-01-02"))
        assert _counts(cat, HOME) == {"a": (1, 0)}

    def test_a_pruned_pack_is_left_out(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        mark_pruned(cat, b.pack_id)
        assert _counts(cat, HOME) == {"a": (1, 0)}
        assert copies_histogram(cat, HOME) == {1: (1, 100)}

    def test_a_volume_waiting_for_the_location_is_counted_apart(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        _vol(cat, "V2", [a, b], status="STAGING")
        assert _counts(cat, HOME) == {"a": (1, 1), "b": (0, 1)}
        assert _counts(cat, BANK) == {"a": (0, 0), "b": (0, 0)}

    def test_a_volume_whose_disc_failed_its_check_is_not_waiting(self, cat) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        bad = _vol(cat, "V2", [a], status="BURNING")
        add_event(cat, bad.volume_id, "VERIFY_FAIL", location=HOME)
        assert _counts(cat, HOME) == {"a": (1, 0)}

    def test_with_no_location_a_volume_with_no_disc_record_is_one(self, cat) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], status="BURNED")
        assert _counts(cat, None) == {"a": (1, 0)}
        assert _counts(cat, HOME) == {"a": (0, 0)}

    def test_a_disc_whose_last_check_failed_is_counted_apart(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        v1 = _vol(cat, "V1", [a, b], (HOME, "2026-01-01"), (BANK, "2026-01-02"))
        _vol(cat, "V2", [a], (HOME, "2026-02-01"))
        at_home, _at_bank = _disc_ids(cat, v1)
        assert packs_only_on_failed(cat, HOME) == 0
        _check(cat, v1, False, "2026-03-01", disc_id=at_home)
        found = {c.pack.sha256[0]: (c.discs, c.failed)
                 for c in pack_copies(cat, HOME).values()}
        assert found == {"a": (2, 1), "b": (1, 1)}
        assert failed_discs(cat) == {at_home}
        assert packs_only_on_failed(cat, HOME) == 1
        assert packs_only_on_failed(cat, BANK) == 0
        assert copies_histogram(cat, HOME) == {1: (1, 100), 2: (1, 100)}
        assert [(d.pack.sha256[0], d.only_on_failed, d.labels_text)
                for d in pack_discs(cat, HOME)] == [
            ("b", True, "V1 (last check failed)"),
            ("a", False, "V1 (last check failed), V2")]

    def test_a_failure_that_names_no_disc(self, cat) -> None:
        """Written before schema v12: about the discs at its location, but
        not one that passed since."""
        [a] = _reg(cat, "a")
        vol = _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        [first] = _disc_ids(cat, vol)
        second = _second_disc(cat, vol, "2026-01-02")
        _check(cat, vol, False, "2026-03-01")
        assert failed_discs(cat) == {first, second}
        _check(cat, vol, True, "2026-03-02", disc_id=second)
        assert failed_discs(cat) == {first}
        [d] = pack_discs(cat, HOME)
        assert d.labels_text == "V1 (2 discs, last check of 1 failed)"
        assert not d.only_on_failed

    def test_a_copy_is_a_disc_for_every_reader(self, cat) -> None:
        """#1335: the readers that count copies agree.  a: one disc, its
        volume linked to it twice; b: two discs of one volume; c: one
        disc each of two volumes.  All at Home, for the readers that ask
        for a location."""
        a, b, c = _reg(cat, "a", "b", "c")
        v1 = _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        bulk_link_packs(cat, v1.volume_id, [a.pack_id])
        v2 = _vol(cat, "V2", [b], (HOME, "2026-01-02"))
        _second_disc(cat, v2, "2026-01-03")
        _vol(cat, "V3", [c], (HOME, "2026-01-04"))
        _vol(cat, "V4", [c], (HOME, "2026-01-05"))
        for location in (HOME, None):
            assert _counts(cat, location) == {
                "a": (1, 0), "b": (2, 0), "c": (2, 0)}
            assert copies_histogram(cat, location) == {
                1: (1, 100), 2: (2, 200)}
        assert {d.pack.sha256[0]: d.copies
                for d in pack_discs(cat, HOME)} == {"a": 1, "b": 2, "c": 2}
        # The report gives no number: under 2 is a, under 3 all of them.
        assert [p.sha256[0] for p in get_redundancy_report(cat, 1)] == []
        assert [p.sha256[0] for p in get_redundancy_report(cat, 2)] == ["a"]
        assert [p.sha256[0] for p in get_redundancy_report(cat, 3)] == [
            "a", "b", "c"]

    def test_the_histogram_and_its_text(self, cat) -> None:
        a, b, c = _reg(cat, "a", "b", "c")
        for n, packs in enumerate(([a, b, c], [a, b], [a], [a]), 1):
            _vol(cat, f"V{n}", packs, (HOME, f"2026-01-0{n}"))
        histogram = copies_histogram(cat, HOME)
        assert histogram == {1: (1, 100), 2: (1, 100), 4: (1, 100)}
        assert copies_text(histogram) == (
            "1 pack on 1 disc, 1 on 2, 1 on 3 or more")
        assert copies_text({1: (3, 9)}) == (
            "3 packs on 1 disc, 0 on 2, 0 on 3 or more")

    def test_the_discs_of_each_pack(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        _vol(cat, "V2", [a], (HOME, "2026-02-01"), (BANK, "2026-02-01"))
        assert [(d.pack.sha256[0], d.copies, d.labels_text)
                for d in pack_discs(cat, HOME)] == [
            ("b", 1, "V1"), ("a", 2, "V1, V2")]
        assert pack_discs(cat, HOME, ["other"]) == []


# --- which packs, in which order ------------------------------------------


@pytest.fixture
def mirror(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path


def _on_disk(mirror: Path, packs: list[Pack]) -> None:
    for p in packs:
        folder = mirror / "data" / p.sha256[:2]
        folder.mkdir(exist_ok=True)
        (folder / p.sha256).write_bytes(b"x" * p.size_bytes)


def _choose(
    conn: sqlite3.Connection, mirror: Path, *volumes: list[Pack],
    location: str | None = HOME, repo_ids: tuple[str, ...] = ("r",),
) -> str:
    """The first letters of the packs chosen for the last of *volumes*,
    with room for all."""
    chooser = ExtraCopyChooser(
        conn, [(packs, 0) for packs in volumes], location=location,
        repo_ids=repo_ids, mirrors={"r": mirror})
    space = MediaSpace(TINY, 0)
    chosen = chooser.choose(space)
    assert chooser.choose(space) == chosen, "a dry run and the stage differ"
    return "".join(p.sha256[0] for p in chosen)


class TestWhichPacks:
    def test_fewest_copies_first(self, cat, mirror) -> None:
        a, b, c, new = _reg(cat, "a", "b", "c", "f")
        _on_disk(mirror, [a, b, c])
        _vol(cat, "V1", [a, b, c], (HOME, "2026-01-01"))
        _vol(cat, "V2", [a, b], (HOME, "2026-02-01"))
        _vol(cat, "V3", [a], (HOME, "2026-02-02"))
        assert _choose(cat, mirror, [new]) == "cba"

    def test_not_a_pack_planned_for_the_last_volume(self, cat, mirror) -> None:
        """#1335: a is on an older disc at Home, so it is a candidate,
        and the volume being filled holds it already."""
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b, new])
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [new]) == "ab"
        assert _choose(cat, mirror, [a, new]) == "b"

    def test_a_pack_only_a_failed_disc_holds_comes_first(self, cat, mirror) -> None:
        a, b, c, new = _reg(cat, "a", "b", "c", "f")
        _on_disk(mirror, [a, b, c])
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        bad = _vol(cat, "V2", [b, c], (HOME, "2026-02-01"))
        _vol(cat, "V3", [c], (HOME, "2026-02-02"))
        assert _choose(cat, mirror, [new]) == "abc"
        # At another location: not about the disc here.
        _check(cat, bad, False, "2026-03-01", location=BANK)
        assert _choose(cat, mirror, [new]) == "abc"
        # b has no good copy now, and c one, as a: a's disc is older.
        [disc] = _disc_ids(cat, bad)
        _check(cat, bad, False, "2026-03-02", disc_id=disc)
        assert _choose(cat, mirror, [new]) == "bac"
        # A later pass clears it.
        _check(cat, bad, True, "2026-03-03", disc_id=disc)
        assert _choose(cat, mirror, [new]) == "abc"

    def test_the_summary_says_how_many_only_failed_discs_held(self, cat, mirror) -> None:
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        bad = _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        _vol(cat, "V2", [b], (HOME, "2026-01-02"))
        _check(cat, bad, False, "2026-03-01", disc_id=_disc_ids(cat, bad)[0])
        chooser = ExtraCopyChooser(
            cat, [([new], 100)], location=HOME, repo_ids=["r"],
            mirrors={"r": mirror})
        assert chooser.summary([a, b]).only_on_failed == 1
        assert ("1 of them were only on discs there whose last check failed. "
                "Once these") in chooser.summary([a, b]).describe()
        assert "last check" not in chooser.summary([b]).describe()

    def test_a_waiting_volume_counts_as_a_copy(self, cat, mirror) -> None:
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        _vol(cat, "V2", [a], status="STAGING")
        assert _choose(cat, mirror, [new]) == "ba"

    def test_then_the_disc_checked_longest_ago(self, cat, mirror) -> None:
        a, b, c, new = _reg(cat, "a", "b", "c", "f")
        _on_disk(mirror, [a, b, c])
        first = _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        _vol(cat, "V2", [b], (HOME, "2026-02-01"))
        _vol(cat, "V3", [c], (HOME, "2026-03-01"))
        assert _choose(cat, mirror, [new]) == "abc"
        cat.execute("UPDATE volume_copies SET last_verified_at = "
                    "'2026-06-01T10:00:00.000+00:00' WHERE volume_id = ?",
                    (first.volume_id,))
        assert _choose(cat, mirror, [new]) == "bca"

    def test_a_disc_with_no_readable_date_counts_as_the_oldest(self, cat, mirror) -> None:
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        undated = _vol(cat, "V2", [b], (HOME, "2026-02-01"))
        cat.execute("UPDATE volume_copies SET burn_date = '' "
                    "WHERE volume_id = ?", (undated.volume_id,))
        assert _choose(cat, mirror, [new]) == "ba"

    def test_then_the_larger_then_the_pack_id(self, cat, mirror) -> None:
        [b], [a, c, new] = _reg(cat, "b", size=900), _reg(cat, "a", "c", "f")
        _on_disk(mirror, [a, b, c])
        _vol(cat, "V1", [c, a, b], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [new]) == "bac"

    def test_packs_of_the_same_stage_come_after_older_discs(self, cat, mirror) -> None:
        a, d, e, new = _reg(cat, "a", "d", "e", "f")
        _on_disk(mirror, [a, d, e])
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [d, e], [new]) == "ade"

    def test_a_same_stage_volume_counts_as_a_copy(self, cat, mirror) -> None:
        """A stage for another location takes packs again that have copies
        elsewhere; with no location they count, and one more is coming."""
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [a], [new], location=None) == "ba"

    def test_a_pack_no_disc_there_holds_is_not_taken(self, cat, mirror) -> None:
        """Only on a waiting volume, only at another location, or on
        nothing: it would be the location's first copy."""
        a, b, c, new = _reg(cat, "a", "b", "c", "f")
        _on_disk(mirror, [a, b, c])
        _vol(cat, "V1", [a], status="STAGING")
        _vol(cat, "V2", [b], (BANK, "2026-01-01"), location=BANK)
        assert _choose(cat, mirror, [new]) == ""

    def test_only_the_repositories_of_the_stage(self, cat, mirror) -> None:
        a, new = _reg(cat, "a", "f")
        _on_disk(mirror, [a])
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [new], repo_ids=("other",)) == ""

    def test_a_pack_missing_or_short_in_the_mirror_is_passed_over(
        self, cat, mirror,
    ) -> None:
        a, b, c, new = _reg(cat, "a", "b", "c", "f")
        _on_disk(mirror, [b, c])
        (mirror / "data" / "bb" / b.sha256).write_bytes(b"short")
        _vol(cat, "V1", [a, b, c], (HOME, "2026-01-01"))
        assert _choose(cat, mirror, [new]) == "c"

    def test_a_pack_on_many_volumes_gets_no_more(self, cat, mirror) -> None:
        """A disc prompt names at most 8 discs of a pack, the newest
        first: more would push the discs of a location off the list."""
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        for n in range(MAX_VOLUMES_OF_A_PACK):
            _vol(cat, f"V{n}", [a, b] if n else [a], (HOME, f"2026-01-0{n + 1}"))
        assert _choose(cat, mirror, [new]) == "b"

    def test_the_summary_counts_the_whole_location(self, cat, mirror) -> None:
        a, b, new = _reg(cat, "a", "b", "f")
        _on_disk(mirror, [a, b])
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"))
        chooser = ExtraCopyChooser(
            cat, [([new], 100)], location=HOME, repo_ids=["r"],
            mirrors={"r": mirror})
        summary = chooser.summary([a])
        assert (summary.on_one_disc_without, summary.on_one_disc) == (3, 2)
        assert summary.total_bytes == 100


def test_the_sentence() -> None:
    packs = tuple(_packs(100, 200))
    assert ExtraCopies(packs, HOME, 2, 5).describe() == (
        "2 pack(s), 300 bytes, that another disc for Home also holds. Once "
        "these discs are burned, 2 pack(s) are on only one disc there, "
        "instead of 5.")
    assert ExtraCopies(packs, None, 0, 0).describe() == (
        "2 pack(s), 300 bytes, that another disc also holds. No pack is on "
        "only one disc in all, with or without them.")


# --- lcsas stage ----------------------------------------------------------

_BOX = """
    [collections.box]
    location = "Bank_Box"
    media_type = "TEST_TINY"
    repos = ["fam"]
    fill_last_volume = true
    """


def _burned(db: Path, location: str = "Bank_Box") -> None:
    """A disc of every waiting volume, burned and kept at *location*."""
    conn = get_connection(db)
    try:
        for vol in list_volumes(conn):
            if vol.status == "STAGING":
                force_status(conn, vol.volume_id, "VERIFIED")
                add_volume_copy(conn, vol.volume_id, location, "2026-01-01")
        conn.commit()
    finally:
        conn.close()


def _sizes_on(db: Path) -> list[list[int]]:
    """The pack sizes on each volume, the oldest volume first."""
    conn = get_connection(db)
    try:
        return [sorted(int(r[0]) for r in conn.execute(
            "SELECT size_bytes FROM volume_packs JOIN packs USING (pack_id) "
            "WHERE volume_id = ?", (v.volume_id,)))
            for v in sorted(list_volumes(conn), key=lambda v: v.volume_id)]
    finally:
        conn.close()


@pytest.fixture
def box(tmp_path: Path) -> tuple[Path, Path]:
    """Packs of 1000 and 2000 bytes on a disc at Bank_Box, and a new pack
    of 3000 bytes in the mirror and the catalog."""
    cfg, db = _setup(tmp_path, _BOX, sizes={"fam": [1000, 2000], "work": []})
    assert _stage(cfg, "--collection", "box") == 0
    assert _sizes_on(db) == [[1000, 2000]]  # nothing to copy yet
    _burned(db)
    sha = _mirror_pack(tmp_path / "mirror" / "fam" / "data", 50, 3000)
    conn = get_connection(db)
    try:
        register_pack(conn, sha256=sha, size_bytes=3000, repo_id="fam")
        conn.commit()
    finally:
        conn.close()
    return cfg, db


def _without_the_new_pack(cfg: Path, db: Path) -> None:
    """Take *box*'s 3000-byte pack out again: every pack of fam is then
    on the disc at Bank_Box."""
    conn = get_connection(db)
    try:
        conn.execute("DELETE FROM packs WHERE size_bytes = 3000")
        conn.commit()
    finally:
        conn.close()
    [path] = [p for p in (cfg.parent / "mirror" / "fam" / "data").rglob("*")
              if p.is_file() and p.stat().st_size == 3000]
    path.unlink()


class TestStage:
    def test_the_last_volume_is_filled(self, box, capsys) -> None:
        cfg, db = box
        capsys.readouterr()
        assert _stage(cfg, "--collection", "box") == 0
        assert _sizes_on(db) == [[1000, 2000], [1000, 2000, 3000]]
        out = capsys.readouterr().out
        assert ", 1 packs + 2 extra copies) on TEST_TINY" in out
        assert ("2 pack(s), 3.0 KB, that another disc for Bank_Box also "
                "holds. Once these discs are burned, 1 pack(s) are on only "
                "one disc there, instead of 3. '--no-fill' stages without "
                "them.") in " ".join(out.split())

    def test_the_volume_records_its_extra_copies(self, box) -> None:
        """They are on the disc, so every record of the volume has them:
        the catalog, the session manifest, the disc's pages and lists."""
        cfg, db = box
        assert _stage(cfg, "--collection", "box") == 0
        conn = get_connection(db)
        try:
            vol = max(list_volumes(conn), key=lambda v: v.volume_id)
        finally:
            conn.close()
        assert vol.used_bytes == 6000
        [tree] = [p for p in (db.parent / "staging").glob(f"*/{vol.label}")
                  if p.is_dir()]
        session = json.loads((tree.parent / "session.json").read_text())
        [entry] = session["volumes"]
        assert (entry["pack_count"], entry["total_data_bytes"]) == (3, 6000)
        assert len([p for p in (tree / "data").rglob("*") if p.is_file()]) == 3
        [listing] = [p for p in tree.glob("metadata/*/LCSAS_PACKS.txt")
                     if "fam" in p.parent.name]
        assert listing.read_text().count(vol.label) >= 3

    def test_a_pack_of_the_volume_is_no_extra_copy_of_it(
        self, box, monkeypatch,
    ) -> None:
        """#1335: the volume has each pack once, though an older disc at
        the location holds the new pack too.  A stage does not plan a
        pack its location has, so that disc is recorded between the plan
        and the fill."""
        cfg, db = box
        real = ExtraCopyChooser.__init__

        def init(self, conn, volumes, **more) -> None:
            [(planned, _bytes)] = volumes
            assert [p.size_bytes for p in planned] == [3000]
            _vol(conn, "OLDER", planned, ("Bank_Box", "2025-01-01"),
                 location="Bank_Box")
            conn.commit()
            real(self, conn, volumes, **more)

        monkeypatch.setattr(ExtraCopyChooser, "__init__", init)
        assert _stage(cfg, "--collection", "box") == 0
        assert _sizes_on(db) == [[1000, 2000], [3000], [1000, 2000, 3000]]
        conn = get_connection(db)
        try:
            vol = max(list_volumes(conn), key=lambda v: v.volume_id)
        finally:
            conn.close()
        assert vol.used_bytes == 6000
        [tree] = [p for p in (db.parent / "staging").glob(f"*/{vol.label}")
                  if p.is_dir()]
        session = json.loads((tree.parent / "session.json").read_text())
        [entry] = session["volumes"]
        assert (entry["pack_count"], entry["total_data_bytes"]) == (3, 6000)
        assert len(set(entry["pack_ids"])) == len(entry["pack_ids"]) == 3
        assert sorted(p.stat().st_size for p in (tree / "data").rglob("*")
                      if p.is_file()) == [1000, 2000, 3000]

    def test_no_fill(self, box, capsys) -> None:
        cfg, db = box
        capsys.readouterr()
        assert _stage(cfg, "--collection", "box", "--no-fill") == 0
        assert _sizes_on(db)[1] == [3000]
        got = capsys.readouterr()
        assert "extra cop" not in (got.out + got.err).lower()

    def test_a_dry_run_says_what_the_stage_does(self, box, capsys) -> None:
        cfg, db = box
        capsys.readouterr()
        assert _stage(cfg, "--collection", "box", "--dry-run") == 0
        out = " ".join(capsys.readouterr().out.split())
        assert "Volume 1: 1 packs, 3,000 bytes" in out  # new packs only
        assert ("[DRY RUN] Extra copies on volume 1: 2 pack(s), 3.0 KB, "
                "that another disc for Bank_Box also holds.") in out
        assert len(_sizes_on(db)) == 1

    def test_nothing_new_is_still_nothing_to_stage(self, tmp_path, capsys) -> None:
        cfg, db = _setup(tmp_path, _BOX, sizes={"fam": [1000], "work": []})
        assert _stage(cfg, "--collection", "box") == 0
        _burned(db)
        assert _stage(cfg, "--collection", "box") == 0
        assert "No packs need staging" in capsys.readouterr().out
        assert len(_sizes_on(db)) == 1

    def test_the_minimum_fill_looks_at_the_new_packs(self, box, capsys) -> None:
        """An almost empty volume is not staged because it could be
        filled with extra copies."""
        cfg, db = box
        assert _stage(cfg, "--collection", "box", "--min-fill", "50") == 0
        out = capsys.readouterr().out
        assert "Nothing staged" in out and "Extra copies" not in out
        assert len(_sizes_on(db)) == 1

    def test_only_the_last_volume_is_filled(self, tmp_path) -> None:
        # Two to a volume: 40% of the pack space of an archive with no
        # mirror, more than the space beside the two mirrors here.
        big = tiny_pack_space() * 40 // 100
        cfg, db = _setup(tmp_path, _BOX, sizes={"fam": [1000], "work": []})
        assert _stage(cfg, "--collection", "box") == 0
        _burned(db)
        for i in range(3):
            _mirror_pack(tmp_path / "mirror" / "fam" / "data", 60 + i, big + i)
        assert _stage(cfg, "--collection", "box") == 0
        _old, first, last = _sizes_on(db)
        assert 1000 not in first
        assert 1000 in last

    def test_the_last_volume_of_a_round_is_filled(self, tmp_path) -> None:
        """``--max-volumes``: the last volume staged is the one filled."""
        big = tiny_pack_space() * 70 // 100
        cfg, db = _setup(tmp_path, _BOX, sizes={"fam": [1000], "work": []})
        assert _stage(cfg, "--collection", "box") == 0
        _burned(db)
        for i in range(2):
            _mirror_pack(tmp_path / "mirror" / "fam" / "data", 60 + i, big + i)
        assert _stage(cfg, "--collection", "box", "--max-volumes", "1") == 0
        assert len(_sizes_on(db)) == 2
        assert 1000 in _sizes_on(db)[1]

    def test_a_retired_repository_gets_none(self, box) -> None:
        """All its packs are on a disc: a stage refuses a retired
        repository with a pack on none."""
        cfg, db = box
        _without_the_new_pack(cfg, db)
        conn = get_connection(db)
        try:
            set_repo_status(conn, "fam", "retired")
            conn.commit()
        finally:
            conn.close()
        _mirror_pack(cfg.parent / "mirror" / "work" / "data", 70, 4000)
        assert _stage(cfg, "--media-type", "TEST_TINY", "--fill") == 0
        assert _sizes_on(db)[1] == [4000]

    def test_a_repository_that_fails_the_preflight_gets_none(
        self, box, capsys, monkeypatch,
    ) -> None:
        """fam has only extra copies on the volume: what refuses a stage
        of its new packs leaves them out, with one line."""
        from lcsas.burn.format_preflight import FormatDriftError
        from lcsas.burn.orchestrator import BurnOrchestrator

        cfg, db = box
        _without_the_new_pack(cfg, db)
        _mirror_pack(cfg.parent / "mirror" / "work" / "data", 70, 4000)
        asked: list[tuple[list[str], list[int]]] = []

        def preflight(
            self, repo_ids: list[str], planned: Iterable[Pack] = (),
        ) -> None:
            asked.append((repo_ids, [p.size_bytes for p in planned]))
            if "fam" in repo_ids:
                raise FormatDriftError("the password does not open it.\nmore")

        monkeypatch.setattr(BurnOrchestrator, "_format_preflight", preflight)
        capsys.readouterr()
        assert _stage(cfg, "--media-type", "TEST_TINY", "--fill",
                      "--for-location", "Bank_Box") == 0
        assert _sizes_on(db)[1] == [4000]
        assert asked == [(["work"], [4000]), (["fam"], [])]
        got = capsys.readouterr()
        assert ("WARNING: no extra copies of repository 'fam' on the last "
                "volume: the password does not open it.\n") in got.err
        assert "Extra copies on" not in got.out

    def test_a_damaged_extra_copy_is_left_out_and_named(self, box, capsys) -> None:
        """Damage in a pack the stage did not need never fails it."""
        cfg, db = box
        [bad] = [p for p in (cfg.parent / "mirror" / "fam" / "data").rglob("*")
                 if p.is_file() and p.stat().st_size == 2000]
        bad.write_bytes(b"Z" * 2000)
        capsys.readouterr()
        assert _stage(cfg, "--collection", "box") == 0
        assert _sizes_on(db)[1] == [1000, 3000]
        got = capsys.readouterr()
        assert "gets no extra copy of them" in got.err
        [row] = [ln for ln in got.err.splitlines()
                 if ln.startswith("  ") and bad.name in ln]
        assert "(on T_TEST_TINY_" in row
        assert " + 1 extra copy) on TEST_TINY" in got.out
        # The mirror's file is as it was: only the staged link went.
        assert bad.read_bytes() == b"Z" * 2000
        # The label holds the year of the stage.
        [kept] = (db.parent / "staging").glob(f"*/*/data/*/{bad.name}")
        assert re.fullmatch(r"T_TEST_TINY_\d{4}_0001", kept.parents[2].name)

    def test_no_room_in_the_staging_area_drops_them(
        self, box, capsys, monkeypatch,
    ) -> None:
        """The stage has room only without them: it goes on, and says so."""
        from lcsas.burn.orchestrator import BurnOrchestrator

        cfg, db = box
        real = BurnOrchestrator._staging_space_needed
        need: list[int] = []

        def seen(self, plans, media):
            got = real(self, plans, media)
            need.append(got[0])
            return got

        monkeypatch.setattr(BurnOrchestrator, "_staging_space_needed", seen)
        assert _stage(cfg, "--collection", "box", "--no-fill", "--dry-run") == 0
        without = need[-1]
        monkeypatch.setattr(shutil, "disk_usage",
                            lambda _p: _Usage(10**12, 0, without))
        capsys.readouterr()
        assert _stage(cfg, "--collection", "box") == 0
        assert _sizes_on(db)[1] == [3000]
        assert "No extra copies on the last volume" in capsys.readouterr().err

    def test_the_order_is_the_same_each_time(self, tmp_path) -> None:
        runs = []
        for name in ("one", "two"):
            root = tmp_path / name
            root.mkdir()
            cfg, db = _setup(root, _BOX, sizes={
                "fam": [100_000 + i for i in range(6)], "work": []})
            assert _stage(cfg, "--collection", "box") == 0
            _burned(db)
            _mirror_pack(root / "mirror" / "fam" / "data", 50, 200_000)
            assert _stage(cfg, "--collection", "box") == 0
            runs.append(_sizes_on(db))
        assert runs[0] == runs[1]


# --- settings -------------------------------------------------------------


class TestSettings:
    def test_on_unless_switched_off(self, tmp_path) -> None:
        cfg, _db = _setup(tmp_path)
        assert load_config(cfg).fill_last_volume is False  # as _setup writes
        cfg.write_text(cfg.read_text().replace(
            "fill_last_volume = false\n", ""))
        assert load_config(cfg).fill_last_volume is True

    @pytest.mark.parametrize(("key", "value"), [
        ("", None), ("fill_last_volume = true\n", True),
        ("fill_last_volume = false\n", False)])
    def test_a_collection_has_its_own(self, tmp_path, key, value) -> None:
        cfg, _db = _setup(tmp_path, _BOX.replace(
            "    fill_last_volume = true\n", f"    {key}" if key else ""))
        assert load_config(cfg).collections["box"].fill_last_volume is value

    @pytest.mark.parametrize("where", ["defaults", "collections.box"])
    def test_it_must_be_true_or_false(self, tmp_path, capsys, where) -> None:
        cfg, _db = _setup(tmp_path, _BOX)
        text = cfg.read_text()
        old = ("fill_last_volume = false" if where == "defaults"
               else "fill_last_volume = true")
        assert text.count(old) == 1
        cfg.write_text(text.replace(old, 'fill_last_volume = "yes"'))
        assert main(["--config", str(cfg), "config", "check"]) == 1
        assert (f"[{where}] fill_last_volume must be true or false without "
                "quotes") in capsys.readouterr().err

    @pytest.mark.parametrize(("argv", "own", "default", "expect"), [
        ([], None, True, True), ([], None, False, False),
        ([], False, True, False), ([], True, False, True),
        (["--fill"], False, False, True), (["--no-fill"], True, True, False),
    ])
    def test_the_flag_then_the_collection_then_the_defaults(
        self, tmp_path, argv, own, default, expect,
    ) -> None:
        from dataclasses import replace

        from lcsas.cli.commands.stage import _stage_again_command, _stage_fill
        from lcsas.cli.parser import build_parser

        cfg, _db = _setup(tmp_path, _BOX)
        config = replace(load_config(cfg), fill_last_volume=default)
        box = replace(config.collections["box"], fill_last_volume=own)
        args = build_parser().parse_args(["stage", *argv])
        assert _stage_fill(args, config, box) is expect
        assert _stage_again_command(args, box) == " ".join(
            ["lcsas stage --collection box", *argv])


# --- what else reads volume_packs -----------------------------------------


class TestOtherReaders:
    def test_deleted_volumes_give_back_no_extra_copy(self, cat) -> None:
        a, b, c = _reg(cat, "a", "b", "c")
        _vol(cat, "V1", [a], (HOME, "2026-01-01"))
        v2 = _vol(cat, "V2", [b], status="STAGING")
        v3 = _vol(cat, "V3", [a, b, c], status="STAGING")
        assert packs_released(cat, [v3.volume_id]) == (1, 100)
        assert packs_released(cat, [v2.volume_id]) == (0, 0)
        assert packs_released(cat, [v2.volume_id, v3.volume_id]) == (2, 200)
        assert packs_released(cat, []) == (0, 0)

    def test_a_pack_another_location_holds_is_given_back(self, cat) -> None:
        [a] = _reg(cat, "a")
        _vol(cat, "V1", [a], (BANK, "2026-01-01"), location=BANK)
        v2 = _vol(cat, "V2", [a], status="STAGING")
        assert packs_released(cat, [v2.volume_id]) == (1, 100)

    def test_a_pack_on_two_waiting_volumes_is_one_that_lacks(self, cat) -> None:
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V1", [a], status="STAGING")
        _vol(cat, "V2", [a, b], status="STAGING")
        assert [(label, n) for label, _s, n in
                waiting_volumes_for_location(cat, HOME)] == [
            ("V1", 1), ("V2", 2)]
        assert waiting_pack_count(cat, HOME) == 2

    def test_a_pick_list_names_no_disc_of_extra_copies(self, cat) -> None:
        """V2 is verified, so it is preferred for the pack it shares with
        V1; V1 is needed anyway and holds both."""
        a, b, c = _reg(cat, "a", "b", "c")
        _vol(cat, "V1", [a, b], (HOME, "2026-01-01"), status="BURNED")
        _vol(cat, "V2", [a, c], (HOME, "2026-02-01"))
        shas = [a.sha256, b.sha256]
        picked = get_pick_list_with_alternates(cat, shas)
        assert {p["primary_label"] for p in picked.values()} == {"V1"}
        assert picked[a.sha256]["alternates"] == ["V2"]

    def test_a_pick_list_is_no_longer_than_without_extra_copies(self, cat) -> None:
        """Labels that sort before the original disc's took a pack each."""
        a, b = _reg(cat, "a", "b")
        _vol(cat, "V9", [a, b], (HOME, "2026-01-01"))
        _vol(cat, "V1", [a], (HOME, "2026-02-01"))
        _vol(cat, "V2", [b], (HOME, "2026-03-01"))
        shas = [a.sha256, b.sha256]
        picked = get_pick_list_with_alternates(cat, shas)
        assert {p["primary_label"] for p in picked.values()} == {"V9"}

    def test_the_reserve_counts_the_labels_of_many_copies(self, cat, tmp_path) -> None:
        """A line of the pack list has room for two labels; the rest are
        measured."""
        [a] = _reg(cat, "a")
        for n in range(5):
            _vol(cat, f"LABEL_{n}", [])
        def size() -> int:
            return measure_disc_metadata(
                cat, {"r": tmp_path}, pack_count=0, volume_count=1).repositories
        before = size()
        for vol in list_volumes(cat):
            bulk_link_packs(cat, vol.volume_id, [a.pack_id])
        assert size() - before == 3 * (len("LABEL_0") + 1)


# --- lcsas location -------------------------------------------------------


@pytest.fixture
def two_copies(box, capsys) -> Iterator[tuple[Path, Path]]:
    cfg, db = box
    assert _stage(cfg, "--collection", "box") == 0
    _burned(db)
    capsys.readouterr()
    yield cfg, db


class TestLocation:
    def test_list(self, two_copies, capsys) -> None:
        cfg, _db = two_copies
        assert main(["--config", str(cfg), "location", "list"]) == 0
        assert ("Bank_Box 2 volumes, 3 packs, all current copies: 1 pack on "
                "1 disc, 2 on 2, 0 on 3 or more") in " ".join(
            capsys.readouterr().out.split())

    def test_copies(self, two_copies, capsys) -> None:
        cfg, _db = two_copies
        assert main(["--config", str(cfg), "location", "copies",
                     "Bank_Box"]) == 0
        out = capsys.readouterr().out
        assert "on 1 disc(s): 1 pack(s), 3.0 KB" in out
        assert "on 2 disc(s): 2 pack(s), 3.0 KB" in out
        assert ("fam: cannot tell how many copies its packs have: the config "
                "has no password_file for it.") in out
        assert "PACK " not in out

    def test_a_disc_whose_last_check_failed(self, two_copies, capsys) -> None:
        """The newest disc failed: its new pack is on no good disc."""
        cfg, db = two_copies
        base = ["--config", str(cfg), "location"]
        assert main([*base, "list"]) == 0
        assert main([*base, "copies", "Bank_Box"]) == 0
        assert "check failed" not in capsys.readouterr().out
        conn = get_connection(db)
        try:
            newest = max(list_volumes(conn), key=lambda v: v.volume_id)
            _check(conn, newest, False, "2026-04-01", location="Bank_Box",
                   disc_id=_disc_ids(conn, newest)[0])
        finally:
            conn.close()
        assert main([*base, "list"]) == 0
        assert ("copies: 1 pack on 1 disc, 2 on 2, 0 on 3 or more 1 pack(s) "
                "only on discs whose last check failed") in " ".join(
            capsys.readouterr().out.split())
        assert main([*base, "copies", "Bank_Box", "--packs"]) == 0
        out = capsys.readouterr().out
        assert ("  1 pack(s) only on discs whose last check failed: "
                f"{newest.label}\n") in out
        assert "on 1 disc(s): 1 pack(s)" in out
        assert out.count(f"{newest.label} (last check failed)") == 3

    def test_copies_packs_and_max(self, two_copies, capsys) -> None:
        cfg, _db = two_copies
        assert main(["--config", str(cfg), "location", "copies", "Bank_Box",
                     "--packs"]) == 0
        rows = capsys.readouterr().out.split("DISCS\n")[1].splitlines()
        assert len(rows) == 3
        assert rows[0].split()[1:5] == ["fam", "3.0", "KB", "1"]
        for row in rows[1:]:  # an extra copy: two discs hold it
            assert row.split()[4] == "2"
            assert row.count("T_TEST_TINY") == 2
        assert main(["--config", str(cfg), "location", "copies", "Bank_Box",
                     "--packs", "--max", "1"]) == 0
        rows = capsys.readouterr().out.split("DISCS\n")[1].splitlines()
        assert len(rows) == 1

    def test_copies_refusals(self, two_copies, capsys) -> None:
        cfg, _db = two_copies
        base = ["--config", str(cfg), "location", "copies"]
        assert main([*base, "Nowhere"]) == 1
        assert "See `lcsas location list`" in capsys.readouterr().err
        assert main([*base, "Bank_Box", "--max", "0"]) == 2
        assert "--max must be 1 or more" in capsys.readouterr().err

    def test_copies_of_one_repository(self, two_copies, capsys) -> None:
        cfg, _db = two_copies
        assert main(["--config", str(cfg), "location", "copies", "Bank_Box",
                     "--repo", "work"]) == 0
        assert ("No disc in service at Bank_Box holds a pack of repository "
                "'work'.") in capsys.readouterr().out

    @pytest.mark.parametrize(("needs", "unreadable", "expect"), [
        ("12", (), "every pack of its newest backup (ffffffff, "
                   "2026-05-01T00:00) is on at least 1 disc(s) there."),
        ("2", (), "is on at least 2 disc(s) there."),
        ("12x", (), "1 of the 3 pack(s) of its newest backup (ffffffff, "
                    "2026-05-01T00:00) are on no disc there."),
        ("1", ("?x",), "part of that backup cannot be read in the mirror."),
    ])
    def test_the_newest_backup(
        self, tmp_path, monkeypatch, needs, unreadable, expect,
    ) -> None:
        """The fewest copies of any pack of the newest snapshot: the last
        of the walk."""
        from lcsas.cli.commands import location
        from lcsas.packs import snapshot_coverage as sc

        cfg, db = _setup(tmp_path, _BOX)
        key = tmp_path / "pw"
        key.write_text("x\n")
        cfg.write_text(cfg.read_text().replace(
            "[repos.work]", f'password_file = "{key}"\n[repos.work]', 1))

        def snap(sid: str, packs: str, bad: tuple[str, ...]) -> sc.SnapshotPacks:
            return sc.SnapshotPacks(
                snapshot_id=sid * 64, time="2026-05-01T00:00:00Z",
                packs=frozenset(packs), unreadable=frozenset(bad))

        monkeypatch.setattr(sc, "snapshot_packs", lambda _m, _p: [
            snap("a", "zz", ()), snap("f", needs, unreadable)])
        conn = get_connection(db)
        try:
            assert expect in location._newest_backup_copies(
                conn, load_config(cfg), "fam", "Bank_Box", {"1": 1, "2": 2})
        finally:
            conn.close()
