"""Extra copies on the last volume of a stage (#1322).

The last volume is usually part full, and the rest of its disc would be
burned blank.  It is filled with further copies of packs that the
stage's location already has, so that one bad disc there costs less.

This module chooses them.  It reads the catalog
(:mod:`lcsas.db.pack_copies`) and asks the mirrors for each file's size;
what fits is :func:`lcsas.burn.planning.extra_copies`.  A stage's dry run
and its real run choose through it, so both make the same choice.

The rules:

- Only packs of the repositories the stage takes, none retired, none
  pruned, with their file in the mirror at its recorded size.
- Only packs that a disc in service at the location holds, or another
  volume of the same stage.  A pack that is only on a volume waiting to
  be burned is not taken: it would be the location's first copy, which
  the stage's own checks decide (#642, #946).
- Fewest copies at the location first; a volume waiting to be burned
  for it, and the stage's other volumes, count as copies.  A disc whose
  newest check failed (:func:`lcsas.db.disc_failures.failed_discs`) does
  not: a pack that only such discs hold has none, and comes first.  The
  copy is made from the mirror, so it is good.  Then the pack
  whose best disc there was read back, or burned, longest ago; the packs
  of the same stage come after those, as their discs are the newest.
  Then the larger pack, then the pack ID.
- None that is on :data:`MAX_VOLUMES_OF_A_PACK` volumes already.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from lcsas.burn.planning import MediaSpace, PlannedVolume, extra_copies
from lcsas.config.media import human_bytes
from lcsas.db.models import Pack
from lcsas.db.pack_copies import pack_copies
from lcsas.utils.pack_layout import find_pack_file

#: A pack on this many volumes gets no extra copy.  A disc prompt names at
#: most 8 discs for a pack, the newest volumes first, at any location
#: (recovery tier 1, and T2_ASK_MAX in restore.sh): with more, the discs
#: of a location that holds the pack only on an old volume would not be
#: named.  Two are kept free for the volumes other locations still get.
MAX_VOLUMES_OF_A_PACK = 6


@dataclass(frozen=True)
class ExtraCopies:
    """The extra copies on one volume, for the owner."""

    packs: tuple[Pack, ...]
    #: The location the copies are counted at; None: all discs in service.
    location: str | None
    #: Packs on only one disc there once the stage's discs are burned.
    on_one_disc: int
    #: The same, had the stage made no extra copies.
    on_one_disc_without: int
    #: Those of ``packs`` that only discs whose newest check failed held
    #: there.
    only_on_failed: int = 0

    @property
    def total_bytes(self) -> int:
        return sum(p.size_bytes for p in self.packs)

    def describe(self) -> str:
        """What they are, and what they change at the location."""
        have = (f"another disc for {self.location}" if self.location
                else "another disc")
        there = "there" if self.location else "in all"
        text = (f"{len(self.packs)} pack(s), "
                f"{human_bytes(self.total_bytes)}, that {have} also holds. ")
        if self.only_on_failed:
            text += (f"{self.only_on_failed} of them were only on discs "
                     f"{'there ' if self.location else ''}whose last check "
                     f"failed. ")
        if self.on_one_disc_without == 0:
            return text + (f"No pack is on only one disc {there}, with or "
                           f"without them.")
        return text + (
            f"Once these discs are burned, {self.on_one_disc} pack(s) are "
            f"on only one disc {there}, instead of "
            f"{self.on_one_disc_without}."
        )


class ExtraCopyChooser:
    """Chooses the extra copies for the last of *volumes*, the volumes a
    stage is about to make, and counts what they change.

    *location* is the one the stage is for, None for a stage with none.
    *repo_ids* are the repositories the stage takes, without the retired
    ones.  *mirrors* is every repository's mirror, by repo_id.  The
    catalog is read once, here.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        volumes: Sequence[PlannedVolume],
        *,
        location: str | None,
        repo_ids: Collection[str],
        mirrors: Mapping[str, Path],
    ) -> None:
        self._volumes = volumes
        self._location = location
        self._repo_ids = frozenset(repo_ids)
        self._mirrors = mirrors
        self._copies = pack_copies(conn, location)

    def leave_out(self, repo_ids: Collection[str]) -> None:
        """Take no further extra copies from *repo_ids*."""
        self._repo_ids -= frozenset(repo_ids)

    def choose(self, space: MediaSpace) -> list[Pack]:
        """The packs that fill the last volume, in the order taken;
        *space* is its media type and metadata reserve."""
        if not self._volumes:
            return []
        return extra_copies(self._volumes[-1][0], space, self._candidates(),
                            usable=self._in_mirror)

    def _candidates(self) -> list[Pack]:
        """Every pack that may get an extra copy, the one that needs it
        most first (see the module's rules)."""
        same_stage = {p.pack_id: p for packs, _b in self._volumes[:-1]
                      for p in packs}
        ranked: list[tuple[tuple[int, int, float, int, str], Pack]] = []
        for pack_id, held in self._copies.items():
            here = pack_id in same_stage
            if not held.discs and not here:
                continue
            if held.volumes + here >= MAX_VOLUMES_OF_A_PACK:
                continue
            ranked.append((
                (held.discs - held.failed + held.waiting + here,
                 0 if held.discs else 1,
                 held.checked if held.checked is not None else 0.0,
                 -held.pack.size_bytes, held.pack.sha256),
                held.pack))
        ranked += [
            ((1, 1, 0.0, -pack.size_bytes, pack.sha256), pack)
            for pack_id, pack in same_stage.items()
            if pack_id not in self._copies
        ]
        ranked.sort(key=lambda r: r[0])
        return [pack for _key, pack in ranked
                if pack.repo_id in self._repo_ids]

    def _in_mirror(self, pack: Pack) -> bool:
        """Whether the pack's file is in its mirror at its recorded size.
        Anything else is passed over without a word: the pack is on a
        disc, and ``scan`` reports a damaged mirror."""
        mirror = self._mirrors.get(pack.repo_id)
        if mirror is None:
            return False
        try:
            path = find_pack_file(mirror / "data", pack.sha256)
            return (path is not None and not path.is_symlink()
                    and path.stat().st_size == pack.size_bytes)
        except OSError:
            return False

    def summary(self, extras: Sequence[Pack]) -> ExtraCopies:
        """*extras* on the last volume, with how many packs of the
        location are then on only one disc there.  Counted over every
        pack the location holds, as ``lcsas location list`` does, and
        those of this stage; a volume that waits to be burned from
        another stage is not counted: its disc may never come."""
        discs = Counter({pack_id: held.discs
                         for pack_id, held in self._copies.items()
                         if held.discs})
        staged = {p.pack_id for packs, _b in self._volumes for p in packs}
        discs.update(staged)
        without = sum(1 for n in discs.values() if n == 1)
        discs.update(p.pack_id for p in extras)
        return ExtraCopies(
            packs=tuple(extras), location=self._location,
            on_one_disc=sum(1 for n in discs.values() if n == 1),
            on_one_disc_without=without,
            only_on_failed=sum(
                1 for p in extras
                if p.pack_id not in staged
                and (held := self._copies.get(p.pack_id)) is not None
                and held.discs == held.failed),
        )
