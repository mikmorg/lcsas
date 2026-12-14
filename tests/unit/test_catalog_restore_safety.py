"""Putting back, losing or upgrading the master catalog leaves a right one.

#1180: a catalog backup copied back after more discs were burned numbered
the next volumes as discs already burned.  ``stage`` now reads the burn
receipts beside the catalog and refuses while one names a label above
every label the catalog knows; the lost-catalog rebuild from the newest
disc clears it.

#1205: a ``catalog.db-wal`` left by a command that died was applied to a
backup copied over the catalog.  The documented restore moves the
catalog aside with every file beside it whose name starts with its name.

#1203: the first write of a newer LCSAS upgraded the catalog one way and
said so only afterwards.  It now saves the catalog beside itself first,
under the lock, names the copy before it upgrades, and does not upgrade
when the copy fails.
"""

from __future__ import annotations

import gzip
import re
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest

from lcsas.burn.receipt import BurnReceipt
from lcsas.cli.main import main
from lcsas.db.backup import CatalogBackupError, backup_catalog
from lcsas.db.connection import get_connection
from lcsas.db.label_mark import (
    CatalogBehindDiscsError,
    label_high_water,
    labels_above_mark,
    next_label_seq,
    raise_label_high_water,
    refuse_catalog_behind_receipts,
)
from lcsas.db.schema import create_all, ensure_schema
from lcsas.db.volumes import create_volume

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"
V10_CATALOG = FIXTURES / "schema-v10" / "catalog.db.gz"


def _label(n: int) -> str:
    return f"LCSAS_BD25_2026_{n:04d}"


def _stage_volume(conn: sqlite3.Connection, n: int) -> None:
    """Record volume *n* as stage does: the row and the label mark in one
    transaction."""
    create_volume(conn, _label(n), f"uuid-{n}", "BD25", 25, "Home_Shelf",
                  "VERIFIED", commit=False)
    raise_label_high_water(conn, n)
    conn.commit()


def _write_receipt(receipts: Path, n: int) -> Path:
    path = receipts / f"S1_{_label(n)}_Home_Shelf.json"
    BurnReceipt(
        volume_label=_label(n), session_id="S1", location="Home_Shelf",
        device="/dev/sr0", burn_date="2026-12-01T00:00:00+00:00",
        iso_sha256="ab" * 32, verify_passed=True,
    ).write(path)
    return path


def _labels(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {str(r[0]) for r in conn.execute("SELECT label FROM volumes")}
    finally:
        conn.close()


def _version(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute(
            "SELECT MAX(version) FROM schema_version").fetchone()[0])
    finally:
        conn.close()


def _put_back(backup: Path, db: Path) -> Path:
    """The documented restore (occasional-tasks.md, "The master catalog is
    lost"): move the catalog and every file beside it whose name starts
    with its name into another folder, then copy the backup in place."""
    old = db.parent / "catalog-old"
    old.mkdir()
    for f in db.parent.glob(db.name + "*"):
        f.rename(old / f.name)
    shutil.copy(backup, db)
    return old


# ---------------------------------------------------------------------------
# #1180: label numbers after a catalog backup is put back
# ---------------------------------------------------------------------------


@pytest.fixture
def restored(tmp_path: Path) -> tuple[Path, Path]:
    """Volume 1, a backup, volumes 2 and 3 burned with receipts, then the
    backup put back.  Returns the catalog and the old catalog moved aside."""
    db = tmp_path / "catalog.db"
    receipts = tmp_path / "receipts"
    conn = get_connection(db)
    ensure_schema(conn)
    _stage_volume(conn, 1)
    conn.close()
    _write_receipt(receipts, 1)
    backup = tmp_path / "usb" / "catalog-backup.db"
    backup.parent.mkdir()
    backup_catalog(db, backup)

    conn = get_connection(db)
    for n in (2, 3):
        _stage_volume(conn, n)
        _write_receipt(receipts, n)
    # The live catalog is not behind its own receipts.
    refuse_catalog_behind_receipts(conn, db)
    conn.close()

    old = _put_back(backup, db)
    return db, old / "catalog.db"


def test_a_backup_put_back_after_later_burns_is_refused(restored):
    db, _old = restored
    conn = get_connection(db)
    try:
        # The hole: numbering on from the backup would issue 2 again.
        assert next_label_seq(conn, "LCSAS") == 2
        assert labels_above_mark(conn, db.parent / "receipts") == [
            _label(2), _label(3)]
        with pytest.raises(CatalogBehindDiscsError) as err:
            refuse_catalog_behind_receipts(conn, db)
    finally:
        conn.close()
    msg = str(err.value)
    assert f"name {_label(2)}, {_label(3)}, numbered above" in msg
    assert "its highest number is 1" in msg
    assert "Nothing was staged." in msg
    hint = err.value.recovery_hint
    assert "The master catalog is lost" in hint
    # The catalog's file as SQLite names it (absolute, maybe resolved).
    assert re.search(r"lcsas catalog rebuild <newest disc folder> --output "
                     r"\S*/catalog\.db'", hint), hint


def test_the_rebuild_from_the_newest_disc_clears_the_refusal(
    restored, tmp_path: Path,
):
    """The remedy works: a catalog rebuilt from the newest disc carries
    that disc's mark, so the stage goes on and numbers after it."""
    from lcsas.db.rebuild import rebuild_catalog

    db, old = restored
    disc = tmp_path / "disc3"
    disc.mkdir()
    shutil.copy(old, disc / "catalog.db")
    aside = tmp_path / "catalog-before-rebuild"
    aside.mkdir()
    for f in tmp_path.glob("catalog.db*"):
        f.rename(aside / f.name)

    result = rebuild_catalog([disc], db)
    assert result.discs_processed == 1, result.errors
    conn = get_connection(db)
    try:
        refuse_catalog_behind_receipts(conn, db)
        assert next_label_seq(conn, "LCSAS") == 4
    finally:
        conn.close()


def test_unreadable_and_foreign_receipts_do_not_refuse(tmp_path: Path):
    db = tmp_path / "catalog.db"
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    (receipts / "junk.json").write_text("not json", encoding="utf-8")
    (receipts / "list.json").write_text("[]", encoding="utf-8")
    conn = get_connection(db)
    try:
        ensure_schema(conn)
        # No receipts folder at all, then only unreadable files.
        refuse_catalog_behind_receipts(conn, tmp_path / "none" / "catalog.db")
        refuse_catalog_behind_receipts(conn, db)
        # A label number at or below the mark is not "behind": a deleted
        # volume keeps its number (#676).
        _stage_volume(conn, 4)
        conn.execute("DELETE FROM volumes")
        conn.commit()
        assert label_high_water(conn) == 4
        _write_receipt(receipts, 4)
        refuse_catalog_behind_receipts(conn, db)
    finally:
        conn.close()


def test_stage_refuses_before_anything_else(tmp_path: Path):
    """``stage`` (and ``consolidate --execute``, which stages through it)
    refuses first, a dry run too."""
    from unittest.mock import MagicMock

    from lcsas.burn.operator import NullOperatorPrompt
    from lcsas.burn.orchestrator import BurnOrchestrator
    from tests.unit.test_session_pipeline import _make_config

    config = _make_config(tmp_path, num_repos=1)
    _write_receipt(config.db_path.parent / "receipts", 5)
    conn = get_connection(config.db_path)
    try:
        create_all(conn)
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock(),
                                prompt=NullOperatorPrompt())
        with pytest.raises(CatalogBehindDiscsError, match=_label(5)):
            orch.stage(dry_run=True)
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 0
    finally:
        conn.close()


def test_import_of_a_receipt_above_the_mark_names_the_rebuild(
    restored, tmp_path: Path, caplog: pytest.LogCaptureFixture,
):
    from lcsas.burn.receipt_import import Imported, ReceiptImport

    db, _old = restored
    receipt = next((db.parent / "receipts").glob(f"*{_label(3)}*"))
    other = BurnReceipt(
        volume_label="VOL_NOT_IN_CATALOG", session_id="S1",
        location="Home_Shelf", device="/dev/sr0", burn_date="2026-12-01",
        iso_sha256="ab" * 32, verify_passed=True,
    )
    other.write(tmp_path / "other.json")
    conn = get_connection(db)
    try:
        run = ReceiptImport(conn)
        assert run.import_file(receipt) is Imported.REFUSED
        assert (f"Volume '{_label(3)}' not found, skipping. Its number is "
                "above every label in this catalog") in caplog.text
        assert "The master catalog is lost" in caplog.text
        caplog.clear()
        # A label with no number above the mark keeps the short refusal.
        assert run.import_file(tmp_path / "other.json") is Imported.REFUSED
        assert "Volume 'VOL_NOT_IN_CATALOG' not found, skipping." \
            in caplog.text
        assert "Its number" not in caplog.text
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# #1205: a leftover -wal is not applied to the backup put back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("documented", [True, False])
def test_the_documented_restore_leaves_a_dead_commands_wal_behind(
    tmp_path: Path, documented: bool,
):
    """Moved aside, the -wal stays with the old catalog.  Left beside the
    catalog (the old instruction, a plain copy over it), SQLite applies it
    to the backup: the dead command's volume comes back (#1205)."""
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    _stage_volume(conn, 1)
    conn.close()
    backup = tmp_path / "usb" / "catalog-backup.db"
    backup.parent.mkdir()
    backup_catalog(db, backup)

    # A later command commits, and dies before its -wal is checkpointed:
    # the -wal is kept as it was at that moment.
    conn = get_connection(db)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    _stage_volume(conn, 2)
    wal = Path(str(db) + "-wal")
    left = wal.read_bytes()
    conn.close()
    wal.write_bytes(left)

    if documented:
        old = _put_back(backup, db)
        assert (old / "catalog.db-wal").exists()
        assert not wal.exists()
    else:
        shutil.copy(backup, db)
    conn = get_connection(db)
    try:
        labels = {r[0] for r in conn.execute("SELECT label FROM volumes")}
    finally:
        conn.close()
    assert labels == ({_label(1)} if documented else {_label(1), _label(2)})


def test_backup_says_how_to_put_it_back(tmp_path: Path,
                                        caplog: pytest.LogCaptureFixture):
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    conn.close()
    assert main(["--catalog", str(db), "catalog", "backup",
                 str(tmp_path / "b.db")]) == 0
    assert (f"move {db} and every file beside it whose name starts with "
            "catalog.db into another folder (a catalog.db-wal left there "
            "would be applied to the backup)") in caplog.text
    assert "Use it only if no disc was burned after it" in caplog.text


def test_damaged_catalog_hint_moves_its_files_aside(tmp_path: Path):
    from lcsas.exceptions import CatalogUnreadableError

    db = tmp_path / "catalog.db"
    db.write_bytes(b"not a catalog" * 100)
    with pytest.raises(CatalogUnreadableError) as err:
        get_connection(db)
    hint = err.value.recovery_hint
    assert "every file beside it whose name starts with catalog.db" in hint
    assert "if no disc was burned after it" in hint


# ---------------------------------------------------------------------------
# #1203: a copy before the upgrade
# ---------------------------------------------------------------------------


def _v10(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    with gzip.open(V10_CATALOG, "rb") as f:
        db.write_bytes(f.read())
    return db


def test_upgrade_saves_the_catalog_first(tmp_path: Path):
    db = _v10(tmp_path)
    before = _labels(db)
    conn = get_connection(db)
    try:
        assert ensure_schema(conn) == 11
    finally:
        conn.close()
    saved = tmp_path / "catalog.db.v10-before-upgrade"
    assert _version(saved) == 10 and _version(db) == 11
    assert _labels(saved) == before
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    conn = sqlite3.connect(saved)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()
    # No temporary file is left beside it.
    assert not list(tmp_path.glob(".catalog.db*"))


def test_an_earlier_copy_is_never_replaced(tmp_path: Path):
    db = _v10(tmp_path)
    first = tmp_path / "catalog.db.v10-before-upgrade"
    first.write_bytes(b"an earlier attempt")
    conn = get_connection(db)
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    assert first.read_bytes() == b"an earlier attempt"
    assert _version(tmp_path / "catalog.db.v10-before-upgrade.2") == 10


def test_no_upgrade_when_the_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    db = _v10(tmp_path)

    def _no_room(src: sqlite3.Connection, dest: Path) -> tuple[int, int]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("lcsas.db.backup.copy_catalog", _no_room)
    conn = get_connection(db)
    try:
        with pytest.raises(CatalogBackupError, match="still v10"):
            ensure_schema(conn)
    finally:
        conn.close()
    assert _version(db) == 10
    caplog.clear()
    assert main(["--catalog", str(db), "meta", "record", "--location",
                 "Home_Shelf"]) == 1
    assert (f"Could not save a copy of the catalog at {db} before upgrading "
            "it from schema v10 to v11") in caplog.text
    assert "Upgrading the catalog" not in caplog.text
    assert _version(db) == 10
    assert not list(tmp_path.glob("*before-upgrade*"))


def test_a_read_neither_upgrades_nor_copies(tmp_path: Path):
    """``volume impact`` reads (#1214): it used to upgrade the catalog
    without the lock."""
    db = _v10(tmp_path)
    label = sorted(_labels(db))[0]
    assert main(["--catalog", str(db), "volume", "impact", label]) == 0
    assert main(["--catalog", str(db), "status"]) == 0
    assert _version(db) == 10
    assert not list(tmp_path.glob("*before-upgrade*"))


def test_a_catalog_too_old_to_upgrade_gets_no_copy(tmp_path: Path):
    from lcsas.db.schema import SchemaVersionError
    from tests.unit.test_db_schema import V4_HISTORICAL_DDL

    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    conn.executescript(V4_HISTORICAL_DDL)
    conn.close()
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(SchemaVersionError):
            ensure_schema(conn)
    finally:
        conn.close()
    assert not list(tmp_path.glob("*before-upgrade*"))


def test_a_new_catalog_gets_no_copy(tmp_path: Path):
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    try:
        ensure_schema(conn)
        ensure_schema(conn)
    finally:
        conn.close()
    assert not list(tmp_path.glob("*before-upgrade*"))
