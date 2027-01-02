"""#1302 (design-8, site-10): ``docker/lcsas-backup`` makes one snapshot
per repository, from the config's ``sources``.

An heir's restore takes the newest snapshot only, so one command per
folder leaves every folder but the last out.  The rule stood in the
guides alone.  The script also stops on a folder that is not mounted
and does not call a backup good when rustic left a file out of it.

``rustic-c`` and ``lcsas`` are stubs that record their arguments.  The
``docker`` stub runs the script's own config reader with this Python, so
the config is read by the real ``load_config``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "docker" / "lcsas-backup"

_DOCKER = f"""#!/bin/sh
[ "$1" = image ] && exit 0
echo "docker $*" | head -n 1 >> "$STUB_LOG.docker"
while [ "$1" != -c ]; do shift; done
exec env PYTHONPATH={REPO / "src"} {sys.executable} "$@"
"""
_RUSTIC = """#!/bin/sh
echo "rustic-c $* | LCSAS_SRC=$LCSAS_SRC" >> "$STUB_LOG"
case "$*" in
  *$STUB_WARN*)
    echo "[WARN] ignoring error: /x/secret.txt: Permission denied" >&2 ;;
esac
case "$*" in *$STUB_FAIL*) echo "error: no such repository" >&2; exit 4 ;; esac
echo "snapshot abcd1234 successfully saved."
"""
_LCSAS = """#!/bin/sh
echo "lcsas $*" >> "$STUB_LOG"
exit "$STUB_SCAN"
"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """LCSAS_ROOT with a config of two repositories, and their folders."""
    for folder in ("docs", "letters", "photos"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.txt").write_text("a")
    root = tmp_path / "root"
    root.mkdir()
    (root / "documents.txt").write_text("the password itself\n")
    _config(root, f"""
[repos.documents]
mirror_path   = "{root}/mirror/documents"
password_file = "{root}/documents.txt"
sources       = ["{tmp_path}/docs", "{tmp_path}/letters"]

[repos.photos]
mirror_path   = "{root}/mirror/photos"
password_file = "{root}/photos.txt"
sources       = ["{tmp_path}/photos"]
""")
    return root


def _config(root: Path, repos: str) -> None:
    (root / "lcsas.toml").write_text(
        f'[paths]\nstaging = "{root}/staging"\ncatalog = "{root}/catalog.db"\n'
        + repos)


def _run(root: Path, *args: str, warn: str = "none-of-them",
         fail: str = "none-of-them", scan: int = 0,
         ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """The script's result and the ``rustic-c`` / ``lcsas`` commands."""
    bin_dir, log = root.parent / "bin", root.parent / "ran.log"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (("docker", _DOCKER), ("rustic-c", _RUSTIC),
                       ("lcsas", _LCSAS)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "STUB_LOG": str(log), "STUB_WARN": warn, "STUB_FAIL": fail,
           "STUB_SCAN": str(scan), "LCSAS_ROOT": str(root)}
    for name in ("LCSAS_CONFIG", "LCSAS_SRC", "LCSAS_IMAGE"):
        env.pop(name, None)
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    return result, log.read_text().splitlines() if log.exists() else []


def _backup(root: Path, name: str, *folders: str) -> str:
    paths = " ".join(f"{root.parent}/{f}" for f in folders)
    return (f"rustic-c backup --repo {root}/mirror/{name} --password-file "
            f"{root}/{name}.txt {paths} | LCSAS_SRC={paths}")


def test_one_backup_for_each_repository_with_every_folder(root: Path) -> None:
    result, ran = _run(root)
    assert result.returncode == 0, result.stderr
    assert ran == [_backup(root, "documents", "docs", "letters"),
                   _backup(root, "photos", "photos"),
                   "lcsas scan"]
    assert result.stdout.rstrip().endswith(
        "lcsas-backup:\n  documents: backed up\n  photos: backed up\n"
        "  lcsas scan: done")


def test_only_the_named_repository(root: Path) -> None:
    result, ran = _run(root, "photos", "photos")
    assert result.returncode == 0, result.stderr
    assert ran == [_backup(root, "photos", "photos"), "lcsas scan"]


@pytest.mark.parametrize("args", [["fotos"], ["photos", "fotos"], ["--exclude"]])
def test_an_argument_that_names_no_repository(root: Path, args: list[str]) -> None:
    result, ran = _run(root, *args)
    assert result.returncode == 2 and ran == []
    assert args[-1] in result.stderr


@pytest.mark.parametrize("what", ["missing", "empty", "file"])
def test_a_folder_that_is_not_mounted_stops_before_the_first_backup(
    root: Path, what: str,
) -> None:
    """It is the LAST repository's folder: checked while the first is
    backed up, the run would stop half way."""
    photos = root.parent / "photos"
    (photos / "a.txt").unlink()
    if what != "empty":
        photos.rmdir()
    if what == "file":
        photos.write_text("x")
    result, ran = _run(root)
    assert result.returncode == 1 and ran == []
    assert f"[repos.photos] {photos}" in result.stderr
    assert "nothing was backed up." in result.stderr


@pytest.mark.parametrize("sources,said", [
    ("", "[repos.x] has no sources"),
    ('sources = ["my docs"]', "has a space in its name"),
    ('sources = ["docs"]', "'docs' is not a full path"),
])
def test_sources_it_cannot_back_up(root: Path, sources: str, said: str) -> None:
    _config(root, f'[repos.x]\nmirror_path = "{root}/m"\n'
                  f'password_file = "{root}/documents.txt"\n{sources}\n')
    result, ran = _run(root)
    assert result.returncode == 1 and ran == []
    assert said in result.stderr


def test_a_repository_with_no_password_file_is_refused(root: Path) -> None:
    """rustic would ask for the password, and cron cannot answer."""
    _config(root, f'[repos.x]\nmirror_path = "{root}/m"\n'
                  f'sources = ["{root.parent}/docs"]\n')
    result, ran = _run(root)
    assert result.returncode == 1 and ran == []
    assert "[repos.x] has no password_file" in result.stderr


def test_a_config_lcsas_refuses_backs_up_nothing(root: Path) -> None:
    _config(root, "[repos.x]\n")
    result, ran = _run(root)
    assert result.returncode == 1 and ran == []
    assert "[repos.x] has no mirror_path" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_file_left_out_is_named_at_the_end_and_exits_1(root: Path) -> None:
    """rustic exits 0 for it."""
    result, ran = _run(root, warn="documents")
    assert result.returncode == 1
    assert ran[-1] == "lcsas scan" and len(ran) == 3
    end = result.stdout.split("\nlcsas-backup:\n", 1)[1]
    assert end.startswith(
        "  documents: backed up WITHOUT these files, which rustic could not "
        "read:\n    [WARN] ignoring error: /x/secret.txt: Permission denied\n"
        "  photos: backed up\n")
    assert "The backup is not complete" in end


def test_a_failed_backup_does_not_stop_the_others(root: Path) -> None:
    result, ran = _run(root, fail="documents")
    assert result.returncode == 1
    assert [r.split(" | ")[0].split()[0] for r in ran] == [
        "rustic-c", "rustic-c", "lcsas"]
    assert "  documents: FAILED (exit code 4)" in result.stdout
    assert "  photos: backed up" in result.stdout


def test_the_scan_s_exit_code_is_the_script_s(root: Path) -> None:
    result, _ran = _run(root, scan=75)
    assert result.returncode == 75
    assert "lcsas scan: exit code 75" in result.stdout


def test_no_password_is_read_or_printed(root: Path) -> None:
    result, _ran = _run(root, warn="documents", fail="photos")
    everything = "".join(p.read_text() for p in root.parent.glob("ran.log*"))
    assert "the password itself" not in result.stdout + result.stderr + everything
    # The container that reads the config sees the config file only.
    [docker] = (root.parent / "ran.log.docker").read_text().splitlines()
    mounts = [w for before, w in zip(docker.split(), docker.split()[1:], strict=False)
              if before == "-v"]
    assert mounts == [f"{root}/lcsas.toml:{root}/lcsas.toml:ro"]


def test_help_prints_the_header(root: Path) -> None:
    result, ran = _run(root, "--help")
    assert result.returncode == 0 and ran == []
    assert result.stdout.startswith("lcsas-backup")
    assert "set -euo" not in result.stdout
    assert result.stdout.rstrip().endswith("run 'lcsas scan' again).")


def test_the_guides_install_and_use_it() -> None:
    install = (REPO / "docs" / "guides" / "docker-install.md").read_text()
    [line] = [ln for ln in install.splitlines()
              if ln.startswith("install -m 0755 ")]
    assert "./lcsas-backup" in line.split()
    routine = (REPO / "docs" / "guides" / "two-media-routine.md").read_text()
    step = routine.split("### 1. Back up", 1)[1].split("### 2.", 1)[0]
    assert "```bash\nlcsas-backup\n```" in step


# -- the mirrors lock ---------------------------------------------------------

_LOCKED = """#!/bin/sh
state=free
flock -n -s "$STUB_LOCK" true || state=held
echo "$(basename "$0") $1: $state" >> "$STUB_LOG"
"""


def test_the_lock_is_held_for_the_backups_and_not_for_the_scan(root: Path) -> None:
    """A scan inside the lock would wait for it for ever."""
    lock = root / "catalog.db.mirrors.lock"
    bin_dir, log = root.parent / "bin", root.parent / "ran.log"
    bin_dir.mkdir()
    for name, text in (("docker", _DOCKER), ("rustic-c", _LOCKED),
                       ("lcsas", _LOCKED)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "STUB_LOG": str(log), "STUB_LOCK": str(lock),
           "LCSAS_ROOT": str(root)}
    for name in ("LCSAS_CONFIG", "LCSAS_IMAGE", "LCSAS_LOCK_TIMEOUT"):
        env.pop(name, None)
    result = subprocess.run(["bash", str(SCRIPT)], env=env, timeout=60,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "rustic-c backup: held", "rustic-c backup: held", "lcsas scan: free"]


def test_it_waits_for_a_stage_and_gives_up_with_75(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lcsas.packs.mirrors_lock import reading_mirrors

    monkeypatch.setenv("LCSAS_LOCK_TIMEOUT", "0.2")
    with reading_mirrors(root / "catalog.db"):
        result, ran = _run(root)
    assert result.returncode == 75 and ran == []
    assert "waiting for the mirrors lock" in result.stderr
    assert "Nothing was backed up" in result.stderr
    result, ran = _run(root)
    assert result.returncode == 0 and ran[-1] == "lcsas scan"


def test_a_lock_file_of_another_user_is_enough_to_read(root: Path) -> None:
    lock = root / "catalog.db.mirrors.lock"
    lock.touch()
    lock.chmod(0o444)
    result, _ran = _run(root)
    assert result.returncode == 0
    assert "cannot open" not in result.stderr
