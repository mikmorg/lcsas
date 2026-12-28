"""What a stage says of the snapshots it reads and the metadata it adds.

#1225: every stage reads all snapshots of every repository, for minutes
or longer, and said nothing; with no ``zstandard`` package it is many
times slower, and that warning was swallowed.  #1302: the metadata on
every disc grows with each stage, and only ``--verbose`` showed it.
"""

from __future__ import annotations

import logging

import pytest

from lcsas.config.media import MediaType
from lcsas.restore import restic_fallback
from tests.unit.test_stage_full_copy_1292 import _env


@pytest.mark.parametrize("dry_run", [False, True])
def test_each_repository_is_named_before_it_is_read(
    tmp_path, monkeypatch, caplog, dry_run,
):
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch, sets=2)
    said_before: list[bool] = []

    import lcsas.burn.orchestrator as module
    walk = module.snapshot_coverage

    def _walk(mirror, password_file, held):
        said_before.append(
            f"snapshots of repository '{mirror.name.title()}' are fully on "
            "discs: 5 to read" in caplog.messages[-1])
        return walk(mirror, password_file, held)

    monkeypatch.setattr(module, "snapshot_coverage", _walk)
    with caplog.at_level(logging.INFO, logger="lcsas"):
        # A dry run reads them only when some packs are left out.
        orch.stage(dry_run=dry_run, max_volumes=2)
    assert said_before == [True, True]


@pytest.mark.parametrize("native", [False, True])
def test_the_slow_decoder_is_said_once(tmp_path, monkeypatch, caplog, native):
    monkeypatch.setattr(restic_fallback, "_HAS_ZSTD", native)
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch, sets=2)
    orch.stage()
    said = [m for m in caplog.messages if "'zstandard'" in m]
    assert len(said) == (0 if native else 1)


def test_a_restore_after_a_stage_still_warns():
    """The stage's silenced read used up the reader's one warning."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    # The child imports the same lcsas as this test.
    src = str(Path(restic_fallback.__file__).parents[2])
    code = """
import sys
sys.modules["zstandard"] = None  # its import fails
from lcsas.restore import restic_fallback as fb
frame = bytes.fromhex("28b52ffd2003190000616263")  # b"abc", stored raw
with fb.quiet_log():
    assert fb._decompress_zstd(frame) == b"abc"
print("then", file=sys.stderr)
assert fb._decompress_zstd(frame) == b"abc"
assert fb._decompress_zstd(frame) == b"abc"
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, check=False,
                          env={**os.environ, "PYTHONPATH": src})
    assert done.returncode == 0, done.stderr
    before, after = done.stderr.split("then")
    assert "slow built-in" not in before
    assert after.count("slow built-in zstd decoder") == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_metadata_that_takes_real_space_is_said(
    tmp_path, monkeypatch, caplog, dry_run,
):
    """On a 2 MB test disc the catalog and the reader take far more than 2%."""
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch)
    with caplog.at_level(logging.INFO, logger="lcsas"):
        orch.stage(dry_run=dry_run)
    [line] = [m for m in caplog.messages if "of archive metadata" in m]
    assert line.startswith(
        "[DRY RUN] Each disc carries " if dry_run else "Each disc carries ")
    assert "% of its space (catalog " in line


def test_metadata_that_takes_little_space_is_not_said(
    tmp_path, monkeypatch, caplog,
):
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch)
    with caplog.at_level(logging.INFO, logger="lcsas"):
        orch.stage(MediaType.BD25, dry_run=True)
    assert "of archive metadata" not in caplog.text
