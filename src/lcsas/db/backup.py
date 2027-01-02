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
    # Before the --overwrite check: --overwrite must never replace these.
    if target in {Path(str(catalog) + side) for side in ("-wal", "-shm", ".lock", ".mirrors.lock")}:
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
            f"{dest} already exists. Add --overwrite to replace it. Nothing was "
            "written."
        )


def _count(conn: sqlite3.Connection, table: str) -> int:
    """The rows of *table*; 0 when the catalog has no such table (an old
    or partial one: only the check decides whether a copy is good)."""
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def copy_catalog(src: sqlite3.Connection, dest: Path) -> tuple[int, int]:
    """Copy the open catalog *src* to *dest*: the copy at the heart of a
    backup.  Returns its count of volumes and of disc records.

    The caller holds the catalog lock (shared for ``catalog backup``,
    exclusive for the copy :func:`~lcsas.db.schema.ensure_schema` makes
    before an upgrade, #1203).  The copy goes to a temporary 0600 file in
    *dest*'s folder, is checked and switched out of WAL mode, and is then
    renamed onto *dest*, which it replaces.  Raises
    :class:`CatalogBackupError` when the check fails and ``OSError`` or
    ``sqlite3.Error`` when the copy cannot be written; nothing is then
    left at *dest* or beside it.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp",
    )
    os.close(fd)  # mkstemp made it 0600; SQLite writes it from here
    tmp = Path(tmp_name)
    try:
        out = sqlite3.connect(str(tmp))
        try:
            src.backup(out)
            # One self-contained file: no -wal beside the copy.
            out.execute("PRAGMA journal_mode=DELETE")
            check = out.execute("PRAGMA quick_check").fetchone()
            if check is None or check[0] != "ok":
                raise CatalogBackupError(
                    f"The copy failed its check ({check[0] if check else 'no answer'}). "
                    f"Nothing was written at {dest}."
                )
            volumes = _count(out, "volumes")
            discs = _count(out, "volume_copies")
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
    return volumes, discs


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

    with locked_connection(db_path, exclusive=False, timeout=timeout) as src:
        volumes, discs = copy_catalog(src, dest)
    return CatalogBackup(dest=dest, size_bytes=dest.stat().st_size,
                         volumes=volumes, discs=discs)


def catalog_file(conn: sqlite3.Connection) -> Path | None:
    """The file of *conn*'s main database, or None for an in-memory or
    temporary one."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def _before_upgrade_paths(db_file: Path, version: int) -> tuple[Path | None, Path]:
    """The newest copy already saved before an upgrade from *version*
    (None when there is none), and the name for a new one:
    ``<catalog>.v<version>-before-upgrade``, then the same name with
    ``.2``, ``.3``, ...  A copy already there is never replaced."""
    base = db_file.with_name(f"{db_file.name}.v{version}-before-upgrade")
    newest: Path | None = None
    path, n = base, 1
    while path.exists() or path.is_symlink():
        newest = path
        n += 1
        path = base.with_name(f"{base.name}.{n}")
    return newest, path


def _same_bytes(a: Path, b: Path) -> bool:
    """True when the files *a* and *b* hold the same bytes."""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                chunk = fa.read(1 << 20)
                if chunk != fb.read(1 << 20):
                    return False
                if not chunk:
                    return True
    except OSError:
        return False


def save_before_upgrade(
    conn: sqlite3.Connection, version: int, target: int,
) -> Path | None:
    """Copy the catalog of *conn*, at schema *version*, beside itself
    before it is upgraded to *target* (#1203).  Returns the copy, or None
    for a catalog that is not a file.  When the newest copy already saved
    from *version* holds the same bytes (an upgrade that failed, and
    nothing changed since), that copy is returned and no new one is kept.

    The caller holds the catalog lock, as :func:`ensure_schema` runs
    under it.  An LCSAS older than the upgrade can still open the copy.
    Raises :class:`CatalogBackupError` when the copy cannot be made: the
    caller then must not upgrade.
    """
    db_file = catalog_file(conn)
    if db_file is None:
        return None
    newest, dest = _before_upgrade_paths(db_file, version)
    try:
        copy_catalog(conn, dest)
    except (OSError, sqlite3.Error, CatalogBackupError) as exc:
        raise CatalogBackupError(
            f"Could not save a copy of the catalog at {db_file} before "
            f"upgrading it from schema v{version} to v{target}: {exc}. "
            f"Nothing was changed: the catalog is still v{version}.",
            recovery_hint=(
                f"Make room or fix the permissions in {db_file.parent}, "
                "then run the command again. Until then an older LCSAS "
                "still opens the catalog."
            ),
        ) from exc
    # A migration that fails on every run (an hourly cron) must not leave
    # a new copy each time: when nothing changed since the newest copy,
    # the two hold the same bytes (the backup API copies the same pages
    # the same way), and the newest copy is kept instead.
    if newest is not None and _same_bytes(newest, dest):
        with contextlib.suppress(OSError):
            dest.unlink()
        return newest
    return dest
