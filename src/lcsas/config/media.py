"""Media type definitions for LCSAS volumes."""

from __future__ import annotations

from collections.abc import Sequence
from enum import Enum

# Max single-extent ISO 9660 file section: 4 GiB - 2 KiB.  A file larger than
# this is stored as multiple extents under ISO 9660 Level 3, which Windows'
# native CDFS driver (the Mount-DiskImage path behind restore.bat) does not
# reassemble — the heir silently sees a truncated file.  The ISO mastering
# step refuses any tree containing such a file, and the bin-packer warns
# about such packs before staging.
ISO_MAX_FILE_BYTES = 0xFFFF_F800


class MediaType(Enum):
    """Supported physical media types with capacity and ECC overhead.

    Each member is a tuple of ``(capacity_bytes, ecc_overhead_pct, family)``.

    capacity_bytes: usable raw capacity of the media.
    ecc_overhead_pct: percentage of capacity reserved for DVDisaster ECC data.
    family: owner-facing media family ("BD-R", "M-DISC", ...).

    The ``family`` field is not decoration.  M-Disc media types share exact
    byte capacities with their BD-R counterparts, and a plain ``Enum``
    collapses members with identical values into aliases -- which silently
    made ``MediaType.MDISC25 is MediaType.BD25`` true, so M-Disc volumes were
    labelled ``BD25``/``BDXL100`` and the MDISC media types never appeared
    when the CLI listed valid media types.  Keeping ``family`` distinct keeps
    every media type a real member.  Any future same-capacity media type
    must differ here too.

    Every production capacity below is a rung on dvdisaster's RS03 medium
    ladder (``RS03_MEDIUM_LADDER_BYTES`` in lcsas/ecc/dvdisaster.py).  That
    is a hard constraint: RS03 augmented images cannot take a redundancy
    setting -- dvdisaster pads the image up to a medium on its ladder
    (``RS03_MEDIUM_SECTORS``) and the slack becomes the parity.  A
    capacity that is not a ladder rung would pad up to the next one and
    burn a disc mostly full of padding, so do not add media types off the
    ladder.
    """

    # Production media
    CD700 = (737_280_000, 15, "CD-R")               # 700 MB CD-R (80 min)
    BD25 = (25_025_314_816, 15, "BD-R")             # 25 GB BD-R single layer
    BD50 = (50_050_629_632, 15, "BD-R DL")          # 50 GB BD-R dual layer
    BDXL100 = (100_103_356_416, 15, "BD-R XL")      # 100 GB BDXL
    MDISC25 = (25_025_314_816, 15, "M-DISC")        # 25 GB M-Disc BD-R
    MDISC50 = (50_050_629_632, 15, "M-DISC DL")     # 50 GB M-Disc BD-R DL
    MDISC100 = (100_103_356_416, 15, "M-DISC XL")   # 100 GB M-Disc BDXL

    # Testing media (tiny volumes for automated tests).
    #
    # Sized so a freshly-staged TEST_TINY ISO (with the full injection —
    # disc catalog + each repository's metadata + ISO 9660 padding) still
    # has a few hundred KB of pack-data headroom.  The 1 MB cap was raised
    # to 2 MB in #142: an empty catalog alone is ~144 KB, the tier-3
    # Python reader is ~44 KB, and xorriso's ISO 9660 overhead
    # adds ~600 KB on small staging trees with many small files.  That put
    # the bare-minimum ISO right at the 1 MB ceiling with zero pack budget,
    # which broke e2e on dev hosts every time the catalog or reader grew.
    TEST_TINY = (2_097_152, 0, "TEST")              # 2 MB — fast unit tests
    # A second test size (#1312), so a test can stage one collection on
    # two media types (``media_types``): its volumes are planned on
    # TEST_SMALL and the last one goes on TEST_TINY when it fits there.
    # Twice TEST_TINY, and no ECC, like it.
    TEST_SMALL = (4_194_304, 0, "TEST")             # 4 MB — mixed-size tests

    # CD700 note — two things to know before choosing it.
    #
    # Sizing: the disc catalog is copied onto EVERY disc and grows
    # with the whole archive, while ``metadata_reserve_mb`` (default 100 MB)
    # is subtracted from every volume's pack budget (or the measured disc
    # metadata, when larger: #811).  Against CD700's 626 MB usable that
    # default eats ~17%, leaving ~522 MB of packs per disc.  Small
    # collections may lower metadata_reserve_mb: stage still keeps the
    # measured size free.  Large archives should not use CD700 at all,
    # because the growing catalog eventually will not fit at any reserve.
    #
    # Durability: CD-R is organic dye on a thin reflective layer and rots
    # far sooner than BD-R HTL or M-Disc's inorganic layer.  Reasonable for
    # bounded collections, transfer discs, and realistic-size testing —
    # a poor choice for the decades-scale archival this project targets.

    def __init__(
        self,
        capacity_bytes: int,
        ecc_overhead_pct: int,
        family: str,
    ) -> None:
        self._capacity_bytes = capacity_bytes
        self._ecc_overhead_pct = ecc_overhead_pct
        self._family = family

    @property
    def capacity_bytes(self) -> int:
        """Total raw capacity in bytes."""
        return self._capacity_bytes

    @property
    def ecc_overhead_pct(self) -> int:
        """Percentage of capacity reserved for ECC data (0–100)."""
        return self._ecc_overhead_pct

    @property
    def family(self) -> str:
        """Owner-facing media family, e.g. ``"M-DISC DL"``."""
        return self._family

    @property
    def usable_bytes(self) -> int:
        """Capacity available for data after subtracting ECC overhead."""
        return int(self._capacity_bytes * (100 - self._ecc_overhead_pct) / 100)

    @property
    def is_test(self) -> bool:
        """Whether this is a testing-only media type."""
        return self.name.startswith("TEST")

    @property
    def needs_bdxl(self) -> bool:
        """Whether a disc of this media type is 100 GB BDXL media, which
        only a BDXL-capable drive reads (#1293, #1294)."""
        return self in (MediaType.BDXL100, MediaType.MDISC100)

    @property
    def label_name(self) -> str:
        """Short media token used in volume labels.

        Defaults to the enum member name.
        """
        return self.name


def largest_media_type(media_types: Sequence[MediaType]) -> MediaType:
    """The largest of *media_types* by capacity; of several of that
    size, the one listed first (#1312).

    A collection that lists several media types plans its volumes on
    this one; only the last volume of a stage may go on a smaller one.
    """
    if not media_types:
        raise ValueError("no media type listed")
    # max() keeps the first of equal items.
    return max(media_types, key=lambda m: m.capacity_bytes)


def human_bytes(n: int) -> str:
    """A byte count in the units an heir reads on a disc box (GB, MB, KB)."""
    for unit, size in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:,} bytes"


def media_type_text(name: str) -> str:
    """``BD25`` -> ``BD25 (25.0 GB BD-R)``; an unknown name is shown as is.

    Shared by a data disc's pages (#1293) and the estate card's WHERE THE
    DISCS ARE block (#1294), so both name a media type the same way."""
    try:
        media = MediaType[name]
    except KeyError:
        return name
    return f"{name} ({human_bytes(media.capacity_bytes)} {media.family})"
