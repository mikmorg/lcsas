"""Bin packing algorithm for fitting data packs onto fixed-capacity media."""

from __future__ import annotations

import logging
from bisect import bisect_left
from collections.abc import Iterable, Sequence

from lcsas.config.media import ISO_MAX_FILE_BYTES
from lcsas.exceptions import InputError

_logger = logging.getLogger(__name__)


#: What is packed: an identifier and its size in bytes.
Item = tuple[str, int]


def fill_volumes(
    sets: Sequence[Sequence[Item]],
    capacity: int,
    reserved: int = 0,
    *,
    top_up: bool = True,
) -> tuple[list[list[Item]], list[Item]]:
    """Fill volumes of *capacity* bytes, less the *reserved* ones, with
    the items of *sets*, first fit decreasing.

    One set after another: a volume takes the items of the first set that
    has any left, the largest first (of equal sizes, the lowest identifier
    first), each that still fits.  When it has taken all of that set, it
    goes on with the next.  When items are left that do not fit, the next
    volume starts with them; with *top_up* the space left is filled first,
    from the other sets, the last one first.  With one set, or *top_up*,
    nothing left over fits any volume but the last.

    Returns the volumes, and the items larger than a whole volume.  The
    same items give the same volumes, whatever their order in a set.
    Each set is sorted once, and the next item that fits is looked up in
    it (#1225).
    """
    usable = max(capacity - reserved, 0)
    groups: list[list[Item]] = []
    too_large: list[Item] = []
    for items in sets:
        ordered = sorted(items, key=lambda item: (-item[1], item[0]))
        fits = bisect_left(ordered, -usable, key=lambda item: -item[1])
        too_large.extend(ordered[:fits])
        groups.append(ordered[fits:])
    if capacity <= reserved:  # not even an empty item
        return [], [*too_large, *(i for group in groups for i in group)]

    volumes: list[list[Item]] = []
    first = 0  # the first set that has items left
    while True:
        while first < len(groups) and not groups[first]:
            first += 1
        if first == len(groups):
            return volumes, too_large
        volume: list[Item] = []
        room = usable
        for n in range(first, len(groups)):
            room = _take_what_fits(groups[n], room, volume)
            if groups[n]:
                if top_up:
                    for other in reversed(groups[n + 1:]):
                        room = _take_what_fits(other, room, volume)
                break
        volumes.append(volume)


def _take_what_fits(group: list[Item], room: int, volume: list[Item]) -> int:
    """Move the items of *group* (largest first) that fit in *room* bytes
    to *volume*, each in its turn; return the room left."""
    start = 0
    while True:
        # The largest item left that fits, and those after it.
        start = bisect_left(group, -room, lo=start, key=lambda item: -item[1])
        end = start
        while end < len(group) and group[end][1] <= room:
            room -= group[end][1]
            end += 1
        if end == start:
            return room
        volume.extend(group[start:end])
        del group[start:end]


def log_unfit(
    items: Iterable[Item], capacity: int, reserved: int = 0,
) -> None:
    """Log the *items* that no volume can hold, and those an ISO image
    cannot hold in one extent."""
    usable = capacity - reserved
    if usable <= 0:
        _logger.error(
            "No usable capacity: capacity=%d bytes, reserved=%d bytes (usable=%d). "
            "Cannot archive any packs on this media type.",
            capacity, reserved, usable,
        )
        return
    sorted_items = sorted(items, key=lambda x: (-x[1], x[0]))
    oversized = [(iid, sz) for iid, sz in sorted_items if sz > usable]
    if oversized:
        oversized_count = len(oversized)
        largest_id, largest_size = oversized[0]
        detail = ", ".join(
            f"'{iid}' ({sz:,} bytes)" for iid, sz in oversized[:5]
        )
        if oversized_count > 5:
            detail += f" ... and {oversized_count - 5} more"
        _logger.error(
            "%d item(s) exceed usable capacity (%d bytes) and can never be "
            "archived on this media type. Largest: '%s' (%d bytes). "
            "All oversized items: %s",
            oversized_count, usable, largest_id, largest_size, detail,
        )

    # Belt-and-braces early warning for the Windows multi-extent trap: a file
    # larger than a single ISO 9660 extent (4 GiB - 2 KiB) is stored across
    # multiple extents, which Windows' native CDFS mount silently truncates.
    # ISO mastering hard-rejects these (iso.xorriso); warn at plan time too so
    # the owner hears about it before staging completes.
    multiextent = [
        (iid, sz) for iid, sz in sorted_items if sz > ISO_MAX_FILE_BYTES
    ]
    if multiextent:
        detail = ", ".join(f"'{iid}' ({sz:,} bytes)" for iid, sz in multiextent[:5])
        if len(multiextent) > 5:
            detail += f" ... and {len(multiextent) - 5} more"
        _logger.warning(
            "%d item(s) exceed the single-extent ISO 9660 limit (%d bytes) and "
            "would be stored multi-extent, which Windows' native mount silently "
            "truncates. ISO mastering will refuse these. Items: %s",
            len(multiextent), ISO_MAX_FILE_BYTES, detail,
        )


def estimate_volumes_needed(
    total_bytes: int,
    capacity: int,
    reserved: int = 0,
    ecc_overhead_pct: int = 0,
) -> int:
    """Estimate how many volumes are needed for a given data size.

    Args:
        total_bytes: Total data to store.
        capacity: Raw media capacity.
        reserved: Per-volume bytes reserved for metadata.
        ecc_overhead_pct: Percentage of capacity lost to error correction.

    Returns:
        Number of volumes needed (minimum 1 if total_bytes > 0).
    """
    if total_bytes <= 0:
        return 0

    usable = int(capacity * (100 - ecc_overhead_pct) / 100) - reserved
    if usable <= 0:
        raise InputError(
            f"No usable capacity: capacity={capacity}, "
            f"ecc={ecc_overhead_pct}%, reserved={reserved}"
        )

    count = (total_bytes + usable - 1) // usable  # ceil division
    return max(1, count)
