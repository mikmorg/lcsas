"""What a data disc carries: the stated list (#969).

The META disc's contents are stated in ``meta/required_contents.py``.
A data disc's were only the call sequence in
``BurnOrchestrator._stage_single_volume``, so nothing said which of its
files the restore programs rely on.  This module is that list.

* The stage code writes ``volume_info.json``'s ``"type"`` from
  :data:`VOLUME_TYPE` and, before it masters the ISO image, checks the
  staged tree with :func:`missing_data_disc_contents`: a disc that lacks
  an entry, or carries a META-disc-only file, is never burned.
* ``tests/recovery_hardening/test_data_disc_recognisers.py`` builds a
  disc from :func:`required_data_disc_paths` and runs each recogniser
  on it -- ``restore.sh``, ``restore.bat`` and tier 1's
  ``disc_locator.c`` -- with the type key and without it.

What each recogniser keys on (:data:`RECOGNISED_BY`):

* ``restore.sh``: a folder holding ``metadata/`` that is not a META disc
  (no ``recovery/scripts/restore.sh``, and no ``"type": "meta"`` in its
  ``volume_info.json``).  Its label is the first ``  Label:`` line of
  ``VOLUME_INFO.txt``, else ``volume_info.json``'s ``"label"``.  A
  backup set on it is ``metadata/<id>/`` with ``keys/`` and ``index/``.
* ``restore.bat``: a drive with a ``data\\`` and a ``metadata\\``
  folder, or with a ``volume_info.json`` and no
  ``recovery\\scripts\\restore.bat``.  A ``data\\`` folder alone is not
  a data disc (#1175).  Its label is read as restore.sh reads it.
* tier 1 (``disc_locator.c``): ``volume_info.json``'s ``"label"`` names
  the disc (``"type": "meta"`` without a label is the META disc); its
  packs are searched under ``data/``.

Each backup set's ``LCSAS_PACKS.txt`` (#1231, :data:`PACK_LIST`) is
required from rc16: a restore script that runs tiers 2 and 2b from
the discs finds a set's packs by it.  Discs burned before have none,
and such a script cannot use those tiers for a set without it.

Old data discs are already burned and their ``volume_info.json`` has no
``"type"`` key: no recogniser may need it.  It only says, in the same
place as on the META disc (``"type": "meta"``), which kind of disc a
program is looking at.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

#: ``volume_info.json``'s ``"type"`` on a data disc (#969).  Discs burned
#: before it have no ``"type"`` key and are data discs all the same.
VOLUME_TYPE = "data"
#: The META disc's ``"type"`` (``meta/builder.py``).
META_VOLUME_TYPE = "meta"

DATA_DIR = "data"
METADATA_DIR = "metadata"
CATALOG = "catalog.db"
VOLUME_INFO_JSON = "volume_info.json"
VOLUME_INFO_TXT = "VOLUME_INFO.txt"
#: The retired backup sets by id (#992), written on every disc.
RETIRED_SETS = f"{METADATA_DIR}/RETIRED_SETS.txt"
#: A backup set's marker: its name and split.  Optional: a restore works
#: without it, so it is not required.
SET_MARKER = "LCSAS_BACKUP_SET.txt"
#: A backup set's pack list (#1231): each of its packs on a disc, with
#: its size and the labels of the discs that hold it.  Required: a
#: restore script running tiers 2 and 2b learns from it alone which
#: packs the set needs, with no SQLite and no key.
PACK_LIST = "LCSAS_PACKS.txt"

#: Files at the root of every data disc.
ROOT_FILES: tuple[str, ...] = (
    CATALOG,
    VOLUME_INFO_JSON,
    VOLUME_INFO_TXT,
    "START_HERE.txt",
    "PASSWORD_INFO.txt",
    "CONFIG_SUMMARY.txt",
    "DISC_CARE.txt",
    "RESTORE_INSTRUCTIONS.txt",
    "python_reader.py",
    "combine_shares.py",
    "SHARE_FORMAT.md",
)
#: Folders at the root of every data disc.
ROOT_DIRS: tuple[str, ...] = (DATA_DIR, METADATA_DIR, "keyshare")
#: The LCSAS source, on production media only (not on test media).
SOURCE_DIR = "lcsas_src"

#: In ``metadata/<id>/`` of each backup set the disc must describe:
#: every active repository and every one with packs on the volume
#: (owner decision Q6, rc14).  ``index/`` and ``snapshots/`` may be
#: empty.
SET_DIRS: tuple[str, ...] = ("keys", "index", "snapshots")
SET_FILES: tuple[str, ...] = ("config", PACK_LIST)

#: Never on a data disc: the files every recogniser takes for the META
#: disc (tier 1's ``meta_disc_is_live`` probes the first).
META_ONLY: tuple[str, ...] = (
    "recovery/scripts/restore.sh",
    "recovery/scripts/restore.bat",
)

#: What each recogniser keys on, for the tests and the reader of this
#: module.  The words are in the module docstring.
RECOGNISED_BY: dict[str, tuple[str, ...]] = {
    "restore.sh": (METADATA_DIR, VOLUME_INFO_TXT, VOLUME_INFO_JSON),
    "restore.bat": (DATA_DIR, METADATA_DIR, VOLUME_INFO_TXT, VOLUME_INFO_JSON),
    "disc_locator.c": (VOLUME_INFO_JSON, DATA_DIR),
}


def required_data_disc_paths(
    set_ids: Iterable[str], *, test_media: bool = False,
) -> list[str]:
    """Every path a data disc must carry, relative to its root.

    Folders end in ``/``.  *set_ids* are the backup sets it must
    describe; *test_media* leaves out the LCSAS source, which test
    media do not carry.
    """
    paths = [f"{d}/" for d in ROOT_DIRS]
    paths += list(ROOT_FILES)
    paths.append(RETIRED_SETS)
    if not test_media:
        paths.append(f"{SOURCE_DIR}/")
    for set_id in sorted(set_ids):
        base = f"{METADATA_DIR}/{set_id}"
        paths += [f"{base}/{d}/" for d in SET_DIRS]
        paths += [f"{base}/{f}" for f in SET_FILES]
    return paths


def missing_data_disc_contents(
    root: Path, set_ids: Iterable[str], *, test_media: bool = False,
) -> list[str]:
    """What the data disc staged at *root* lacks, and what it carries
    that only a META disc may: one line each, empty when it is whole."""
    problems: list[str] = []
    for rel in required_data_disc_paths(set_ids, test_media=test_media):
        path = root / rel.rstrip("/")
        ok = path.is_dir() if rel.endswith("/") else path.is_file()
        if not ok:
            problems.append(f"missing {rel}")
    for rel in META_ONLY:
        if (root / rel).exists():
            problems.append(f"{rel} is a META disc file; a data disc "
                            "carrying it would be taken for the META disc")
    return problems
