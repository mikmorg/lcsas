"""#1085: ``lcsas stage --clean --dry-run`` deletes nothing.

``args.clean`` was handled before ``--dry-run`` was looked at: the dry
run printed "deleting", removed the volume and the session folder, and
exited 0.  With a split-machine burn in flight, that volume's receipt
could then never be imported.  Now the dry run runs every refusal check,
says what a real clean would delete, and changes nothing.  ``--session``
without ``--clean`` is named as ignored.  ``--force`` is gone (#1208):
``stage --clean --force`` aborted a never-burned session without the
question ``session abort`` asks, so it is refused, naming that command.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from tests.unit.test_stage_cli_checks import _fake_create_iso, _setup
from tests.unit.unverified_stage import STAGE


def _stage(cfg: Path) -> str:
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        assert main(["--config", str(cfg), *STAGE]) == 0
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


_FORCE_REFUSED = (
    "lcsas: lcsas stage --force was removed: to abort a session (delete "
    "its volumes not yet burned), use lcsas session abort ID (lcsas "
    "session list shows the IDs); add --dry-run to see what it would do "
    "first"
)


def test_clean_force_is_refused_and_deletes_nothing(
    tmp_path, caplog, capsys,
) -> None:
    """#1208: it deleted the volumes without the question 'session
    abort' asks; now it exits 2 (usage), naming that command."""
    cfg, _db = _setup(tmp_path)
    sid = _stage(cfg)
    before = _state(tmp_path)
    capsys.readouterr()
    for extra in (["--dry-run"], []):
        rc = main(["--config", str(cfg), "stage", "--clean", "--force",
                   *extra, "--session", sid])
        assert rc == 2
        assert capsys.readouterr().err.strip() == _FORCE_REFUSED
        assert _state(tmp_path) == before


def test_clean_dry_run_still_refuses_like_the_real_clean(
    tmp_path, caplog,
) -> None:
    """A never-burned session is refused; the dry run says so too,
    exits 1, and changes nothing."""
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


def test_session_abort_is_the_way_to_delete_it(tmp_path, caplog) -> None:
    """What the refusals name (#1208): 'session abort' with the ID."""
    cfg, _db = _setup(tmp_path)
    sid = _stage(cfg)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(cfg), "stage", "--clean",
                   "--session", sid])
        assert rc == 1
        assert f"'lcsas session abort {sid}'" in caplog.text
        rc = main(["--config", str(cfg), "session", "abort", "--yes", sid])
    assert rc == 0, caplog.text
    assert f"Aborted session {sid}" in caplog.text
    staging = tmp_path / "staging"
    assert list(staging.iterdir()) == []


def test_session_without_clean_is_named_and_force_is_refused(
    tmp_path, caplog, capsys,
) -> None:
    cfg, _db = _setup(tmp_path)
    caplog.clear()
    rc = main(["--config", str(cfg), *STAGE, "--dry-run",
               "--session", "sessA"])
    assert rc == 0, caplog.text
    assert "--session is ignored without --clean" in caplog.text
    capsys.readouterr()
    rc = main(["--config", str(cfg), *STAGE, "--dry-run", "--force"])
    assert rc == 2
    assert capsys.readouterr().err.strip() == _FORCE_REFUSED
