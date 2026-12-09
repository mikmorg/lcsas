"""A consistent copy of the master catalog (``lcsas catalog backup``, #1097).

The catalog runs in WAL mode, so a plain file copy taken while a command
writes can miss the ``-wal`` file and come out torn.  This copies it with
SQLite's online backup API while holding the catalog lock shared: no
``lcsas`` command can write meanwhile (writers take it exclusive), so a
backup started from cron beside a running ``scan`` or ``stage`` waits for
it, or gives up after ``--lock-timeout``, and never copies half a change.

The copy is written to a temporary file in the destination's folder,
checked, switched out of WAL mode (it is one self-contained file, as a
disc catalog is), and renamed into place, so a failed backup never
leaves a damaged file where a good backup was.  It is created 0600, like
the catalog.  The catalog itself is only read: its schema is not
migrated.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from lcsas.db.connection import locked_connection
from lcsas.exceptions import CatalogError


class CatalogBackupError(CatalogError):
    """A backup refused or failed; nothing was written at the destination."""


@dataclass(frozen=True)
class CatalogBackup:
    """What a backup wrote."""

    dest: Path
    size_bytes: int
    volumes: int
    discs: int


def _check_dest(db_path: Path, dest: Path, *, force: bool) -> None:
    catalog = db_path.resolve()
    target = dest.resolve()
    if target == catalog or (dest.exists() and os.path.samefile(dest, db_path)):
        raise CatalogBackupError(
            f"{dest} is the catalog itself. Give the backup another name. "
            "Nothing was written."
        )
    # Before the --force check: --force must never replace these.
    if target in {Path(str(catalog) + side) for side in ("-wal", "-shm", ".lock")}:
        raise CatalogBackupError(
            f"{dest} is a file the catalog uses. Give the backup another "
            "name. Nothing was written."
        )
    if dest.is_dir():
        raise CatalogBackupError(
            f"{dest} is a folder. Give the backup a file name, for example "
            f"{dest / 'catalog-backup.db'}. Nothing was written."
        )
    if not dest.parent.is_dir():
        raise CatalogBackupError(
            f"The folder {dest.parent} does not exist. Nothing was written."
        )
    if (dest.exists() or dest.is_symlink()) and not force:
        raise CatalogBackupError(
            f"{dest} already exists. Add --force to replace it. Nothing was "
            "written."
        )


def backup_catalog(
    db_path: Path,
    dest: Path,
    *,
    force: bool = False,
    timeout: float | None = None,
) -> CatalogBackup:
    """Copy the catalog at *db_path* to *dest* (see the module docstring).

    The caller has checked that *db_path* is a catalog (opening it here
    would create a missing file).  Raises :class:`CatalogBackupError`
    when *dest* exists without *force*, is the catalog or one of its
    files, is a folder, or the copy fails its check; and
    :class:`~lcsas.exceptions.CatalogLockTimeout` when the lock is not
    free within *timeout* seconds.
    """
    db_path = Path(db_path)
    dest = Path(dest)
    _check_dest(db_path, dest, force=force)

    fd, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp",
    )
    os.close(fd)  # mkstemp made it 0600; SQLite writes it from here
    tmp = Path(tmp_name)
    try:
        with locked_connection(db_path, exclusive=False, timeout=timeout) as src:
            out = sqlite3.connect(str(tmp))
            try:
                src.backup(out)
                # One self-contained file: no -wal beside the backup.
                out.execute("PRAGMA journal_mode=DELETE")
                check = out.execute("PRAGMA quick_check").fetchone()
                if check is None or check[0] != "ok":
                    raise CatalogBackupError(
                        f"The copy failed its check ({check[0] if check else 'no answer'}). "
                        f"Nothing was written at {dest}."
                    )
                volumes = int(out.execute("SELECT COUNT(*) FROM volumes").fetchone()[0])
                discs = int(out.execute(
                    "SELECT COUNT(*) FROM volume_copies").fetchone()[0])
            finally:
                out.close()
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        with contextlib.suppress(OSError):
            dir_fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return CatalogBackup(dest=dest, size_bytes=dest.stat().st_size,
                         volumes=volumes, discs=discs)
