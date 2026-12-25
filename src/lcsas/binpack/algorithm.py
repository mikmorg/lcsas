"""Bin packing algorithm for fitting data packs onto fixed-capacity media."""

from __future__ import annotations

import logging

from lcsas.config.media import ISO_MAX_FILE_BYTES
from lcsas.exceptions import InputError

_logger = logging.getLogger(__name__)


def first_fit_decreasing(
    items: list[tuple[str, int]],
    capacity: int,
    reserved: int = 0,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Select items to fill a bin using First-Fit Decreasing.

    Args:
        items: List of (identifier, size_bytes) tuples.
        capacity: Total bin capacity in bytes.
        reserved: Bytes reserved for metadata/overhead (subtracted from capacity).

    Returns:
        (selected, remaining): Two lists of (identifier, size_bytes) tuples.
        ``selected`` fits within (capacity - reserved).
        ``remaining`` is everything that didn't fit.
    """
    usable = capacity - reserved
    if usable <= 0:
        _logger.error(
            "No usable capacity: capacity=%d bytes, reserved=%d bytes (usable=%d). "
            "Cannot archive any packs on this media type.",
            capacity, reserved, usable,
        )
        return [], list(items)

    # Sort by size descending, then by identifier ascending as tiebreaker
    # to ensure deterministic output across runs.
    sorted_items = sorted(items, key=lambda x: (-x[1], x[0]))

    # Log an error if any item exceeds usable capacity — it will never fit on
    # any single volume and will always land in `remaining`.  Callers should
    # treat oversized items in `remaining` as a fatal configuration error.
    oversized = [(iid, sz) for iid, sz in sorted_items if sz > usable]
    if oversized:
        oversized_count = len(oversized)
        largest_id, largest_size = max(oversized, key=lambda x: x[1])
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

    selected: list[tuple[str, int]] = []
    remaining: list[tuple[str, int]] = []
    current_fill = 0

    for item_id, size in sorted_items:
        if current_fill + size <= usable:
            selected.append((item_id, size))
            current_fill += size
        else:
            remaining.append((item_id, size))

    return selected, remaining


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
