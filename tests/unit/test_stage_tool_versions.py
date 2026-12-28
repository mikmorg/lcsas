"""#731: ``lcsas stage`` refuses an xorriso or dvdisaster that is too old.

The check ran only in the single-volume ``execute()`` path removed by
#699.  ``stage()`` now runs it before any side effect; a dry run does not
run the tools, so it does not need them.  The tools here are small fake
executables that print a version, put first on PATH.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn import tool_versions
from lcsas.burn.tool_versions import (
    DVDISASTER_MIN_VERSION,
    XORRISO_MIN_VERSION,
    check_tool_versions,
)
from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
from lcsas.exceptions import BinaryError
from lcsas.iso.xorriso import SubprocessXorrisoRunner
from tests.unit.unverified_stage import STAGE

# The real check; tests/unit/conftest.py stubs it for every other test.
_REAL_PREFLIGHT = check_tool_versions


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    monkeypatch.setattr(tool_versions, "check_tool_versions",
                        _REAL_PREFLIGHT)


def _tool(bin_dir: Path, name: str, banner: str) -> Path:
    bin_dir.mkdir(exist_ok=True)
    p = bin_dir / name
    p.write_text(f"#!/bin/sh\necho '{banner}'\n")
    p.chmod(0o755)
    return p


def _runners(
    xorriso: Path, dvdisaster: Path,
) -> tuple[SubprocessXorrisoRunner, SubprocessDVDisasterRunner]:
    return (SubprocessXorrisoRunner(str(xorriso)),
            SubprocessDVDisasterRunner(str(dvdisaster)))


def test_minimums_are_the_documented_ones():
    assert XORRISO_MIN_VERSION == (1, 4, 0)
    assert DVDISASTER_MIN_VERSION == (0, 79, 6)


def test_old_xorriso_is_refused(tmp_path):
    bins = tmp_path / "bin"
    tools = _runners(_tool(bins, "xorriso", "xorriso 1.3.8 : RockRidge"),
                     _tool(bins, "dvdisaster", "dvdisaster 0.79.10"))
    with pytest.raises(BinaryError, match=r"version 1\.3\.8 is too old; 1\.4\.0\+"):
        check_tool_versions(*tools, apply_ecc=False)


def test_old_dvdisaster_is_refused_only_with_ecc(tmp_path):
    bins = tmp_path / "bin"
    tools = _runners(_tool(bins, "xorriso", "xorriso 1.5.6 : RockRidge"),
                     _tool(bins, "dvdisaster", "dvdisaster 0.72.4"))
    with pytest.raises(BinaryError, match=r"version 0\.72\.4 is too old; 0\.79\.6\+"):
        check_tool_versions(*tools, apply_ecc=True)
    # No ECC on this media: dvdisaster is not run, so not checked.
    check_tool_versions(*tools, apply_ecc=False)


def test_dvdisaster_without_100_gb_media_is_refused(tmp_path):
    """#1300: Debian 12's 0.79.5 passed the old 0.79.0 floor, and then
    every stage on 100 GB media failed: they came in 0.79.6."""
    bins = tmp_path / "bin"
    tools = _runners(_tool(bins, "xorriso", "xorriso 1.5.4 : RockRidge"),
                     _tool(bins, "dvdisaster", "dvdisaster 0.79.5 (unstable)"))
    with pytest.raises(BinaryError, match=r"version 0\.79\.5 is too old; 0\.79\.6\+"):
        check_tool_versions(*tools, apply_ecc=True)


@pytest.mark.parametrize("banner", [
    "dvdisaster 0.79.6 (devel)",
    # What docker/Dockerfile.host-a builds.
    "dvdisaster 0.79.10 (unofficial patchlevel 6) build NOGUI-speed47.build1",
])
def test_dvdisaster_with_100_gb_media_passes(tmp_path, banner):
    bins = tmp_path / "bin"
    tools = _runners(_tool(bins, "xorriso", "xorriso 1.5.4 : RockRidge"),
                     _tool(bins, "dvdisaster", banner))
    check_tool_versions(*tools, apply_ecc=True)


def test_new_enough_tools_pass(tmp_path):
    bins = tmp_path / "bin"
    tools = _runners(_tool(bins, "xorriso", "xorriso 1.5.6 : RockRidge"),
                     _tool(bins, "dvdisaster", "dvdisaster 0.79.10 (unstable)"))
    check_tool_versions(*tools, apply_ecc=True)


def test_missing_xorriso_is_refused(tmp_path):
    tools = _runners(tmp_path / "no-such-xorriso",
                     tmp_path / "no-such-dvdisaster")
    with pytest.raises(BinaryError, match="not found"):
        check_tool_versions(*tools, apply_ecc=False)


def test_fakes_are_not_checked():
    """An injected fake runner runs no binary, so it is not checked."""
    check_tool_versions(MagicMock(), MagicMock(), apply_ecc=True)


# ---------------------------------------------------------------------------
# Through the CLI
# ---------------------------------------------------------------------------


def _catalog(tmp_path: Path) -> Path:
    staging = tmp_path / "staging"
    staging.mkdir()
    mirror = tmp_path / "mirror" / "fam"
    for sub in ("index", "snapshots", "keys"):
        (mirror / sub).mkdir(parents=True)
        # Named by a 64-character hex id, as rustic names them (#1200).
        (mirror / sub / ("de" * 32)).write_text("{}")
    (mirror / "config").write_text("{}")
    content = b"x" * 64
    sha = hashlib.sha256(content).hexdigest()
    (mirror / "data" / sha[:2]).mkdir(parents=True)
    (mirror / "data" / sha[:2] / sha).write_bytes(content)
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{staging}"
catalog = "{db}"

[survivability]
password_hints = "Test hint: sealed envelope"
[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
label_prefix = "T"

[repos.fam]
mirror_path = "{mirror}"
""")
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "fam", "fam", str(mirror))
    register_pack(conn, sha256=sha, size_bytes=64, repo_id="fam")
    conn.commit()
    conn.close()
    return cfg


def _sessions(cfg: Path) -> int:
    conn = get_connection(cfg.parent / "catalog.db")
    try:
        return int(conn.execute("SELECT COUNT(*) FROM burn_sessions").fetchone()[0])
    finally:
        conn.close()


def _old_xorriso_first_on_path(tmp_path: Path, monkeypatch) -> None:
    bins = tmp_path / "bin"
    _tool(bins, "xorriso", "xorriso 1.3.8 : RockRidge")
    monkeypatch.setenv("PATH", f"{bins}{os.pathsep}{os.environ['PATH']}")


def test_stage_cli_refuses_old_xorriso(tmp_path, monkeypatch, capsys):
    cfg = _catalog(tmp_path)
    _old_xorriso_first_on_path(tmp_path, monkeypatch)

    assert main(["--config", str(cfg), *STAGE]) == 1
    out = capsys.readouterr()
    text = out.out + out.err
    assert "'xorriso' version 1.3.8 is too old; 1.4.0+ is required." in text
    assert "Unexpected error" not in text
    assert _sessions(cfg) == 0  # refused before any side effect


def test_stage_dry_run_needs_no_tools(tmp_path, monkeypatch, capsys):
    cfg = _catalog(tmp_path)
    _old_xorriso_first_on_path(tmp_path, monkeypatch)

    assert main(["--config", str(cfg), *STAGE, "--dry-run"]) == 0
    out = capsys.readouterr()
    assert "too old" not in out.out + out.err
    assert _sessions(cfg) == 0


def test_stage_runs_the_injected_check(tmp_path):
    """#969: the orchestrator takes the check as a dependency; stage()
    runs the one it was given, with its own runners, before any side
    effect."""
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.settings import load_config

    cfg = _catalog(tmp_path)
    config = load_config(cfg)
    xorriso, dvdisaster = MagicMock(), MagicMock()
    calls: list[tuple[object, object, bool]] = []

    def refuse(x: object, d: object, *, apply_ecc: bool) -> None:
        calls.append((x, d, apply_ecc))
        raise BinaryError("injected check refused")

    conn = get_connection(cfg.parent / "catalog.db")
    try:
        orch = BurnOrchestrator(config, conn, xorriso, dvdisaster,
                                tool_preflight=refuse)
        with pytest.raises(BinaryError, match="injected check refused"):
            orch.stage()
    finally:
        conn.close()
    # TEST_TINY carries no ECC.
    assert calls == [(xorriso, dvdisaster, False)]
    xorriso.create_iso.assert_not_called()
    assert _sessions(cfg) == 0
