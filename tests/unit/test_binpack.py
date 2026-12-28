"""Tests for the bin packing algorithm."""

from __future__ import annotations

import random

import pytest

from lcsas.binpack.algorithm import (
    Item,
    estimate_volumes_needed,
    fill_volumes,
    log_unfit,
)
from lcsas.config.media import MediaType


def first_fit_decreasing(
    items: list[Item], capacity: int, reserved: int = 0,
) -> tuple[list[Item], list[Item]]:
    """The first volume of *items*, and what is left for the others."""
    log_unfit(items, capacity, reserved)
    volumes, too_large = fill_volumes([items], capacity, reserved)
    first, *others = volumes or [[]]
    return first, [*too_large, *(item for vol in others for item in vol)]


def _one_volume_at_a_time(
    items: list[Item], capacity: int, reserved: int,
) -> list[list[Item]]:
    """The algorithm before #1225: all that is left is sorted and read
    again for each volume."""
    volumes: list[list[Item]] = []
    while items:
        volume: list[Item] = []
        rest: list[Item] = []
        fill = 0
        for item in sorted(items, key=lambda x: (-x[1], x[0])):
            if fill + item[1] <= capacity - reserved:
                volume.append(item)
                fill += item[1]
            else:
                rest.append(item)
        if not volume:
            break
        volumes.append(volume)
        items = rest
    return volumes


class TestFirstFitDecreasing:
    def test_empty_list(self):
        selected, remaining = first_fit_decreasing([], capacity=1000)
        assert selected == []
        assert remaining == []

    def test_single_item_fits(self):
        items = [("a", 500)]
        selected, remaining = first_fit_decreasing(items, capacity=1000)
        assert selected == [("a", 500)]
        assert remaining == []

    def test_single_item_too_large(self):
        items = [("a", 2000)]
        selected, remaining = first_fit_decreasing(items, capacity=1000)
        assert selected == []
        assert remaining == [("a", 2000)]

    def test_exact_fit(self):
        items = [("a", 500), ("b", 500)]
        selected, remaining = first_fit_decreasing(items, capacity=1000)
        assert len(selected) == 2
        assert remaining == []

    def test_sorts_largest_first(self):
        items = [("small", 100), ("big", 900), ("med", 500)]
        selected, remaining = first_fit_decreasing(items, capacity=1000)
        # Should pick big (900) + small (100) = 1000
        selected_ids = {s[0] for s in selected}
        assert "big" in selected_ids
        assert "small" in selected_ids

    def test_reserved_space(self):
        items = [("a", 800)]
        selected, remaining = first_fit_decreasing(items, capacity=1000, reserved=300)
        # Usable = 700, item is 800 -> doesn't fit
        assert selected == []
        assert remaining == [("a", 800)]

    def test_many_small_items(self):
        items = [(f"p{i}", 10) for i in range(100)]
        selected, remaining = first_fit_decreasing(items, capacity=500)
        total = sum(s for _, s in selected)
        assert total <= 500
        assert len(selected) == 50

    def test_test_tiny_capacity(self):
        """Simulate packing into TEST_TINY (2 MB) media."""
        capacity = 2_097_152
        items = [(f"pack_{i}", 100_000) for i in range(30)]
        selected, remaining = first_fit_decreasing(items, capacity=capacity)
        total = sum(s for _, s in selected)
        assert total <= capacity
        assert len(selected) == 20  # 20 * 100KB = 2MB
        assert len(remaining) == 10

    def test_zero_capacity(self):
        items = [("a", 1)]
        selected, remaining = first_fit_decreasing(items, capacity=0)
        assert selected == []
        assert remaining == [("a", 1)]

    def test_oversized_item_emits_error(self, caplog):
        """When the largest item exceeds usable capacity, an ERROR is logged."""
        import logging

        items = [("huge_pack", 2_000_000), ("small", 100)]
        with caplog.at_level(logging.ERROR, logger="lcsas.binpack.algorithm"):
            selected, remaining = first_fit_decreasing(items, capacity=1_000_000)

        # Only the oversized pack ends up in remaining; small fits
        selected_ids = {i[0] for i in selected}
        remaining_ids = {i[0] for i in remaining}
        assert "huge_pack" in remaining_ids
        assert "small" in selected_ids
        assert any("huge_pack" in r.message for r in caplog.records)
        assert any(r.levelno == logging.ERROR for r in caplog.records)


class TestFillVolumes:
    @pytest.mark.parametrize("seed", range(60))
    def test_one_set_gives_the_volumes_of_the_old_algorithm(self, seed):
        """#1225: faster, and the same volumes in the same order."""
        rnd = random.Random(seed)
        sizes = [0, 1, 7, 250, 251, *(rnd.randrange(400) for _ in range(9))]
        items = [(f"{rnd.getrandbits(32):08x}{n}", rnd.choice(sizes))
                 for n in range(rnd.randrange(120))]
        capacity, reserved = 300, rnd.choice([0, 20])
        volumes, too_large = fill_volumes([items], capacity, reserved)
        assert volumes == _one_volume_at_a_time(items, capacity, reserved)
        assert sorted(i for v in [*volumes, too_large] for i in v) == \
            sorted(items)

    def test_the_items_are_not_read_again_for_each_volume(self):
        """#1225: 20,000 packs on 100 volumes: each is looked at a few
        times, not once for each volume."""
        looks = 0

        class Size(int):
            def __neg__(self) -> int:
                nonlocal looks
                looks += 1
                return -int(self)

            def __le__(self, other: int) -> bool:
                nonlocal looks
                looks += 1
                return int(self) <= int(other)

        rnd = random.Random(1)
        items = [(f"{n:05}", Size(rnd.randrange(900, 1100)))
                 for n in range(20_000)]
        volumes, _too_large = fill_volumes([items], 200_000)
        assert len(volumes) in (100, 101)
        assert looks < 10 * len(items)

    def test_one_set_after_another(self):
        """#1302: each set's items together, the space left free, or
        filled from the last set."""
        sets = [[("a1", 60), ("a2", 60)], [("b1", 50), ("b2", 30)],
                [("c1", 80), ("c2", 70), ("c3", 10)]]
        volumes, too_large = fill_volumes(sets, 100, top_up=False)
        assert [[i for i, _s in v] for v in volumes] == [
            ["a1"], ["a2", "b2"], ["b1", "c3"], ["c1"], ["c2"]]
        assert too_large == []
        volumes, _none = fill_volumes(sets, 100, top_up=True)
        assert [[i for i, _s in v] for v in volumes] == [
            ["a1", "c3", "b2"], ["a2"], ["b1"], ["c1"], ["c2"]]


class TestEstimateVolumes:
    def test_zero_data(self):
        assert estimate_volumes_needed(0, 1000) == 0

    def test_fits_in_one(self):
        assert estimate_volumes_needed(500, 1000) == 1

    def test_needs_two(self):
        assert estimate_volumes_needed(1500, 1000) == 2

    def test_exact_boundary(self):
        assert estimate_volumes_needed(1000, 1000) == 1

    def test_with_ecc_overhead(self):
        # 1000 capacity, 20% ECC -> 800 usable
        assert estimate_volumes_needed(1600, 1000, ecc_overhead_pct=20) == 2

    def test_with_reserved(self):
        # 1000 capacity, 200 reserved -> 800 usable
        assert estimate_volumes_needed(1600, 1000, reserved=200) == 2

    def test_invalid_usable(self):
        with pytest.raises(ValueError, match="No usable capacity"):
            estimate_volumes_needed(100, 100, reserved=200)


class TestBinpackEdgeCases:
    def test_zero_size_items(self):
        """Zero-byte items should fit (they take no space)."""
        items = [("a", 0), ("b", 0), ("c", 0)]
        selected, remaining = first_fit_decreasing(items, capacity=100)
        assert len(selected) == 3
        assert remaining == []

    def test_single_item_exact_fit(self):
        """One item exactly equal to usable capacity."""
        items = [("a", 100)]
        selected, remaining = first_fit_decreasing(items, capacity=100, reserved=0)
        assert len(selected) == 1

    def test_single_item_with_reserved_exact(self):
        """Item fits exactly after reserved space."""
        items = [("a", 80)]
        selected, remaining = first_fit_decreasing(items, capacity=100, reserved=20)
        assert len(selected) == 1

    def test_all_items_too_large(self):
        """All items exceed capacity → none selected."""
        items = [("a", 200), ("b", 300)]
        selected, remaining = first_fit_decreasing(items, capacity=100, reserved=0)
        assert selected == []
        assert len(remaining) == 2

    def test_estimate_volumes_needed_zero_bytes(self):
        est = estimate_volumes_needed(0, MediaType.TEST_TINY.capacity_bytes)
        assert est == 0

    def test_estimate_volumes_needed_exact_fit(self):
        mt = MediaType.TEST_TINY
        est = estimate_volumes_needed(
            mt.usable_bytes, mt.capacity_bytes,
            ecc_overhead_pct=mt.ecc_overhead_pct,
        )
        assert est == 1
