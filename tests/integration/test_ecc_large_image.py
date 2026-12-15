"""lcsas-ecc on an image past 4 GiB, on the 32-bit builds too (#1067).

Every production medium (BD25/50/100, M-Disc) gives an augmented image
far over 2 GiB.  lcsas-ecc used to size the image with a `long` ftell
and read all of it into memory: on Windows and armv7 (`long` is 32 bits)
an image of 2 GiB or more stopped with "cannot size", so
``--check-disc`` could not work there at all.  It now streams the image
with 64-bit offsets.

The image is the fixture generator's ``--big`` one: 4.7 GB, sparse
(~170 MB written), with the ECC header, the CRC layer and the damaged
data sector all past 4 GiB.  Each binary below must read its geometry,
find one damaged sector after sector 2,200,000 is zeroed, and repair
it byte-identically:

  * a native build of this checkout's source;
  * the committed armv7 binary, under qemu-arm-static;
  * the committed Windows binary, under wine.

A binary or its runner that is missing skips its case.  Opt-in with the
other slow ECC proofs (LCSAS_ECC_REPAIR=1, ecc-repair.yml): each fix
writes a full 4.7 GB repaired copy, and qemu takes minutes per pass.
``LCSAS_ECC_BIN_ARMV7`` / ``LCSAS_ECC_BIN_WINDOWS`` point a case at
another binary (a dev build).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY = REPO_ROOT / "recovery"
ECC_DIR = RECOVERY / "src" / "lcsas-ecc"
FIXTURE_SRC = RECOVERY / "tests" / "ecc_make_fixture.c"

SECTOR = 2048
TOTAL_SECTORS = 255 * 9000          # ecc_make_fixture --big
VICTIM = 2_200_000                  # a data sector at byte 4.5e9

_CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("LCSAS_ECC_REPAIR"),
        reason="set LCSAS_ECC_REPAIR=1 to run the slow RS03 ECC proofs "
        "(this one writes 4.7 GB per case)",
    ),
    pytest.mark.skipif(_CC is None, reason="needs a C compiler"),
]


def _compile(out: Path, *sources: Path) -> None:
    cmd = [
        str(_CC), "-std=c89", "-O2", "-D_POSIX_C_SOURCE=200809L",
        "-D_FILE_OFFSET_BITS=64", "-Wno-long-long", "-I", str(ECC_DIR),
        *[str(s) for s in sources], "-o", str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"compile failed:\n{res.stderr}"


@pytest.fixture(scope="module")
def tools(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("ecc_big_tools")
    gf, rs = ECC_DIR / "gf256.c", ECC_DIR / "rs03.c"
    fixture = d / "ecc_make_fixture"
    _compile(fixture, FIXTURE_SRC, gf, rs)
    native = d / "lcsas-ecc"
    _compile(native, ECC_DIR / "main.c", gf, rs)
    return {"fixture": fixture, "native": native}


@pytest.fixture(scope="module")
def pristine(tools: dict[str, Path],
             tmp_path_factory: pytest.TempPathFactory) -> Path:
    img = tmp_path_factory.mktemp("ecc_big") / "pristine.img"
    res = subprocess.run([str(tools["fixture"]), str(img), "--big"],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert img.stat().st_size == TOTAL_SECTORS * SECTOR
    return img


def _wine_path(p: Path) -> str:
    return "Z:" + str(p).replace("/", "\\")


def _runner(
    case: str, tools: dict[str, Path],
) -> tuple[list[str], Callable[[Path], str]]:
    """(command prefix, path mapper) for a case, or skip."""
    if case == "native":
        return [str(tools["native"])], str
    if case == "armv7":
        qemu = shutil.which("qemu-arm-static")
        exe = Path(os.environ.get("LCSAS_ECC_BIN_ARMV7")
                   or RECOVERY / "bin" / "armv7" / "lcsas-ecc")
        if not qemu or not exe.is_file():
            pytest.skip(f"needs qemu-arm-static and {exe}")
        return [qemu, str(exe)], str
    wine = shutil.which("wine")
    exe = Path(os.environ.get("LCSAS_ECC_BIN_WINDOWS")
               or RECOVERY / "bin" / "x86_64-windows" / "lcsas-ecc.exe")
    if not wine or not exe.is_file():
        pytest.skip(f"needs wine and {exe}")
    return [wine, str(exe)], _wine_path


def _read_sector(img: Path, n: int) -> bytes:
    with open(img, "rb") as f:
        f.seek(n * SECTOR)
        return f.read(SECTOR)


@pytest.mark.parametrize("case", ["native", "armv7", "windows"])
def test_image_past_4gib(case: str, tools: dict[str, Path],
                         pristine: Path, tmp_path: Path) -> None:
    prefix, mapped = _runner(case, tools)
    env = dict(os.environ, WINEDEBUG="-all")

    def run(*args: str | Path) -> subprocess.CompletedProcess[str]:
        argv = [a if isinstance(a, str) else mapped(a) for a in args]
        return subprocess.run([*prefix, *argv], capture_output=True,
                              text=True, env=env, timeout=1800)

    img = tmp_path / "disc.img"
    subprocess.run(["cp", "--sparse=always", str(pristine), str(img)],
                   check=True)
    try:
        r = run("info", img)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"total sectors     : {TOTAL_SECTORS}" in r.stdout, r.stdout

        good = _read_sector(img, VICTIM)
        with open(img, "r+b") as f:
            f.seek(VICTIM * SECTOR)
            f.write(bytes(SECTOR))

        r = run("verify", img)
        assert r.returncode == 1, r.stdout + r.stderr
        # "-- 1 damaged sector(s): 1 data, ..." since #1189; the
        # committed armv7 and Windows bins say "1 damaged data sector(s)"
        # until they are rebuilt from this source.
        assert "-- 1 damaged " in r.stdout, r.stdout

        # fix verifies the repaired copy itself before it replaces the
        # image (a pass less under qemu than a verify of our own).
        r = run("fix", img)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "-- 1 sector(s) reconstructed" in r.stdout, r.stdout
        assert img.stat().st_size == TOTAL_SECTORS * SECTOR
        assert _read_sector(img, VICTIM) == good
    finally:
        img.unlink(missing_ok=True)
        Path(str(img) + ".part").unlink(missing_ok=True)
