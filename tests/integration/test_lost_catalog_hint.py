"""#1004: the owner who lost the master catalog follows the hint.

A real install (real rustic, real xorriso ISOs) with one burned disc,
whose master catalog is then deleted.  ``lcsas status`` names the command
that brings it back, with the missing path as ``--output``; running that
command gives a catalog with the same repository id and the same volume,
so the next ``scan`` finds nothing new to burn.  Following the old hint
(``lcsas init``) gave the repository a new id and every pack back as
unarchived.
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


def test_the_hint_for_a_lost_catalog_brings_it_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = ScratchInstall(tmp_path / "install", repos=("family",))
    inst.backup("family", "a.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    for session in inst.sessions():
        inst.mark_burned(session)
    repo_id = inst.repo_id("family")
    labels = inst.labels()
    assert labels
    discs = [str(tree) for _label, tree in sorted(inst.disc_trees().items())]

    inst.db.unlink()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("status") == 1
    assert f"No catalog at {inst.db}." in caplog.text
    assert "do NOT run init" in caplog.text
    assert (
        f"`lcsas catalog rebuild <disc folder>... --output {inst.db}`"
    ) in caplog.text
    assert not inst.db.exists()

    # The command the hint names, with the disc folders filled in.
    assert inst.lcsas(
        "catalog", "rebuild", *discs, "--output", str(inst.db),
    ) == 0
    assert inst.repo_id("family") == repo_id
    assert inst.labels() == labels
    assert inst.lcsas("scan") == 0
    assert inst.query(
        "SELECT COUNT(*) FROM packs p WHERE NOT EXISTS ("
        "SELECT 1 FROM volume_packs vp WHERE vp.pack_id = p.pack_id)"
    )[0][0] == 0, "a pack came back as unarchived"


def test_config_check_with_a_lost_catalog_gives_the_same_hint(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Pre-tag D4-4: `config check` with collections and no catalog said
    to run the check again after 'lcsas init', the trap #1004 closed for
    every other command."""
    inst = ScratchInstall(
        tmp_path / "install", repos=("family",),
        extra_config=(
            "[collections.home]\n"
            'location = "Home_Shelf"\n'
            'repos = ["family"]\n'
        ),
    )
    inst.db.unlink()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("config", "check") == 0
    assert "lcsas init'" not in caplog.text
    assert "do NOT run init" in caplog.text
    assert (
        f"`lcsas catalog rebuild <disc folder>... --output {inst.db}`"
    ) in caplog.text
    assert not inst.db.exists()
