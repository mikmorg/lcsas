"""Every method of the real rustic adapter runs the real binary (#969).

``RusticRunner`` is a seam with one real adapter,
``SubprocessRusticRunner``, and many doubles in the unit tests
(``tests/unit/test_rustic_doubles.py`` keeps them honest).  A double
proves nothing about the command line the adapter builds or the JSON it
parses: ``restore_dry_run`` passed in every double long after rustic
stopped accepting its command (#948).  So each method has one test here
that calls it on ``SubprocessRusticRunner`` against the real ``rustic``,
and ``tests/unit/test_rustic_runner_inventory.py`` fails when a method
of the adapter has none.
"""

from __future__ import annotations

import random
import subprocess
from pathlib import Path

import pytest

from lcsas.rustic.wrapper import SubprocessRusticRunner

pytestmark = [pytest.mark.integration, pytest.mark.requires_rustic]

_PW = "runner-real-test-pw\n"


def _runner(tmp_path: Path) -> SubprocessRusticRunner:
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    return SubprocessRusticRunner(tmpdir=tmp)


def _rustic(repo: Path, pw: Path, *args: str) -> None:
    """Run rustic as the owner does: LCSAS makes no repository and no
    backup."""
    subprocess.run(
        ["rustic", "-r", str(repo), "--password-file", str(pw), *args],
        check=True, capture_output=True, timeout=300)


def _repo(tmp_path: Path) -> tuple[SubprocessRusticRunner, Path, Path]:
    """A runner, an initialised repository and its password file."""
    pw = tmp_path / "pw"
    pw.write_text(_PW)
    repo = tmp_path / "repo"
    _rustic(repo, pw, "init")
    return _runner(tmp_path), repo, pw


def _backup(repo: Path, pw: Path, src: Path) -> str:
    """Back *src* up; the new snapshot's ID, from its file's name."""
    before = {p.name for p in (repo / "snapshots").glob("*")}
    _rustic(repo, pw, "backup", str(src))
    [new] = {p.name for p in (repo / "snapshots").iterdir()} - before
    return new


def _source(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    src = tmp_path / "src"
    files = {"a.txt": b"alpha\n",
             "sub/b.bin": random.Random(969).randbytes(70_000)}
    for rel, data in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(data)
    return src, files


def test_snapshots_lists_each_backup(tmp_path: Path) -> None:
    runner, repo, pw = _repo(tmp_path)
    src, _files = _source(tmp_path)
    first = _backup(repo, pw, src)
    second = _backup(repo, pw, src)
    infos = runner.snapshots(repo, pw)
    assert {i.snapshot_id[:8] for i in infos} == {first[:8], second[:8]}
    assert all(i.paths for i in infos), infos


def test_restore_writes_the_files_back(tmp_path: Path) -> None:
    runner, repo, pw = _repo(tmp_path)
    src, files = _source(tmp_path)
    snap = _backup(repo, pw, src)
    target = tmp_path / "out"
    target.mkdir()
    runner.restore(snap, repo, pw, target)
    restored = {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    by_name = {p.relative_to(target).as_posix().split("src/", 1)[-1]: data
               for p, data in restored.items()}
    assert by_name == files
