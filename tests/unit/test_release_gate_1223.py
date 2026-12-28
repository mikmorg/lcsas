"""``scripts/release_gate.sh``: the release gates that no CI job runs (#1223).

The commands that proved a release lived only in private scripts, written
again for each one, while the committed targets ran 5 of the 11 blind
variants and no step for the kits or the image.  The script is run by hand,
with CDEmu, sudo and real spend, so what can be held here is held here:

* the sweep runs every variant that ``run_variant.sh`` knows and can run,
  split-key-docs twice;
* it starts nothing without LCSAS_BLIND_ACK_COST=1;
* every step works on a clean checkout of the commit it was given.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release_gate.sh"
RUN_VARIANT = (REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"
               / "run_variant.sh")
STEPS = ("sweep", "cdemu", "meta", "kit", "kitcheck", "image")


def _sweep_variants() -> list[str]:
    m = re.search(r'^SWEEP_VARIANTS="\n(.*?)^"', SCRIPT.read_text(encoding="utf-8"),
                  re.MULTILINE | re.DOTALL)
    assert m is not None
    return m.group(1).split()


def _known_variants() -> set[str]:
    """The names the first ``case`` of run_variant.sh accepts."""
    m = re.search(r'^case "\$VARIANT" in\n(.*?)^    \*\)',
                  RUN_VARIANT.read_text(encoding="utf-8"),
                  re.MULTILINE | re.DOTALL)
    assert m is not None
    names: set[str] = set()
    for arm in re.findall(r"^    ([a-z0-9|-]+)\)", m.group(1), re.MULTILINE):
        names |= set(arm.split("|"))
    assert len(names) >= 13, names
    return names


def test_sweep_runs_every_variant_and_split_key_docs_twice() -> None:
    sweep = _sweep_variants()
    # default is single-key by another name; windows was never built (#479).
    assert set(sweep) == _known_variants() - {"default", "windows"}
    assert {v for v in sweep if sweep.count(v) > 1} == {"split-key-docs"}
    assert sweep.count("split-key-docs") == 2


@pytest.fixture
def gate(tmp_path: Path):
    """A copy of the script in a small git repository, with stubs that
    write down each call.  Returns (repo, commit, calls file, run)."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / "release_gate.sh")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("LCSAS_", "GIT_"))}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             *args], cwd=repo, env=env, check=True, capture_output=True,
            text=True).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "one")
    commit = git("rev-parse", "HEAD")

    calls = tmp_path / "calls.txt"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("sudo", "docker", "python3"):
        stub = stubs / name
        stub.write_text(
            "#!/bin/sh\n"
            f'printf \'%s|%s|%s\\n\' "$PWD" {name} "$*" >> "{calls}"\n'
            'case "$*" in *"${FAIL_ON:-nothing-fails}"*) exit 7;; esac\n',
            encoding="utf-8")
        stub.chmod(0o755)
    env["PATH"] = f"{stubs}{os.pathsep}{env['PATH']}"

    def run(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(repo / "scripts" / "release_gate.sh"), *args],
            cwd=tmp_path, env={**env, **extra}, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=60)

    return repo, commit, calls, run


def _variant_runs(calls: Path) -> list[str]:
    return re.findall(r"run_variant\.sh (\S+)", calls.read_text(encoding="utf-8"))


def test_sweep_needs_the_cost_variable(gate, tmp_path: Path) -> None:
    _, commit, calls, run = gate
    for extra in ({}, {"LCSAS_BLIND_ACK_COST": "0"}):
        r = run("sweep", commit, str(tmp_path / "out"), **extra)
        assert r.returncode == 1
        assert "LCSAS_BLIND_ACK_COST=1" in r.stderr
    assert not calls.exists()
    assert not (tmp_path / "out").exists()


def test_sweep_runs_the_list_from_a_checkout_of_the_commit(gate, tmp_path) -> None:
    repo, commit, calls, run = gate
    (repo / "not-committed.txt").write_text("x", encoding="utf-8")
    out = tmp_path / "out"
    r = run("sweep", commit, str(out), LCSAS_BLIND_ACK_COST="1")
    assert r.returncode == 0, r.stderr
    assert _variant_runs(calls) == _sweep_variants()
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert {line.split("|")[0] for line in lines} == {str((out / "src").resolve())}
    # By name: sudo-rs drops the environment (#1055).
    first = next(line for line in lines if "run_variant.sh" in line)
    for name in ("PATH=", "LCSAS_RECOVERY_CACHE=", "LCSAS_BLIND_ACK_COST=1",
                 "LCSAS_BLIND_KEEP_RUN=1"):
        assert f" {name}" in first
    assert not (out / "src" / "not-committed.txt").exists()
    assert (out / "summary.txt").read_text(encoding="utf-8").count(": exit 0,") == 12


def test_sweep_stops_at_the_first_red_and_can_go_on(gate, tmp_path) -> None:
    _, commit, calls, run = gate
    args = ("sweep", commit, str(tmp_path / "out"))
    r = run(*args, LCSAS_BLIND_ACK_COST="1", FAIL_ON="run_variant.sh no-catalog")
    assert r.returncode == 1
    assert _variant_runs(calls)[-1] == "no-catalog"
    assert "passed" not in (tmp_path / "out" / "summary.txt").read_text()
    # The virtual drive is freed after a red too.
    assert "teardown.sh" in calls.read_text().splitlines()[-1]

    calls.unlink()
    r = run(*args, "no-catalog", "two-copies", LCSAS_BLIND_ACK_COST="1")
    assert r.returncode == 0, r.stderr
    assert _variant_runs(calls) == ["no-catalog", "two-copies"]

    calls.unlink()
    assert run(*args, "windows", LCSAS_BLIND_ACK_COST="1").returncode == 1
    assert not calls.exists()


def test_the_hooks(gate, tmp_path: Path) -> None:
    _, commit, calls, run = gate
    out = tmp_path / "out"
    r = run("image", commit, str(out), "lcsas:test", LCSAS_GATE_BEFORE="false")
    assert r.returncode == 1
    assert not calls.exists()
    r = run("image", commit, str(out), "lcsas:test", LCSAS_GATE_WRAP="env WRAPPED=1",
            FAIL_ON="docker/Dockerfile.host-a")
    assert r.returncode == 1
    assert "build --progress=plain -t lcsas:test" in calls.read_text()


def test_meta_needs_its_image(gate, tmp_path: Path) -> None:
    repo, _, calls, run = gate
    script = repo / "recovery" / "scripts" / "fetch_upstream.sh"
    script.parent.mkdir(parents=True)
    script.write_text("exit 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "-m", "two"], cwd=repo, check=True, capture_output=True)
    out = tmp_path / "out"
    r = run("meta", "HEAD", str(out))  # the stub python3 makes no image
    assert r.returncode == 1 and "no ISO image" in r.stderr
    assert f"--iso {out}/LCSAS_META.iso" in calls.read_text(encoding="utf-8")
    (out / "LCSAS_META.iso").write_bytes(b"x")
    r = run("meta", "HEAD", str(out))
    assert r.returncode == 0, r.stderr
    assert "  LCSAS_META.iso" in (out / "summary.txt").read_text(encoding="utf-8")


def test_an_output_folder_belongs_to_one_commit(gate, tmp_path: Path) -> None:
    repo, commit, calls, run = gate
    out = tmp_path / "out"
    args = ("kit", commit, str(out), "posix")
    assert run(*args).returncode == 0
    assert "--profile posix" in calls.read_text(encoding="utf-8")
    calls.unlink()
    (out / "src" / "stray.txt").write_text("x", encoding="utf-8")
    r = run("cdemu", commit, str(out))
    assert r.returncode == 1 and "has changes" in r.stderr
    (out / "src" / "stray.txt").unlink()
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "two"],
        cwd=repo, check=True, capture_output=True)
    r = run("cdemu", "HEAD", str(out))
    assert r.returncode == 1 and "another commit" in r.stderr
    assert not calls.exists()


@pytest.mark.parametrize("args", [(), ("sweep",), ("sweep", "HEAD"),
                                  ("no-such-step", "HEAD", "out")])
def test_bad_usage(gate, tmp_path: Path, args: tuple[str, ...]) -> None:
    *_, calls, run = gate
    r = run(*args)
    assert r.returncode == 2
    assert "release_gate.sh STEP COMMIT OUTPUT-FOLDER" in r.stderr
    assert not calls.exists() and not (tmp_path / "out").exists()


def test_the_paths_the_steps_name_exist() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("#"))
    paths = set(re.findall(
        r"\b(?:tests|scripts|docker|recovery)/[\w./-]+", code))
    assert len(paths) >= 9, paths
    for p in paths:
        assert (REPO_ROOT / p).exists(), p
    test_name = re.search(r"\.py::(\w+)", code)
    assert test_name is not None
    assert f"def {test_name.group(1)}(" in (
        REPO_ROOT / "tests/recovery_hardening/test_meta_bundling_completeness.py"
    ).read_text(encoding="utf-8")


def test_the_script_names_no_machine_and_no_release() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"/scratch|/home/|\brc\d+|sudo -E", text)
    assert os.access(SCRIPT, os.X_OK)


def test_the_release_steps_name_every_step() -> None:
    text = (REPO_ROOT / "docs/development/maintaining.md").read_text(encoding="utf-8")
    assert "scripts/release_gate.sh" in text
    for step in STEPS:
        assert f"`{step}`" in text, step
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    for gone in ("meta-gate", "blind-restore-variants", "blind-restore-x5"):
        assert gone not in makefile
