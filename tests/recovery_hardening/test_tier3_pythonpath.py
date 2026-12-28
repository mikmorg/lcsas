"""Hardening test: restore.sh leaves PYTHONPATH alone for tier 3.

META discs built before rc18 carried the building computer's Python
standard library and its ``zstandard`` package in tools/lib/python3.X/,
and restore.sh put that folder, later only the package, on PYTHONPATH
(#239, #1130).  The package loaded only on an x86_64 glibc computer whose
own python3 had the building computer's minor version, and a standard
library of another version stopped the reader at ``import re`` ("SRE
module mismatch").  #1224 took both off the disc: python_reader.py has
its own zstd decoder and uses an installed ``zstandard`` when there is
one.

What this test catches:
  - restore.sh putting any folder of the disc on the Python path again.
  - restore.sh dropping a PYTHONPATH the person set (to an unpacked
    ``zstandard``, say).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
HOST_TARGET = "x86_64-unknown-linux-musl"


@pytest.mark.parametrize("own", [None, "/opt/my-modules"])
def test_tier3_runs_with_the_persons_own_python_path(
    tmp_path: Path, own: str | None,
) -> None:
    """A real Python runs the reader on a META tree that still has an old
    tools/lib, whose ``re`` fails to load."""
    meta = tmp_path / "meta"
    recovery = meta / "recovery"
    # No tier-1 and no tier-2 program: tier 3 is the only one left.
    (recovery / "bin" / HOST_TARGET).mkdir(parents=True)
    (recovery / "scripts").mkdir()
    repo = recovery / "metadata" / "alpha"
    (repo / "keys").mkdir(parents=True)
    (repo / "index").mkdir()
    lib = meta / "tools" / "lib" / "python3.99"
    for package, text in (
        ("zstandard", "__version__ = '0.0.0'\n"),
        ("re", 'raise AssertionError("SRE module mismatch")\n'),
    ):
        (lib / package).mkdir(parents=True)
        (lib / package / "__init__.py").write_text(text)
    log = tmp_path / "reader.log"
    (meta / "python_reader.py").write_text(
        "import os, pathlib, re\n"
        f"pathlib.Path({str(log)!r}).write_text("
        "os.environ.get('PYTHONPATH', '<unset>'))\n"
    )
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    stub = stub_dir / "python3"
    stub.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    stub.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{stub_dir}:" + os.environ.get("PATH", ""),
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
        "PYTHONNOUSERSITE": "1",
        "HOME": str(tmp_path),
    }
    env.pop("PYTHONPATH", None)
    if own is not None:
        env["PYTHONPATH"] = own
    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(tmp_path / "restored"),
         str(recovery)],
        input="stub-password\n", capture_output=True, text=True,
        env=env, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert log.read_text() == (own or "<unset>"), res.stderr
    assert "zstandard" not in res.stderr, res.stderr
