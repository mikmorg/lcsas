"""Putting back, losing or upgrading the master catalog leaves a right one.

#1180: a catalog backup copied back after more discs were burned numbered
the next volumes as discs already burned, and did not know discs burned
after it.  ``stage`` now reads the burn receipts beside the catalog and
refuses while one names a label above every label the catalog knows (the
remedy: the lost-catalog rebuild from the newest disc), or a disc whose
volume the catalog still has waiting with no disc recorded (the remedy:
``catalog import-receipts``).

#1205: a ``catalog.db-wal`` left by a command that died was applied to a
backup copied over the catalog.  The guide's restore moves the catalog
aside with its ``-wal`` and ``-shm`` files first; the test runs the
guide's own lines.

#1203: the first write of a newer LCSAS upgraded the catalog one way and
said so only afterwards.  It now saves the catalog beside itself first,
under the lock, names the copy before it upgrades, and does not upgrade
when the copy fails.

Every test goes through interfaces that exist before these fixes (stage,
import-receipts, ensure_schema, the CLI, the guide), so on the old code
each one fails on its own assertion; the few that only guard against a
false refusal or a stray copy say so.
"""

from __future__ import annotations

import dataclasses
import glob
import gzip
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, NothingToStageError
from lcsas.burn.receipt import BurnReceipt
from lcsas.burn.receipt_import import Imported, ReceiptImport
from lcsas.cli.main import main
from lcsas.config.settings import LCSASConfig
from lcsas.db.backup import CatalogBackupError, backup_catalog
from lcsas.db.connection import get_connection
from lcsas.db.label_mark import next_label_seq, raise_label_high_water
from lcsas.db.locations import ensure_location
from lcsas.db.repos import register_repo
from lcsas.db.schema import CURRENT_SCHEMA_VERSION, ensure_schema
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume
from lcsas.exceptions import CatalogError
from tests.unit.test_session_pipeline import _make_config

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE = REPO_ROOT / "docs" / "guides" / "occasional-tasks.md"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"
V10_CATALOG = FIXTURES / "schema-v10" / "catalog.db.gz"


def _label(n: int) -> str:
    return f"LCSAS_BD25_2026_{n:04d}"


def _new_catalog(config: LCSASConfig) -> Path:
    """The config's catalog, created, with its repositories registered."""
    conn = get_connection(config.db_path)
    try:
        ensure_schema(conn)
        for name, repo in config.repositories.items():
            register_repo(conn, name, name.title(), str(repo.mirror_path))
        conn.commit()
    finally:
        conn.close()
    return config.db_path


def _stage_volume(db: Path, n: int, *, burned: bool = True) -> None:
    """Record volume *n* as stage does (the row and the label mark in one
    transaction) and, when *burned*, its disc as burn does."""
    conn = get_connection(db)
    try:
        vol = create_volume(conn, _label(n), f"uuid-{n}", "BD25", 25,
                            "Home_Shelf", "VERIFIED" if burned else "STAGING",
                            commit=False)
        raise_label_high_water(conn, n)
        if burned:
            ensure_location(conn, "Home_Shelf")
            add_volume_copy(conn, vol.volume_id, "Home_Shelf", commit=False)
        conn.commit()
    finally:
        conn.close()


def _burn_disc(db: Path, n: int) -> None:
    """What a burn (or import-receipts) records for volume *n*'s disc."""
    conn = get_connection(db)
    try:
        (vid,) = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                              (_label(n),)).fetchone()
        conn.execute("UPDATE volumes SET status = 'VERIFIED' "
                     "WHERE volume_id = ?", (vid,))
        ensure_location(conn, "Home_Shelf")
        add_volume_copy(conn, vid, "Home_Shelf", commit=False)
        conn.commit()
    finally:
        conn.close()


def _write_receipt(receipts: Path, n: int, *, verify_passed: bool = True,
                   label: str | None = None) -> Path:
    label = label or _label(n)
    path = receipts / f"S1_{label}_Home_Shelf.json"
    BurnReceipt(
        volume_label=label, session_id="S1", location="Home_Shelf",
        device="/dev/sr0", burn_date="2026-12-01T00:00:00+00:00",
        iso_sha256="ab" * 32, verify_passed=verify_passed,
    ).write(path)
    return path


def _stage_dry_run(config: LCSASConfig, db: Path | None = None) -> None:
    conn = get_connection(db or config.db_path)
    try:
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock(),
                                prompt=NullOperatorPrompt())
        orch.stage(dry_run=True)
    finally:
        conn.close()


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


def _guide_restore_lines() -> list[str]:
    """The command lines of the guide's backup restore: the first bash
    block of "The master catalog is lost"."""
    text = GUIDE.read_text(encoding="utf-8")
    section = text[text.index("## The master catalog is lost"):]
    block = re.search(r"```bash\n(.*?)```", section, re.DOTALL)
    assert block, "no command block in 'The master catalog is lost'"
    return [ln.strip() for ln in block.group(1).splitlines() if ln.strip()]


def _run_guide_restore(home: Path, backup: Path, db: Path) -> None:
    """Run the guide's restore lines with ``~/lcsas`` as *home* and the
    USB stick's backup as *backup*: the shell lines in bash, the lcsas
    lines through the API they name."""
    for line in _guide_restore_lines():
        line = (line.replace("~/lcsas", str(home))
                .replace("/media/$USER/USBSTICK/catalog-backup.db",
                         str(backup)))
        if line.startswith("lcsas "):
            argv = shlex.split(line)[1:]
            assert argv[:2] == ["catalog", "import-receipts"], line
            files = [Path(p) for a in argv[2:] for p in sorted(glob.glob(a))]
            conn = get_connection(db)
            try:
                run = ReceiptImport(conn)
                for f in files:
                    run.import_file(f)
            finally:
                conn.close()
        else:
            subprocess.run(["bash", "-c", line], check=False,
                           capture_output=True)


# ---------------------------------------------------------------------------
# #1180: a catalog backup put back
# ---------------------------------------------------------------------------


@pytest.fixture
def restored(tmp_path: Path) -> tuple[LCSASConfig, Path]:
    """Volume 1 burned, a backup, volumes 2 and 3 staged and burned with
    their receipts, then the backup put back.  Returns the config and the
    old catalog, moved aside."""
    config = _make_config(tmp_path, num_repos=1)
    db = _new_catalog(config)
    receipts = db.parent / "receipts"
    _stage_volume(db, 1)
    _write_receipt(receipts, 1)
    backup = tmp_path / "usb" / "catalog-backup.db"
    backup.parent.mkdir()
    backup_catalog(db, backup)
    for n in (2, 3):
        _stage_volume(db, n)
        _write_receipt(receipts, n)
    # The live catalog is not refused by its own receipts.
    with pytest.raises(NothingToStageError):
        _stage_dry_run(config)

    old = tmp_path / "catalog-old"
    old.mkdir()
    for name in ("catalog.db", "catalog.db-wal", "catalog.db-shm"):
        if (db.parent / name).exists():
            (db.parent / name).rename(old / name)
    shutil.copy(backup, db)
    return config, old / "catalog.db"


def test_a_backup_older_than_a_staged_volume_is_refused(restored):
    config, _old = restored
    conn = get_connection(config.db_path)
    try:
        # The hole: numbering on from the backup would issue 2 again.
        assert next_label_seq(conn, "LCSAS") == 2
    finally:
        conn.close()
    with pytest.raises(CatalogError) as err:
        _stage_dry_run(config)
    msg = str(err.value)
    assert f"name {_label(2)}, {_label(3)}, numbered above" in msg
    assert "its highest number is 1" in msg
    assert "Nothing was staged." in msg
    hint = err.value.recovery_hint
    assert "The master catalog is lost" in hint
    assert re.search(r"lcsas catalog rebuild <newest disc folder> --output "
                     r"\S*/catalog\.db'", hint), hint
    assert "move catalog.db, catalog.db-wal and catalog.db-shm out of" in hint
    assert "Only if those receipts are not from this archive" in hint
    assert "never move them when this catalog was copied back" in hint


def test_the_rebuild_from_the_newest_disc_clears_the_refusal(
    restored, tmp_path: Path,
):
    """Guards against a refusal the remedy cannot clear: a catalog rebuilt
    from the newest disc carries that disc's mark.  (Passes on the old
    code too, which refused nothing.)"""
    from lcsas.db.rebuild import rebuild_catalog

    config, old = restored
    db = config.db_path
    disc = tmp_path / "disc3"
    disc.mkdir()
    shutil.copy(old, disc / "catalog.db")
    aside = tmp_path / "catalog-before-rebuild"
    aside.mkdir()
    for name in ("catalog.db", "catalog.db-wal", "catalog.db-shm"):
        if (tmp_path / name).exists():
            (tmp_path / name).rename(aside / name)

    result = rebuild_catalog([disc], db)
    assert result.discs_processed == 1, result.errors
    with pytest.raises(NothingToStageError):
        _stage_dry_run(config)
    conn = get_connection(db)
    try:
        assert next_label_seq(conn, "LCSAS") == 4
    finally:
        conn.close()


def test_a_backup_between_a_stage_and_its_burn_is_refused(tmp_path: Path):
    """The backup has volumes 2 and 3 staged; disc 2 is burned after it,
    disc 3 fails its read-back.  The stage says to record disc 2 from its
    receipt, and once it is recorded the stage goes on."""
    config = _make_config(tmp_path, num_repos=1)
    db = _new_catalog(config)
    receipts = db.parent / "receipts"
    _stage_volume(db, 1)
    _write_receipt(receipts, 1)
    _stage_volume(db, 2, burned=False)
    _stage_volume(db, 3, burned=False)
    backup = tmp_path / "catalog-backup.db"
    backup_catalog(db, backup)
    _burn_disc(db, 2)
    _write_receipt(receipts, 2)
    # A failed read-back leaves its volume waiting for a new disc: no
    # refusal for it.
    _write_receipt(receipts, 3, verify_passed=False)
    shutil.copy(backup, db)

    with pytest.raises(CatalogError) as err:
        _stage_dry_run(config)
    msg = str(err.value)
    assert f"does not know that discs of {_label(2)} were burned" in msg
    assert _label(3) not in msg
    assert "catalog import-receipts" in err.value.recovery_hint
    assert "Only if those receipts are not from this archive" \
        in err.value.recovery_hint

    _burn_disc(db, 2)  # what import-receipts records
    with pytest.raises(NothingToStageError):
        _stage_dry_run(config)


def test_the_receipts_read_are_those_beside_the_open_catalog(
    tmp_path: Path,
):
    """``--catalog`` wins over the config's path: the receipts read are
    those beside the catalog that is open, where import-receipts keeps
    its copies, not those beside the config's catalog."""
    config = _make_config(tmp_path, num_repos=1)
    _write_receipt(config.db_path.parent / "receipts", 7)  # the config's
    other = tmp_path / "rehearsal" / "catalog.db"
    other.parent.mkdir()
    _new_catalog(dataclasses.replace(config, db_path=other))
    with pytest.raises(NothingToStageError):
        _stage_dry_run(config, other)
    _write_receipt(other.parent / "receipts", 7)
    with pytest.raises(CatalogError, match=_label(7)):
        _stage_dry_run(config, other)


def test_unreadable_receipts_and_numbers_at_the_mark_do_not_refuse(
    tmp_path: Path,
):
    """Guards against a false refusal (passes on the old code too)."""
    config = _make_config(tmp_path, num_repos=1)
    db = _new_catalog(config)
    receipts = db.parent / "receipts"
    receipts.mkdir()
    (receipts / "junk.json").write_text("not json", encoding="utf-8")
    (receipts / "list.json").write_text("[]", encoding="utf-8")
    # A deleted volume keeps its number (#676): its receipt is not ahead.
    _stage_volume(db, 4)
    conn = get_connection(db)
    conn.execute("DELETE FROM volume_copies")
    conn.execute("DELETE FROM volumes")
    conn.commit()
    conn.close()
    _write_receipt(receipts, 4)
    with pytest.raises(NothingToStageError):
        _stage_dry_run(config)


def test_import_of_a_receipt_above_the_mark_names_the_rebuild(
    restored, tmp_path: Path, caplog: pytest.LogCaptureFixture,
):
    config, _old = restored
    receipt = next((config.db_path.parent / "receipts").glob(
        f"*{_label(3)}*"))
    other = _write_receipt(tmp_path / "elsewhere", 0,
                           label="VOL_NOT_IN_CATALOG")
    conn = get_connection(config.db_path)
    try:
        run = ReceiptImport(conn)
        assert run.import_file(receipt) is Imported.REFUSED
        assert (f"Volume '{_label(3)}' not found, skipping. Its number is "
                "above every label in this catalog") in caplog.text
        assert "The master catalog is lost" in caplog.text
        caplog.clear()
        # A label with no number above the mark keeps the short refusal.
        assert run.import_file(other) is Imported.REFUSED
        assert "Volume 'VOL_NOT_IN_CATALOG' not found, skipping." \
            in caplog.text
        assert "Its number" not in caplog.text
    finally:
        conn.close()


def test_import_of_a_receipt_of_a_deleted_volume_says_what_the_disc_is(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
):
    """#1299: a disc burned from an ISO left over from an aborted session.
    Its number was given out, so the volume was deleted: the refusal says
    not to keep the disc with the others."""
    config = _make_config(tmp_path, num_repos=1)
    db = _new_catalog(config)
    _stage_volume(db, 4)
    conn = get_connection(db)
    try:
        conn.execute("DELETE FROM volume_copies")
        conn.execute("DELETE FROM volumes")
        conn.commit()
        run = ReceiptImport(conn)
        with caplog.at_level("WARNING"):
            assert run.import_file(_write_receipt(
                tmp_path / "elsewhere", 4)) is Imported.REFUSED
        assert f"Volume '{_label(4)}' not found, skipping." in caplog.text
        assert "the volume was deleted" in caplog.text
        assert "do not keep it with the others" in caplog.text
        assert "above every label" not in caplog.text
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# #1205: the guide's restore leaves a dead command's -wal behind
# ---------------------------------------------------------------------------


def test_the_guides_restore_keeps_a_dead_commands_wal_off_the_backup(
    tmp_path: Path,
):
    """The guide's lines, run as written: the -wal goes with the old
    catalog, other files beside it stay, and the backup comes back as it
    was."""
    home = tmp_path / "lcsas"
    home.mkdir()
    db = home / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    conn.close()
    _stage_volume(db, 1)
    (home / "catalog.db.estate-card").write_text("card", encoding="utf-8")
    backup = tmp_path / "usb" / "catalog-backup.db"
    backup.parent.mkdir()
    backup_catalog(db, backup)

    # A later command commits, and dies before its -wal is checkpointed:
    # the -wal is kept as it was at that moment.
    conn = get_connection(db)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    create_volume(conn, _label(2), "uuid-2", "BD25", 25, "Home_Shelf",
                  "VERIFIED")
    wal = Path(str(db) + "-wal")
    left = wal.read_bytes()
    conn.close()
    wal.write_bytes(left)

    _run_guide_restore(home, backup, db)
    assert not wal.exists()
    assert (home / "catalog.db.estate-card").exists()
    assert _labels(db) == {_label(1)}


def test_backup_says_how_to_put_it_back(tmp_path: Path,
                                        caplog: pytest.LogCaptureFixture):
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    conn.close()
    assert main(["--catalog", str(db), "catalog", "backup",
                 str(tmp_path / "b.db")]) == 0
    text = " ".join(caplog.text.split())
    assert ("move catalog.db, catalog.db-wal and catalog.db-shm (those that "
            f"are there) out of {tmp_path} into another folder (a "
            "catalog.db-wal left there would be applied to the backup)") \
        in text
    assert ("then record the discs burned since it: lcsas catalog "
            f"import-receipts {tmp_path / 'receipts'}/*.json") in text


def test_damaged_catalog_hint_moves_its_files_aside(tmp_path: Path):
    from lcsas.exceptions import CatalogUnreadableError

    db = tmp_path / "catalog.db"
    db.write_bytes(b"not a catalog" * 100)
    with pytest.raises(CatalogUnreadableError) as err:
        get_connection(db)
    hint = err.value.recovery_hint
    assert ("Move catalog.db, catalog.db-wal and catalog.db-shm (those that "
            "are there) into another folder") in hint
    assert "lcsas catalog import-receipts" in hint


# ---------------------------------------------------------------------------
# #1203: a copy before the upgrade
# ---------------------------------------------------------------------------


def _v10(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    with gzip.open(V10_CATALOG, "rb") as f:
        db.write_bytes(f.read())
    return db


def _upgrade(db: Path) -> int:
    conn = get_connection(db)
    try:
        return ensure_schema(conn)
    finally:
        conn.close()


def test_upgrade_saves_the_catalog_first(tmp_path: Path):
    db = _v10(tmp_path)
    before = _labels(db)
    assert _upgrade(db) == CURRENT_SCHEMA_VERSION
    saved = tmp_path / "catalog.db.v10-before-upgrade"
    assert _version(saved) == 10
    assert _version(db) == CURRENT_SCHEMA_VERSION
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
    _upgrade(db)
    assert first.read_bytes() == b"an earlier attempt"
    assert _version(tmp_path / "catalog.db.v10-before-upgrade.2") == 10


def test_a_migration_that_keeps_failing_keeps_one_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """An hourly cron on a migration that fails each time: one copy, and
    a new one only once the catalog changed."""
    db = _v10(tmp_path)

    def _fails(conn: sqlite3.Connection) -> None:
        raise RuntimeError("migration failed")

    monkeypatch.setattr("lcsas.db.schema.create_all", _fails)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            _upgrade(db)
    assert sorted(p.name for p in tmp_path.glob("*before-upgrade*")) == [
        "catalog.db.v10-before-upgrade"]
    conn = sqlite3.connect(db)
    conn.execute("UPDATE volumes SET used_bytes = used_bytes + 1")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError):
        _upgrade(db)
    assert sorted(p.name for p in tmp_path.glob("*before-upgrade*")) == [
        "catalog.db.v10-before-upgrade", "catalog.db.v10-before-upgrade.2"]


def test_no_upgrade_when_the_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    db = _v10(tmp_path)

    def _no_room(src: sqlite3.Connection, dest: Path) -> tuple[int, int]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("lcsas.db.backup.copy_catalog", _no_room,
                        raising=False)
    with pytest.raises(CatalogBackupError, match="still v10"):
        _upgrade(db)
    assert _version(db) == 10
    caplog.clear()
    assert main(["--catalog", str(db), "meta", "record", "--location",
                 "Home_Shelf"]) == 1
    assert (f"Could not save a copy of the catalog at {db} before upgrading "
            f"it from schema v10 to v{CURRENT_SCHEMA_VERSION}") in caplog.text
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
    """Guards against a stray copy (passes on the old code too)."""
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
    """Guards against a stray copy (passes on the old code too)."""
    db = tmp_path / "catalog.db"
    _upgrade(db)
    _upgrade(db)
    assert not list(tmp_path.glob("*before-upgrade*"))
