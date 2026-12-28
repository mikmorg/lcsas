"""Detect and clean orphaned staging directories."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from lcsas.config.settings import LCSASConfig
from lcsas.utils.fs import safe_remove_tree

# Burn-session directories use iso-timestamp with colons→dashes + UUID suffix,
# e.g. 2026-02-23T10-30-00.123456+00-00-a1b2c3d4
_SESSION_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}")


def is_session_dir(path: Path) -> bool:
    """Whether *path* is a folder named as ``stage`` names a session's."""
    return path.is_dir() and _SESSION_DIR_RE.match(path.name) is not None


def _session_dirs(
    conn: sqlite3.Connection, staging_root: Path, *, cleaned: bool = False,
) -> set[Path]:
    """The staging folders of every burn session not CLEANED, or with
    *cleaned* of every CLEANED one, resolved.

    Each session has the folder it recorded, and the one here that
    ``stage`` names after the session ID.  The recorded path is not
    enough: the staging area may have moved or be mounted elsewhere
    (#1227), and a catalog rebuilt from discs has blank ``staging_dir``
    values (a disc copy carries no paths, #958).  A blank value is never
    ``Path('')``, the cwd.
    """
    folders: set[Path] = set()
    for session_id, staging_dir in conn.execute(
        "SELECT session_id, staging_dir FROM burn_sessions "
        f"WHERE status {'=' if cleaned else '!='} 'CLEANED'"
    ):
        folders.add(
            (staging_root / str(session_id).replace(":", "-")).resolve())
        if staging_dir:
            folders.add(Path(staging_dir).resolve())
    return folders


def staged_iso_count(folder: Path) -> int | None:
    """How many finished ISO images *folder*, named like a burn session,
    holds at its top; None when it holds no staged work at all: no ISO
    image and no ``session.json``, which marks a finished stage.

    An ISO image still being made is named ``.unfinished``, not ``.iso``.
    A folder that cannot be read counts as staged work.
    """
    from lcsas.burn.orchestrator import SESSION_MANIFEST

    try:
        names = [p.name for p in folder.iterdir()]
    except OSError:
        return 0
    isos = sum(name.endswith(".iso") for name in names)
    return isos if isos or SESSION_MANIFEST in names else None


def _split_session_dirs(
    config: LCSASConfig, conn: sqlite3.Connection,
) -> tuple[list[Path], list[Path]]:
    """The folders named like a burn session that no session not CLEANED
    owns: those that may be removed, and those that hold staged work of a
    session this catalog does not know (#1227).

    Such work is another archive's that uses the same staging area, or was
    staged after the backup this catalog was copied back from; its ISO
    images may be waiting for their burn.  What a CLEANED session left
    behind may be removed, whatever it holds.
    """
    staging_root = config.staging_path
    active = _session_dirs(conn, staging_root)
    cleaned = _session_dirs(conn, staging_root, cleaned=True)
    removable: list[Path] = []
    unknown: list[Path] = []
    for child in sorted(staging_root.iterdir()):
        if not is_session_dir(child):
            continue
        resolved = child.resolve()
        if resolved in active:
            continue
        if resolved not in cleaned and staged_iso_count(child) is not None:
            unknown.append(child)
        else:
            removable.append(child)
    return removable, unknown


def detect_orphaned_staging(
    config: LCSASConfig,
    conn: sqlite3.Connection,
) -> list[Path]:
    """Return staging directories that exist on disk but have no active burn session.

    A directory is considered orphaned if it is present under
    ``config.staging_path``, is named like a burn session and is not
    referenced by any ``burn_sessions`` row whose status is not
    ``'CLEANED'``.  One that holds staged work of a session the catalog
    does not know at all is not: :func:`detect_unmanaged_staging` lists it.
    """
    if not config.staging_path.is_dir():
        return []
    return _split_session_dirs(config, conn)[0]


def detect_unmanaged_staging(
    config: LCSASConfig,
    conn: sqlite3.Connection,
) -> list[Path]:
    """Return staging entries that orphan detection can't attribute (#486).

    These are REPORTED, never removed: the root-level files and the
    directories not named like a burn session may be left by the
    single-volume ``prepare()``/``execute()`` path of older releases
    (``<staging>/<label>/`` and ``<staging>/<label>.iso``; removed in
    #699) or belong to something that isn't LCSAS at all,
    so only the owner can tell whether they're stale.  So may a burn
    session's folder with an ISO image or a ``session.json`` that this
    catalog does not know (#1227, :func:`staged_iso_count`).

    Orphaned burn-session directories (see :func:`detect_orphaned_staging`)
    and directories of tracked burn sessions are not listed here.
    """
    staging_root = config.staging_path
    if not staging_root.is_dir():
        return []

    active_dirs = _session_dirs(conn, staging_root)
    unknown = _split_session_dirs(config, conn)[1]
    catalog = config.db_path.resolve()

    unmanaged: list[Path] = []
    for child in sorted(staging_root.iterdir()):
        resolved = child.resolve()
        if resolved == catalog or catalog.is_relative_to(resolved):
            continue  # the catalog itself (or its directory) lives here
        if resolved in active_dirs:
            continue
        if is_session_dir(child) and child not in unknown:
            continue  # an orphaned burn-session dir: detect_orphaned_staging's job
        unmanaged.append(child)
    return unmanaged


def clean_orphaned_staging(paths: list[Path]) -> int:
    """Remove orphaned staging directories, returning the count removed."""
    removed = 0
    for p in paths:
        safe_remove_tree(p)
        removed += 1
    return removed
