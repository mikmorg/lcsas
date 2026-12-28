#!/usr/bin/env python3
"""Build the Debian/Ubuntu packages lcsas-core, lcsas-burner and lcsas (#1333).

    python3 packaging/build_deb.py [--output FOLDER] [--arch amd64|arm64]
                                   [--rustic-archive FILE]

Run it from a git checkout, as an ordinary user.  It needs Python 3.11, git
and dpkg-deb, and it downloads rustic (about 20 MB) unless --rustic-archive
names the file.  The packages go to FOLDER (default: dist/deb), in place of
those of an earlier build: it holds one set, so that a "lcsas_*.deb" typed
there means one file.  Give each architecture its own FOLDER.

It only writes files here: it uploads and publishes nothing.  See
packaging/README.md for what is in each package and when they may be
attached to a release.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
UPSTREAM = ROOT / "recovery" / "UPSTREAM.sha256"

#: The rustic builds in recovery/UPSTREAM.sha256 that need no library of the
#: system, by Debian architecture.
RUSTIC_TARGETS = {
    "amd64": "x86_64-unknown-linux-musl",
    "arm64": "aarch64-unknown-linux-musl",
}
RUSTIC_URL = "https://github.com/rustic-rs/rustic/releases/download/v{version}/{name}"

PACKAGES = ("lcsas-core", "lcsas-burner", "lcsas")
BURNER_COMMANDS = ("lcsas-fetch", "lcsas-burn", "lcsas-send-receipts")


class BuildError(Exception):
    """The packages cannot be built; the message says why."""


@dataclass(frozen=True)
class RusticPin:
    """One rustic archive of recovery/UPSTREAM.sha256."""

    sha256: str
    name: str
    url: str


# --------------------------------------------------------------------- #
# Facts read from the source tree, so that no second copy can go stale
# --------------------------------------------------------------------- #


def _project() -> dict[str, str]:
    with open(ROOT / "pyproject.toml", "rb") as f:
        project: dict[str, str] = tomllib.load(f)["project"]
    return project


def debian_version(version: str) -> str:
    """The package version of a Python version: 1.0.0rc17 -> 1.0.0~rc17.

    dpkg sorts "~" before everything, so the release candidate is older
    than 1.0.0; without it dpkg would call 1.0.0 the older one.
    """
    m = re.fullmatch(r"(\d+(?:\.\d+)+)(?:(a|b|rc)(\d+))?", version)
    if m is None:
        raise BuildError(f"no package version is defined for '{version}'")
    release, kind, number = m.groups()
    return f"{release}~{kind}{number}" if kind else release


def _minimum(name: str) -> str:
    """A version constant of src/lcsas/burn/tool_versions.py, dotted."""
    source = ROOT / "src" / "lcsas" / "burn" / "tool_versions.py"
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if (isinstance(node, ast.AnnAssign) and node.value is not None
                and isinstance(node.target, ast.Name) and node.target.id == name):
            return ".".join(str(n) for n in ast.literal_eval(node.value))
    raise BuildError(f"{source} does not define {name}")


def control_values(arch: str) -> dict[str, str]:
    """What the @NAME@ marks of the control files stand for."""
    project = _project()
    python_min = re.fullmatch(r">=\s*(\d+\.\d+)", project["requires-python"])
    if python_min is None:
        raise BuildError(f"requires-python is '{project['requires-python']}', "
                         "which this script cannot turn into a dependency")
    return {
        "VERSION": debian_version(project["version"]),
        "ARCH": arch,
        "PYTHON_MIN": python_min.group(1),
        "XORRISO_MIN": _minimum("XORRISO_MIN_VERSION"),
        "DVDISASTER_MIN": _minimum("DVDISASTER_MIN_VERSION"),
    }


# --------------------------------------------------------------------- #
# rustic
# --------------------------------------------------------------------- #


def rustic_pin(arch: str, manifest: Path = UPSTREAM) -> RusticPin:
    """The pinned rustic archive for a Debian architecture."""
    target = RUSTIC_TARGETS.get(arch)
    if target is None:
        raise BuildError(f"no rustic is bundled for '{arch}' "
                         f"(only {', '.join(RUSTIC_TARGETS)})")
    for line in manifest.read_text(encoding="utf-8").splitlines():
        m = re.fullmatch(
            rf"([0-9a-f]{{64}})\s+rustic/{re.escape(target)}/"
            rf"(rustic-v([0-9.]+)-{re.escape(target)}\.tar\.gz)", line.strip())
        if m:
            sha256, name, version = m.groups()
            return RusticPin(sha256, name, RUSTIC_URL.format(version=version, name=name))
    raise BuildError(f"{manifest} pins no rustic for {target}")


def rustic_program(pin: RusticPin, archive: Path | None = None) -> bytes:
    """The rustic program from the pinned archive: *archive*, or a download.
    An archive with another SHA-256 is refused."""
    if archive is not None:
        data = archive.read_bytes()
    else:
        print(f"downloading {pin.url}", flush=True)
        with urllib.request.urlopen(pin.url, timeout=120) as reply:
            data = reply.read()
    got = hashlib.sha256(data).hexdigest()
    if got != pin.sha256:
        raise BuildError(f"{archive or pin.url} has the SHA-256 {got}, but "
                         f"recovery/UPSTREAM.sha256 pins {pin.sha256}")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar:
            if member.isfile() and member.name.removeprefix("./") == "rustic":
                program = tar.extractfile(member)
                assert program is not None  # isfile()
                return program.read()
    raise BuildError(f"{pin.name} holds no program named rustic")


# --------------------------------------------------------------------- #
# The package trees
# --------------------------------------------------------------------- #


def _source_files() -> list[str]:
    """The files of src/lcsas that git tracks, relative to src/."""
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--", "src/lcsas"],
        check=True, capture_output=True, text=True).stdout
    files = [name.removeprefix("src/") for name in listed.split("\0") if name]
    if not files:
        raise BuildError(f"git lists no file under {ROOT}/src/lcsas: "
                         "build from a git checkout")
    return files


def _write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def _copy(source: Path, target: Path, mode: int = 0o644) -> None:
    _write(target, source.read_bytes(), mode)


def _link(link: Path, target: str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)


def _core(tree: Path) -> None:
    for name in _source_files():
        _copy(ROOT / "src" / name, tree / "usr/share/lcsas/src" / name)
    _copy(PACKAGING / "lcsas-core" / "lcsas", tree / "usr/bin/lcsas", 0o755)
    for script in ("postinst", "prerm"):
        _copy(PACKAGING / "lcsas-core" / script, tree / "DEBIAN" / script, 0o755)


def _burner(tree: Path) -> None:
    source, folder = PACKAGING / "lcsas-burner", tree / "usr/share/lcsas/burner"
    _copy(source / "lcsas-burner-lib.sh", folder / "lcsas-burner-lib.sh")
    for name in BURNER_COMMANDS:
        # The commands look for the shared file beside the real script.
        _copy(source / name, folder / name, 0o755)
        _link(tree / "usr/bin" / name, f"../share/lcsas/burner/{name}")
    _copy(source / "lcsas-burner.conf",
          tree / "usr/share/lcsas/examples/lcsas-burner.conf")


def _complete(tree: Path, rustic: bytes) -> None:
    source = PACKAGING / "lcsas"
    _write(tree / "usr/lib/lcsas/bin/rustic", rustic, 0o755)
    _link(tree / "usr/bin/lcsas-rustic", "../lib/lcsas/bin/rustic")
    _copy(source / "lcsas-receipts", tree / "usr/bin/lcsas-receipts", 0o755)
    _copy(source / "lcsas.toml", tree / "usr/share/lcsas/examples/lcsas.toml")


def lay_out(package: str, tree: Path, values: dict[str, str],
            rustic: bytes = b"") -> None:
    """Write everything *package* installs, and its DEBIAN folder, to *tree*.

    Nothing an owner needs goes in /usr/share/doc: the Debian and Ubuntu
    container images drop that folder.
    """
    if package == "lcsas-core":
        _core(tree)
    elif package == "lcsas-burner":
        _burner(tree)
    elif package == "lcsas":
        _complete(tree, rustic)
    else:
        raise BuildError(f"no package '{package}'")
    terms = (PACKAGING / "copyright").read_bytes()
    if package == "lcsas":
        terms += (PACKAGING / "lcsas" / "copyright-rustic").read_bytes()
    _write(tree / "usr/share/doc" / package / "copyright", terms)

    files = sorted(p for p in (tree / "usr").rglob("*")
                   if p.is_file() and not p.is_symlink())
    sums = "".join(f"{hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest()}"
                   f"  {p.relative_to(tree)}\n" for p in files)
    _write(tree / "DEBIAN/md5sums", sums.encode())

    control = (PACKAGING / package / "control").read_text(encoding="utf-8")
    kib = sum(-(-p.stat().st_size // 1024) for p in files)
    for name, value in {**values, "INSTALLED_SIZE": str(kib)}.items():
        control = control.replace(f"@{name}@", value)
    left = re.search(r"@[A-Z_]+@", control)
    if left:
        raise BuildError(f"{package}/control: {left.group()} has no value")
    _write(tree / "DEBIAN/control", control.encode())
    # Whatever the umask: other users must be able to read the packages' files.
    for folder in (tree, *(p for p in tree.rglob("*") if p.is_dir() and not p.is_symlink())):
        folder.chmod(0o755)


def package_file(package: str, values: dict[str, str]) -> str:
    arch = values["ARCH"] if package == "lcsas" else "all"
    return f"{package}_{values['VERSION']}_{arch}.deb"


def _commit_time() -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), "log", "-1", "--format=%ct"],
        check=True, capture_output=True, text=True).stdout.strip()


def _remove_others(output: Path, built: list[Path]) -> None:
    """Delete the packages of earlier builds (another version or
    architecture) from *output*.  The guide installs with globs, and apt
    must not be given two versions of one package."""
    for package in PACKAGES:
        for path in sorted(output.glob(f"{package}_*.deb")):
            if path not in built:
                path.unlink()
                print(f"removed {path}, of an earlier build")


def build(output: Path, arch: str, rustic_archive: Path | None = None) -> list[Path]:
    """Build the three packages into *output*; returns their files."""
    if shutil.which("dpkg-deb") is None:
        raise BuildError("dpkg-deb is not installed: build on Debian or Ubuntu")
    values = control_values(arch)
    rustic = rustic_program(rustic_pin(arch), rustic_archive)
    output.mkdir(parents=True, exist_ok=True)
    env = {**os.environ}
    # The files' dates in the package: those of the commit.
    env.setdefault("SOURCE_DATE_EPOCH", _commit_time())
    built = []
    with tempfile.TemporaryDirectory(prefix="lcsas-deb-") as tmp:
        for package in PACKAGES:
            tree = Path(tmp) / package
            lay_out(package, tree, values, rustic)
            target = output / package_file(package, values)
            # xz: every dpkg reads it.  Ubuntu's default, zstd, is newer.
            subprocess.run(
                ["dpkg-deb", "--build", "--root-owner-group", "-Zxz",
                 str(tree), str(target)], check=True, env=env)
            built.append(target)
    _remove_others(output, built)
    return built


def _host_arch() -> str:
    if shutil.which("dpkg") is None:
        raise BuildError("dpkg is not installed: build on Debian or Ubuntu")
    return subprocess.run(["dpkg", "--print-architecture"], check=True,
                          capture_output=True, text=True).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the packages lcsas-core, lcsas-burner and lcsas.")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "deb",
                        help="the folder for the packages (default: dist/deb)")
    parser.add_argument("--arch", choices=sorted(RUSTIC_TARGETS), default=None,
                        help="the architecture of the package lcsas, which "
                             "holds rustic (default: this computer's)")
    parser.add_argument("--rustic-archive", type=Path, default=None,
                        help="the pinned rustic archive, instead of a download")
    args = parser.parse_args(argv)
    try:
        built = build(args.output, args.arch or _host_arch(), args.rustic_archive)
    except (BuildError, OSError, subprocess.CalledProcessError) as exc:
        print(f"build_deb.py: {exc}", file=sys.stderr)
        return 1
    print("built:")
    for path in built:
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
