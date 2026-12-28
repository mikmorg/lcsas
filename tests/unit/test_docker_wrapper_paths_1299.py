"""#1299: ``docker/lcsas`` refuses a path the container has no mount for.

``lcsas estate card --output /tmp/card.txt`` through the wrapper wrote the
card inside the throwaway container and said it was written.  ``docker`` is
a stub that records its arguments; no container runs.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

WRAPPER = Path(__file__).resolve().parents[2] / "docker" / "lcsas"


def _run(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """The wrapper's result, and what it passed to ``docker run`` ("" when
    it started none)."""
    root, extra = tmp_path / "root", tmp_path / "extra"
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    for folder in (root, extra, bin_dir):
        folder.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\n[ "$1" = run ] && echo "$@" >> "' + str(log) + '"\nexit 0\n')
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "LCSAS_ROOT": str(root), "LCSAS_EXTRA": str(extra),
           "LCSAS_CONFIG": str(root / "lcsas.toml")}
    result = subprocess.run(
        ["bash", str(WRAPPER), *[a.replace("@", str(tmp_path)) for a in args]],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    return result, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("path", [
    "@/elsewhere/card.txt",
    "@/root/../elsewhere/card.txt",
    "@/rootless/card.txt",       # a name that only starts like the mount
    "/etc/lcsas.toml",
    "../elsewhere/card.txt",     # the container starts in LCSAS_ROOT
])
@pytest.mark.parametrize("form", ["--output {}", "--output={}"])
def test_a_path_outside_the_mounts_is_refused(
    tmp_path: Path, path: str, form: str,
) -> None:
    result, ran = _run(tmp_path, "estate", "card",
                       *form.format(path).split(" "))
    assert result.returncode == 2
    assert ran == "", "the container was started"
    assert "LCSAS_EXTRA" in result.stderr
    assert path.replace("@", str(tmp_path)) in result.stderr


@pytest.mark.parametrize("path", [
    "@/root/cards/card.txt",
    "@/root",
    "@/root//cards/./card.txt",
    "@/extra/card.txt",
    "@/elsewhere/../root/card.txt",
    "/dev/sr0",
    "cards/card.txt",
])
@pytest.mark.parametrize("form", ["--output {}", "--output={}"])
def test_a_path_in_a_mount_reaches_the_container(
    tmp_path: Path, path: str, form: str,
) -> None:
    words = form.format(path).split(" ")
    result, ran = _run(tmp_path, "estate", "card", *words)
    assert result.returncode == 0, result.stderr
    assert " ".join(words).replace("@", str(tmp_path)) in ran


@pytest.mark.parametrize("words,named", [
    (["-o/tmp/x"], "/tmp/x"),                    # a short option, no space
    (["-o@/elsewhere/x"], "@/elsewhere/x"),
    (["-o../x"], "../x"),
    (["-osub/../../../tmp/x"], "sub/../../../tmp/x"),
    (["-o", "sub/../../../tmp/x"], "sub/../../../tmp/x"),
    (["--output=sub/../../../tmp/x"], "sub/../../../tmp/x"),
    (["--output", "sub/../.."], "sub/../.."),
    (["--output", ".."], ".."),
    (["--output=.."], ".."),
])
def test_every_spelling_of_a_path_outside_is_refused(
    tmp_path: Path, words: list[str], named: str,
) -> None:
    """#1302: the check knew only a path that starts the argument, or
    follows --option=, with "/" or "../"."""
    result, ran = _run(tmp_path, "estate", "card", *words)
    assert result.returncode == 2, words
    assert ran == "", "the container was started"
    assert named.replace("@", str(tmp_path)) in result.stderr


@pytest.mark.parametrize("words", [
    ["-o@/root/x"],
    ["-o@/extra/x"],
    ["-ocards/x"],
    ["--output", "a/../b"],
    ["--output=a/../b"],
    ["-oa/../b"],
    ["--output", "a/b/.."],
    ["--detail", "a scratch... see note"],
    ["-n"],
])
def test_other_spellings_in_a_mount_reach_the_container(
    tmp_path: Path, words: list[str],
) -> None:
    result, ran = _run(tmp_path, "estate", "card", *words)
    assert result.returncode == 0, result.stderr
    assert " ".join(words).replace("@", str(tmp_path)) in ran


def test_no_arguments_prints_the_header_comment(tmp_path: Path) -> None:
    result, ran = _run(tmp_path)
    assert result.returncode == 2 and ran == ""
    assert "LCSAS_EXTRA" in result.stdout
    assert "Keep both under one root." in result.stdout
    assert "set -euo" not in result.stdout
