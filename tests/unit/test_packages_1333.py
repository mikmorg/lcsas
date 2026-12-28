"""#1333: what ``packaging/build_deb.py`` puts in the Debian packages.

The tests lay the package trees out in a temporary folder; they build no
package, download nothing and need no Debian tool.
``.github/workflows/packages.yml`` builds the real ones and installs them
in clean Debian 12 and Ubuntu 24.04 containers.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest

from lcsas import __version__
from lcsas.burn.tool_versions import DVDISASTER_MIN_VERSION, XORRISO_MIN_VERSION
from lcsas.config.settings import load_config

REPO = Path(__file__).resolve().parents[2]
PACKAGING = REPO / "packaging"
WORKFLOW = REPO / ".github" / "workflows" / "packages.yml"

_spec = importlib.util.spec_from_file_location("build_deb", PACKAGING / "build_deb.py")
assert _spec is not None and _spec.loader is not None
deb = importlib.util.module_from_spec(_spec)
sys.modules["build_deb"] = deb
_spec.loader.exec_module(deb)


@pytest.fixture(scope="module")
def trees(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """{package: its tree}, with a stand-in for rustic."""
    base = tmp_path_factory.mktemp("trees")
    values = deb.control_values("amd64")
    for package in deb.PACKAGES:
        deb.lay_out(package, base / package, values, b"#!/bin/sh\n")
    return {package: base / package for package in deb.PACKAGES}


def _files(tree: Path) -> set[str]:
    """What the package installs, relative to /."""
    return {str(p.relative_to(tree)) for p in tree.rglob("*")
            if not p.is_dir() and "DEBIAN" not in p.relative_to(tree).parts}


def _control(tree: Path) -> dict[str, str]:
    text = (tree / "DEBIAN" / "control").read_text(encoding="utf-8")
    return dict(re.findall(r"^([A-Z][A-Za-z-]+): (.*)$", text, re.M))


# --------------------------------------------------------------------- #
# Version and dependencies
# --------------------------------------------------------------------- #


@pytest.mark.parametrize(("python", "debian"), [
    ("1.0.0", "1.0.0"), ("1.0.1", "1.0.1"),
    ("1.0.0rc17", "1.0.0~rc17"), ("1.1.0b2", "1.1.0~b2"),
])
def test_a_prerelease_sorts_before_its_release(python: str, debian: str) -> None:
    """dpkg sorts "~" before the end of the version, and "rc" after it."""
    assert deb.debian_version(python) == debian


@pytest.mark.parametrize("version", ["1.0.0.dev3", "1.0.0+local", "1.0.0-1", "v1.0.0"])
def test_a_version_with_no_rule_is_refused(version: str) -> None:
    with pytest.raises(deb.BuildError, match="no package version"):
        deb.debian_version(version)


def test_the_packages_carry_this_version_and_the_codes_own_minimums(
    trees: dict[str, Path],
) -> None:
    control = {name: _control(tree) for name, tree in trees.items()}
    version = deb.debian_version(__version__)
    assert {c["Version"] for c in control.values()} == {version}
    assert {n: c["Architecture"] for n, c in control.items()} == {
        "lcsas-core": "all", "lcsas-burner": "all", "lcsas": "amd64"}

    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    python = pyproject["project"]["requires-python"].removeprefix(">=")
    xorriso = ".".join(map(str, XORRISO_MIN_VERSION))
    dvdisaster = ".".join(map(str, DVDISASTER_MIN_VERSION))
    assert control["lcsas-core"]["Depends"] == (
        f"python3 (>= {python}), xorriso (>= {xorriso})")
    assert control["lcsas-burner"]["Depends"] == (
        f"lcsas-core (= {version}), rsync, openssh-client")
    # Debian 12 has dvdisaster 0.79.5: this is what makes apt refuse there.
    assert control["lcsas"]["Depends"] == (
        f"lcsas-core (= {version}), dvdisaster (>= {dvdisaster})")


# --------------------------------------------------------------------- #
# rustic
# --------------------------------------------------------------------- #


def _archive(path: Path, name: str = "rustic") -> bytes:
    program = b"the program"
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(program)
        tar.addfile(info, io.BytesIO(program))
    return program


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_rustic_is_the_one_upstream_sha256_pins(arch: str) -> None:
    pin = deb.rustic_pin(arch)
    target = deb.RUSTIC_TARGETS[arch]
    rows = (REPO / "recovery" / "UPSTREAM.sha256").read_text(encoding="utf-8").splitlines()
    assert f"{pin.sha256}  rustic/{target}/{pin.name}" in rows
    assert pin.url.startswith("https://github.com/rustic-rs/rustic/releases/download/v")
    assert pin.url.endswith(f"/{pin.name}")


def test_an_architecture_without_a_bundled_rustic_is_refused() -> None:
    with pytest.raises(deb.BuildError, match="riscv64"):
        deb.rustic_pin("riscv64")


def test_another_rustic_archive_is_refused(tmp_path: Path) -> None:
    archive = tmp_path / "rustic.tar.gz"
    program = _archive(archive)
    with pytest.raises(deb.BuildError, match="UPSTREAM.sha256"):
        deb.rustic_program(deb.rustic_pin("amd64"), archive)
    pin = deb.RusticPin(hashlib.sha256(archive.read_bytes()).hexdigest(), "r.tar.gz", "")
    assert deb.rustic_program(pin, archive) == program


def test_the_build_copies_no_pin() -> None:
    """The hash has one home, recovery/UPSTREAM.sha256."""
    for path in [WORKFLOW, *(p for p in PACKAGING.rglob("*") if p.suffix != ".pyc")]:
        if path.is_file():
            assert not re.search(r"\b[0-9a-f]{64}\b", path.read_text(encoding="utf-8")), path


# --------------------------------------------------------------------- #
# The trees
# --------------------------------------------------------------------- #


def test_core_holds_all_of_the_code(trees: dict[str, Path]) -> None:
    files = _files(trees["lcsas-core"])
    for name in ("cli/main.py", "keyshare/wordlist.txt", "staging/assets/SHARE_FORMAT.md",
                 "meta/combine_shares.py"):
        assert f"usr/share/lcsas/src/lcsas/{name}" in files
    assert not [f for f in files if "__pycache__" in f or f.endswith(".pyc")]


def test_each_file_and_its_mode(trees: dict[str, Path]) -> None:
    commands = {f for tree in trees.values() for f in _files(tree) if f.startswith("usr/bin/")}
    assert commands == {f"usr/bin/{name}" for name in (
        "lcsas", "lcsas-burn", "lcsas-fetch", "lcsas-send-receipts",
        "lcsas-receipts", "lcsas-rustic")}
    for tree in trees.values():
        for path in tree.rglob("*"):
            mode = path.stat().st_mode & 0o777  # through a link: it must resolve
            runs = path.is_dir() or path.read_bytes()[:2] == b"#!" and (
                path.suffix not in (".py", ".sh"))
            assert mode == (0o755 if runs else 0o644), path


def test_no_two_packages_install_one_file(trees: dict[str, Path]) -> None:
    """dpkg refuses the second package; and none may own a file named
    ``rustic`` on PATH, which another package or the owner may have."""
    seen: dict[str, str] = {}
    for package, tree in trees.items():
        for name in _files(tree):
            assert name not in seen, f"{name}: {package} and {seen[name]}"
            seen[name] = package
    assert "usr/bin/rustic" not in seen
    assert seen["usr/lib/lcsas/bin/rustic"] == "lcsas"


def test_the_sums_match_the_files(trees: dict[str, Path]) -> None:
    for tree in trees.values():
        rows = (tree / "DEBIAN" / "md5sums").read_text().splitlines()
        assert rows
        for row in rows:
            digest, name = row.split("  ", 1)
            assert hashlib.md5((tree / name).read_bytes()).hexdigest() == digest


def test_the_installed_command_runs_from_its_own_folder(trees: dict[str, Path]) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-B", str(trees["lcsas-core"] / "usr/bin/lcsas"), "--version"],
        env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["lcsas", __version__]


@pytest.mark.parametrize("complete", [True, False])
def test_lcsas_runs_the_rustic_it_brings(tmp_path: Path, complete: bool) -> None:
    """The bundled one first, and the owner's where none is bundled."""
    tree, own = tmp_path / "tree", tmp_path / "own"
    values = deb.control_values("amd64")
    deb.lay_out("lcsas-core", tree, values)
    if complete:
        deb.lay_out("lcsas", tree, values, b"#!/bin/sh\n")
    own.mkdir()
    (own / "rustic").write_text("#!/bin/sh\n")
    (own / "rustic").chmod(0o755)
    (tree / "usr/share/lcsas/src/lcsas/cli/main.py").write_text(
        "import shutil\ndef main():\n    print(shutil.which('rustic'))\n")
    result = subprocess.run(
        [sys.executable, "-B", str(tree / "usr/bin/lcsas")],
        env={**os.environ, "PATH": f"{own}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    used = tree / "usr/lib/lcsas/bin/rustic" if complete else own / "rustic"
    assert result.stdout.strip() == str(used)


def test_the_example_config_is_the_guides(trees: dict[str, Path]) -> None:
    """One config to keep right: the package's example says what
    getting-started.md, step 5, has the owner write."""
    example = trees["lcsas"] / "usr/share/lcsas/examples/lcsas.toml"
    guide = (REPO / "docs/guides/getting-started.md").read_text(encoding="utf-8")
    block = guide.split("lcsas.toml <<EOF\n", 1)[1].split("\nEOF\n", 1)[0]
    assert tomllib.loads(example.read_text(encoding="utf-8")) == tomllib.loads(
        block.replace("$HOME", "/home/YOU"))
    load_config(example)


def test_a_build_replaces_the_packages_of_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guide installs with ``lcsas-core_*.deb lcsas_*.deb``: each must
    match one file, also after a second build."""
    def dpkg_deb(command: list[str], **_: object) -> None:
        Path(command[-1]).write_text("a package")

    monkeypatch.setattr(deb.shutil, "which", lambda name: name)
    monkeypatch.setattr(deb, "rustic_program", lambda pin, archive: b"")
    monkeypatch.setattr(deb, "_commit_time", lambda: "0")
    monkeypatch.setattr(deb, "lay_out", lambda *args: None)
    monkeypatch.setattr(deb.subprocess, "run", dpkg_deb)
    for name in ("lcsas-core_0.9_all.deb", "lcsas-burner_0.9_all.deb",
                 "lcsas_0.9_amd64.deb", "lcsas_0.9_arm64.deb"):
        (tmp_path / name).touch()
    others = {tmp_path / "lcsas-other_1_all.deb", tmp_path / "notes.txt"}
    for path in others:
        path.touch()
    built = deb.build(tmp_path, "amd64")
    assert len(built) == 3
    assert set(tmp_path.iterdir()) == others | set(built)


# --------------------------------------------------------------------- #
# The folder and the workflow
# --------------------------------------------------------------------- #


def test_the_folder_does_not_hide_the_packaging_module() -> None:
    """pytest puts the repository on sys.path, and ``packaging`` is also a
    module pytest and pip use.  A folder with no __init__.py gives way."""
    assert not (PACKAGING / "__init__.py").exists()


def test_the_workflow_publishes_nothing() -> None:
    """#1333, the owner's rule: packages are attached to a release by hand,
    from v1.0.0 on, with their word each time."""
    code = "\n".join(ln for ln in WORKFLOW.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("#"))
    assert re.search(r"^permissions:\n  contents: read$", code, re.M)
    assert code.count("permissions:") == 1
    for word in ("upload-artifact", "gh release", "action-gh-release", "secrets.",
                 "docker push", "GH_TOKEN", "github.token"):
        assert word not in code, word
    assert set(re.findall(r"uses: (\S+)", code)) == {"actions/checkout@v4"}
    assert "refused" in code and "complete" in code
