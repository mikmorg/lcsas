"""#1009 (rc15): the owner's common commands, on a scratch install.

A password split after the stage is named by ``status`` and ``burn
--dry-run``, and ``burn`` refuses the session, until it is staged again; the stage's progress line
reads KB; ``location move`` and ``restore exec`` need no flag that has
one sensible value; ``restore plan`` says where the discs are; an
``EDIT ME`` left in ``technical_contact`` stops ``stage``.

Real rustic, real xorriso, every owner command through ``main()``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall, tree_digest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def test_owner_friction_flow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x",
                          locations=("Home_Shelf", "Offsite_Safe"))
    capsys.readouterr()
    assert inst.lcsas("repo", "add", "alpha", str(inst.mirror("alpha"))) == 0
    assert ("Next: make its password card (lcsas --config "
            f"{inst.config} password card --repo alpha --output "
            "<your cards folder>/password-card-alpha.txt)") in _out(capsys)
    assert inst.lcsas("repo", "add", "beta", str(inst.mirror("beta"))) == 0
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    assert inst.lcsas("scan") == 0
    capsys.readouterr()

    assert inst.lcsas("stage") == 0
    out = _out(capsys)
    assert "MB hashed" not in out and " KB hashed)" in out
    (first,) = inst.sessions()

    # The split comes after the stage: the waiting discs do not say so.
    inst.config.write_text(inst.config.read_text().replace(
        "[repos.alpha]\n",
        "[repos.alpha]\nsplit = true\nsplit_threshold = 2\nsplit_shares = 3\n"))
    assert inst.lcsas("password", "split", "--repo", "alpha", "--output",
                      str(tmp_path / "shares")) == 0
    capsys.readouterr()
    late = f"Burn session {first} (LCSAS_TEST_TINY_"
    for argv in (("status",), ("burn", "--dry-run")):
        assert inst.lcsas(*argv) == 0
        out = _out(capsys)
        assert late in out, argv
        assert "was staged before the password of 'alpha' was split" in out
        assert f"'lcsas session abort {first}'" in out
    # A real burn refuses it (no override); nothing is burned.
    before = inst.snapshot()
    assert inst.lcsas("burn", "--device", str(inst.config),
                      "--no-prompt") == 1
    out = _out(capsys)
    assert late in out and out.rstrip().endswith("Nothing was burned.")
    assert inst.snapshot() == before

    # Staged again, the warning is gone.
    assert inst.lcsas("session", "abort", first, "--yes") == 0
    assert inst.lcsas("stage") == 0
    capsys.readouterr()
    assert inst.lcsas("status") == 0
    assert "was staged before the password" not in _out(capsys)
    second = inst.sessions()[-1]
    inst.mark_burned(second)
    (label,) = [lbl for lbl in inst.labels()]

    # location move: the one disc's location is --from.
    assert inst.lcsas("location", "move", label, "--to", "Offsite_Safe") == 0
    assert f"Moved {label}: Home_Shelf → Offsite_Safe" in _out(capsys)

    # restore plan names where the disc is.
    assert inst.lcsas("restore", "plan", "--repo", "beta", "latest") == 0
    out = _out(capsys)
    assert label in out and "at Offsite_Safe" in out
    assert "0.0 MB" not in out

    # restore exec takes the password file from lcsas.toml.
    restored = tmp_path / "restored"
    session_dir = inst.disc_trees()[label].parent
    assert inst.lcsas("restore", "exec", "--repo", "beta", "latest",
                      str(restored), "--volume-dir", str(session_dir)) == 0
    out = _out(capsys)
    assert (f"Password file: {inst.key('beta')} (password_file in "
            "[repos.beta])") in out
    assert tree_digest(restored / "beta") == tree_digest(inst.data("beta"))

    # EDIT ME left in technical_contact: stage refuses, nothing changes.
    inst.config.write_text(inst.config.read_text().replace(
        'technical_contact = "Test Contact"',
        'technical_contact = "EDIT ME: a name and how to reach them"'))
    inst.backup("beta", "f2.bin")
    assert inst.lcsas("scan") == 0
    before = inst.snapshot()
    capsys.readouterr()
    assert inst.lcsas("stage") == 1
    assert ("[survivability] technical_contact still says EDIT ME"
            in _out(capsys))
    assert inst.snapshot() == before
