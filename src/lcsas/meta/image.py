"""The META disc's ISO image: ``lcsas meta build --iso FILE`` (#1223).

The guides used to give a hand-typed xorriso line for it.  A mistyped
label made a disc no page tells an heir to look for, and the image had no
RS03 error correction, so nothing could repair a META disc that rotted.
"""

from __future__ import annotations

import os
from pathlib import Path

from lcsas.burn.iso_checks import fsync_dir, fsync_file, rs03_problem
from lcsas.config.media import MediaType
from lcsas.db.meta_discs import META_LABEL
from lcsas.ecc.dvdisaster import DVDisasterRunner, rs03_pad_target_bytes
from lcsas.exceptions import StagingError
from lcsas.iso.xorriso import XORRISO_DEFAULT_PADDING_BYTES, XorrisoRunner


class MetaImageError(StagingError):
    """The META disc's ISO image could not be made."""


def image_path_problem(iso: Path, tree: Path) -> str | None:
    """Why ``--iso`` *iso* cannot be used for the tree at *tree*, or None.
    Asked before the build, which takes a while."""
    if iso.exists():
        return (f"{iso} is already there. Delete it, or give --iso another "
                "name")
    if not iso.parent.is_dir():
        return f"--iso: there is no folder {iso.parent}"
    if iso == tree or tree in iso.parents:
        return (f"--iso {iso} is inside the output folder {tree}, and would "
                "become part of the disc")
    return None


def write_meta_image(
    tree: Path, iso: Path, xorriso: XorrisoRunner, dvdisaster: DVDisasterRunner,
) -> None:
    """Master *tree* into *iso* with the label an heir looks for, and add
    RS03 error correction, as ``lcsas stage`` does for a data disc.

    The work is done under another name, so *iso* is there only when it
    is finished; on any failure the unfinished file is removed.
    """
    work = iso.with_name(iso.name + ".unfinished")
    expected = sum(p.stat().st_size for p in tree.rglob("*") if p.is_file())
    try:
        xorriso.create_iso(tree, work, META_LABEL, expected_bytes=expected)
        size = work.stat().st_size
        # An image just under the size of a CD (or a DVD) would get very
        # little error correction: pad it on to the next size (#732).
        target = rs03_pad_target_bytes(size, MediaType.BD25.capacity_bytes)
        if target is not None and target > size:
            xorriso.create_iso(
                tree, work, META_LABEL, expected_bytes=target,
                padding_bytes=target - size + XORRISO_DEFAULT_PADDING_BYTES,
            )
            size = work.stat().st_size
        dvdisaster.augment_iso(work)
        problem = rs03_problem(work, size)
        if problem is not None:
            raise MetaImageError(
                f"Error correction was added to the META disc's image, but "
                f"{problem}. The image was not kept.",
                recovery_hint=(
                    "Check dvdisaster ('dvdisaster --version') and the free "
                    f"space in {iso.parent}, then run the same command again."
                ),
            )
        fsync_file(work)
        os.replace(work, iso)
        fsync_dir(iso.parent)
    finally:
        work.unlink(missing_ok=True)
