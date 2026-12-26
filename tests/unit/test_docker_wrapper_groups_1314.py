"""#1314: the Docker wrappers keep the user's groups, and ``rustic-c``
runs rustic without a cache it has nowhere to keep.

``docker run -u uid:gid`` drops every other group of the user.  A file
readable only through a group was then skipped by the backup in the
container: rustic printed ``[WARN] ignoring error ... Permission
denied``, saved the snapshot without the file and exited 0.

``docker`` and ``id`` are stubs: no container runs, and the groups are
the same on every computer.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

DOCKER = Path(__file__).resolve().parents[2] / "docker"


def _run(tmp_path: Path, wrapper: str, *args: str,
         groups: str = "1000 27 998") -> list[str]:
    """The words *wrapper* passed to ``docker run``."""
    root, src = tmp_path / "root", tmp_path / "src"
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    for folder in (root, src, bin_dir):
        folder.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(
        '#!/bin/sh\n[ "$1" = run ] && printf "%s\\n" "$@" > "'
        + str(log) + '"\nexit 0\n')
    (bin_dir / "id").write_text(
        "#!/bin/sh\ncase \"$1\" in\n  -u) echo 1000 ;;\n  -g) echo 1000 ;;\n"
        f"  -G) echo {groups} ;;\n  *) echo unexpected >&2; exit 1 ;;\nesac\n")
    for stub in ("docker", "id"):
        (bin_dir / stub).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "LCSAS_ROOT": str(root), "LCSAS_SRC": str(src),
           "LCSAS_CONFIG": str(root / "lcsas.toml")}
    env.pop("LCSAS_EXTRA", None)
    result = subprocess.run(
        ["bash", str(DOCKER / wrapper), *args],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return log.read_text().splitlines()


def _values(words: list[str], option: str) -> list[str]:
    return [words[i + 1] for i, w in enumerate(words) if w == option]


@pytest.mark.parametrize(("wrapper", "args"), [
    ("rustic-c", ("backup", "--repo", "mirror/documents", "src")),
    ("lcsas", ("scan",)),
])
def test_the_container_gets_the_user_s_other_groups(
    tmp_path: Path, wrapper: str, args: tuple[str, ...],
) -> None:
    words = _run(tmp_path, wrapper, *args)
    assert _values(words, "-u") == ["1000:1000"]
    # Every group but the primary one, which -u names already.
    assert _values(words, "--group-add") == ["27", "998"]
    # Before the image: an option of 'docker run', not of the program.
    image = words.index("lcsas:host-a")
    assert max(i for i, w in enumerate(words) if w == "--group-add") < image


@pytest.mark.parametrize("wrapper", ["rustic-c", "lcsas"])
def test_a_user_in_one_group_adds_none(tmp_path: Path, wrapper: str) -> None:
    words = _run(tmp_path, wrapper, "snapshots", groups="1000")
    assert "--group-add" not in words


def test_rustic_runs_without_a_cache(tmp_path: Path) -> None:
    """The container has no home folder for the user, so rustic had no
    place for its cache and warned on every run: a [WARN] line an owner
    learns to skip, beside the one that says a file was left out."""
    words = _run(tmp_path, "rustic-c", "backup", "--repo", "mirror/x", "src")
    assert _values(words, "-e") == ["RUSTIC_NO_CACHE=true"]
    assert words.index("-e") < words.index("lcsas:host-a")
    # The words typed reach rustic as they are.
    assert words[-4:] == ["backup", "--repo", "mirror/x", "src"]


@pytest.mark.parametrize("own", [
    ("--cache-dir", "cache"), ("--cache-dir=cache",), ("--no-cache",),
])
def test_a_cache_the_owner_names_is_left_alone(
    tmp_path: Path, own: tuple[str, ...],
) -> None:
    words = _run(tmp_path, "rustic-c", *own, "snapshots")
    assert "-e" not in words
    assert words[-len(own) - 1:] == [*own, "snapshots"]


def test_the_header_says_what_a_warn_line_means(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", str(DOCKER / "rustic-c")],
        capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 2
    assert "[WARN] ignoring error" in result.stdout
    assert "LCSAS_ROOT is a single mount on purpose." in result.stdout
    assert "set -euo pipefail" not in result.stdout


def _refusal(tmp_path: Path, wrapper: str, *args: str,
             **env: str) -> subprocess.CompletedProcess[str]:
    """Run *wrapper* again with *env* changed (after :func:`_run`)."""
    base = {**os.environ,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "LCSAS_ROOT": str(tmp_path / "root")}
    base.pop("LCSAS_EXTRA", None)
    return subprocess.run(
        ["bash", str(DOCKER / wrapper), *args], env={**base, **env},
        capture_output=True, text=True, timeout=60, check=False)


def test_a_config_outside_the_mounts_is_refused(tmp_path: Path) -> None:
    """#1226: it was named to a container that could not see it.  A
    relative LCSAS_CONFIG is taken from LCSAS_ROOT."""
    _run(tmp_path, "lcsas", "status")
    (tmp_path / "root" / "lcsas.toml").write_text("")
    (tmp_path / "away.toml").write_text("")
    ok = _refusal(tmp_path, "lcsas", "status", LCSAS_CONFIG="lcsas.toml")
    assert ok.returncode == 0, ok.stderr
    words = (tmp_path / "docker.log").read_text().splitlines()
    assert _values(words, "--config") == [
        str(tmp_path / "root" / "lcsas.toml")]
    bad = _refusal(tmp_path, "lcsas", "status",
                   LCSAS_CONFIG=str(tmp_path / "away.toml"))
    assert bad.returncode == 2
    assert "is outside the folders" in bad.stderr


def test_only_a_backup_needs_every_source(tmp_path: Path) -> None:
    _run(tmp_path, "rustic-c", "snapshots")
    gone = str(tmp_path / "gone")
    assert _refusal(tmp_path, "rustic-c", "snapshots",
                    LCSAS_SRC=gone).returncode == 0
    assert _refusal(tmp_path, "rustic-c", "backup", "x",
                    LCSAS_SRC=gone).returncode == 1


@pytest.mark.skipif(not Path("/etc/localtime").exists(),
                    reason="this computer has no /etc/localtime")
@pytest.mark.parametrize("wrapper", ["rustic-c", "lcsas"])
def test_the_container_runs_in_the_hosts_time_zone(
    tmp_path: Path, wrapper: str,
) -> None:
    """#1302: it ran in UTC, so a card printed late could be dated the
    next day."""
    words = _run(tmp_path, wrapper, "snapshots")
    zone = "/etc/localtime:/etc/localtime:ro"
    assert zone in _values(words, "-v")
    assert words.index(zone) < words.index("lcsas:host-a")
