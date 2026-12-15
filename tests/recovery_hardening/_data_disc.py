"""A data disc built from the stated list (#969).

``lcsas.staging.data_disc_contents`` says what a data disc carries.  The
recogniser tests (restore.sh, restore.bat under wine, tier 1's
disc_locator.c) build their disc with :func:`fill_from_list`, so a
recogniser that needs something the list does not promise fails there.
``volume_info.json`` and ``VOLUME_INFO.txt`` come from the real writer;
``typed=False`` drops the ``"type"`` key, as on every disc burned before
#969.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from lcsas.db.models import Volume
from lcsas.staging.data_disc_contents import (
    PACK_LIST,
    VOLUME_INFO_JSON,
    VOLUME_TYPE,
    missing_data_disc_contents,
    required_data_disc_paths,
)
from lcsas.staging.metadata import HolographicInjector, render_pack_list


def write_volume_info(root: Path, label: str, *, typed: bool = True) -> None:
    """``volume_info.json`` and ``VOLUME_INFO.txt`` as a burn writes them;
    without the ``"type"`` key when *typed* is False (an old disc)."""
    vol = Volume(
        volume_id=2, label=label, uuid=f"uuid-{label}",
        media_type="TEST_TINY", capacity_bytes=2 * 2**20,
        used_bytes=0, location="Home", status="STAGING",
        created_at="2026-10-19 10:00:00", closed_at=None, verified_at=None,
    )
    injector = HolographicInjector(root)
    injector.write_volume_info(vol)
    injector.write_retired_sets([])   # metadata/RETIRED_SETS.txt: none
    info_path = root / VOLUME_INFO_JSON
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert info["type"] == VOLUME_TYPE, info
    if not typed:
        del info["type"]
        info_path.write_text(json.dumps(info, indent=2), encoding="utf-8")


def fill_from_list(root: Path, set_ids: Iterable[str]) -> None:
    """Every entry of the stated list that *root* lacks: a folder, a
    valid empty pack list (#1231: complete=yes, no pack), or a one-line
    placeholder file.  What is already there is kept."""
    ids = list(set_ids)
    for rel in required_data_disc_paths(ids, test_media=True):
        path = root / rel.rstrip("/")
        if rel.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        elif not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                render_pack_list({}, complete=True) if path.name == PACK_LIST
                else "placeholder\n", encoding="utf-8", newline="\n")
    assert missing_data_disc_contents(root, ids, test_media=True) == []


def data_disc(root: Path, label: str, set_ids: Iterable[str], *,
              typed: bool = True) -> Path:
    """A whole data disc at *root*, labelled *label*."""
    root.mkdir(parents=True, exist_ok=True)
    write_volume_info(root, label, typed=typed)
    fill_from_list(root, set_ids)
    return root
