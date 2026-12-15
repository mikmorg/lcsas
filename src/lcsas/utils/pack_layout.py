"""Helpers for the two-level hash-prefix pack file layout.

Both Rustic mirrors (written by rustic itself) and LCSAS staging-area/restore
trees use the same two-level directory structure::

    <root>/
    └── data/
        ├── ab/
        │   └── abcdef1234...   (full pack ID)
        └── cd/
            └── cdef5678...

The functions here centralise the path logic so it is not duplicated
across staging, restore, and scanner modules.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

_logger = logging.getLogger(__name__)

# Sub-directories present inside each repository-metadata tree.
# Defined here so all modules refer to the same names rather than
# hardcoding strings independently.
METADATA_SUBDIRS: tuple[str, ...] = ("index", "snapshots", "keys")

#: How rustic and restic name each file in a repository's ``keys/``,
#: ``index/`` and ``snapshots/`` folders: the 64-character hex id of
#: its content.  They read nothing else there (#1200).
RUSTIC_ID_RE = re.compile(r"[0-9a-f]{64}")


def is_rustic_file(path: Path) -> bool:
    """Whether *path*, in a repository's ``keys/``, ``index/`` or
    ``snapshots/`` folder, is one of rustic's files: a file named by a
    64-character hex id.  Only these go on a disc (#1200): anything
    else there (a password file kept in ``keys/``, a ``.DS_Store``, an
    editor's backup, a folder) is not rustic's and is left out.  A link
    named by an id counts, and its target's content is copied as a plain
    file: stock restic reads a key through such a link (rustic 0.11.2
    does not: "No suitable key found"), and leaving it out could drop
    the only key from every disc, where the copy is a plain file that
    both read."""
    return RUSTIC_ID_RE.fullmatch(path.name) is not None and path.is_file()


def rustic_files(folder: Path) -> list[Path]:
    """The files of *folder* that :func:`is_rustic_file` keeps, sorted.
    Each other entry is named in a warning, as it is left off the
    disc."""
    kept = []
    for entry in sorted(folder.iterdir()):
        if is_rustic_file(entry):
            kept.append(entry)
        else:
            warn_not_copied(entry)
    return kept


def warn_not_copied(path: Path) -> None:
    """Say that *path*, in a mirror's metadata folder, is not copied to
    the disc, and what to do if it is a password file (#1200)."""
    _logger.warning(
        "%s is not copied to the disc: it is not one of rustic's files, "
        "which are named by a 64-character id. If it is a password file, "
        "move it out of the mirror and change password_file to its new "
        "place.", path,
    )


def skip_not_rustic(folder: str, names: list[str]) -> set[str]:
    """A ``shutil.copytree`` *ignore* function that leaves out each entry
    of a metadata folder that is not one of rustic's files
    (:func:`is_rustic_file`), and warns of each (#1200)."""
    skipped = set()
    for name in sorted(names):
        path = Path(folder) / name
        if not is_rustic_file(path):
            warn_not_copied(path)
            skipped.add(name)
    return skipped



def find_pack_file(data_dir: Path, sha256: str) -> Path | None:
    """Locate a pack file under *data_dir* by its pack ID.

    Checks the two-level layout (``data/<prefix>/<hash>``) first, then
    falls back to the flat layout (``data/<hash>``).

    Args:
        data_dir: The ``data/`` directory of a mirror or staging tree.
        sha256: Pack ID (full SHA-256 hex) of the pack to find.

    Returns:
        Absolute path to the pack file, or *None* if not present.
    """
    if len(sha256) >= 2:
        prefixed = data_dir / sha256[:2] / sha256
        if prefixed.is_file():
            return prefixed

    flat = data_dir / sha256
    if flat.is_file():
        return flat

    return None


def pack_dest_path(data_dir: Path, sha256: str) -> Path:
    """Return the canonical destination path for a pack in *data_dir*.

    Always uses the two-level layout for newly staged/cached packs so
    that the resulting tree is compatible with rustic/restic 0.14+.

    Args:
        data_dir: The ``data/`` directory of a staging tree or cache.
        sha256: Pack ID (full SHA-256 hex) of the pack.

    Returns:
        Absolute destination path (parent directory may not exist yet).
    """
    if len(sha256) >= 2:
        return data_dir / sha256[:2] / sha256
    return data_dir / sha256
