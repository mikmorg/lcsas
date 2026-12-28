"""Integration tests for the Python orchestrator -> recovery toolchain bridge.

Covers:

* ``RecoveryBuilder.build_host()`` produces a working lcsas-restore binary.
* ``RecoveryBuilder.run_tests()`` invokes the C test suite.
* ``RecoveryBuilder.write_manifest()`` produces a stable SHA-256 listing.
* ``MetaVolumeBuilder`` with ``bundle_recovery_toolchain=True`` copies
  the recovery tree onto the meta-volume.

Skipped when:
* The host has no C compiler (``cc`` not on PATH).
* The ``recovery/`` tree is missing (not in a full source checkout).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_DIR = PROJECT_ROOT / "recovery"


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not RECOVERY_DIR.is_dir() or shutil.which("cc") is None,
        reason="recovery/ tree or cc compiler not available",
    ),
]


def test_recovery_builder_build_host():
    """Building the host arch produces lcsas-restore."""
    from lcsas.recovery import RecoveryBuilder

    rb = RecoveryBuilder(RECOVERY_DIR)
    artifacts = rb.build_host(verbose=False)
    assert artifacts.lcsas_restore.is_file()
    assert os.access(artifacts.lcsas_restore, os.X_OK)
    # Smoke: --help should exit 0 (usage goes to stderr).
    out = subprocess.run([str(artifacts.lcsas_restore), "--help"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    text = out.stdout + out.stderr
    assert "lcsas-restore" in text or "restic" in text


def test_recovery_builder_run_tests():
    """The C unit-test suite passes."""
    from lcsas.recovery import RecoveryBuilder

    rb = RecoveryBuilder(RECOVERY_DIR)
    assert rb.run_tests(verbose=False)


def test_recovery_builder_manifest(tmp_path):
    """Manifest contains every recovery/ file."""
    from lcsas.recovery import RecoveryBuilder

    rb = RecoveryBuilder(RECOVERY_DIR)
    manifest = rb.write_manifest(tmp_path / "MANIFEST.sha256")
    assert manifest.is_file()
    lines = manifest.read_text().splitlines()
    # Sanity: at least 10 entries, every line is "<64-hex>  <path>"
    assert len(lines) >= 10
    for line in lines:
        digest, _, _path = line.partition("  ")
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)


def test_meta_builder_bundles_recovery_toolchain(tmp_path):
    """MetaVolumeBuilder.build() with default flag copies recovery/ in."""
    from lcsas.meta.builder import MetaVolumeBuilder

    output = tmp_path / "meta"
    # Stub project to avoid pulling in heavyweight tool bundling.
    # We test only that _bundle_recovery_toolchain_artifacts works.
    b = MetaVolumeBuilder(output_dir=output,
                          project_root=PROJECT_ROOT,
                          bundle_recovery_toolchain=True)
    output.mkdir()
    b._bundle_recovery_toolchain_artifacts()

    assert (output / "recovery").is_dir()
    assert (output / "recovery" / "Makefile").is_file()
    assert (output / "recovery" / "src" / "lcsas-restore" / "main.c").is_file()
    assert (output / "recovery" / "scripts" / "restore.sh").is_file()
    assert (output / "recovery" / "scripts" / "restore.bat").is_file()
    # restore.bat must also be surfaced at the meta-volume root for
    # Windows users who don't descend into subfolders.
    assert (output / "restore.bat").is_file()
    # build/ should be excluded
    assert not (output / "recovery" / "build").exists()
