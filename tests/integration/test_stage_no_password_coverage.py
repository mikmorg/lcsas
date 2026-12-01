"""#994: stage refuses a repository whose snapshots it cannot check.

Every disc carries every repository's snapshot files.  ``stage`` keeps a
snapshot off its discs while some of its packs are on no disc (#657), and
refuses a stage that a waiting session would leave with a gap (#946).
Both need the repository's password file to read which packs each
snapshot needs.  A repository with no ``password_file`` was not filtered:
every snapshot file was copied, including one whose packs were on no
disc, and the #946 refusal could not fire.

The format check (FMT-03) already refused such a repository when it had
packs to stage; one with nothing new to stage (``stage --repo`` another
one) went through.  Now the stage stops before anything is created and
names the missing password file, unless ``allow_unverified_repo_format``
is set, which keeps the old behaviour (every snapshot copied, a warning).

Real rustic, real xorriso, every owner command through ``main()``.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def _beta_has_no_password(tmp_path: Path) -> ScratchInstall:
    """alpha and beta on a burned first disc; a new backup of each,
    scanned; then beta's password_file taken out of the config."""
    inst = ScratchInstall(tmp_path / "x")
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    (session,) = inst.sessions()
    inst.mark_burned(session)
    for name in inst.repos:
        inst.backup(name, "r4.bin")
    assert inst.lcsas("scan") == 0
    line = f'password_file = "{inst.key("beta")}"\n'
    text = inst.config.read_text()
    assert line in text
    inst.config.write_text(text.replace(line, ""))
    return inst


def test_stage_refuses_a_repository_with_no_password_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """beta's newest snapshot needs packs on no disc.  Unchecked, its
    file would have gone on alpha's new disc (the #657 trap)."""
    inst = _beta_has_no_password(tmp_path)
    before = inst.snapshot()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--repo", "alpha") == 1
    assert "Repository 'beta' has no password_file in [repos.beta]" in caplog.text
    assert "cannot check which of its snapshots" in caplog.text
    assert "Set password_file in [repos.beta]" in caplog.text
    assert "allow_unverified_repo_format = true" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert inst.snapshot() == before, "a refused stage changed something"


def test_a_retired_repository_with_no_table_does_not_stop_the_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A retired repository is never staged again (#1020) and its table
    may be gone while its mirror is still on disk: no refusal."""
    inst = ScratchInstall(tmp_path / "x")
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    (session,) = inst.sessions()
    inst.mark_burned(session)
    inst.backup("alpha", "r4.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("repo", "retire", "beta") == 0
    table = (f'[repos.beta]\nmirror_path = "{inst.mirror("beta")}"\n'
             f'password_file = "{inst.key("beta")}"\n')
    text = inst.config.read_text()
    assert table in text
    inst.config.write_text(text.replace(table, ""))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0
    assert "cannot check which of its snapshots" not in caplog.text


def test_allow_unverified_repo_format_copies_every_snapshot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The owner's opt-out keeps the old behaviour, and says so."""
    inst = _beta_has_no_password(tmp_path)
    text = inst.config.read_text()
    inst.config.write_text(text.replace(
        "[defaults]\n", "[defaults]\nallow_unverified_repo_format = true\n", 1))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--repo", "alpha") == 0
    assert ("Repository 'beta': could not check which snapshots are fully "
            "on discs (no password_file configured)") in caplog.text
    new = inst.labels()[-1]
    assert inst.disc_snapshots(new, "beta") == inst.mirror_snapshots("beta")
    assert len(inst.mirror_snapshots("beta")) == 2
