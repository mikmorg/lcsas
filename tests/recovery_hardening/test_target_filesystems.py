"""Restores onto real FAT32 and exFAT targets, both readers (#1104).

An heir may restore onto a USB disk formatted FAT32 or exFAT.
RESTORE.txt ("TARGET FILESYSTEM LIMITATIONS", "NAMES THAT DIFFER ONLY
IN CASE", "ITEMS NOT RESTORED") promises:

- a file over 4 GiB (FAT32), a name longer than the file system takes,
  or a name it cannot hold (: ? * < > | or a double quote) is listed in
  RESTORE_FAILURES.txt with its reason, the restore goes on and ends
  with exit code 4;
- of two names in one folder that differ only in upper/lower case, the
  first is restored and the second listed (these targets ignore case);
- a symbolic link is listed ("link not created ... does not support
  symlinks");
- nothing is lost silently: every file is restored byte for byte or has
  a row.

test_readers_target_errors.py checks the same reasons on the lab's own
file system, with the errors simulated (an over-long name on ext4,
RLIMIT_FSIZE, hard links for a case clash).  Here the errors come from
the kernel's vfat and exfat drivers, on loop images.

Opt-in: ``LCSAS_TARGET_FS=1``, and passwordless ``sudo`` for mount,
umount and losetup only (the readers run as the user, as an heir's
would).  .github/workflows/target-fs.yml runs it.  With the gate open a
missing mkfs.vfat or mkfs.exfat fails the test rather than skipping it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.recovery_hardening.test_readers_target_errors import (
    _env,
    _pwfile,
    _tier1,
    _tier3,
    rows,
)
from tests.unit.tier3_repo_builder import Blob, RawNode, Tree, build_repo

_OPT_IN = os.environ.get("LCSAS_TARGET_FS") == "1"
pytestmark = pytest.mark.skipif(
    not _OPT_IN, reason="opt-in: LCSAS_TARGET_FS=1 (loop-mounts with sudo)")

TOO_LONG = "the name is too long for the target file system"
CANNOT_HOLD = "the target file system cannot hold this name"
TOO_BIG = "the file is too big for the target file system"
CASE_CLASH = ("same name as another item in this folder apart from "
              "upper/lower case or trailing dots and spaces; this "
              "computer treats them as one")
NO_LINKS = "link not created: the target file system does not support symlinks"

#: mkfs command and mount options of each target.
_FS = {
    "fat32": (["mkfs.vfat", "-F", "32"], "utf8"),
    "exfat": (["mkfs.exfat"], "iocharset=utf8"),
}


def _sudo(*argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sudo", "-n", *argv], check=check,
                          capture_output=True, text=True, timeout=120)


@pytest.fixture
def mount_target(tmp_path: Path) -> Iterator[object]:
    """``make(fs, size_mib) -> Path``: a fresh image of *fs*, mounted
    writable for this user; unmounted and detached afterwards."""
    mounted: list[tuple[Path, Path]] = []

    def make(fs: str, size_mib: int) -> Path:
        mkfs, opts = _FS[fs]
        assert shutil.which(mkfs[0]), (
            f"{mkfs[0]} is not installed: LCSAS_TARGET_FS=1 needs it "
            "(apt-get install dosfstools exfatprogs)")
        img = tmp_path / f"{fs}-{len(mounted)}.img"
        with img.open("wb") as f:
            f.truncate(size_mib * 1024 * 1024)
        subprocess.run([*mkfs, str(img)], check=True, capture_output=True, timeout=120)
        mnt = tmp_path / f"{fs}-{len(mounted)}"
        mnt.mkdir()
        _sudo("mount", "-o", f"loop,uid={os.getuid()},gid={os.getgid()},{opts}",
              str(img), str(mnt))
        mounted.append((img, mnt))
        return mnt

    yield make
    for img, mnt in mounted:
        _sudo("umount", str(mnt), check=False)
        found = _sudo("losetup", "-j", str(img), check=False)
        for line in found.stdout.splitlines():
            dev = line.split(":")[0].strip()
            if dev:
                _sudo("losetup", "-d", dev, check=False)
        img.unlink(missing_ok=True)


def _restore(reader: str, repo: Path, target: Path, tmp_path: Path,
             factory: pytest.TempPathFactory, timeout: int = 300,
             ) -> subprocess.CompletedProcess[str]:
    if reader == "tier1":
        empty = tmp_path / "no-discs"
        empty.mkdir(exist_ok=True)
        cmd = [str(_tier1()), "--repo", str(repo),
               "--password-file", str(_pwfile(tmp_path)),
               "--mount-parent", str(empty), "--interactive", "off",
               "--restore-folder", str(target)]
    else:
        cmd = [sys.executable, "-I", str(_tier3(factory)), "--repo", str(repo),
               "--password-file", str(_pwfile(tmp_path)),
               "--interactive", "off", "--restore-folder", str(target)]
    return subprocess.run(cmd, capture_output=True, text=True,  # noqa: S603
                          stdin=subprocess.DEVNULL, env=_env(),
                          timeout=timeout, check=False)


def _files(tree: Tree, at: str = "") -> dict[str, bytes]:
    """Every file of *tree*: its path ("/"-joined stored names) -> bytes."""
    out: dict[str, bytes] = {}
    for name, item in tree.items():
        path = f"{at}/{name}" if at else name
        if isinstance(item, dict):
            out.update(_files(item, path))
        elif isinstance(item, bytes):
            out[path] = item
        elif isinstance(item, list):
            out[path] = b"".join(b.stored for b in item)
    return out


def _nothing_lost(target: Path, tree: Tree) -> dict[str, str]:
    """Each file of *tree* is at its path with its bytes, or has a row.
    Returns the rows, path -> reason."""
    listed = dict(rows(target))
    for path, content in _files(tree).items():
        p = target / path
        if path in listed:
            continue
        assert p.is_file(), f"{path!r}: not restored and not listed ({listed})"
        assert p.read_bytes() == content, f"{path!r}: wrong bytes"
    leftovers = [p.name for p in target.rglob(".lcsas-*")]
    assert not leftovers, f"partial files left behind: {leftovers}"
    return listed


#: The reserved characters RESTORE.txt names for FAT32 and exFAT.
_RESERVED = ['a:b', 'what?', 'star*', 'lt<', 'gt>', 'pipe|', 'say"hi"']
_NAMES: Tree = {
    "plain.txt": b"plain\n",
    "n" * 238 + ".txt": b"242 bytes\n",
    "m" * 246 + ".txt": b"250 bytes\n",
    "k" * 251 + ".txt": b"255 bytes\n",
    "x" * 256: b"256 bytes: too long\n",
    **{name: f"{name}\n".encode() for name in _RESERVED},
    "README": b"the first one\n",
    "readme": b"the second one\n",
    "folder": {"inner.txt": b"inside\n", "Inner.TXT": b"also inside\n"},
    "link": RawNode({"type": "symlink", "mode": 0o777, "linktarget": "plain.txt",
                     "mtime": "2026-01-15T10:00:00.000000000Z"}),
}


@pytest.mark.parametrize("fs", ["fat32", "exfat"])
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_names_on_a_fat_target(reader: str, fs: str, tmp_path: Path, mount_target: object,
                               tmp_path_factory: pytest.TempPathFactory) -> None:
    repo = build_repo(tmp_path, _NAMES)
    target = mount_target(fs, 64)  # type: ignore[operator]
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode == 4, res.stderr
    listed = _nothing_lost(target, _NAMES)
    want = {
        "x" * 256: TOO_LONG,
        **{name: CANNOT_HOLD for name in _RESERVED},
        "readme": CASE_CLASH,
        "folder/Inner.TXT": CASE_CLASH,
        "link": NO_LINKS,
    }
    assert listed == want, res.stderr
    assert (target / "README").read_bytes() == b"the first one\n"


_TAILS: Tree = {
    "dot": b"no dot\n", "dot.": b"one dot\n",
    "space": b"no space\n", "space ": b"one space\n",
}
_WIDE: Tree = {
    "é" * 128: b"256 bytes, 128 UTF-16 units\n",
    "dir": {"ü" * 127 + ".t": b"256 bytes in a folder\n"},
}


@pytest.mark.parametrize("fs", ["fat32", "exfat"])
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_wide_names_that_fit_are_restored(
    reader: str, fs: str, tmp_path: Path, mount_target: object,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A name of 256 bytes that is 128 UTF-16 units fits FAT and exFAT
    (the limit is 255 units): restored, with no row."""
    repo = build_repo(tmp_path, _WIDE)
    target = mount_target(fs, 64)  # type: ignore[operator]
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode == 0, res.stderr
    assert _nothing_lost(target, _WIDE) == {}


@pytest.mark.parametrize("fs", ["fat32", "exfat"])
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_trailing_dots_and_spaces_are_never_lost_silently(
    reader: str, fs: str, tmp_path: Path, mount_target: object,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The Linux vfat and exfat drivers drop a trailing dot: "dot."
    opened "dot" and replaced its bytes, with no row (#1129).  Neither
    file of a pair may be lost silently; "dot." is listed with the
    case-clash row (RESTORE.txt, TARGET FILESYSTEM LIMITATIONS).  vfat
    refuses a trailing space ("cannot hold this name")."""
    repo = build_repo(tmp_path, _TAILS)
    target = mount_target(fs, 64)  # type: ignore[operator]
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode in (0, 4), res.stderr
    listed = _nothing_lost(target, _TAILS)
    assert listed.get("dot.") == CASE_CLASH, res.stderr
    assert set(listed.values()) <= {CASE_CLASH, CANNOT_HOLD}, listed
    assert res.returncode == (4 if listed else 0), res.stderr


_MIB = b"\0" * (1 << 20)


@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_a_file_over_4_gib_on_fat32(reader: str, tmp_path: Path, mount_target: object,
                                    tmp_path_factory: pytest.TempPathFactory) -> None:
    """4 GiB + 1 MiB of one repeated blob (the repository stays small, the
    reader really writes past 4 GiB).  Tier 3 checks every blob's MAC in
    pure Python (about 14 MB/s): about five minutes."""
    tree: Tree = {"big.bin": [Blob(_MIB)] * 4097, "small.txt": b"small\n"}
    repo = build_repo(tmp_path, tree)
    target = mount_target("fat32", 4096 + 512)  # type: ignore[operator]
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory, timeout=1500)
    assert res.returncode == 4, res.stderr
    assert rows(target) == [("big.bin", TOO_BIG)], res.stderr
    assert not (target / "big.bin").exists()
    assert (target / "small.txt").read_bytes() == b"small\n"
    assert not list(target.glob(".lcsas-*")), "partial file left behind"
