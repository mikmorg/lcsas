"""#1085: ``lcsas stage --clean --dry-run`` deletes nothing.

``args.clean`` was handled before ``--dry-run`` was looked at: the dry
run printed "deleting", removed the volume and the session folder, and
exited 0.  With a split-machine burn in flight, that volume's receipt
could then never be imported.  Now the dry run runs every refusal check,
says what a real clean would delete, and changes nothing.  ``--session``
and ``--force`` without ``--clean`` are named as ignored.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from tests.unit.test_stage_cli_checks import _fake_create_iso, _setup


def _stage(cfg: Path) -> str:
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        assert main(["--config", str(cfg), "stage"]) == 0
    conn = get_connection(cfg.parent / "catalog.db")
    try:
        (sid,) = [r[0] for r in conn.execute(
            "SELECT session_id FROM burn_sessions")]
    finally:
        conn.close()
    return str(sid)


def _state(tmp_path: Path) -> tuple[list[str], list[tuple[str, int]]]:
    """Every catalog row and every file (with its mode) under tmp_path."""
    conn = get_connection(tmp_path / "catalog.db")
    try:
        rows = [line for line in conn.iterdump()
                if line.startswith("INSERT")]
    finally:
        conn.close()
    files = sorted(
        (str(p.relative_to(tmp_path)), p.stat().st_mode)
        for p in tmp_path.rglob("*")
        if p.name not in ("catalog.db-wal", "catalog.db-shm", "catalog.db",
                          "catalog.db.lock")
    )
    return rows, files


def test_clean_force_dry_run_deletes_nothing(tmp_path, caplog) -> None:
    cfg, _db = _setup(tmp_path)
    sid = _stage(cfg)
    before = _state(tmp_path)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(cfg), "stage", "--clean", "--force",
                   "--dry-run", "--session", sid])
    assert rc == 0, caplog.text
    assert _state(tmp_path) == before
    text = caplog.text
    assert "[DRY RUN] Would delete volume T_TEST_TINY_" in text
    assert "pack(s) would return to the unarchived pool" in text
    assert "[DRY RUN] Would remove the staging folder" in text
    assert f"[DRY RUN] Would mark session {sid} cleaned" in text
    assert "Cleaned session" not in text


def test_clean_dry_run_still_refuses_like_the_real_clean(
    tmp_path, caplog,
) -> None:
    """Without --force a never-burned session is refused; the dry run
    says so too, exits 1, and changes nothing."""
    cfg, _db = _setup(tmp_path)
    sid = _stage(cfg)
    before = _state(tmp_path)
    caplog.clear()
    rc = main(["--config", str(cfg), "stage", "--clean", "--dry-run",
               "--session", sid])
    assert rc == 1
    assert "no verified disc" in caplog.text
    assert "[DRY RUN]" not in caplog.text
    assert _state(tmp_path) == before


def test_the_real_clean_still_cleans(tmp_path, caplog) -> None:
    cfg, _db = _setup(tmp_path)
    sid = _stage(cfg)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(cfg), "stage", "--clean", "--force",
                   "--session", sid])
    assert rc == 0, caplog.text
    assert f"Cleaned session: {sid}" in caplog.text
    staging = tmp_path / "staging"
    assert list(staging.iterdir()) == []


def test_session_and_force_without_clean_are_named(tmp_path, caplog) -> None:
    cfg, _db = _setup(tmp_path)
    caplog.clear()
    rc = main(["--config", str(cfg), "stage", "--dry-run", "--force",
               "--session", "sessA"])
    assert rc == 0, caplog.text
    assert "--session is ignored without --clean" in caplog.text
    assert "--force is ignored without --clean" in caplog.text
