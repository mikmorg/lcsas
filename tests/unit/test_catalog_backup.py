"""#1097: ``lcsas catalog backup DEST`` copies the master catalog safely.

The copy is taken with SQLite's online backup API under the catalog lock
(shared), so it is consistent while cron runs other commands; it is one
self-contained file (no WAL), 0600, and never replaces a file without
``--overwrite``.
"""

from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.backup import CatalogBackupError, backup_catalog
from lcsas.db.connection import get_connection, locked_connection
from lcsas.db.locations import create_location
from lcsas.db.schema import create_all, get_schema_version
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume
from lcsas.exceptions import CatalogLockTimeout


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    create_location(conn, "Home")
    for i in range(3):
        vol = create_volume(
            conn, label=f"V_{i}", uuid=f"uuid-{i}", media_type="TEST_TINY",
            capacity_bytes=2_097_152, status="VERIFIED",
        )
        add_volume_copy(conn, vol.volume_id, "Home", commit=False)
    conn.commit()
    create_volume(conn, label="V_WAL", uuid="uuid-wal",
                  media_type="TEST_TINY", capacity_bytes=2_097_152)
    conn.commit()
    conn.close()
    return db


def _labels(db: Path) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {r[0] for r in conn.execute("SELECT label FROM volumes")}
    finally:
        conn.close()


def test_backup_is_a_whole_self_contained_copy(catalog: Path, tmp_path: Path):
    dest = tmp_path / "out" / "backup.db"
    dest.parent.mkdir()
    made = backup_catalog(catalog, dest)

    assert made.volumes == 4 and made.discs == 3
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert _labels(dest) == {"V_0", "V_1", "V_2", "V_WAL"}
    conn = sqlite3.connect(str(dest))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert get_schema_version(conn) == get_schema_version(
            get_connection(catalog))
    finally:
        conn.close()
    # Nothing but the backup in its folder: no -wal, no temporary file.
    assert sorted(p.name for p in dest.parent.iterdir()) == ["backup.db"]


def test_backup_holds_what_is_still_in_the_wal(catalog: Path, tmp_path: Path):
    """A change committed but not yet checkpointed lives in the -wal file:
    a plain copy of catalog.db misses it, the backup does not."""
    import shutil

    conn = sqlite3.connect(str(catalog))
    try:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes) "
            "VALUES ('V_LATE', 'uuid-late', 'TEST_TINY', 2097152)")
        conn.commit()
        assert Path(str(catalog) + "-wal").stat().st_size > 0
        plain = tmp_path / "plain.db"
        shutil.copyfile(catalog, plain)
        assert "V_LATE" not in _labels(plain)

        backup_catalog(catalog, tmp_path / "backup.db")
        assert "V_LATE" in _labels(tmp_path / "backup.db")
    finally:
        conn.close()


def test_existing_file_is_refused_without_force(catalog: Path, tmp_path: Path):
    dest = tmp_path / "backup.db"
    dest.write_bytes(b"an older backup")
    with pytest.raises(CatalogBackupError, match="Add --overwrite"):
        backup_catalog(catalog, dest)
    assert dest.read_bytes() == b"an older backup"

    backup_catalog(catalog, dest, force=True)
    assert _labels(dest) == {"V_0", "V_1", "V_2", "V_WAL"}


@pytest.mark.parametrize("name", ["catalog.db", "catalog.db-wal",
                                  "catalog.db-shm", "catalog.db.lock"])
def test_the_catalog_and_its_files_are_refused_even_with_force(
        catalog: Path, name: str):
    target = catalog.parent / name
    before = target.read_bytes() if target.exists() else None
    with pytest.raises(CatalogBackupError, match="Nothing was written"):
        backup_catalog(catalog, target, force=True)
    assert (target.read_bytes() if target.exists() else None) == before


def test_folder_and_missing_folder_are_refused(catalog: Path, tmp_path: Path):
    with pytest.raises(CatalogBackupError, match="is a folder"):
        backup_catalog(catalog, tmp_path)
    with pytest.raises(CatalogBackupError, match="does not exist"):
        backup_catalog(catalog, tmp_path / "nope" / "backup.db")
    assert not (tmp_path / "nope").exists()


def test_waits_for_a_writer_and_gives_up_after_the_timeout(
        catalog: Path, tmp_path: Path):
    """A command writing the catalog holds the lock exclusive: the backup
    waits for it (here: gives up), and leaves nothing behind."""
    dest = tmp_path / "out"
    dest.mkdir()
    with locked_connection(catalog), pytest.raises(CatalogLockTimeout):
        backup_catalog(catalog, dest / "backup.db", timeout=0.3)
    assert list(dest.iterdir()) == []


def test_cli_backup(catalog: Path, tmp_path: Path, caplog):
    dest = tmp_path / "backup.db"
    assert main(["--catalog", str(catalog), "catalog", "backup", str(dest)]) == 0
    assert "Backed up the master catalog" in caplog.text
    assert "4 volume(s), 3 disc record(s)" in caplog.text
    assert _labels(dest) == {"V_0", "V_1", "V_2", "V_WAL"}

    caplog.clear()
    assert main(["--catalog", str(catalog), "catalog", "backup", str(dest)]) == 1
    assert "already exists. Add --overwrite" in caplog.text
    assert main(["--catalog", str(catalog), "catalog", "backup", str(dest),
                 "--overwrite"]) == 0


def test_cli_refuses_a_missing_catalog_and_creates_none(tmp_path: Path, caplog):
    missing = tmp_path / "typo.db"
    rc = main(["--catalog", str(missing), "catalog", "backup",
               str(tmp_path / "backup.db")])
    assert rc != 0
    assert not missing.exists()
    assert not (tmp_path / "backup.db").exists()
