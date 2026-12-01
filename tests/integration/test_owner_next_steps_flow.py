"""#1009: from a backup to a burn, each command names the next one.

``scan`` says to stage; ``stage`` is quiet (the reader's lines, the
format check and the disc-metadata line need ``--verbose``) and ends with
the full burn command; ``status`` prints it; ``burn`` with no
``--session`` takes the one waiting session.

Real rustic, real xorriso, every owner command through ``main()``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def test_each_step_names_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x")
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    capsys.readouterr()

    assert inst.lcsas("scan") == 0
    assert "with 'lcsas stage', then burn." in _out(capsys)

    assert inst.lcsas("stage") == 0
    out = _out(capsys)
    (session,) = inst.sessions()
    assert "[restic-fallback]" not in out
    assert "format preflight OK" not in out
    assert "Disc metadata:" not in out
    assert " GB, " not in out          # a few KB, not "0.0 GB"
    assert (f"Next: burn the discs with: lcsas burn --session {session} "
            f"--location Home_Shelf") in out

    assert inst.lcsas("status") == 0
    out = _out(capsys)
    assert f"lcsas burn --session {session} --location Home_Shelf" in out
    assert "pack(s) are NOT on any disc" in out

    assert inst.lcsas("burn", "--dry-run") == 0
    out = _out(capsys)
    assert f"Burn session {session} is the one waiting to be burned" in out
    assert "Blank discs needed: 1 x TEST_TINY (TEST)" in out

    inst.mark_burned(session)
    capsys.readouterr()
    assert inst.lcsas("status") == 0
    out = _out(capsys)
    assert "Nothing waits to be staged or burned." in out
    assert "exist on only one disc. To put them on a second disc" in out


def test_verbose_stage_shows_the_check_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    inst.backup("alpha", "f1.bin")
    inst.add_repos()
    capsys.readouterr()
    assert inst.lcsas("--verbose", "stage") == 0
    out = _out(capsys)
    assert "Disc metadata:" in out
    assert "format preflight OK for" in out
    assert "[restic-fallback]" in out
