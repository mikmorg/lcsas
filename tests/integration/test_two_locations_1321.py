"""Two locations, each with bad discs, restore together what neither can
alone (#1321).

The set is on the discs of two collections, at two locations, packed
differently (TEST_TINY and TEST_SMALL).  Every pack is bad at exactly one
of them: damaged, cut short or unreadable (which, and where, is seeded).
Files have many chunks (fixed size), so one file needs packs from both.

- Each location alone (the controls): incomplete, said so with a
  non-zero exit, and no file is wrong.
- Both together: every file byte for byte, exit 0, with tier 1, with a
  stock program (rustic as tier 2; restic as tier 2b), with tier 3, and
  with one drive, following the screen.

The stock programs run with tier 3 turned off, so what they restored is
their own.  The restic row is there only where restic is installed: the
``test`` job has none (test.yml says why); a real restic on a damaged
pack runs in CI in
tests/recovery_hardening/test_restore_sh_stock_leftovers_1321.py.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.e2e.restore_sh_driver import (
    ENTER,
    TIER1_DONE,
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

SET = "alpha"
HOME, OFFSITE = "Home_Shelf", "Offsite"
COLLECTIONS = "".join(
    f'[collections.{name}]\nlocation = "{loc}"\nmedia_type = "{media}"\nrepos = ["{SET}"]\n'
    for name, loc, media in (("offsite", OFFSITE, "TEST_SMALL"), ("home", HOME, "TEST_TINY")))
KINDS = ("damaged", "cut", "unreadable")
STOCK = [pytest.param("rustic-static", id="rustic")]
if shutil.which("restic"):
    STOCK.append(pytest.param("restic", id="restic"))


def _number(label: str) -> int:
    """The number at the end of a label: the highest is the newest disc
    (LCSAS_TEST_TINY_... sorts after LCSAS_TEST_SMALL_... as text)."""
    return int(label.rsplit("_", 1)[1])


@dataclass
class _Archive:
    install: ScratchInstall
    meta: Path
    #: label -> location
    where: dict[str, str]
    #: location -> {pack: how it is bad there}
    bad: dict[str, dict[str, str]]
    want: dict[str, str]

    def at(self, *locations: str) -> list[str]:
        return [lab for lab, loc in self.where.items() if loc in locations]


@pytest.fixture(scope="module")
def archive(tmp_path_factory: pytest.TempPathFactory) -> _Archive:
    from lcsas.meta.builder import MetaVolumeBuilder

    root = tmp_path_factory.mktemp("two-locations")
    ins = ScratchInstall(root / "own", repos=(SET,), locations=(HOME, OFFSITE),
                         extra_config=COLLECTIONS)
    ins.rustic(SET, "config", "--set-chunker", "fixed_size", "--set-chunk-size", "256KiB",
               "--set-datapack-size", "256KiB", "--set-datapack-size-limit", "512KiB",
               "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
    ins.add_repos()
    rng = random.Random(1321)
    (ins.data(SET) / "big.bin").write_bytes(rng.randbytes(1_500_000))
    for i in range(6):
        folder = ins.data(SET) / f"dir {i % 2}"
        folder.mkdir(exist_ok=True)
        (folder / f"f{i}.bin").write_bytes(rng.randbytes(290_000))
    ins.rustic(SET, "backup", str(ins.data(SET)), "--as-path", f"/{SET}")
    assert ins.lcsas("scan") == 0

    where: dict[str, str] = {}
    for collection, location in (("offsite", OFFSITE), ("home", HOME)):
        sessions, labels = set(ins.sessions()), set(ins.labels())
        assert ins.lcsas("stage", "--collection", collection) == 0
        for session in set(ins.sessions()) - sessions:
            ins.mark_burned(session, location)
        where.update(dict.fromkeys(set(ins.labels()) - labels, location))

    trees = ins.disc_trees()
    packs = {loc: {p.name for lab, at in where.items() if at == loc
                   for p in (trees[lab] / "data").rglob("*") if p.is_file()}
             for loc in (HOME, OFFSITE)}
    assert packs[HOME] == packs[OFFSITE] and len(packs[HOME]) >= 8, packs
    # Each kind at each location, then the order is shuffled.
    slots = [(loc, kind) for kind in KINDS for loc in (HOME, OFFSITE)]
    order = sorted(packs[HOME])
    rng.shuffle(order)
    bad: dict[str, dict[str, str]] = {HOME: {}, OFFSITE: {}}
    for i, pack in enumerate(order):
        loc, kind = slots[i % len(slots)]
        bad[loc][pack] = kind

    meta = root / "meta"
    MetaVolumeBuilder(meta, catalog_db_path=None, allow_no_dvdisaster_source=True).build()
    return _Archive(ins, meta, where, bad, tree_digest(ins.data(SET)))


def _put_disc(archive: _Archive, label: str, dest: Path) -> None:
    """A copy of the disc *label* at *dest*, with its location's bad packs."""
    shutil.copytree(archive.install.disc_trees()[label], dest)
    for p in [q for q in (dest / "data").rglob("*") if q.is_file()]:
        kind = archive.bad[archive.where[label]].get(p.name)
        if kind is None:
            continue
        p.chmod(0o644)
        data = bytearray(p.read_bytes())
        if kind == "damaged":
            for k in range(0, len(data), 997):
                data[k] ^= 0xFF
            p.write_bytes(bytes(data))
        elif kind == "cut" or os.geteuid() == 0:  # root reads any mode
            p.write_bytes(bytes(data[: len(data) // 2]))
        else:
            p.chmod(0)


def _put_meta(archive: _Archive, mnt: Path, program: str) -> Path:
    """The META disc in *mnt*, with *program* as its one restore program:
    lcsas-restore, rustic-static, restic or python."""
    meta = mnt / "LCSAS_META"
    shutil.copytree(archive.meta, meta, symlinks=True, copy_function=os.link)
    if program == "lcsas-restore":
        return meta
    readers = list((meta / "recovery" / "bin").rglob("lcsas-restore*"))
    assert readers, "the META disc has no tier-1 program to take away"
    for name in ("rustic-static", "restic", "rustic"):
        for p in (meta / "recovery" / "bin").rglob(name):
            p.unlink()
    for p in readers:
        if program != "python" and p.suffix != ".exe":
            real = shutil.which("rustic" if program == "rustic-static" else program)
            assert real
            shutil.copy2(real, p.with_name(program))
        p.unlink()
    return meta


def _restore(archive: _Archive, tmp_path: Path, locations: tuple[str, ...],
             program: str) -> tuple[int, str, dict[str, str]]:
    """Every disc of *locations* in a drive, no one to answer: the exit
    code, the output and the restored files."""
    mnt, out = tmp_path / "mnt", tmp_path / "out"
    for d in (mnt, tmp_path / "home", tmp_path / "tmp"):
        d.mkdir()
    for label in archive.at(*locations):
        _put_disc(archive, label, mnt / label)
        if program == "python":
            # As written before rc16: a rustic or restic in /usr/bin
            # cannot use the discs then, and tier 3 runs.
            for listed in (mnt / label / "metadata").glob("*/LCSAS_PACKS.txt"):
                listed.parent.chmod(0o755)
                listed.unlink()
    meta = _put_meta(archive, mnt, program)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "LCSAS_MOUNT_DIRS": str(mnt),
        "LCSAS_TOOLS_DIR": str(tmp_path / "tools"),
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_ANOTHER_SET": "0",
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_BACKUP_SET": SET,
        "LCSAS_ALLOW_PYTHON_TIER": "1" if program == "python" else "0",
    }
    res = subprocess.run(
        ["sh", str(meta / "restore.sh"), "--password-file", str(archive.install.key(SET)),
         "--restore-folder", str(out)],
        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=200)
    got = tree_digest(out / SET) if (out / SET).is_dir() else {}
    return res.returncode, res.stdout + res.stderr, got


@pytest.mark.parametrize("location", [HOME, OFFSITE])
def test_one_location_alone_is_incomplete_and_says_so(
        archive: _Archive, tmp_path: Path, location: str) -> None:
    rc, text, got = _restore(archive, tmp_path, (location,), "lcsas-restore")
    assert rc == 4, f"rc={rc}\n{text[-4000:]}"
    assert got != archive.want
    assert {k: v for k, v in got.items() if archive.want.get(k) != v} == {}, "wrong files"
    assert (tmp_path / "out" / "RESTORE_FAILURES.txt").is_file()


def test_both_locations_tier_1(archive: _Archive, tmp_path: Path) -> None:
    rc, text, got = _restore(archive, tmp_path, (HOME, OFFSITE), "lcsas-restore")
    assert rc == 0, f"rc={rc}\n{text[-4000:]}"
    assert got == archive.want
    assert TIER1_DONE.decode() in text, text[-4000:]


@pytest.mark.parametrize("program", STOCK)
def test_both_locations_a_stock_program(
        archive: _Archive, tmp_path: Path, program: str) -> None:
    """It fails on the copies linked first; the packs are checked, the
    good copies linked, and it restores the set."""
    rc, text, got = _restore(archive, tmp_path, (HOME, OFFSITE), program)
    assert rc == 0, f"rc={rc}\n{text[-4000:]}"
    assert got == archive.want
    assert "Each has a good copy too." in text and "once more, on the good copies" in text
    assert not (tmp_path / "out" / "LCSAS_NOT_FINISHED").exists()


def test_both_locations_tier_3(archive: _Archive, tmp_path: Path) -> None:
    rc, text, got = _restore(archive, tmp_path, (HOME, OFFSITE), "python")
    assert rc == 0, f"rc={rc}\n{text[-4000:]}"
    assert got == archive.want
    assert "[tier 3] falling back to Python" in text, text[-4000:]


def test_both_locations_one_drive(archive: _Archive, tmp_path: Path) -> None:
    """One drive, following the screen: the disc with the highest number
    first, then a disc the box names.  A box that still names the disc in
    the drive did not get what it needs from it: the other one goes in."""
    shelf, mnt, out = tmp_path / "shelf", tmp_path / "mnt", tmp_path / "out"
    drive = mnt / "drive"
    for d in (shelf, drive, out, tmp_path / "home", tmp_path / "tmp"):
        d.mkdir(parents=True)
    for label in archive.where:
        _put_disc(archive, label, shelf / label)
    meta = _put_meta(archive, mnt, "lcsas-restore")
    in_drive: list[str] = []
    history: list[str] = []

    def insert(label: str) -> None:
        if in_drive:
            os.rename(drive, shelf / in_drive.pop())
        else:
            drive.rmdir()
        os.rename(shelf / label, drive)
        in_drive.append(label)
        history.append(label)

    def answer(prompt: Prompt, _n: int) -> bytes | None:
        if prompt.kind == "newest":
            insert(max(archive.where, key=_number))
            return ENTER
        if prompt.kind == "ram":
            return b"y\n"
        if prompt.kind != "disc":
            return None
        others = [lab for lab in prompt.labels
                  if lab in archive.where and lab not in in_drive]
        assert others, f"named {prompt.labels}, in the drive {in_drive}"
        assert len(history) < 4 * len(archive.where), f"going round: {history}"
        # The one put in longest ago (or never).
        insert(min(others, key=lambda lab: max(
            (i for i, was in enumerate(history) if was == lab), default=-1)))
        return ENTER

    rc, text = drive_restore(
        build_restore_cmd(meta, key=archive.install.key(SET), target=out, repo=SET),
        build_restore_env(home=tmp_path / "home", tools_dir=tmp_path / "tools",
                          mount_dir=mnt, meta_disc=meta, tmpdir=tmp_path / "tmp"),
        answer, timeout=200)
    assert rc == 0, f"rc={rc}, discs put in: {history}\n{text[-4000:]}"
    assert tree_digest(out / SET) == archive.want
    assert TIER1_DONE.decode() in text, text[-4000:]
