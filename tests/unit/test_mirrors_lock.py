"""The mirrors lock: a backup job that takes it and a scan or stage never
run at the same time (``lcsas.packs.mirrors_lock``).

rustic takes no lock.  A backup job of the owner's own takes this one with
``flock(1)``, so the other side here is that program, not this module.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.exceptions import CatalogError, MirrorsLockTimeout
from lcsas.packs.mirrors_lock import mirrors_lock_path, reading_mirrors
from tests.unit.test_stage_cli_checks import _setup


@contextmanager
def _a_backup_runs(catalog: Path) -> Iterator[None]:
    """What ``flock <lock> rustic backup`` holds."""
    with open(mirrors_lock_path(catalog), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _job(catalog: Path) -> int:
    """The exit code of a backup job that does not wait."""
    assert shutil.which("flock"), "flock (util-linux) is needed"
    return subprocess.run(
        ["flock", "-n", "-E", "75", str(mirrors_lock_path(catalog)), "true"],
        timeout=30, check=False).returncode


def test_the_lock_file_stands_beside_the_catalog(tmp_path: Path) -> None:
    """The guides name it: a job's script has this path typed in."""
    assert mirrors_lock_path("/srv/lcsas/catalog.db") == Path(
        "/srv/lcsas/catalog.db.mirrors.lock")


def test_readers_share_it_and_a_job_waits_for_both(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.db"
    with reading_mirrors(catalog), reading_mirrors(catalog, timeout=0):
        assert _job(catalog) == 75
    assert _job(catalog) == 0


def test_a_reader_waits_for_the_job(
    tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    catalog = tmp_path / "catalog.db"
    got_it = threading.Event()

    def read() -> None:
        with reading_mirrors(catalog):
            got_it.set()

    with _a_backup_runs(catalog):
        reader = threading.Thread(target=read)
        reader.start()
        assert not got_it.wait(0.3)
    reader.join(timeout=15)
    assert got_it.is_set()
    err = capfd.readouterr().err
    assert str(mirrors_lock_path(catalog)) in err
    assert "a backup or a prune is writing" in err


def test_the_wait_ends_at_the_timeout(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.db"
    with (_a_backup_runs(catalog), pytest.raises(MirrorsLockTimeout),
          reading_mirrors(catalog, timeout=0.2)):
        raise AssertionError("it read the mirrors during a backup")


def test_a_lock_file_it_may_only_read_is_enough(tmp_path: Path) -> None:
    """A job that runs as root makes the file."""
    catalog = tmp_path / "catalog.db"
    path = mirrors_lock_path(catalog)
    path.touch()
    path.chmod(0o444)
    with reading_mirrors(catalog, timeout=0):
        pass


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open every file")
def test_a_lock_file_it_may_not_read_says_what_to_do(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.db"
    path = mirrors_lock_path(catalog)
    path.touch()
    path.chmod(0o000)
    with pytest.raises(CatalogError) as caught, reading_mirrors(catalog):
        pass
    assert f"chmod a+r {path}" in str(caught.value.recovery_hint)


# -- the commands -------------------------------------------------------------

@pytest.mark.parametrize("command", [
    ["scan"],
    ["stage"],
    ["stage", "--dry-run"],
    ["consolidate", "--all", "--execute", "--yes"],
])
def test_a_command_that_reads_the_mirrors_gives_up_with_75(
    tmp_path: Path, command: list[str], capfd: pytest.CaptureFixture[str],
) -> None:
    cfg, db = _setup(tmp_path)
    with _a_backup_runs(db):
        assert main(["--config", str(cfg), "--lock-timeout", "0.2",
                     *command]) == 75
    assert "waiting for the mirrors lock" in capfd.readouterr().err


@pytest.mark.parametrize("command", [
    ["status"],
    ["stage", "--clean"],
    ["location", "add", "Elsewhere"],
    ["consolidate", "--all"],
])
def test_a_command_that_does_not_read_them_does_not_wait(
    tmp_path: Path, command: list[str],
) -> None:
    """A backup of hours must not hold up a burn or a receipt import."""
    cfg, db = _setup(tmp_path)
    with _a_backup_runs(db):
        assert main(["--config", str(cfg), "--lock-timeout", "0.2",
                     *command]) != 75


def test_the_catalog_is_free_while_a_scan_waits_for_a_backup(
    tmp_path: Path,
) -> None:
    """The mirrors lock is taken first, so the wait holds nothing."""
    cfg, db = _setup(tmp_path)
    done: list[int] = []
    with _a_backup_runs(db):
        scan = threading.Thread(target=lambda: done.append(main(
            ["--config", str(cfg), "scan", "--no-snapshots"])))
        scan.start()
        scan.join(timeout=0.5)
        assert scan.is_alive()
        with open(f"{db}.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    scan.join(timeout=30)
    assert done and done[0] != 75


def test_a_mistyped_catalog_gets_no_lock_file(tmp_path: Path) -> None:
    """#941: "No catalog at X" leaves nothing behind at X."""
    cfg, _db = _setup(tmp_path)
    wrong = tmp_path / "typo" / "catalog.db"
    assert main(["--config", str(cfg), "--catalog", str(wrong), "scan"]) == 1
    assert not wrong.parent.exists()
