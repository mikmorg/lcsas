"""Three backup cycles into two collections, then each location's discs
restored alone (#1302).

The setup an owner lives with for years: two backup sets in two
collections with different media and rules.  ``home`` takes every pack at
once on small discs.  ``offsite`` waits until a disc is half full, so it
falls behind: the second cycle's packs wait, and the third stages one
full disc and leaves the rest out.  Every other end-to-end test burns a
set once.

Cycles are backup, scan, and a stage of each collection; a cycle changes
files, adds some and deletes one.  Then the discs of ONE location go in,
and restore.sh restores each set with tier 1 and with tier 3.  What must
come back is the newest backup that location's newest disc lists, byte
for byte.  Where that is an older backup than the owner's last, the
restore must say so (#1317), and nowhere else.

Which packs the offsite stage leaves out depends on the size of the disc
metadata, which grows with the code.  So the test reads what each disc
lists, and checks only that the archive has the shape it is about.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.e2e.restore_sh_driver import TIER1_DONE
from tests.integration.scratch_install import ScratchInstall, tree_digest
from tests.recovery_hardening.test_old_release_restore import _path_without_stock_tools

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

SETS = ("alpha", "beta")
HOME, OFFSITE = "Home_Shelf", "Offsite"
COLLECTIONS = (
    f'[collections.home]\nlocation = "{HOME}"\nmedia_type = "TEST_TINY"\n'
    'repos = ["alpha", "beta"]\n'
    f'[collections.offsite]\nlocation = "{OFFSITE}"\nmedia_type = "TEST_SMALL"\n'
    'min_fill_pct = 50\nrepos = ["alpha", "beta"]\n')

#: One dict a cycle: set -> {file: size}.  A file named again is changed.
#: Each file is under rustic's smallest chunk, so it is one pack of its
#: size.  A TEST_SMALL disc holds 8 to 10 of them: the first cycle (6)
#: is over half a disc, the second (2) is not, and the second and third
#: together (11) are one disc and a rest below half.  beta's files of the
#: third cycle are the smallest, so they are planned last.
CYCLES: list[dict[str, dict[str, int]]] = [
    {"alpha": {f"a{i}.bin": 310_000 for i in range(3)},
     "beta": {f"b{i}.bin": 295_000 for i in range(3)}},
    {"alpha": {"a0.bin": 310_000}, "beta": {"b0.bin": 295_000}},
    {"alpha": {f"dir a/a{i}.bin": 310_000 for i in range(3, 7)},
     "beta": {"b0.bin": 285_000, **{f"b{i}.bin": 285_000 for i in range(3, 7)}}},
]
#: The file each set loses before that cycle's backup.
DELETED = [None, "2.bin", "1.bin"]


def _number(label: str) -> int:
    """Label numbers run across both collections; the highest is newest."""
    return int(label.rsplit("_", 1)[1])


@dataclass
class _Archive:
    install: ScratchInstall
    meta: Path
    #: location -> its discs' labels, cycle by cycle
    made: dict[str, list[set[str]]]
    #: set -> the snapshot file of each cycle
    snapshots: dict[str, list[str]] = field(default_factory=dict)
    #: set -> the files of each cycle
    files: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    def labels(self, location: str) -> list[str]:
        return sorted(set().union(*self.made[location]), key=_number)

    def listed(self, location: str, name: str) -> int:
        """The newest cycle of set *name* that *location*'s newest disc
        lists (0 the first)."""
        on_disc = self.install.disc_snapshots(self.labels(location)[-1], name)
        cycles = [i for i, snap in enumerate(self.snapshots[name]) if snap in on_disc]
        assert cycles, f"{self.labels(location)[-1]} lists no backup of {name}"
        return cycles[-1]


@pytest.fixture(scope="module")
def archive(tmp_path_factory: pytest.TempPathFactory) -> _Archive:
    from lcsas.meta.builder import MetaVolumeBuilder

    root = tmp_path_factory.mktemp("collection-cycles")
    ins = ScratchInstall(root / "own", repos=SETS, locations=(HOME, OFFSITE),
                         extra_config=COLLECTIONS)
    for name in SETS:
        ins.rustic(name, "config",
                   "--set-datapack-size", "256KiB", "--set-datapack-size-limit", "512KiB",
                   "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
    ins.add_repos()
    meta = root / "meta"
    MetaVolumeBuilder(meta, catalog_db_path=None, allow_no_dvdisaster_source=True).build()

    got = _Archive(ins, meta, {HOME: [], OFFSITE: []},
                   {name: [] for name in SETS}, {name: [] for name in SETS})
    rng = random.Random(1302)
    for cycle, gone in zip(CYCLES, DELETED, strict=True):
        for name in SETS:
            folder = ins.data(name)
            if gone:
                (folder / f"{name[0]}{gone}").unlink()
            for rel, size in cycle[name].items():
                (folder / rel).parent.mkdir(exist_ok=True)
                (folder / rel).write_bytes(rng.randbytes(size))
            before = ins.mirror_snapshots(name)
            ins.rustic(name, "backup", str(folder), "--as-path", f"/{name}")
            (new,) = ins.mirror_snapshots(name) - before
            got.snapshots[name].append(new)
            got.files[name].append(tree_digest(folder))
        assert ins.lcsas("scan") == 0
        for collection, location in (("home", HOME), ("offsite", OFFSITE)):
            sessions, labels = set(ins.sessions()), set(ins.labels())
            assert ins.lcsas("stage", "--collection", collection) == 0
            for session in set(ins.sessions()) - sessions:
                ins.mark_burned(session, location)
            got.made[location].append(set(ins.labels()) - labels)
    return got


def test_the_offsite_location_waits_and_falls_behind(archive: _Archive) -> None:
    """The shape the restores below are about."""
    assert all(archive.made[HOME]), "home stages every cycle"
    first, second, third = archive.made[OFFSITE]
    assert first and not second and third, archive.made[OFFSITE]
    for name in SETS:
        assert archive.listed(HOME, name) == 2, name
    assert archive.listed(OFFSITE, "beta") < 2, "the third stage left nothing out"


def _restore(archive: _Archive, tmp_path: Path, location: str, name: str,
             tier: int) -> tuple[int, str, dict[str, str]]:
    """Every disc of *location* in a drive, no one to answer."""
    mnt, out = tmp_path / "mnt", tmp_path / "out"
    for d in (mnt, tmp_path / "home", tmp_path / "tmp"):
        d.mkdir()
    trees = archive.install.disc_trees()
    for label in archive.labels(location):
        shutil.copytree(trees[label], mnt / label)
    meta = mnt / "LCSAS_META"
    shutil.copytree(archive.meta, meta, symlinks=True, copy_function=os.link)
    path = "/usr/bin:/bin"
    if tier == 3:
        bins = meta / "recovery" / "bin"
        gone = list(bins.rglob("lcsas-restore*"))
        assert gone, "the META disc has no tier-1 program to take away"
        for p in [*gone, *bins.rglob("rustic-static*"), *bins.rglob("restic*")]:
            p.unlink()
        path = str(_path_without_stock_tools(tmp_path / "path"))
    env = {
        "PATH": path,
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "LCSAS_MOUNT_DIRS": str(mnt),
        "LCSAS_TOOLS_DIR": str(tmp_path / "tools"),
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_ANOTHER_SET": "0",
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_BACKUP_SET": name,
    }
    res = subprocess.run(
        ["sh", str(meta / "restore.sh"), "--password-file", str(archive.install.key(name)),
         "--restore-folder", str(out)],
        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
    got = tree_digest(out / name) if (out / name).is_dir() else {}
    return res.returncode, res.stdout + res.stderr, got


@pytest.mark.parametrize("tier", [1, 3], ids=["tier1", "tier3"])
@pytest.mark.parametrize("name", SETS)
@pytest.mark.parametrize("location", [HOME, OFFSITE])
def test_a_location_alone_restores_the_newest_backup_it_lists(
    archive: _Archive, tmp_path: Path, location: str, name: str, tier: int,
) -> None:
    rc, text, got = _restore(archive, tmp_path, location, name, tier)
    assert rc == 0, f"rc={rc}\n{text[-4000:]}"
    said = TIER1_DONE.decode() if tier == 1 else "[tier 3] falling back to Python"
    assert said in text, text[-4000:]
    cycle = archive.listed(location, name)
    assert got == archive.files[name][cycle], f"not the files of cycle {cycle + 1}"

    behind = len(CYCLES) - 1 - cycle
    label = archive.labels(location)[-1]
    if behind:
        assert f"The data disc labelled {label} leaves out\n" in text, text[-4000:]
        assert (f"{behind} newer backup{'s' if behind > 1 else ''} of '{name}'"
                in text), text[-4000:]
    else:
        assert "leaves out" not in text, text[-4000:]
