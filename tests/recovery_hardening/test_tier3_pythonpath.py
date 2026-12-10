"""Hardening test: restore.sh tier-3 PYTHONPATH wiring for bundled zstandard.

Issue #239 — the bundled CPython at $RECOVERY/bin/$TARGET/python/ does
NOT carry the `zstandard` Python package; that package is bundled
separately at <META>/tools/lib/python3.X/zstandard/ by
`MetaVolumeBuilder._bundle_tools`.  `restore.sh`'s tier-3 exec must
export PYTHONPATH so the bundled CPython can `import zstandard`.

Without this wiring, tier-3 starts (the `import zstandard` guard in
restic_fallback.py degrades to _HAS_ZSTD=False) but immediately fails
on the first zstd-compressed pack — which is every pack in a real
rustic v2 repository.  The blind-restore `tier1-tier2-missing` variant
(issue #236) was a 11/15-14/15 flake because of this.

What this test catches:
  - PYTHONPATH not being exported by restore.sh before tier-3 exec.
  - PYTHONPATH being exported but missing the bundled zstandard dir.
  - The bundled zstandard sibling tree at $META/tools/lib/python3.X/
    being relocated / renamed without the lookup being updated.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
HOST_TARGET = "x86_64-unknown-linux-musl"
PY_MINOR = f"python{sys.version_info.major}.{sys.version_info.minor}"


def _install_python_stub(bin_dir: Path) -> tuple[Path, Path]:
    """A `python3` shim that captures argv + env to files and exits 0.

    Returns (argv_log, env_log).
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    argv_log = bin_dir / "argv.log"
    env_log = bin_dir / "env.log"
    stub = bin_dir / "python3"
    # #1130: also where the first PYTHONPATH folder's zstandard really
    # is, and what that folder holds (it is gone once restore.sh ends).
    stub.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        : > {argv_log}
        for a in "$@"; do
            printf '%s\\n' "$a" >> {argv_log}
        done
        env > {env_log}
        _pp="${{PYTHONPATH%%:*}}"
        if [ -n "$_pp" ] && [ -d "$_pp/zstandard" ]; then
            (cd "$_pp/zstandard" && pwd -P) > {bin_dir}/zstd_dir.log
            rm -rf {bin_dir}/pp_listing
            mkdir {bin_dir}/pp_listing
            for _e in "$_pp"/*; do : > "{bin_dir}/pp_listing/${{_e##*/}}"; done
        fi
        exit 0
    """))
    stub.chmod(0o755)
    return argv_log, env_log


def _stage_meta_layout(root: Path) -> Path:
    """Synthesise a fake meta-disc layout, returning the `recovery/` dir.

    Mimics the structure produced by `MetaVolumeBuilder`:

        <root>/
        ├── recovery/
        │   ├── bin/<TARGET>/                  (no tier-1, no tier-2; force tier-3)
        │   └── scripts/
        ├── python_reader.py             (sibling of recovery/)
        └── tools/lib/<py3.X>/zstandard/__init__.py   (the bundle under test)
    """
    recovery = root / "recovery"
    (recovery / "bin" / HOST_TARGET).mkdir(parents=True)
    (recovery / "scripts").mkdir(parents=True)

    # The script lookup tries ../python_reader.py first, so
    # placing the stub there matches the production lookup order.
    (root / "python_reader.py").write_text("# placeholder for tier-3\n")

    # Bundled zstandard tree (matches ToolBundler.bundle_python_package).
    zstd_dir = root / "tools" / "lib" / PY_MINOR / "zstandard"
    zstd_dir.mkdir(parents=True)
    (zstd_dir / "__init__.py").write_text("__version__ = '0.0.0'\n")

    return recovery


def _make_minimal_repo(recovery: Path) -> Path:
    repo = recovery / "metadata" / "alpha"
    (repo / "keys").mkdir(parents=True)
    (repo / "index").mkdir()
    return repo


def test_tier3_exports_pythonpath_to_bundled_zstandard(tmp_path: Path) -> None:
    """restore.sh must export PYTHONPATH pointing at $META/tools/lib/py3.X/
    so the bundled CPython's `import zstandard` resolves."""
    meta_root = tmp_path / "meta"
    meta_root.mkdir()
    recovery = _stage_meta_layout(meta_root)
    _make_minimal_repo(recovery)

    stub_dir = tmp_path / "stubbin"
    _argv_log, env_log = _install_python_stub(stub_dir)

    target = tmp_path / "restored"
    env = {
        **os.environ,
        "PATH": f"{stub_dir}:" + os.environ.get("PATH", ""),
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
    }
    # Wipe any inherited PYTHONPATH so we know the value comes from
    # restore.sh's tier-3 wiring, not from our test harness.
    env.pop("PYTHONPATH", None)

    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target), str(recovery)],
        input="stub-password\n", capture_output=True, text=True,
        env=env, timeout=15,
    )
    assert res.returncode == 0, (
        f"restore.sh exited {res.returncode}; stderr:\n{res.stderr}"
    )
    assert env_log.is_file(), "tier 3 was not reached"

    captured_env = dict(
        line.split("=", 1) for line in env_log.read_text().splitlines()
        if "=" in line
    )
    pythonpath = captured_env.get("PYTHONPATH", "")
    libdir = meta_root / "tools" / "lib" / PY_MINOR
    assert pythonpath, (
        f"PYTHONPATH was not exported by restore.sh tier-3 exec; "
        f"captured env keys: {sorted(captured_env)[:20]}..."
    )
    # #1130: a folder holding only the package, never the META's
    # tools/lib/python3.X (the builder's whole standard library).
    assert str(libdir) not in pythonpath.split(":"), pythonpath
    assert pythonpath.split(":")[0].endswith("/tools/python-path"), pythonpath
    zstd_seen = (stub_dir / "zstd_dir.log").read_text().strip()
    assert zstd_seen == str((libdir / "zstandard").resolve()), (
        f"PYTHONPATH={pythonpath!r}: its zstandard is {zstd_seen!r}, not "
        f"the bundled one at {libdir / 'zstandard'}"
    )
    assert sorted(os.listdir(stub_dir / "pp_listing")) == ["zstandard"], (
        "the PYTHONPATH folder holds more than the zstandard package")

    # And the diagnostic must surface on stderr so the operator/agent
    # can see which path the script picked.
    assert "[tier 3] using the bundled zstandard at" in res.stderr, (
        f"missing diagnostic line on stderr:\n{res.stderr}"
    )


def test_tier3_pythonpath_can_actually_import_zstandard(tmp_path: Path) -> None:
    """End-to-end: a real `python3` invoked through restore.sh tier-3
    can `import zstandard` from the PYTHONPATH that restore.sh exports."""
    meta_root = tmp_path / "meta"
    meta_root.mkdir()
    recovery = _stage_meta_layout(meta_root)
    _make_minimal_repo(recovery)

    # This time the python stub is a REAL python interpreter that
    # tries `import zstandard` and writes the version to a log.  We
    # don't need argparse handling -- the stub just exits.
    import_log = tmp_path / "import.log"
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    real_py = sys.executable
    stub = stub_dir / "python3"
    stub.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        # restore.sh first checks the interpreter runs (#714).
        case "$1" in -c) exit 0 ;; esac
        # We get exec'd as `python3 python_reader.py --repo ...`.
        # Ignore the script + args; just probe the PYTHONPATH-resolved
        # zstandard module.
        exec {real_py} -c '
        import sys, zstandard, pathlib
        pathlib.Path("{import_log}").write_text(zstandard.__version__)
        sys.exit(0)
        '
    """))
    stub.chmod(0o755)

    target = tmp_path / "restored"
    env = {
        **os.environ,
        "PATH": f"{stub_dir}:" + os.environ.get("PATH", ""),
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_ALLOW_NO_PACK_SEARCH": "1",
        # Force the real python to behave as a fresh-host interpreter
        # so the only place it can find zstandard is via the PYTHONPATH
        # restore.sh exports.
        "PYTHONNOUSERSITE": "1",
        "HOME": str(tmp_path),
    }
    env.pop("PYTHONPATH", None)

    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target), str(recovery)],
        input="stub-password\n", capture_output=True, text=True,
        env=env, timeout=20,
    )
    assert res.returncode == 0, (
        f"restore.sh exited {res.returncode}; stderr:\n{res.stderr}"
    )
    assert import_log.is_file(), (
        "real python did not run -- tier 3 was not reached or "
        f"PYTHONPATH wiring is broken.  stderr:\n{res.stderr}"
    )
    assert import_log.read_text().strip() == "0.0.0", (
        "The stub zstandard at the bundle dir was NOT the one imported; "
        "PYTHONPATH ordering or contents are wrong."
    )


def _foreign_stdlib_meta(meta_root: Path, reader: str, zstd_init: str) -> Path:
    """A META whose tools/lib holds another Python's standard library
    next to zstandard, as MetaVolumeBuilder bundles the builder's
    (#1130): its ``re`` dies as a 3.12 ``re`` does in Python 3.14."""
    recovery = _stage_meta_layout(meta_root)
    _make_minimal_repo(recovery)
    shutil.rmtree(meta_root / "tools" / "lib" / PY_MINOR)
    lib = meta_root / "tools" / "lib" / "python3.99"
    (lib / "zstandard").mkdir(parents=True)
    (lib / "zstandard" / "__init__.py").write_text(zstd_init)
    (lib / "re").mkdir()
    (lib / "re" / "__init__.py").write_text(
        'raise AssertionError("SRE module mismatch")\n')
    (meta_root / "python_reader.py").write_text(reader)
    return recovery


def _run_with_real_python(
    tmp_path: Path, recovery: Path,
) -> subprocess.CompletedProcess[str]:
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
    return subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(tmp_path / "restored"),
         str(recovery)],
        input="stub-password\n", capture_output=True, text=True,
        env=env, timeout=30,
    )


def test_tier3_a_foreign_stdlib_beside_zstandard_is_not_on_pythonpath(
    tmp_path: Path,
) -> None:
    """#1130: a host python3 of another minor version than the META
    builder's must not find the builder's standard library first: it
    died at ``import re`` ("SRE module mismatch") before the reader
    started.  Only the zstandard package is on PYTHONPATH, and it still
    loads."""
    log = tmp_path / "reader.log"
    recovery = _foreign_stdlib_meta(
        tmp_path / "meta",
        reader=("import re, zstandard, pathlib\n"
                f"pathlib.Path({str(log)!r}).write_text(zstandard.__version__)\n"),
        zstd_init="import re\n__version__ = '0.0.0'\n",
    )
    res = _run_with_real_python(tmp_path, recovery)
    assert res.returncode == 0, res.stderr
    assert "SRE module mismatch" not in res.stderr, res.stderr
    assert log.read_text() == "0.0.0", res.stderr
    assert "[tier 3] using the bundled zstandard at" in res.stderr, res.stderr


def test_tier3_a_zstandard_that_does_not_load_leaves_pythonpath_alone(
    tmp_path: Path,
) -> None:
    """#1130: when the bundled zstandard does not load in this Python
    (built for another one), nothing of the META goes on PYTHONPATH:
    the reader runs with its built-in decoder."""
    log = tmp_path / "reader.log"
    recovery = _foreign_stdlib_meta(
        tmp_path / "meta",
        reader=("import os, re, pathlib\n"
                f"pathlib.Path({str(log)!r}).write_text("
                "os.environ.get('PYTHONPATH', '<unset>'))\n"),
        zstd_init='raise ImportError("built for another Python")\n',
    )
    res = _run_with_real_python(tmp_path, recovery)
    assert res.returncode == 0, res.stderr
    assert log.read_text() == "<unset>", res.stderr
    assert "does not load in this Python" in res.stderr, res.stderr
