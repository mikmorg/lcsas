"""#1006: ``restore from-disc`` given an older disc does not restore an
older backup as the newest.

The snapshot list comes from the disc named first.  Given an older disc,
with the newer one only under ``--volume-dir``, the command restored the
older backup, said "the newest on these discs" and exited 0.

A real install with two burn sessions (real rustic, ISOs mastered by
xorriso), one backup before each, and the discs read back from
``xorriso -osirrox`` extracts: disc 1 knows the first backup only, disc 2
knows both.
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from lcsas.cli.main import main
from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def _digests(folder: Path) -> dict[str, str]:
    """File name -> sha256 of every ``.bin`` file under *folder*."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.rglob("*.bin") if p.is_file()
    }


class _World:
    """Two burn sessions of the set ``family``, one disc each."""

    def __init__(self, root: Path) -> None:
        inst = ScratchInstall(root / "install", repos=("family",))
        inst.add_repos()
        self.snaps: list[str] = []
        self.files: list[dict[str, str]] = []
        for name in ("first.bin", "second.bin"):
            before = inst.mirror_snapshots("family")
            inst.backup("family", name)
            (snap,) = inst.mirror_snapshots("family") - before
            self.snaps.append(snap)
            self.files.append(_digests(inst.data("family")))
            done = set(inst.sessions())
            assert inst.lcsas("scan") == 0
            assert inst.lcsas("stage") == 0
            for session in set(inst.sessions()) - done:
                inst.mark_burned(session)
        self.inst = inst
        self.older, self.newer = inst.labels()
        # Every disc as the owner reads it: an xorriso extract.
        self.discs = root / "discs"
        self.discs.mkdir()
        for label in (self.older, self.newer):
            iso = inst.disc_trees()[label].parent / f"{label}.iso"
            subprocess.run(
                ["xorriso", "-osirrox", "on", "-indev", str(iso),
                 "-extract", "/", str(self.discs / label)],
                capture_output=True, text=True, check=True,
            )
        assert inst.disc_snapshots(self.older, "family") == {self.snaps[0]}
        assert inst.disc_snapshots(self.newer, "family") == set(self.snaps)

    def from_disc(self, disc: str, out: Path, *extra: str) -> int:
        # No --config: the command works from the discs alone.
        return main([
            "restore", "from-disc", str(self.discs / disc), str(out),
            "--repo", "family", "--volume-dir", str(self.discs),
            "--password-file", str(self.inst.key("family")), *extra,
        ])


def _make_writable(root: Path) -> None:
    """Extracted discs are read-only; let pytest remove them."""
    for p in [root, *root.rglob("*")]:
        if p.is_dir() and not p.is_symlink():
            os.chmod(p, p.stat().st_mode | 0o700)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_World]:
    root = tmp_path_factory.mktemp("from-disc-newest")
    yield _World(root)
    _make_writable(root)


def test_an_older_disc_first_is_refused(
    world: _World, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = tmp_path / "restored"
    with caplog.at_level(logging.INFO):
        rc = world.from_disc(world.older, out)
    assert rc == 2, caplog.text
    assert caplog.records[-1].getMessage() == (
        f"{world.newer} under --volume-dir is a newer disc than "
        f"{world.older} and knows a backup that {world.older} does not. "
        "The newest disc knows the latest backup: pass it as the disc. To "
        "restore an older backup on purpose, name it with --snapshot."
    )
    assert "Restore complete" not in caplog.text
    assert not out.exists() or not any(out.iterdir()), (
        "something was written to the restore folder"
    )


def test_the_newest_disc_first_restores_the_newest_backup(
    world: _World, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = tmp_path / "restored"
    with caplog.at_level(logging.INFO):
        rc = world.from_disc(world.newer, out)
    assert rc == 0, caplog.text
    assert _digests(out) == world.files[1]
    assert set(world.files[1]) == {"first.bin", "second.bin"}


def test_an_older_disc_with_a_snapshot_named_restores_it(
    world: _World, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """``--snapshot`` says the older backup is wanted: as before."""
    out = tmp_path / "restored"
    with caplog.at_level(logging.INFO):
        rc = world.from_disc(world.older, out, "--snapshot", world.snaps[0])
    assert rc == 0, caplog.text
    assert _digests(out) == world.files[0]
    assert set(world.files[0]) == {"first.bin"}
