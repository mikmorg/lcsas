"""Extra copies on the last disc bring files back when a disc is lost (#1322).

Two backups, each on one part-full TEST_TINY disc at one location.  The
second stage fills its disc with extra copies of the first disc's packs:
real rustic repositories, real xorriso, the owner's commands, and the
real restore.sh of a META disc (tier 1).

- Room for all of them: the second disc alone restores the newest backup.
- Room for some of them: with the first disc lost, every file whose pack
  had a second copy comes back, and only the others are missing.
- With both discs and one drive, no disc is asked for twice.
"""

from __future__ import annotations

import os
import random
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.e2e.restore_sh_driver import (
    ENTER,
    TIER1_DONE,
    DiscPicker,
    Prompt,
    build_restore_cmd,
    build_restore_env,
    drive_restore,
)
from tests.integration.scratch_install import ScratchInstall, tree_digest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

SET = "photos"
HOME = "Home_Shelf"


@dataclass
class _Archive:
    install: ScratchInstall
    first: str
    second: str

    def packs(self, label: str) -> dict[str, int]:
        """The packs on disc *label* and their sizes."""
        return {p.name: p.stat().st_size
                for p in (self.install.disc_trees()[label] / "data").rglob("*")
                if p.is_file()}


def _two_discs(root: Path, first_size: int, second_size: int) -> _Archive:
    """Three files of *first_size* on one disc, then two more of
    *second_size* on the next.  A file over 128 KiB has a pack of its
    own."""
    ins = ScratchInstall(root, repos=(SET,), locations=(HOME,),
                         fill_last_volume=True)
    # A file is one blob (rustic never cuts one below 512 KiB), and this
    # pack size closes a pack after each larger one.
    ins.rustic(SET, "config",
               "--set-datapack-size", "128KiB", "--set-datapack-size-limit", "256KiB",
               "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
    ins.add_repos()
    rng = random.Random(1322)
    labels: list[str] = []
    for names, size in ((("a", "b", "c"), first_size), (("d", "e"), second_size)):
        for name in names:
            (ins.data(SET) / f"{name}.jpg").write_bytes(rng.randbytes(size))
        ins.rustic(SET, "backup", str(ins.data(SET)), "--as-path", f"/{SET}")
        assert ins.lcsas("stage", "--for-location", HOME) == 0
        [new] = set(ins.labels()) - set(labels)
        labels.append(new)
        ins.mark_burned(ins.sessions()[-1], HOME)
    return _Archive(ins, *labels)


@pytest.fixture(scope="module")
def all_copied(tmp_path_factory: pytest.TempPathFactory) -> _Archive:
    return _two_discs(tmp_path_factory.mktemp("all-copied"), 40_000, 40_000)


@pytest.fixture(scope="module")
def some_copied(tmp_path_factory: pytest.TempPathFactory) -> _Archive:
    return _two_discs(tmp_path_factory.mktemp("some-copied"), 200_000, 150_000)


def test_the_newest_disc_alone_restores_the_newest_backup(
    all_copied: _Archive, tmp_path: Path,
) -> None:
    ins = all_copied.install
    assert set(all_copied.packs(all_copied.first)) < set(
        all_copied.packs(all_copied.second))
    out = tmp_path / "out"
    res = ins.heir_restore(SET, out, [all_copied.second])
    assert res.returncode == 0, (res.stdout + res.stderr)[-4000:]
    assert tree_digest(out / SET) == tree_digest(ins.data(SET))


def test_a_lost_disc_takes_only_the_packs_with_one_copy(
    some_copied: _Archive, tmp_path: Path,
) -> None:
    ins = some_copied.install
    first = some_copied.packs(some_copied.first)
    second = some_copied.packs(some_copied.second)
    assert set(first) & set(second), "no extra copy was made"
    lost = {name: size for name, size in first.items() if name not in second}
    # Only file packs: a small folder pack always fits.
    assert lost and all(size > 100_000 for size in lost.values()), lost
    out = tmp_path / "out"
    res = ins.heir_restore(SET, out, [some_copied.second])
    assert res.returncode == 4, (res.stdout + res.stderr)[-4000:]
    want, got = tree_digest(ins.data(SET)), tree_digest(out / SET)
    assert {k: v for k, v in got.items() if want.get(k) != v} == {}, "wrong files"
    assert len(want) - len(got) == len(lost)


def test_the_catalog_counts_them(
    some_copied: _Archive, caplog: pytest.LogCaptureFixture,
) -> None:
    first = some_copied.packs(some_copied.first)
    second = some_copied.packs(some_copied.second)
    two = len(set(first) & set(second))
    one = len(set(first) | set(second)) - two
    caplog.set_level("INFO", logger="lcsas")
    caplog.clear()
    assert some_copied.install.lcsas("location", "list") == 0
    assert (f"copies: {one} pack{'' if one == 1 else 's'} on 1 disc, {two} "
            f"on 2, 0 on 3 or more") in caplog.text
    caplog.clear()
    assert some_copied.install.lcsas("location", "copies", HOME) == 0
    assert f"on 1 disc(s): {one} pack(s)" in caplog.text
    # Its files not copied are on the first disc only.
    assert "is on at least 1 disc(s) there." in caplog.text


@pytest.mark.parametrize("which", ["all_copied", "some_copied"])
def test_one_drive_asks_for_no_disc_twice(
    which: str, request: pytest.FixtureRequest, tmp_path: Path,
) -> None:
    from lcsas.meta.builder import MetaVolumeBuilder

    archive: _Archive = request.getfixturevalue(which)
    shelf, mount_dir = tmp_path / "shelf", tmp_path / "mnt"
    drive = mount_dir / "drive"
    drive.mkdir(parents=True)
    for label, tree in archive.install.disc_trees().items():
        shutil.copytree(tree, shelf / label)
    meta = mount_dir / "LCSAS_META"
    MetaVolumeBuilder(meta, catalog_db_path=None,
                      allow_no_dvdisaster_source=True).build()

    in_drive: list[str] = []
    asked: Counter[str] = Counter()

    def eject() -> None:
        if in_drive:
            os.rename(drive, shelf / in_drive.pop())
            drive.mkdir()

    def insert(label: str) -> None:
        if in_drive == [label]:
            return
        eject()
        drive.rmdir()
        os.rename(shelf / label, drive)
        in_drive.append(label)

    picker = DiscPicker([archive.first, archive.second])

    def answer(prompt: Prompt, _n: int) -> bytes | None:
        if prompt.kind == "newest":
            insert(archive.second)
            return ENTER
        if prompt.kind == "ram":
            return b"y\n"
        if prompt.kind != "disc":
            return None
        label = picker.pick(prompt.labels)
        assert label is not None, f"asked for discs we lack: {prompt.labels}"
        asked[label] += 1
        insert(label)
        return ENTER

    target, home, tmp = (tmp_path / n for n in ("restored", "home", "tmp"))
    for folder in (target, home, tmp):
        folder.mkdir()
    cmd = build_restore_cmd(meta, key=archive.install.key(SET), target=target,
                            repo=SET)
    env = build_restore_env(home=home, tools_dir=tmp_path / "tools",
                            mount_dir=mount_dir, meta_disc=meta, tmpdir=tmp)
    try:
        rc, out = drive_restore(cmd, env, answer, timeout=600)
    finally:
        eject()
    assert rc == 0, f"restore.sh failed (rc={rc}):\n{out[-4000:]}"
    assert TIER1_DONE.decode() in out, out[-4000:]
    restored = next(p for p in target.rglob(SET) if p.is_dir())
    assert tree_digest(restored) == tree_digest(archive.install.data(SET))
    # The newest disc went in first; the older one is asked for once at
    # most, and not at all when the newest holds every pack.
    assert dict(asked) == ({} if which == "all_copied" else {archive.first: 1})
