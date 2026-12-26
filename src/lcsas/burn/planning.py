"""Planning a stage: which packs go on which volume (#969).

Pure: it takes the packs, the media type and the measured disc metadata,
and returns the plan.  With several media types (#1312) the volumes are
planned on the largest, and the last one goes on the smallest that holds
it (:func:`tail_media`).  The space left on the last volume staged is
filled with extra copies (#1322, :func:`extra_copies`).  It reads no
catalog, no mirror and no file, and writes nothing; the caller measures
the disc metadata (:func:`~lcsas.staging.metadata.measure_disc_metadata`)
and passes the measurement in as a callable.  The one side effect is the
error it logs before refusing packs too large for the media type.

:meth:`lcsas.burn.orchestrator.BurnOrchestrator.stage` and
:meth:`~lcsas.burn.orchestrator.BurnOrchestrator.plan_volumes` (which
``lcsas consolidate`` previews with) plan through it, so both make the
same volumes of the same packs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from lcsas.binpack.algorithm import first_fit_decreasing
from lcsas.config.media import MediaType
from lcsas.db.models import Pack
from lcsas.exceptions import InputError, StagingError
from lcsas.staging.metadata import (
    EXTRA_COPY_METADATA_BYTES,
    DiscMetadataSize,
    pack_disc_bytes,
)

_logger = logging.getLogger(__name__)

#: One planned volume: its packs, and their own size in bytes.
PlannedVolume = tuple[list[Pack], int]

#: Measures the metadata every disc of the stage carries, for this many
#: packs and volumes: ``measure(pack_count, volume_count)``.
Measure = Callable[[int, int], DiscMetadataSize]


class DiscMetadataTooLargeError(StagingError):
    """One disc cannot hold the disc metadata and a pack (#811)."""


@dataclass(frozen=True)
class MediaSpace:
    """A media type a volume may go on, and the bytes kept on such a
    volume for the disc metadata (:func:`metadata_reserve`)."""

    media_type: MediaType
    reserve: int

    @property
    def pack_space_bytes(self) -> int:
        """Bytes of packs one volume holds (:func:`pack_space_bytes`)."""
        return pack_space_bytes(self.media_type, self.reserve)

    def holds(self, packs: Sequence[Pack]) -> bool:
        """Whether *packs*, each with its ISO 9660 overhead, fit one
        volume beside the reserve, as the bin-packing counts them."""
        need = sum(pack_disc_bytes(p.size_bytes) for p in packs)
        return need <= self.media_type.usable_bytes - self.reserve


@dataclass(frozen=True)
class UnderfilledVolume:
    """A planned volume below the minimum fill, not staged (#701).

    #1312: measured on *media_name*, the media type the volume would
    have gone on: the smallest listed one that holds it.
    """

    pack_count: int
    data_bytes: int
    pack_space_bytes: int
    fill_pct: float
    min_fill_pct: float
    media_name: str

    def describe(self) -> str:
        return (
            f"{self.pack_count} pack(s), {self.data_bytes:,} bytes: "
            f"{self.fill_pct:.1f}% of a {self.media_name} volume's pack "
            f"space ({self.pack_space_bytes:,} bytes), below the minimum "
            f"fill of {self.min_fill_pct:g}%"
        )


@dataclass(frozen=True)
class VolumePlan:
    """The volumes a stage makes, and the last one it left out."""

    volumes: list[PlannedVolume]
    # #701: the last planned volume, left out because it filled less of
    # its pack space than the minimum fill.
    underfilled: UnderfilledVolume | None = None
    # #1312: the smaller media type the last of *volumes* goes on, with
    # the reserve kept on it.  None: it is on the media type the plan
    # was made on, like the volumes before it.
    tail: MediaSpace | None = None

    def media(self, main: MediaSpace) -> list[MediaSpace]:
        """The media type of each of *volumes*, in order: *main* (what
        the plan was made on), and :attr:`tail` for the last."""
        media = [main] * len(self.volumes)
        if media and self.tail is not None:
            media[-1] = self.tail
        return media


def metadata_reserve(
    packs: Sequence[Pack],
    media_type: MediaType,
    *,
    configured_bytes: int,
    measure: Measure,
) -> tuple[int, DiscMetadataSize]:
    """The space kept for the disc metadata on each volume (#811).

    ``max(configured_bytes, measured + margin)``: the configured reserve
    (``metadata_reserve_mb``) is a floor, and the measurement covers an
    archive whose catalog and index files have outgrown it.  Returns the
    reserve and the measurement.
    """
    measured = measure(len(packs), 1)
    # The catalog gains rows for each volume of the stage: estimate how
    # many volumes the packs need, then count them in.
    space = media_type.usable_bytes - max(configured_bytes, measured.reserve)
    if space > 0 and len(packs) > 1:
        pack_bytes = sum(pack_disc_bytes(p.size_bytes) for p in packs)
        extra = -(-pack_bytes // space)  # one more than needed
        measured = measure(len(packs), 1 + extra)
    return max(configured_bytes, measured.reserve), measured


def plan_volumes(
    packs: Sequence[Pack],
    media_type: MediaType,
    *,
    reserve: int,
    measured: DiscMetadataSize,
    configured_bytes: int,
    min_fill_pct: float = 0.0,
    partial: bool = False,
    smaller: Sequence[MediaSpace] = (),
) -> VolumePlan:
    """The volumes *packs* make on *media_type*, *reserve* bytes kept on
    each for the disc metadata (:func:`metadata_reserve`).

    Raises :class:`DiscMetadataTooLargeError` when one disc cannot hold
    the metadata and the smallest pack, and ``ValueError`` naming the
    packs too large for the media type.  The volumes are filled first
    fit decreasing, each pack counted with its ISO 9660 overhead
    (:func:`~lcsas.staging.metadata.pack_disc_bytes`).

    #1312: *smaller* is the other media types the owner has blanks for,
    in the order listed, each with its own reserve.  The last volume
    goes on the smallest of them that holds it (:func:`tail_media`);
    the volumes before it stay on *media_type*, which they fill.

    With a *min_fill_pct*, a last volume below it is left out
    (:func:`trim_underfilled`) unless *partial*.  Its fill is measured
    on the media type chosen for it.
    """
    _check_metadata_fits(packs, media_type, reserve, measured,
                         configured_bytes=configured_bytes)
    volumes = _bin_pack(packs, media_type, reserve)
    main = MediaSpace(media_type, reserve)
    tail = tail_media(volumes[-1][0], main, smaller) if volumes else main
    volumes, underfilled = trim_underfilled(
        volumes, tail.media_type, min_fill_pct, partial=partial,
        reserve=tail.reserve,
    )
    if underfilled is not None or tail == main:
        return VolumePlan(volumes=volumes, underfilled=underfilled)
    return VolumePlan(volumes=volumes, tail=tail)


def tail_media(
    packs: Sequence[Pack],
    main: MediaSpace,
    smaller: Sequence[MediaSpace],
) -> MediaSpace:
    """The media type the last volume of a stage goes on (#1312): the
    smallest of *main* and *smaller* that holds its *packs*.

    Only the last volume is asked: the bin-packing fills each volume as
    far as the packs allow before it starts the next, so the volumes
    before it need *main*.  Of two types of one capacity, the one
    listed first is taken (*main* before *smaller*, then the order of
    *smaller*).  A type larger than *main* is never taken.  When no
    smaller type holds the packs, the volume stays on *main*.
    """
    limit = main.media_type.capacity_bytes
    listed = [main, *(s for s in smaller
                      if s.media_type.capacity_bytes <= limit)]
    # sorted() is stable: types of one capacity keep the listed order.
    for space in sorted(listed, key=lambda s: s.media_type.capacity_bytes):
        if space.holds(packs):
            return space
    return main


def extra_copies(
    packs: Sequence[Pack],
    space: MediaSpace,
    candidates: Iterable[Pack],
    *,
    usable: Callable[[Pack], bool] = lambda _pack: True,
) -> list[Pack]:
    """#1322: the extra copies that go on a volume holding *packs*: those
    of *candidates*, in their order, that fit in the space left.

    *space* is the volume's media type and the metadata reserve measured
    for the stage's new packs.  Each pack is counted as the bin-packing
    counts it (:func:`~lcsas.staging.metadata.pack_disc_bytes`), and each
    extra copy with the metadata it adds, so a filled volume fits as a
    full one does.  A candidate too large for what is left is passed
    over and the next one tried.  A pack is never taken twice, nor one
    of *packs*.

    *usable* is asked only of a candidate that fits: whether its file in
    the mirror can be read (the caller's; this module reads no file).
    """
    room = (space.media_type.usable_bytes - space.reserve
            - sum(pack_disc_bytes(p.size_bytes) for p in packs))
    least = pack_disc_bytes(0) + EXTRA_COPY_METADATA_BYTES
    on_volume = {p.sha256 for p in packs}
    taken: list[Pack] = []
    for pack in candidates:
        if room < least:
            break
        need = pack_disc_bytes(pack.size_bytes) + EXTRA_COPY_METADATA_BYTES
        if need > room or pack.sha256 in on_volume or not usable(pack):
            continue
        on_volume.add(pack.sha256)
        taken.append(pack)
        room -= need
    return taken


def pack_space_bytes(media_type: MediaType, reserve: int) -> int:
    """Bytes of packs one volume can hold: what :func:`plan_volumes` fills.

    The medium's usable bytes (after the ECC share) less the metadata
    *reserve*.  A volume with this many bytes of packs is 100% full.
    """
    return max(1, media_type.usable_bytes - reserve)


def trim_underfilled(
    volume_plans: list[PlannedVolume],
    media_type: MediaType,
    min_fill_pct: float,
    *,
    partial: bool,
    reserve: int,
) -> tuple[list[PlannedVolume], UnderfilledVolume | None]:
    """Drop the last planned volume when it is below *min_fill_pct* (#701).

    Fill is measured against the volume's pack space
    (:func:`pack_space_bytes`), so a volume packed as full as it can be
    is at 100%, whatever the medium's ECC share.  Only the last volume is
    checked: the bin-packing fills each volume as far as the packs allow
    before it starts the next, so the last one holds what is left over.
    With *partial*, or no minimum, nothing is dropped.

    #1312: *media_type* and *reserve* are those of the last volume: the
    media type chosen for it (:func:`tail_media`), which may be smaller
    than the one the volumes before it are on.
    """
    if min_fill_pct <= 0 or partial or not volume_plans:
        return volume_plans, None
    packs, data_bytes = volume_plans[-1]
    space = pack_space_bytes(media_type, reserve)
    fill = data_bytes / space * 100
    if fill >= min_fill_pct:
        return volume_plans, None
    return volume_plans[:-1], UnderfilledVolume(
        pack_count=len(packs),
        data_bytes=data_bytes,
        pack_space_bytes=space,
        fill_pct=fill,
        min_fill_pct=min_fill_pct,
        media_name=media_type.name,
    )


def _check_metadata_fits(
    packs: Sequence[Pack],
    media_type: MediaType,
    reserve: int,
    measured: DiscMetadataSize,
    *,
    configured_bytes: int,
) -> None:
    """Refuse the stage when one disc cannot hold the disc metadata and
    the smallest pack (#811), before anything is staged.

    A pack too large for the medium even without metadata is left to
    :func:`_bin_pack`, which names it.
    """
    if not packs:
        return
    usable = media_type.usable_bytes
    smallest = min(pack_disc_bytes(p.size_bytes) for p in packs)
    if reserve + smallest <= usable:
        return
    if smallest > usable - configured_bytes:
        return  # the pack itself is too large: _bin_pack says so
    raise DiscMetadataTooLargeError(
        f"The metadata that goes on every disc needs {reserve:,} bytes "
        f"({measured.total:,} measured: {measured.describe()}; plus "
        f"a margin). A {media_type.name} disc holds {usable:,} bytes "
        f"besides its error correction, so it has no room left for "
        f"even the smallest pack ({smallest:,} bytes). Nothing was "
        f"staged.",
        recovery_hint=(
            "Use a larger media type: 'lcsas stage --media <type>', "
            "or media_type in lcsas.toml."
        ),
    )


def _bin_pack(
    packs: Sequence[Pack],
    media_type: MediaType,
    reserve: int,
) -> list[PlannedVolume]:
    """Bin-pack *packs* into volumes, *reserve* bytes kept on each.

    Returns one ``(selected_packs, total_bytes)`` per volume;
    total_bytes is the packs' own size.
    """
    remaining_packs = list(packs)
    volume_plans: list[PlannedVolume] = []

    while remaining_packs:
        items = [
            (p.sha256, pack_disc_bytes(p.size_bytes))
            for p in remaining_packs
        ]
        selected_items, _leftover_items = first_fit_decreasing(
            items,
            capacity=media_type.usable_bytes,
            reserved=reserve,
        )

        if not selected_items:
            # None of the remaining packs fit — they're all too large.
            usable = media_type.usable_bytes - reserve
            oversized = [
                p for p in remaining_packs
                if pack_disc_bytes(p.size_bytes) > usable
            ]
            if oversized:
                _logger.error(
                    "%d pack(s) exceed %s usable capacity (%d bytes) "
                    "and can never be archived on this media type: %s",
                    len(oversized),
                    media_type.name,
                    usable,
                    ", ".join(
                        f"{p.sha256[:12]} ({p.size_bytes:,} B)"
                        for p in oversized[:10]
                    ),
                )
                details = ", ".join(
                    f"{p.sha256[:12]} ({p.size_bytes:,} bytes)" for p in oversized
                )
                raise InputError(
                    f"{len(oversized)} pack(s) exceed {media_type.name} usable "
                    f"capacity ({usable:,} bytes) and can never be archived on "
                    f"this media type: {details}. "
                    f"Consider using a larger media type (e.g. BDXL100)."
                )
            raise InputError(
                f"Cannot fit remaining packs into {media_type.name} "
                f"(usable={media_type.usable_bytes}, "
                f"reserved={reserve})"
            )

        selected_hashes = {sha for sha, _size in selected_items}
        selected_packs = [
            p for p in remaining_packs if p.sha256 in selected_hashes
        ]
        total_bytes = sum(p.size_bytes for p in selected_packs)
        volume_plans.append((selected_packs, total_bytes))

        remaining_packs = [
            p for p in remaining_packs if p.sha256 not in selected_hashes
        ]

    return volume_plans
