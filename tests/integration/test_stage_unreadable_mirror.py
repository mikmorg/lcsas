"""Owner decision Q6 (rc14): ``stage`` refuses an active repository's
unreadable mirror.

Every disc carries every active repository's metadata (index, snapshot
and key files), so an heir can start from any one disc.  A mirror that
was not mounted used to be skipped without a word unless its repository
had packs on the volume: the new disc then said nothing of it.  (A
``[repos.<name>]`` mirror_path that does not exist was already refused by
the config check; an empty mount point was not.)  Now the stage stops
before anything is created and names the repository and the mirror.  A
retired repository is exempt, and a repository that was created but
never backed up is readable.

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


def _three_sets(tmp_path: Path) -> ScratchInstall:
    """alpha and beta backed up and scanned; gamma made with ``rustic
    init`` and registered, never backed up."""
    inst = ScratchInstall(tmp_path / "x", repos=("alpha", "beta", "gamma"))
    inst.backup("alpha", "f1.bin")
    inst.backup("beta", "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    return inst


def test_stage_refuses_while_a_mirror_is_away_then_carries_every_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _three_sets(tmp_path)
    beta = inst.mirror("beta")
    away = beta.with_name("beta-unmounted")
    beta.rename(away)
    beta.mkdir()  # the NAS is not mounted: an empty mount point
    before = inst.snapshot()
    for args in ((), ("--repo", "alpha"), ("--dry-run",)):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert inst.lcsas("stage", *args) == 1, args
        assert (f"The mirror of repository 'beta' at {beta} cannot be read: "
                f"the folder is empty (is it mounted?).") in caplog.text
        assert "Nothing was staged." in caplog.text
        assert "Unexpected error" not in caplog.text
        assert inst.snapshot() == before, f"stage {args} changed something"

    # Mounted again: the stage goes through, and the one disc carries
    # all three sets, gamma's with no snapshot yet.
    beta.rmdir()
    away.rename(beta)
    assert inst.lcsas("stage") == 0
    (label,) = inst.labels()
    tree = inst.disc_trees()[label]
    for name in inst.repos:
        meta = tree / "metadata" / inst.repo_id(name)
        assert (meta / "config").is_file(), name
        assert any((meta / "keys").iterdir()), name
    assert inst.disc_snapshots(label, "beta") == inst.mirror_snapshots("beta")
    assert inst.disc_snapshots(label, "gamma") == set()


def test_a_retired_set_whose_mirror_is_gone_does_not_stop_the_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = _three_sets(tmp_path)
    assert inst.lcsas("stage") == 0
    (session,) = inst.sessions()
    inst.mark_burned(session)
    inst.backup("alpha", "r2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("repo", "retire", "beta") == 0
    # Its mirror deleted, and (as 'repo retire' says) its table too.
    table = (f'[repos.beta]\nmirror_path = "{inst.mirror("beta")}"\n'
             f'password_file = "{inst.key("beta")}"\n')
    text = inst.config.read_text()
    assert table in text
    inst.config.write_text(text.replace(table, ""))
    inst.mirror("beta").rename(inst.mirror("beta").with_name("beta-deleted"))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage") == 0, caplog.text
    assert "cannot be read" not in caplog.text
    new = inst.labels()[-1]
    meta = inst.disc_trees()[new] / "metadata"
    assert not (meta / inst.repo_id("beta")).exists()
    assert (meta / inst.repo_id("gamma") / "config").is_file()
