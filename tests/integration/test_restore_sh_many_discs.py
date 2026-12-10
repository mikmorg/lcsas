"""restore.sh over a large pick list: one set on 20+ data discs (#1104).

The other single-drive journeys restore from 2 or 3 data discs
(test_interactive_restore.py, the journeys of tests/contract).
RESTORE.txt ("EXPECTED SWAP COUNT") promises that with the pack cache,
which restore.sh keeps by default, each data disc is needed only once:
O(N) swaps for N discs.  A restore that asks for the same disc again
does not show at 3 discs; at 20 it costs an heir an evening.

The archive is built through the owner's commands (ScratchInstall:
rustic with small packs, ``lcsas scan``, ``lcsas stage``) on TEST_TINY
media, and the staged disc folders are the discs.  The real META disc's
restore.sh runs under a pseudoterminal with one drive: putting a disc
in renames its folder onto the drive (as test_interactive_restore.py
does).  Each disc question is answered with the disc it names.

Checks: every file comes back byte for byte; at least 20 data discs;
every data disc is asked for (all hold packs of the one snapshot), and
none is asked for twice.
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

pytestmark = [pytest.mark.integration, pytest.mark.requires_rustic]

SET = "photos"
#: About 18 MB of incompressible data.  rustic's chunker never cuts a
#: file under its 512 KiB minimum chunk, so each file is one blob, and a
#: 256 KiB pack target closes each pack after one blob: packs of about
#: 300 KB, two to a 2 MB TEST_TINY disc (whose usable pack capacity,
#: after its catalog and metadata, is about 760 KB; a bigger pack is
#: refused by ``lcsas stage``).  About 30 discs.
FILES = 60
FILE_BYTES = 300_000
MIN_DISCS = 20


@dataclass
class _Archive:
    install: ScratchInstall
    discs: dict[str, Path]


@pytest.fixture(scope="module")
def archive(tmp_path_factory: pytest.TempPathFactory) -> _Archive:
    root = tmp_path_factory.mktemp("many-discs")
    ins = ScratchInstall(root, repos=(SET,))
    # Small packs (as tests/e2e/fixture_lib.py's init_rustic_repo), so
    # packs spread over many 2 MB discs.
    ins.rustic(SET, "config",
               "--set-datapack-size", "256KiB", "--set-datapack-size-limit", "512KiB",
               "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
    rng = random.Random(1104)
    folder = ins.data(SET)
    for i in range(FILES):
        sub = folder / f"album-{i % 4}"
        sub.mkdir(exist_ok=True)
        (sub / f"photo-{i:02d}.jpg").write_bytes(rng.randbytes(FILE_BYTES))
    ins.rustic(SET, "backup", str(folder), "--as-path", f"/{SET}")
    ins.add_repos()
    assert ins.lcsas("scan") == 0
    assert ins.lcsas("stage") == 0
    discs = ins.disc_trees()
    assert len(discs) >= MIN_DISCS, f"only {len(discs)} discs: {sorted(discs)}"
    return _Archive(ins, discs)


def test_restore_sh_asks_for_each_of_many_discs_once(
    archive: _Archive, tmp_path: Path,
) -> None:
    from lcsas.meta.builder import MetaVolumeBuilder

    shelf = tmp_path / "shelf"
    mount_dir = tmp_path / "mnt"
    drive = mount_dir / "drive"
    drive.mkdir(parents=True)
    for label, tree in archive.discs.items():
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

    labels = sorted(archive.discs)
    picker = DiscPicker(labels)
    prompts: list[Prompt] = []

    def answer(prompt: Prompt, _n: int) -> bytes | None:
        prompts.append(prompt)
        if prompt.kind == "newest":
            insert(labels[-1])
            return ENTER
        if prompt.kind == "ram":
            return b"y\n"
        if prompt.kind != "disc":
            return None
        label = picker.pick(prompt.labels)
        assert label is not None, f"tier 1 asked for discs we lack: {prompt.labels}"
        asked[label] += 1
        insert(label)
        return ENTER

    target = tmp_path / "restored"
    target.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "tmp").mkdir()
    cmd = build_restore_cmd(meta, key=archive.install.key(SET), target=target, repo=SET)
    env = build_restore_env(home=home, tools_dir=tmp_path / "tools",
                            mount_dir=mount_dir, meta_disc=meta,
                            tmpdir=tmp_path / "tmp")
    try:
        rc, out = drive_restore(cmd, env, answer, timeout=900)
    finally:
        eject()

    assert rc == 0, f"restore.sh failed (rc={rc}):\n{out[-4000:]}"
    assert TIER1_DONE.decode() in out, out[-4000:]
    restored = next(p for p in target.rglob(SET) if p.is_dir())
    assert tree_digest(restored) == tree_digest(archive.install.data(SET))

    twice = {lab: n for lab, n in asked.items() if n > 1}
    assert not twice, f"asked for again (the pack cache should prevent it): {twice}"
    # The newest disc went in at step 0; every other disc holds packs of
    # the snapshot, so each must have been asked for once.
    never = set(labels) - set(asked) - {labels[-1]}
    assert not never, f"never asked for: {sorted(never)}"
