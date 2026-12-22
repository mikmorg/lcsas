"""Pack sizes for TEST_TINY fixtures, from the real disc metadata (#1284).

Every data disc carries the disc metadata (the catalog, each repository's
index, snapshot and key files, the Python reader and the share combiner),
and stage keeps room for it on each volume (#811).  It keeps growing,
mostly with the Python reader, so a fixture that sized its packs by hand
("two 400 KB packs fit a TEST_TINY volume, three do not") broke each time
it grew, in an unrelated test, and was shrunk by hand.

These helpers size the packs from the measurement stage itself makes
(:func:`lcsas.staging.metadata.measure_disc_metadata`): the fixtures say
what they need (two packs a volume) and not a byte count.

:func:`tiny_reserve` measures the smallest archive: an empty catalog, no
mirror, no pack, one volume.  Every fixture's own reserve is at least
that (more catalog rows, its mirrors' files), so with
:func:`tiny_pack_size` one more pack than asked never fits; and as each
size is in the middle of its window, a fixture's own metadata may be up
to half a pack larger before one pack fewer fits.  The fixtures assert
their volume count, so that would fail there, by name.
"""
from __future__ import annotations

from functools import cache

from lcsas.config.media import MediaType
from lcsas.db.connection import get_memory_connection
from lcsas.db.schema import create_all
from lcsas.staging.metadata import (
    ISO_SECTOR_BYTES,
    DiscMetadataSize,
    measure_disc_metadata,
    pack_disc_bytes,
)

TINY = MediaType.TEST_TINY


@cache
def smallest_measurement() -> DiscMetadataSize:
    """The disc metadata of the smallest TEST_TINY stage, as stage
    measures it: an empty catalog, no mirror, no pack, one volume.  It
    builds the Python reader, so it is made once (:func:`reset`)."""
    conn = get_memory_connection()
    create_all(conn)
    try:
        return measure_disc_metadata(conn, {}, pack_count=0, volume_count=1,
                                     with_source=False)
    finally:
        conn.close()


def reset() -> None:
    """Measure again at the next call (a test that patches the reader)."""
    smallest_measurement.cache_clear()


def tiny_reserve() -> int:
    """The reserve a stage keeps on a TEST_TINY volume of the smallest
    archive: a lower bound of every fixture's."""
    return smallest_measurement().reserve


def tiny_pack_space(reserve: int | None = None) -> int:
    """Bytes of packs one TEST_TINY volume holds beside *reserve* bytes
    of disc metadata (default :func:`tiny_reserve`)."""
    return TINY.usable_bytes - (tiny_reserve() if reserve is None
                                else reserve)


def size_on_disc(on_disc: int) -> int:
    """The largest pack size whose :func:`pack_disc_bytes` is at most
    *on_disc*."""
    size = on_disc - pack_disc_bytes(0)
    size -= size % ISO_SECTOR_BYTES
    assert size > 0 and pack_disc_bytes(size) <= on_disc
    return size


def tiny_pack_size(per_volume: int, *, space: int | None = None) -> int:
    """A pack size of which *per_volume* fit one TEST_TINY volume and
    one more does not, in the middle of that window: each takes
    ``space / (per_volume + 0.5)`` on the disc.  *space*: the volume's
    pack space (default :func:`tiny_pack_space`)."""
    if space is None:
        space = tiny_pack_space()
    size = size_on_disc(int(space / (per_volume + 0.5)))
    assert per_volume * pack_disc_bytes(size) <= space
    assert (per_volume + 1) * pack_disc_bytes(size) > space
    return size


def tiny_fill_size(fill: float, *, space: int | None = None) -> int:
    """A pack size that is *fill* (0 to 1) of a TEST_TINY volume's pack
    *space* (default :func:`tiny_pack_space`), as the minimum fill
    counts it (the packs' own bytes)."""
    if space is None:
        space = tiny_pack_space()
    return round(space * fill)
