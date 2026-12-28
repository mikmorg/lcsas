"""#1302: the packs of one repository are kept together on few volumes.

The packs of all repositories were sorted by size alone, so every disc
held some of each, and a restore of the smallest needed nearly every
disc.  Kept together, they may never cost a disc more than that plan.
"""

from __future__ import annotations

import logging
import random

import pytest

from lcsas.burn.planning import MediaSpace, VolumePlan, plan_volumes
from lcsas.config.media import MediaType
from lcsas.db.models import Pack
from lcsas.exceptions import InputError
from lcsas.staging.metadata import DiscMetadataSize, pack_disc_bytes

RESERVE = 60_000_000
M100, M25 = MediaType.MDISC100, MediaType.MDISC25
MB, GB = 10**6, 10**9

_NO_METADATA = DiscMetadataSize(
    catalog=0, repositories=0, tools=0, texts=0, iso_overhead=0)


def _packs(rnd: random.Random, **totals: int) -> list[Pack]:
    """Packs of about 128 MB, one in ten smaller, for each repository,
    up to its total; in no order."""
    packs: list[Pack] = []
    for repo, total in totals.items():
        while total > 0:
            size = int(128 * MB * (rnd.uniform(0.95, 1.1) if rnd.random() < 0.9
                                   else rnd.uniform(0.01, 1)))
            packs.append(Pack(
                pack_id=len(packs) + 1, sha256=f"{rnd.getrandbits(256):064x}",
                size_bytes=size, repo_id=repo, is_pruned=False, created_at=""))
            total -= size
    rnd.shuffle(packs)
    return packs


def _plan(packs: list[Pack], media: MediaType = M25,
          smaller: tuple[MediaType, ...] = (), **kwargs: float) -> VolumePlan:
    return plan_volumes(
        packs, media, reserve=RESERVE, measured=_NO_METADATA,
        configured_bytes=RESERVE,
        smaller=[MediaSpace(m, RESERVE) for m in smaller],
        min_fill_pct=kwargs.get("min_fill_pct", 0.0))


def _by_size_alone(packs: list[Pack]) -> list[Pack]:
    """The same packs as one repository's: sorted by size alone."""
    return [Pack(p.pack_id, p.sha256, p.size_bytes, "one", p.is_pruned,
                 p.created_at) for p in packs]


def _discs_of(plan: VolumePlan, repo: str) -> int:
    return sum(any(p.repo_id == repo for p in packs)
               for packs, _bytes in plan.volumes)


def test_each_of_three_repositories_is_on_few_volumes() -> None:
    packs = _packs(random.Random(1), big=150 * GB, small=5 * GB, mid=45 * GB)
    plan = _plan(packs)
    assert len(plan.volumes) == 10
    assert _discs_of(plan, "small") == 1
    assert _discs_of(plan, "mid") <= 3 + 1
    assert _discs_of(plan, "big") <= 8 + 1
    # The smallest first: its backup is whole after the first disc.
    assert {p.repo_id for p in plan.volumes[0][0]} == {"small", "mid"}


@pytest.mark.parametrize("seed", range(20))
def test_it_never_costs_a_disc(seed: int) -> None:
    """Against the packs sorted by size alone: no more volumes, no larger
    last disc, every pack once, no volume too full."""
    rnd = random.Random(seed)
    packs = _packs(rnd, **{
        f"r{n}": rnd.choice([2, 20, 90]) * GB for n in range(rnd.randrange(2, 5))})
    main, smaller = rnd.choice([(M25, ()), (M100, (MediaType.MDISC50, M25))])
    plan = _plan(packs, main, smaller)
    alone = _plan(_by_size_alone(packs), main, smaller)
    assert len(plan.volumes) <= len(alone.volumes)
    space = MediaSpace(main, RESERVE)
    assert (plan.media(space)[-1].media_type.capacity_bytes
            <= alone.media(space)[-1].media_type.capacity_bytes)
    assert sorted(p.sha256 for v, _b in plan.volumes for p in v) == \
        sorted(p.sha256 for p in packs)
    assert all(on.holds(v) for (v, _b), on in
               zip(plan.volumes, plan.media(space), strict=True))


def test_large_packs_kept_together_only_when_it_costs_no_disc() -> None:
    """Two packs of 60% of a volume and two of 40%: kept together they
    make three volumes, mixed they fill two."""
    room = M25.usable_bytes - RESERVE
    sizes = [("a", 60), ("a", 60), ("b", 40), ("b", 40)]
    packs = [Pack(n, f"{n:064x}", room * pct // 100 - 10**5, repo, False, "")
             for n, (repo, pct) in enumerate(sizes, 1)]
    assert sum(pack_disc_bytes(p.size_bytes) for p in packs[1:3]) <= room
    plan = _plan(packs)
    assert [{p.repo_id for p in v} for v, _b in plan.volumes] == [
        {"a", "b"}, {"a", "b"}]


    # With a minimum fill the third volume would wait, and two discs that
    # are not full would be burned: no more discs, but not as good.
    plan = _plan(packs, min_fill_pct=70)
    assert plan.underfilled is None
    assert [len(v) for v, _b in plan.volumes] == [2, 2]


@pytest.mark.parametrize("seed", range(20))
def test_a_minimum_fill_leaves_no_more_waiting(seed: int) -> None:
    rnd = random.Random(seed)
    packs = _packs(rnd, a=30 * GB, b=70 * GB, c=rnd.randrange(5, 60) * GB)
    plan = _plan(packs, min_fill_pct=80)
    alone = _plan(_by_size_alone(packs), min_fill_pct=80)
    assert len(plan.volumes) == len(alone.volumes)
    assert (plan.underfilled is None) == (alone.underfilled is None)
    staged, most = (sum(b for _v, b in p.volumes) for p in (plan, alone))
    assert staged >= 0.99 * most


def test_a_last_volume_that_waits_is_not_made_fuller_to_be_burned() -> None:
    """One full volume and a tail that waits for more data must not
    become two half-full discs."""
    room = M25.usable_bytes - RESERVE
    packs = [Pack(n, f"{n:064x}", int(room * share), repo, False, "")
             for n, (repo, share) in enumerate(
                 [("big", 0.62), ("small", 0.37), ("big", 0.06),
                  ("small", 0.06)], 1)]
    assert len(_plan(packs).volumes) == 2
    plan = _plan(packs, min_fill_pct=50)
    assert len(plan.volumes) == 1
    assert plan.underfilled is not None
    assert plan.underfilled.pack_count == 2


def test_the_same_packs_give_the_same_volumes_in_any_order() -> None:
    packs = _packs(random.Random(3), one=30 * GB, two=30 * GB, three=9 * GB)
    want = [{p.sha256 for p in v} for v, _b in _plan(packs).volumes]
    for seed in range(5):
        random.Random(seed).shuffle(packs)
        plan = _plan(packs)
        assert [{p.sha256 for p in v} for v, _b in plan.volumes] == want


def test_a_pack_too_large_is_said_once(caplog: pytest.LogCaptureFixture) -> None:
    """#1225: it was logged again for each volume planned."""
    packs = _packs(random.Random(4), one=50 * GB, two=30 * GB)
    packs.append(Pack(9999, "f" * 64, M25.usable_bytes, "one", False, ""))
    with (caplog.at_level(logging.ERROR, logger="lcsas"),
          pytest.raises(InputError, match="1 pack.s. exceed MDISC25 usable")):
        _plan(packs)
    assert len(caplog.records) == 1
