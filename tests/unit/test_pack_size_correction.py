"""#1092: a wrongly recorded pack size no longer blocks every stage.

The first size a scan records was kept for ever; a scan that caught a
half-written pack recorded too few bytes.  Every later stage hashed the
full file, passed, then failed ``assert_staged_complete`` against the
stale size with "1 pack(s) not found in mirror", and no command
corrected ``packs.size_bytes``.

Now ``lcsas scan`` and the scan that ``lcsas stage`` runs first read a
pack whose size differs from the catalog: when its content hashes to its
pack ID, the file is complete and the catalog takes its size (before the
volumes are planned, so the plan uses the right size).  A pack whose
content does not match still only warns (#524: a truncated mirror pack
must not overwrite the recorded size).  The staging check names a size
mismatch as such.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.models import Pack
from lcsas.staging.builder import MissingPacksError, StagingBuilder
from tests.unit.test_stage_cli_checks import _fake_create_iso, _setup
from tests.unit.unverified_stage import STAGE


def _sizes(db: Path) -> dict[str, int]:
    conn = get_connection(db)
    try:
        return {str(r[0]): int(r[1]) for r in conn.execute(
            "SELECT sha256, size_bytes FROM packs")}
    finally:
        conn.close()


def _record_size(db: Path, sha: str, size: int) -> None:
    conn = get_connection(db)
    try:
        conn.execute("UPDATE packs SET size_bytes = ? WHERE sha256 = ?",
                     (size, sha))
        conn.commit()
    finally:
        conn.close()


def test_stage_corrects_a_stale_size_and_stages(tmp_path, caplog) -> None:
    cfg, db = _setup(tmp_path)
    sha = sorted(_sizes(db))[0]
    _record_size(db, sha, 32)  # a scan caught the pack half-written
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"), \
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
                  _fake_create_iso):
        rc = main(["--config", str(cfg), *STAGE])
    assert rc == 0, caplog.text
    assert _sizes(db)[sha] == 64
    assert f"Pack {sha[:16]}: the catalog recorded 32 bytes" in caplog.text
    conn = get_connection(db)
    try:
        assert conn.execute(
            "SELECT used_bytes FROM volumes").fetchone()[0] == 128
    finally:
        conn.close()


def test_scan_corrects_a_stale_size(tmp_path, caplog) -> None:
    cfg, db = _setup(tmp_path)
    sha = sorted(_sizes(db))[0]
    _record_size(db, sha, 32)
    assert main(["--config", str(cfg), "scan", "--no-snapshots"]) == 0, \
        caplog.text
    assert _sizes(db)[sha] == 64


def test_scan_keeps_the_size_of_a_truncated_pack(tmp_path, caplog) -> None:
    """#524: content that does not match its ID is damage, not news."""
    cfg, db = _setup(tmp_path)
    sha = sorted(_sizes(db))[0]
    pack = tmp_path / "mirror" / "fam" / "data" / sha[:2] / sha
    pack.write_bytes(pack.read_bytes()[:40])
    caplog.clear()
    assert main(["--config", str(cfg), "scan", "--no-snapshots"]) == 0
    assert _sizes(db)[sha] == 64
    assert "size mismatch" in caplog.text


def test_dry_run_stage_corrects_nothing(tmp_path, caplog) -> None:
    cfg, db = _setup(tmp_path)
    sha = sorted(_sizes(db))[0]
    _record_size(db, sha, 32)
    assert main(["--config", str(cfg), *STAGE, "--dry-run"]) == 0
    assert _sizes(db)[sha] == 32


def test_staged_check_names_a_size_mismatch(tmp_path) -> None:
    """A size the catalog has wrong (a stage through the API, which does
    not scan first): the error says so and how to fix it."""
    import hashlib

    content = b"z" * 64
    sha = hashlib.sha256(content).hexdigest()
    data = tmp_path / "mirror" / "data"
    (data / sha[:2]).mkdir(parents=True)
    (data / sha[:2] / sha).write_bytes(content)
    pack = Pack(pack_id=1, sha256=sha, size_bytes=32, repo_id="r",
                is_pruned=False, created_at="2026-01-01")
    builder = StagingBuilder(tmp_path / "staging")
    builder.initialize()
    builder.stage_packs([pack], data)
    with pytest.raises(MissingPacksError) as exc_info:
        builder.assert_staged_complete([pack])
    msg = str(exc_info.value)
    assert "not found in mirror" not in msg
    assert f"{sha[:12]}: the staged file is 64 bytes" in msg
    assert "the catalog records 32" in msg
    assert "lcsas scan" in msg


@pytest.mark.parametrize("status", ["STAGING", "VERIFIED"])
def test_a_pack_on_a_volume_keeps_its_recorded_size(
    tmp_path, caplog, status,
) -> None:
    """A pack already on a volume (staged, or on a disc) is never
    corrected: the volume's records and used_bytes stay as they are; the
    mismatch is warned about instead."""
    cfg, db = _setup(tmp_path)
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        assert main(["--config", str(cfg), *STAGE]) == 0, caplog.text
    sha = sorted(_sizes(db))[0]
    conn = get_connection(db)
    try:
        conn.execute("UPDATE volumes SET status = ?", (status,))
        conn.commit()
        (used_before,) = conn.execute(
            "SELECT used_bytes FROM volumes").fetchone()
    finally:
        conn.close()
    _record_size(db, sha, 32)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        assert main(["--config", str(cfg), "scan", "--no-snapshots"]) == 0
    assert _sizes(db)[sha] == 32
    assert (f"Pack {sha[:16]} is on a volume already, recorded as 32 "
            f"bytes") in caplog.text
    assert "The recorded size is kept" in caplog.text
    conn = get_connection(db)
    try:
        assert conn.execute(
            "SELECT used_bytes FROM volumes").fetchone()[0] == used_before
    finally:
        conn.close()
