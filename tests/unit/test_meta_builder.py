"""Unit tests for the meta disc builder and tool bundler."""

from __future__ import annotations

import dataclasses
import importlib as _importlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import types as _types
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.meta import builder as _builder_mod
from lcsas.meta.builder import (
    _RETIRED_META_FILES,
    RESTORE_AUTO_SCRIPT_PATH,
    MetaBuildError,
    MetaVolumeBuilder,
    _get_tool_version,
    _is_dir_bounded,
    pinned_dvdisaster_source_name,
)
from lcsas.meta.bundler import (
    ToolBundler,
    get_python_paths,
    get_shared_libs,
    resolve_binary,
)
from tests.fixtures.upstream_cache import add_upstream
from tests.unit.test_heir_doc_commands import _accepted_flags

#: Key and index file names: 64-character hex ids, as rustic names them.
#: A disc carries nothing else from keys/, index/ and snapshots/ (#1200).
K0 = "0" * 63 + "1"
IDX0 = "0" * 63 + "2"


# ── resolve_binary ───────────────────────────────────────────────


class TestResolveBinary:
    def test_finds_existing_binary(self):
        """Should find well-known system binaries."""
        p = resolve_binary("ls")
        assert p is not None
        assert p.is_file()

    def test_returns_none_for_nonexistent(self):
        assert resolve_binary("definitely_not_a_real_binary_xyz") is None

    def test_resolves_symlinks(self):
        p = resolve_binary("python3")
        if p is not None:
            # Should be the real path, not a symlink
            assert p == p.resolve()


# ── get_shared_libs ──────────────────────────────────────────────


class TestGetSharedLibs:
    def test_returns_list_for_known_binary(self):
        ls_path = resolve_binary("ls")
        if ls_path is None:
            pytest.skip("ls not found")
        libs = get_shared_libs(ls_path)
        assert isinstance(libs, list)

    def test_returns_empty_for_nonexistent(self):
        libs = get_shared_libs(Path("/nonexistent/binary"))
        assert libs == []

    def test_skips_glibc_family(self):
        """Should NOT include libc.so, ld-linux, etc."""
        ls_path = resolve_binary("ls")
        if ls_path is None:
            pytest.skip("ls not found")
        libs = get_shared_libs(ls_path)
        lib_names = {lib.name for lib in libs}
        for name in lib_names:
            assert not name.startswith("libc.so"), f"libc should not be bundled: {name}"
            assert not name.startswith("ld-linux"), "ld-linux should not be bundled"


# ── get_python_paths ─────────────────────────────────────────────


class TestGetPythonPaths:
    def test_finds_python_and_stdlib(self):
        exe, stdlib = get_python_paths()
        assert exe.is_file()
        assert stdlib.is_dir()
        assert (stdlib / "os.py").is_file()

    def test_stdlib_has_sqlite3(self):
        _, stdlib = get_python_paths()
        assert (stdlib / "sqlite3").is_dir()


# ── ToolBundler ──────────────────────────────────────────────────


class TestToolBundler:
    def test_bundle_binary(self, tmp_path: Path):
        """Create a simple binary and verify it's copied."""
        # Create a minimal script as a "binary"
        fake_bin = tmp_path / "fake_tool"
        fake_bin.write_text("#!/bin/sh\necho hello\n")
        os.chmod(str(fake_bin), 0o755)

        out_dir = tmp_path / "bundle"
        bundler = ToolBundler(out_dir)
        dest = bundler.bundle_binary("fake_tool", fake_bin)

        assert dest.is_file()
        assert dest == out_dir / "bin" / "fake_tool"
        assert os.access(str(dest), os.X_OK)
        assert "fake_tool" in bundler.bundled

    def test_bundle_binary_not_found(self, tmp_path: Path):
        bundler = ToolBundler(tmp_path / "bundle")
        with pytest.raises(FileNotFoundError):
            bundler.bundle_binary("totally_nonexistent_binary_xyz")

    @pytest.mark.skipif(
        not resolve_binary("rustic"), reason="rustic not installed"
    )
    def test_bundle_rustic(self, tmp_path: Path):
        """Bundle the real rustic binary."""
        bundler = ToolBundler(tmp_path / "bundle")
        dest = bundler.bundle_binary("rustic")
        assert dest.is_file()

        # The bundled binary should be executable
        result = subprocess.run(
            [str(dest), "--version"],
            capture_output=True,
            text=True,
            env={"LD_LIBRARY_PATH": str(bundler.lib_dir), "HOME": str(tmp_path)},
        )
        assert result.returncode == 0
        assert "rustic" in result.stdout.lower()

    def test_bundle_python(self, tmp_path: Path):
        """Bundle Python and verify the stdlib is present."""
        bundler = ToolBundler(tmp_path / "bundle")
        dest = bundler.bundle_python()

        assert dest.is_file()
        assert dest.name == "python3"
        assert os.access(str(dest), os.X_OK)

        # stdlib should be in lib/
        import sys
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        stdlib = bundler.lib_dir / version
        assert stdlib.is_dir()
        assert (stdlib / "os.py").is_file()
        assert (stdlib / "json").is_dir()
        assert (stdlib / "sqlite3").is_dir()
        assert (stdlib / "pathlib.py").is_file()

        # lib-dynload should have _sqlite3
        dynload = stdlib / "lib-dynload"
        assert dynload.is_dir()
        sqlite_sos = list(dynload.glob("_sqlite3*"))
        assert len(sqlite_sos) >= 1

        # ── verify bundled Python actually runs ──────────────────
        env = {
            "LD_LIBRARY_PATH": str(bundler.lib_dir),
            "PYTHONHOME": str(bundler.root),
            "HOME": str(tmp_path),
        }
        result = subprocess.run(
            [str(dest), "-c", "import sqlite3; print('ok')"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, (
            f"Bundled Python failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert result.stdout.strip() == "ok"

        # ── verify test suites are stripped from stdlib ───────────
        assert not (stdlib / "test").exists(), "stdlib test/ should be excluded"
        assert not (stdlib / "tkinter").exists(), "tkinter should be excluded"


# ── MetaVolumeBuilder ───────────────────────────────────────────


@pytest.mark.skipif(
    not resolve_binary("rustic"), reason="rustic not installed"
)
@pytest.mark.skipif(
    not resolve_binary("xorriso"), reason="xorriso not installed"
)
class TestMetaVolumeBuilder:
    """Tests for the full meta disc build.

    The build is expensive (~200 MB of bundled tools), so a single
    class-scoped fixture is shared across all tests instead of
    rebuilding per-test.
    """

    @pytest.fixture(autouse=True, scope="class")
    def _build_meta(self, tmp_path_factory):
        """Build the meta disc tree once for all tests in this class."""
        base = tmp_path_factory.mktemp("meta_builder")
        output = base / "meta"
        # allow_no_dvdisaster_source: this fixture asserts nothing about
        # the FMT-02 RS03 source tarball and must build on hosts with a
        # cold recovery cache. The dedicated bundling assertions live in
        # tests/recovery_hardening/test_meta_bundles_dvdisaster_source.py.
        builder = MetaVolumeBuilder(output, allow_no_dvdisaster_source=True)
        builder.build()
        # Store on the class so test methods can access them
        TestMetaVolumeBuilder._output = output
        TestMetaVolumeBuilder._builder = builder
        TestMetaVolumeBuilder._base = base
        yield
        # Eager cleanup — avoid retaining ~200 MB in pytest tmp dir
        import shutil
        shutil.rmtree(str(base), ignore_errors=True)

    @property
    def output(self) -> Path:
        return self._output

    def test_recovery_manifest_matches_on_disc(self):
        """Issue #365: after the build replaces recovery/scripts/restore.sh
        with the redirect stub, its recovery/MANIFEST.sha256 row must match
        the stub on disc -- otherwise an heir's `sha256sum -c` reports a
        MISMATCH on the single most important recovery file.  Verify that
        row explicitly, plus every other row whose file is present.
        """
        import hashlib

        manifest = self.output / "recovery" / "MANIFEST.sha256"
        if not manifest.is_file():
            pytest.skip("build produced no recovery/MANIFEST.sha256")
        recovery = self.output / "recovery"

        rows: dict[str, str] = {}
        for line in manifest.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("  ", 1)
            if len(parts) == 2:
                rows[parts[1]] = parts[0]

        def _sha(p: Path) -> str:
            h = hashlib.sha256()
            h.update(p.read_bytes())
            return h.hexdigest()

        # The stub row must exist and match the stub on disc.
        assert "./scripts/restore.sh" in rows, (
            "recovery/MANIFEST.sha256 has no ./scripts/restore.sh row"
        )
        stub = recovery / "scripts" / "restore.sh"
        assert stub.is_file()
        assert _sha(stub) == rows["./scripts/restore.sh"], (
            "MANIFEST row for scripts/restore.sh does not match the on-disc "
            "stub -- heir `sha256sum -c` would report a MISMATCH (issue #365)"
        )

        # Defensive: no listed file that IS present may mismatch.
        mismatches = [
            rel for rel, want in rows.items()
            if (recovery / rel.removeprefix("./")).is_file()
            and _sha(recovery / rel.removeprefix("./")) != want
        ]
        assert not mismatches, (
            f"MANIFEST rows mismatch their on-disc files: {mismatches}"
        )

    def test_full_build_leaves_no_unlisted_recovery_files(self):
        """Issue #562: a full build from this checkout must not trip the
        build-time EXTRA warning, even though later build steps still
        write into recovery/ after it is bundled."""
        if not (self.output / "recovery" / "MANIFEST.sha256").is_file():
            pytest.skip("build produced no recovery/MANIFEST.sha256")
        assert self._builder.unlisted_recovery_files() == []

    def test_build_creates_directory_structure(self):
        """Build a meta disc tree and verify all expected components."""
        # Restore script
        assert (self.output / "restore.sh").is_file()
        assert os.access(str(self.output / "restore.sh"), os.X_OK)

        # The one-page start (#1008: no README_RESTORE.md/.txt)
        assert (self.output / "START_HERE.txt").is_file()
        assert not (self.output / "README_RESTORE.md").exists()
        assert not (self.output / "README_RESTORE.txt").exists()

        # Volume info
        assert (self.output / "volume_info.json").is_file()
        vi = json.loads((self.output / "volume_info.json").read_text())
        assert vi["type"] == "meta"
        assert (self.output / "VOLUME_INFO.txt").is_file()

        # #689: one restore driver; the one automation script is the
        # POSIX recovery/scripts/restore_auto.sh, and the retired legacy
        # driver, its helper and the bash restore-auto.sh are gone.
        assert vi["contents"]["restore_auto_script"] == RESTORE_AUTO_SCRIPT_PATH
        assert (self.output / RESTORE_AUTO_SCRIPT_PATH).is_file()
        retired = [r for r in _RETIRED_META_FILES if (self.output / r).exists()]
        assert not retired, f"retired files on the meta disc: {retired}"
        assert sorted(p.name for p in self.output.glob("*.sh")) == ["restore.sh"]
        assert "rustic" in vi["contents"]["tools"]
        assert "xorriso" in vi["contents"]["tools"]
        assert "python3" in vi["contents"]["tools"]

        # Tool versions should be recorded
        assert "tool_versions" in vi["contents"]
        tv = vi["contents"]["tool_versions"]
        assert "python" in tv
        assert "rustic" in tv
        assert "xorriso" in tv

        # Tools
        assert (self.output / "tools" / "bin" / "rustic").is_file()
        assert (self.output / "tools" / "bin" / "xorriso").is_file()
        assert (self.output / "tools" / "bin" / "python3").is_file()
        assert (self.output / "tools" / "lib").is_dir()

        # LCSAS source
        assert (self.output / "lcsas" / "src" / "lcsas" / "__init__.py").is_file()
        assert (self.output / "lcsas" / "src" / "lcsas" / "meta" / "builder.py").is_file()

    def test_build_bundles_documentation(self):
        """Docs and README should be included, under source/ (#1008)."""
        # Project README
        if (self._builder.project_root / "README.md").is_file():
            assert (self.output / "source" / "README.md").is_file()

        # Architecture docs
        if (self._builder.project_root / "docs").is_dir():
            assert (self.output / "source" / "docs").is_dir()

    def test_build_top_level_is_the_owners_listing(self):
        """#1008: the top level of a META disc built with no config and
        no catalog is exactly these 12 entries."""
        from tests.unit.test_meta_top_level import META_TOP_LEVEL, top_level

        assert top_level(self.output) == META_TOP_LEVEL

    def test_restic_format_spec_bundled(self):
        """The restic format specification must be on every meta disc."""
        spec = self.output / "source" / "docs" / "RESTIC_FORMAT_SPEC.md"
        assert spec.is_file(), "RESTIC_FORMAT_SPEC.md not bundled"
        content = spec.read_text()
        assert "AES-256-CTR" in content
        assert "scrypt" in content
        assert "Pack File Format" in content

    def test_bundled_rustic_works(self):
        """The bundled rustic binary should execute successfully."""
        rustic = self.output / "tools" / "bin" / "rustic"
        env = {
            "LD_LIBRARY_PATH": str(self.output / "tools" / "lib"),
            "HOME": str(self._base),
        }
        result = subprocess.run(
            [str(rustic), "--version"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0

    def test_bundled_xorriso_works(self):
        """The bundled xorriso binary should execute successfully."""
        xorriso = self.output / "tools" / "bin" / "xorriso"
        env = {
            "LD_LIBRARY_PATH": str(self.output / "tools" / "lib"),
            "HOME": str(self._base),
        }
        result = subprocess.run(
            [str(xorriso), "--version"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0

    def test_restore_script_is_valid_bash(self):
        """The generated restore.sh should pass bash syntax check."""
        result = subprocess.run(
            ["bash", "-n", str(self.output / "restore.sh")],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"restore.sh has syntax errors:\n{result.stderr}"
        )

    def test_restore_script_shows_help(self):
        """restore.sh --help should print usage and exit 0.

        The active driver is recovery/scripts/restore.sh (POSIX-sh, 3-tier
        cascade).  It prints a usage block to stderr and exits 0 when given
        --help; legacy --key / --isos flags are not part of the new
        contract.
        """
        result = subprocess.run(
            ["sh", str(self.output / "restore.sh"), "--help"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        out = result.stdout + result.stderr
        assert "restore.sh" in out
        # The new driver documents positional usage, recovery tree layout,
        # and the password env vars.
        assert "RECOVERY_ROOT" in out
        assert "LCSAS_PASSWORD" in out or "LCSAS_PASSWORD_FILE" in out

    def test_restore_script_has_cascades(self):
        """restore.sh should declare the 3-tier recovery cascade.

        Tier 1: prebuilt static lcsas-restore (C89).
        Tier 2: vendored rustic-static.
        Tier 3: Python fallback via python_reader.py.
        """
        content = (self.output / "restore.sh").read_text()
        assert "lcsas-restore" in content, "Missing tier-1 lcsas-restore reference"
        assert "rustic-static" in content, "Missing tier-2 rustic-static reference"
        assert "python_reader.py" in content, (
            "Missing tier-3 Python fallback reference"
        )
        assert "Tier 1" in content and "Tier 2" in content and "Tier 3" in content

    def test_no_pycache_in_source(self):
        """Bundled LCSAS source should not contain __pycache__."""
        pycache_dirs = list((self.output / "lcsas").rglob("__pycache__"))
        assert len(pycache_dirs) == 0, (
            f"Found __pycache__ in bundled source: {pycache_dirs}"
        )

    def test_start_here_generated(self):
        """The meta disc should have a START_HERE.txt file.

        The fixture builds without an LCSASConfig, so the minimal
        START_HERE generator is used (no per-repository password info).  We
        only validate the title block and that operating-system
        sections are present so the doc is usable.
        """
        path = self.output / "START_HERE.txt"
        assert path.is_file(), "START_HERE.txt not generated on meta disc"
        content = path.read_text()
        assert "START HERE" in content
        # The minimal version covers OS-specific entry points.
        upper = content.upper()
        assert "WINDOWS" in upper
        assert "LINUX" in upper or "MACOS" in upper

    def test_start_here_boot_claim_matches_bootability(self):
        """UX-03: a default build (bootable=False) must not tell the
        heir to boot the disc — no build the CLI can produce is
        bootable — and must offer the borrow-a-computer + live-USB
        route instead.
        """
        content = (self.output / "START_HERE.txt").read_text()
        # Collapse the hard-wrapped 60-column layout so assertions are
        # not sensitive to where a phrase happens to wrap.
        flat = " ".join(content.split())
        assert "Boot directly from the disc" not in flat, (
            "START_HERE.txt promises a bootable disc on a non-bootable "
            "build (the boot-the-disc dead end of UX-03/BOOT-01)"
        )
        assert "NOT bootable" in flat, (
            "START_HERE.txt must state plainly that the disc is not "
            "bootable so the heir does not try the dead-end route"
        )
        assert "do NOT require a special computer" in flat, (
            "START_HERE.txt no-OS section must offer the "
            "borrow-a-computer route"
        )
        assert "live Linux USB" in flat, (
            "START_HERE.txt no-OS section must offer the live-USB route"
        )

    def test_disc_care_txt_generated(self):
        """The meta disc should have a DISC_CARE.txt file."""
        path = self.output / "DISC_CARE.txt"
        assert path.is_file(), "DISC_CARE.txt not generated on meta disc"
        content = path.read_text()
        assert "DISC CARE" in content
        assert "M-DISC" in content

    def test_python_reader_bundled(self):
        """python_reader.py must be present at the meta disc root."""
        sr = self.output / "python_reader.py"
        assert sr.is_file(), "python_reader.py not bundled on meta disc"
        content = sr.read_text()
        # Should contain the CLI entry point
        assert "def main(" in content
        assert "PurePythonRestorer" in content
        # Should be executable
        assert os.access(str(sr), os.X_OK)

    def test_restore_script_has_python_fallback(self):
        """restore.sh should reference the tier-3 Python fallback path."""
        content = (self.output / "restore.sh").read_text()
        assert "python_reader.py" in content, (
            "restore.sh missing python_reader.py reference"
        )
        # Tier 3 is opt-in via an explicit allow flag — the bare path
        # (tiers 1-2) stays Python-free.
        assert "LCSAS_ALLOW_PYTHON_TIER" in content, (
            "restore.sh missing Python tier gate"
        )
        assert "python3" in content, "restore.sh missing python3 invocation"

    def test_inner_restore_sh_is_redirect_stub(self):
        """recovery/scripts/restore.sh on the meta disc must be a redirect stub.

        The canonical entry point is /restore.sh at the disc root.  The inner
        copy must exec that root script so agents who navigate into the recovery
        tree land on the same driver, not a silent duplicate.  Closes #94.
        """
        inner = self.output / "recovery" / "scripts" / "restore.sh"
        assert inner.is_file(), "recovery/scripts/restore.sh not present"
        content = inner.read_text()
        assert "exec" in content and "restore.sh" in content, (
            "recovery/scripts/restore.sh must redirect to root restore.sh"
        )
        root = self.output / "restore.sh"
        assert root.read_text() != content, (
            "recovery/scripts/restore.sh must differ from root restore.sh "
            "(should be redirect stub, not duplicate)"
        )

    def test_no_incomplete_marker_after_build(self):
        """After a successful build, .incomplete marker must be removed."""
        assert not (self.output / ".incomplete").exists(), (
            ".incomplete marker still present after successful build"
        )

    def test_combine_sharesr_and_package_bundled(self):
        """K2.4(b): the production build ships the share combiner.

        Asserts the real ``build()`` output (not a direct helper call)
        carries (1) ``combine_shares.py`` at the meta disc root, and
        (2) the ``keyshare`` package + its ``wordlist.txt`` under the
        bundled stdlib — the two halves the heir pre-step needs.
        """
        import sys as _sys

        combiner = self.output / "combine_shares.py"
        assert combiner.is_file(), "combine_shares.py not at meta disc root"
        assert os.access(str(combiner), os.X_OK)

        version = f"python{_sys.version_info.major}.{_sys.version_info.minor}"
        pkg = self.output / "tools" / "lib" / version / "keyshare"
        assert pkg.is_dir(), "keyshare package not bundled under tools/lib/"
        assert (pkg / "wordlist.txt").is_file(), "SLIP-0039 wordlist not bundled"
        assert (pkg / "slip39.py").is_file()


# ── #689: one restore driver; restore_auto.sh is the one automation script ──

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _partial_meta_tree(out: Path, cache: Path) -> None:
    """Build the parts of a meta tree the restore scripts depend on.

    Skips the ~200 MB tool bundling (no rustic/xorriso needed) and points
    the upstream-binary cache at an empty dir so nothing large is copied.
    """
    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    builder = MetaVolumeBuilder(out)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("LCSAS_RECOVERY_CACHE", str(cache))
        builder._bundle_standalone_restorer()
        builder._bundle_recovery_toolchain_artifacts()
        builder._write_restore_script()
        builder._write_volume_info()
        builder._write_start_here()


class TestMovedRestoreScripts:
    """#689: the meta disc holds ONE restore driver, ``restore.sh`` at the
    root (``recovery/scripts/restore.sh`` is a redirect to it), and ONE
    automation script, the POSIX ``recovery/scripts/restore_auto.sh``.
    (#491 had moved the bash ``restore-auto.sh`` and ``restore_legacy.sh``
    off the root; #689 retired both.)"""

    @pytest.fixture()
    def meta_tree(self, tmp_path: Path) -> Path:
        out = tmp_path / "meta"
        _partial_meta_tree(out, tmp_path / "empty-cache")
        return out

    def test_one_restore_driver(self, meta_tree: Path) -> None:
        assert sorted(p.name for p in meta_tree.glob("*.sh")) == ["restore.sh"]
        retired = [r for r in _RETIRED_META_FILES if (meta_tree / r).exists()]
        assert not retired, f"retired files on the meta disc: {retired}"
        inner = (meta_tree / "recovery" / "scripts" / "restore.sh").read_text()
        assert inner.startswith("#!/bin/sh\nexec "), inner
        assert len(inner.splitlines()) == 2, inner
        # The automation script is the verbatim source-tree copy.
        src_auto = _REPO_ROOT / "recovery" / "scripts" / "restore_auto.sh"
        on_disc = meta_tree / RESTORE_AUTO_SCRIPT_PATH
        assert on_disc.read_bytes() == src_auto.read_bytes()
        assert os.access(on_disc, os.X_OK)

    def test_manifest_pins_the_scripts(self, meta_tree: Path) -> None:
        """Every file under recovery/ needs a MANIFEST.sha256 row (`lcsas
        meta verify --strict`, BOOT-07 gate); the rows must match, and no
        row may name a retired script."""
        import hashlib

        manifest = meta_tree / "recovery" / "MANIFEST.sha256"
        rows = {}
        for line in manifest.read_text().splitlines():
            parts = line.strip().split("  ", 1)
            if len(parts) == 2 and not line.startswith("#"):
                rows[parts[1]] = parts[0]
        for rel in (RESTORE_AUTO_SCRIPT_PATH, "recovery/scripts/restore.sh"):
            key = "./" + rel.removeprefix("recovery/")
            assert key in rows, f"no MANIFEST row for {key}"
            digest = hashlib.sha256((meta_tree / rel).read_bytes()).hexdigest()
            assert rows[key] == digest, f"MANIFEST row for {key} does not match"
        for gone in ("./scripts/restore-auto.sh", "./scripts/restore_legacy.sh"):
            assert gone not in rows, f"MANIFEST still names {gone}"

    def test_volume_info_names_the_auto_script(self, meta_tree: Path) -> None:
        info = json.loads((meta_tree / "volume_info.json").read_text())
        rel = info["contents"]["restore_auto_script"]
        assert rel == "recovery/scripts/restore_auto.sh"
        assert (meta_tree / rel).is_file()
        assert info["contents"]["restore_script"] == "restore.sh"

    def test_start_here_points_at_the_manuals(self, meta_tree: Path) -> None:
        """#689 (C), #1008: START_HERE.txt points at the manuals (the
        README_RESTORE files that also did are gone)."""
        start = (meta_tree / "START_HERE.txt").read_text(encoding="utf-8")
        assert "recovery/docs/RESTORE.txt" in start
        assert "recovery/docs/RESTORE_WINDOWS.txt" in start
        for stale in ("restore-auto.sh", "restore_legacy.sh", "restore_c89.sh",
                      "restore_single_drive.py", "--disc-cmd", "--isos"):
            assert stale not in start, f"START_HERE.txt still names {stale}"
        for rel in ("recovery/docs/RESTORE.txt", "recovery/docs/RESTORE_WINDOWS.txt",
                    "restore.bat", RESTORE_AUTO_SCRIPT_PATH):
            assert (meta_tree / rel).is_file(), f"missing {rel}"
        assert not (meta_tree / "README_RESTORE.md").exists()
        assert not (meta_tree / "README_RESTORE.txt").exists()

    def test_auto_script_finds_the_sets_on_the_meta_disc(
        self, meta_tree: Path, tmp_path: Path
    ) -> None:
        """Run restore_auto.sh as its header says (RECOVERY = the disc's
        recovery/ folder): it must find the backup sets in the disc root's
        metadata/ and run restore.sh once per set, by id.  restore.sh is
        replaced with a recording stub: this tests the discovery only."""
        record = tmp_path / "calls.txt"
        stub = meta_tree / "recovery" / "scripts" / "restore.sh"
        stub.write_text(
            "#!/bin/sh\n"
            'printf "%s|%s\\n" "$LCSAS_BACKUP_SET" "$2" >> "$RECORD"\n'
        )
        for set_id in ("set-a", "set-b"):
            (meta_tree / "metadata" / set_id / "keys").mkdir(parents=True)
        (meta_tree / "metadata" / "no-keys").mkdir()
        pw = tmp_path / "pw"
        pw.write_text("pw\n")
        out = tmp_path / "restored"
        # LCSAS_MOUNT_DIRS="": no disc mounted on this machine joins the
        # list (restore_auto.sh lists the mounted discs' sets too, #801).
        env = {**os.environ, "LCSAS_PASSWORD_FILE": str(pw), "RECORD": str(record),
               "LCSAS_MOUNT_DIRS": ""}
        result = subprocess.run(
            ["sh", str(meta_tree / RESTORE_AUTO_SCRIPT_PATH),
             str(meta_tree / "recovery"), str(out)],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert sorted(record.read_text().splitlines()) == [
            f"set-a|{out}/set-a", f"set-b|{out}/set-b",
        ]

    def test_auto_script_with_no_set_fails(
        self, meta_tree: Path, tmp_path: Path
    ) -> None:
        """No metadata/ on the disc (a build with no catalog): nothing to
        restore is an error, not a silent success (#689)."""
        pw = tmp_path / "pw"
        pw.write_text("pw\n")
        env = {**os.environ, "LCSAS_PASSWORD_FILE": str(pw), "LCSAS_MOUNT_DIRS": ""}
        result = subprocess.run(
            ["sh", str(meta_tree / RESTORE_AUTO_SCRIPT_PATH),
             str(meta_tree / "recovery"), str(tmp_path / "restored")],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 1, result.stderr
        assert "no backup set found" in result.stderr

    def test_build_without_recovery_tree_fails_loud(self, tmp_path: Path) -> None:
        """#689 (A): a build with no recovery/ tree used to write the legacy
        bash driver as the root restore.sh.  That driver is retired, so the
        build now stops with a MetaBuildError naming the missing driver."""
        out = tmp_path / "meta"
        builder = MetaVolumeBuilder(out, recovery_dir=tmp_path / "no-recovery")
        with pytest.raises(MetaBuildError, match="restore driver"):
            builder.build()
        assert not (out / "restore.sh").exists()

    def test_rebuild_removes_stale_retired_files(self, tmp_path: Path) -> None:
        """Building into a tree from an older build leaves none of the
        retired drivers behind (#491 root copies, #689 retirements)."""
        out = tmp_path / "meta"
        for rel in _RETIRED_META_FILES:
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_text("#!/bin/sh\n")
        _partial_meta_tree(out, tmp_path / "empty-cache")
        left = [rel for rel in _RETIRED_META_FILES if (out / rel).exists()]
        assert not left, f"stale retired files survived a rebuild: {left}"
        assert (out / "restore.sh").is_file()
        assert (out / RESTORE_AUTO_SCRIPT_PATH).is_file()

    def test_manifest_row_upsert(self, tmp_path: Path) -> None:
        """add_missing appends a row; without it a missing row is not added,
        and an existing row is replaced in place."""
        import hashlib

        out = tmp_path / "meta"
        (out / "recovery").mkdir(parents=True)
        manifest = out / "recovery" / "MANIFEST.sha256"
        manifest.write_text("# header\n" + "0" * 64 + "  ./a.txt\n")
        f = out / "recovery" / "b.sh"
        f.write_text("echo b\n")
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        builder = MetaVolumeBuilder(out)

        builder._refresh_recovery_manifest_row(f, "./b.sh")
        assert "./b.sh" not in manifest.read_text()

        builder._refresh_recovery_manifest_row(f, "./b.sh", add_missing=True)
        assert manifest.read_text().splitlines() == [
            "# header", "0" * 64 + "  ./a.txt", f"{digest}  ./b.sh",
        ]

        f.write_text("echo b2\n")
        builder._refresh_recovery_manifest_row(f, "./b.sh", add_missing=True)
        new_digest = hashlib.sha256(f.read_bytes()).hexdigest()
        lines = manifest.read_text().splitlines()
        assert lines.count(f"{new_digest}  ./b.sh") == 1
        assert len(lines) == 3


class TestMetaVolumeInfoTxt:
    """#491 (UX_CONCERNS 010): the meta disc's plain-text VOLUME_INFO.txt."""

    def test_written_next_to_the_json(self, tmp_path: Path) -> None:
        from datetime import datetime

        from lcsas import __version__

        out = tmp_path / "meta"
        out.mkdir()
        MetaVolumeBuilder(out)._write_volume_info()
        info = json.loads((out / "volume_info.json").read_text())
        text = (out / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        flat = " ".join(text.split())

        assert "META disc" in text
        assert "holds no backup data and no catalog" in flat
        assert "recovery tools" in flat
        assert f"LCSAS version {__version__}" in text
        # "Built on" is the same instant as the JSON's created_at.
        built = datetime.fromisoformat(info["created_at"])
        assert f"Built on:      {built:%Y-%m-%d %H:%M:%S} UTC" in text
        assert "START_HERE.txt" in text
        assert "volume_info.json" in text
        # The meta disc is not a volume, and the build is not a burn.
        assert "burned on" not in text.lower()


# ────────────────────────────────────────────────────────────────────
#  _bundle_upstream_binaries — Phase 21.1.b
# ────────────────────────────────────────────────────────────────────


class TestBundleUpstreamBinaries:
    """Tests for the per-target upstream-binary bundler.

    Uses a synthetic cache directory (no real rustic / python download
    required) to exercise the dispatch logic.
    """

    def _make_cache(
        self, root, target, *, with_rustic=True, with_python=True,
        recovery_dir=None,
    ):
        """Pin and cache fake upstream archives for one target.

        #832: the builder unpacks the archives pinned in UPSTREAM.sha256,
        so the fake cache holds archives (plus the copy fetch_upstream.sh
        unpacks beside them), pinned in ``<root>/../pins/UPSTREAM.sha256``
        unless *recovery_dir* is given.  Pass the same folder to the
        builder as ``recovery_dir``.  Python lands under its own triple,
        x86_64-pc-windows-MSVC for the windows-gnu target, exactly as the
        real fetch does (#404).
        """
        add_upstream(
            root, recovery_dir or root.parent / "pins", target,
            rustic=with_rustic, python=with_python,
        )

    def test_no_cache_dir_is_silent_skip(self, tmp_path, monkeypatch):
        """Missing cache root → the *bundler* returns without error or
        output.  This low-level tolerance is intentional: a partial cache
        must not crash the build.  Completeness is enforced one level up,
        by the RST-05 build gate in ``cmd_meta_build`` (default ON,
        escape hatch ``--allow-incomplete``) — see
        ``test_cli_meta.TestCmdMetaBuildGate``."""
        from lcsas.meta.builder import MetaVolumeBuilder
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "nonexistent"))
        b = MetaVolumeBuilder(tmp_path / "meta", recovery_dir=tmp_path / "pins")
        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        # Must not raise.
        b._bundle_upstream_binaries(recovery_dst)
        # And must not create any bin/ subdirectory.
        assert not (recovery_dst / "bin").exists()

    def test_single_target_cached(self, tmp_path, monkeypatch):
        """A cache holding one target produces bin/<target>/rustic-static
        and bin/<target>/python/."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        self._make_cache(cache_root, "x86_64-unknown-linux-musl")
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(tmp_path / "meta", recovery_dir=tmp_path / "pins")
        b._bundle_upstream_binaries(recovery_dst)

        target_dir = recovery_dst / "bin" / "x86_64-unknown-linux-musl"
        assert target_dir.is_dir()
        rustic = target_dir / "rustic-static"
        assert rustic.is_file()
        assert os.access(str(rustic), os.X_OK)
        py = target_dir / "python" / "bin" / "python3"
        assert py.is_file()
        assert os.access(str(py), os.X_OK)

    def test_unknown_targets_in_cache_are_ignored(self, tmp_path, monkeypatch):
        """Bundler iterates the *approved* target list, not the cache —
        random extra directories don't leak into the meta disc."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        # Pollute the cache with an unapproved target.
        bogus = cache_root / "rustic" / "sparc64-unknown-linux-gnu"
        bogus.mkdir(parents=True)
        (bogus / "rustic").write_text("evil\n")
        # And an approved one to ensure the bundler does run.
        self._make_cache(cache_root, "aarch64-apple-darwin", with_python=False)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(tmp_path / "meta", recovery_dir=tmp_path / "pins")
        b._bundle_upstream_binaries(recovery_dst)

        # Approved target landed.
        assert (recovery_dst / "bin" / "aarch64-apple-darwin" / "rustic-static").is_file()
        # Unapproved target did NOT.
        assert not (recovery_dst / "bin" / "sparc64-unknown-linux-gnu").exists()

    def test_partial_cache_rustic_only(self, tmp_path, monkeypatch):
        """A target with only rustic (no python) still bundles rustic
        without creating a stray bin/<target>/python/ dir."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        self._make_cache(
            cache_root, "armv7-unknown-linux-gnueabihf",
            with_rustic=True, with_python=False,
        )
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(tmp_path / "meta", recovery_dir=tmp_path / "pins")
        b._bundle_upstream_binaries(recovery_dst)

        target_dir = recovery_dst / "bin" / "armv7-unknown-linux-gnueabihf"
        assert (target_dir / "rustic-static").is_file()
        assert not (target_dir / "python").exists()

    def test_all_six_targets_round_trip(self, tmp_path, monkeypatch):
        """When the cache holds every approved target, every target's
        bin/ subtree appears on the meta disc."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        targets = [
            "x86_64-unknown-linux-musl",
            "aarch64-unknown-linux-musl",
            "armv7-unknown-linux-gnueabihf",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
            "x86_64-pc-windows-gnu",
        ]
        for t in targets:
            self._make_cache(cache_root, t)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(tmp_path / "meta", recovery_dir=tmp_path / "pins")
        b._bundle_upstream_binaries(recovery_dst)

        # Windows names come from the real archives: rustic.exe in the
        # rustic tarball, python.exe at the top of the CPython tree.
        for t in targets:
            win = t == "x86_64-pc-windows-gnu"
            rustic = "rustic-static.exe" if win else "rustic-static"
            python = "python.exe" if win else "bin/python3"
            assert (recovery_dst / "bin" / t / rustic).is_file(), t
            assert (recovery_dst / "bin" / t / "python" / python).is_file(), t

    def test_python_trees_carry_no_bytecode(self, tmp_path, monkeypatch):
        """#815: a .pyc file names the folder it was compiled in, so the
        CPython trees must reach the meta disc without __pycache__, .pyc
        or .pyo, even when the pinned archive itself carries them (#832:
        the disc gets the archive's members, not the cache's copy).
        Both layouts: a python/ tree, and the flat Windows tree."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        pins = tmp_path / "pins"
        add_upstream(
            cache_root, pins, "x86_64-unknown-linux-musl", rustic=False,
            python_extra=(
                ("lib/__pycache__", None, 0o755),
                ("lib/__pycache__/os.cpython-312.pyc", b"pyc", 0o644),
                ("lib/old.pyo", b"pyo", 0o644),
            ),
        )
        add_upstream(
            cache_root, pins, "x86_64-pc-windows-gnu", rustic=False,
            python_flat=True,
            python_extra=(
                ("Lib/__pycache__", None, 0o755),
                ("Lib/__pycache__/os.cpython-312.pyc", b"pyc", 0o644),
                ("stray.pyc", b"pyc", 0o644),
            ),
        )
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        MetaVolumeBuilder(
            tmp_path / "meta", recovery_dir=pins,
        )._bundle_upstream_binaries(recovery_dst)

        bin_dir = recovery_dst / "bin"
        linux_py = bin_dir / "x86_64-unknown-linux-musl" / "python"
        win_py = bin_dir / "x86_64-pc-windows-gnu" / "python"
        assert (linux_py / "lib" / "os.py").is_file()
        assert (win_py / "Lib" / "os.py").is_file()
        assert (win_py / "python.exe").is_file()
        bytecode = [
            p.relative_to(bin_dir).as_posix()
            for p in bin_dir.rglob("*")
            if p.name == "__pycache__" or p.suffix in (".pyc", ".pyo")
        ]
        assert bytecode == []

    def test_musl_loader_lands_in_the_python_tree(self, tmp_path, monkeypatch):
        """#714: the cached musl loader (fetch_upstream.sh extracts it to
        musl/<target>/ld-musl-<arch>.so.1) lands executable in the Linux
        musl python tree's lib/, at the path required_contents names.
        Targets that need none (armv7 glibc, macOS) get none."""
        from lcsas.meta.builder import MetaVolumeBuilder
        from lcsas.meta.required_contents import (
            MUSL_LOADER_ARCH,
            musl_loader_path,
        )
        cache_root = tmp_path / "cache"
        targets = [
            "x86_64-unknown-linux-musl",
            "aarch64-unknown-linux-musl",
            "armv7-unknown-linux-gnueabihf",
            "x86_64-apple-darwin",
        ]
        for t in targets:
            self._make_cache(cache_root, t)
        for t in MUSL_LOADER_ARCH:
            add_upstream(cache_root, tmp_path / "pins", t,
                         rustic=False, python=False, musl=True)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        meta = tmp_path / "meta"
        recovery_dst = meta / "recovery"
        recovery_dst.mkdir(parents=True)
        MetaVolumeBuilder(
            meta, recovery_dir=tmp_path / "pins",
        )._bundle_upstream_binaries(recovery_dst)

        for t in targets:
            rel = musl_loader_path(t)
            if t not in MUSL_LOADER_ARCH:
                assert rel is None, t
                assert not list((recovery_dst / "bin" / t).rglob("ld-musl-*")), t
                continue
            assert rel is not None
            loader = meta / rel
            assert loader.is_file(), rel
            assert os.access(str(loader), os.X_OK), rel
            assert loader.read_bytes().endswith(MUSL_LOADER_ARCH[t].encode())

    def test_musl_loader_skipped_without_python_tree(self, tmp_path, monkeypatch):
        """No python tree for a target: no stray python/lib/ for the loader."""
        from lcsas.meta.builder import MetaVolumeBuilder
        cache_root = tmp_path / "cache"
        self._make_cache(cache_root, "x86_64-unknown-linux-musl",
                         with_python=False)
        add_upstream(cache_root, tmp_path / "pins", "x86_64-unknown-linux-musl",
                     rustic=False, python=False, musl=True)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        recovery_dst = tmp_path / "meta" / "recovery"
        recovery_dst.mkdir(parents=True)
        MetaVolumeBuilder(
            tmp_path / "meta", recovery_dir=tmp_path / "pins",
        )._bundle_upstream_binaries(recovery_dst)

        target_dir = recovery_dst / "bin" / "x86_64-unknown-linux-musl"
        assert (target_dir / "rustic-static").is_file()
        assert not (target_dir / "python").exists()

    def test_orchestration_via_bundle_recovery_toolchain_artifacts(
        self, tmp_path, monkeypatch,
    ):
        """End-to-end: call the orchestrating method, not the bundler
        helper directly, and confirm a synthetic multi-arch cache lands
        on the meta disc in the expected location.

        This is the Phase 21.1.e integration check: proves the cache →
        ``_bundle_recovery_toolchain_artifacts`` → ``_bundle_upstream_binaries``
        wiring works, not just the leaf helper in isolation.
        """
        import shutil as _sh

        from lcsas.meta.builder import MetaVolumeBuilder


        # Use a COPY of the real recovery tree as the source.  We
        # delete its bin/ subtree first so the test sees a deterministic
        # state — the on-disk `recovery/bin/` may carry whatever the
        # developer or CI just cross-compiled (Phase 21.10.b–21.12),
        # which would otherwise leak into the test as "unexpected"
        # targets and make the assertion flaky.
        repo_root = Path(__file__).resolve().parents[2]
        src_recovery = tmp_path / "source_recovery"
        _sh.copytree(repo_root / "recovery", src_recovery, symlinks=True)
        bin_root = src_recovery / "bin"
        if bin_root.exists():
            _sh.rmtree(bin_root)
        # The fake archives are pinned in the copy's UPSTREAM.sha256.
        cache_root = tmp_path / "cache"
        self._make_cache(cache_root, "aarch64-unknown-linux-musl",
                         recovery_dir=src_recovery)
        self._make_cache(cache_root, "x86_64-pc-windows-gnu",
                         with_python=False, recovery_dir=src_recovery)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        out = tmp_path / "meta"
        out.mkdir()
        b = MetaVolumeBuilder(
            out,
            project_root=repo_root,
            recovery_dir=src_recovery,
        )
        b._bundle_recovery_toolchain_artifacts()

        # The recovery/ tree got copied to meta/recovery/...
        assert (out / "recovery" / "scripts" / "restore.sh").is_file()
        # ...AND the per-target binaries from our synthetic cache landed.
        arm = out / "recovery" / "bin" / "aarch64-unknown-linux-musl"
        assert arm.is_dir()
        assert (arm / "rustic-static").is_file()
        assert (arm / "python" / "bin" / "python3").is_file()
        win = out / "recovery" / "bin" / "x86_64-pc-windows-gnu"
        assert win.is_dir()
        assert (win / "rustic-static.exe").is_file()
        # No python on the windows target (we asked for rustic-only).
        assert not (win / "python").exists()
        # And no other approved target slipped in.  (We cleared the
        # source bin/ above, so tier-1 bundling won't pick up any
        # locally-built lcsas-restore for these targets either.)
        for unexpected in (
            "x86_64-unknown-linux-musl",
            "armv7-unknown-linux-gnueabihf",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
        ):
            assert not (out / "recovery" / "bin" / unexpected).exists(), unexpected


# ────────────────────────────────────────────────────────────────────
#  _bundle_tier1_binaries — Phase 21.10.b
# ────────────────────────────────────────────────────────────────────


class TestBundleTier1Binaries:
    """Tests for the tier-1 (lcsas-restore) cross-bundle step.

    Uses a synthetic source recovery/ tree (no real cross-compile
    required) to exercise the dispatch logic.
    """

    def _make_source_recovery(self, tmp_path, builds):
        """Synthesize a source recovery/ tree with pre-built binaries.

        ``builds`` is a dict mapping short-arch name → exe_name.
        Each entry creates ``<recovery>/bin/<short-arch>/<exe>``.
        """
        src = tmp_path / "source_recovery"
        src.mkdir()
        for short_arch, exe_name in builds.items():
            bin_dir = src / "bin" / short_arch
            bin_dir.mkdir(parents=True)
            bin_path = bin_dir / exe_name
            bin_path.write_text(f"#!/bin/sh\nfake {short_arch}\n")
            bin_path.chmod(0o755)
        return src

    def test_no_source_bin_dir_is_silent_skip(self, tmp_path):
        """No source `recovery/bin/` at all → no-op, no error."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = tmp_path / "source_recovery"
        src.mkdir()  # No bin/ subdir.
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)
        # No rust-triple dirs should appear under bin/.
        assert not (recovery_dst / "bin").exists() or not any(
            (recovery_dst / "bin").iterdir()
        )

    def test_linux_targets_mapped_and_copied(self, tmp_path):
        """Source has x86_64 + aarch64 short-arch builds → meta disc
        gets x86_64-unknown-linux-musl + aarch64-unknown-linux-musl
        copies."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "x86_64": "lcsas-restore",
            "aarch64": "lcsas-restore",
        })
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        assert (recovery_dst / "bin" / "x86_64-unknown-linux-musl" / "lcsas-restore").is_file()
        assert (recovery_dst / "bin" / "aarch64-unknown-linux-musl" / "lcsas-restore").is_file()

    def test_windows_target_mapped_with_exe_suffix(self, tmp_path):
        """Source has x86_64-windows/lcsas-restore.exe → meta disc
        gets bin/x86_64-pc-windows-gnu/lcsas-restore.exe."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "x86_64-windows": "lcsas-restore.exe",
        })
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        dst = recovery_dst / "bin" / "x86_64-pc-windows-gnu" / "lcsas-restore.exe"
        assert dst.is_file()

    def test_combine_sharesr_relocated_alongside_tier1(self, tmp_path):
        """KEY-05: lcsas-shares[.exe] must land in the same rust-triple
        dir as lcsas-restore — the heir-facing Windows docs name a single
        on-disc bin dir (bin\\x86_64-pc-windows-gnu\\) for both binaries.
        Targets without a built keyshare binary are skipped silently."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "x86_64": "lcsas-restore",
            "x86_64-windows": "lcsas-restore.exe",
            "aarch64": "lcsas-restore",  # no keyshare build for this one
        })
        for short_arch, exe in (
            ("x86_64", "lcsas-shares"),
            ("x86_64-windows", "lcsas-shares.exe"),
        ):
            p = src / "bin" / short_arch / exe
            p.write_text(f"fake keyshare {short_arch}\n")
            p.chmod(0o755)
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        bin_root = recovery_dst / "bin"
        assert (bin_root / "x86_64-unknown-linux-musl" / "lcsas-shares").is_file()
        assert (bin_root / "x86_64-pc-windows-gnu" / "lcsas-shares.exe").is_file()
        # lcsas-restore still lands as before.
        assert (bin_root / "x86_64-pc-windows-gnu" / "lcsas-restore.exe").is_file()
        # Missing keyshare build → restore copied, keyshare skipped.
        assert (bin_root / "aarch64-unknown-linux-musl" / "lcsas-restore").is_file()
        assert not (bin_root / "aarch64-unknown-linux-musl" / "lcsas-shares").exists()

    def test_unmapped_short_arch_names_skipped(self, tmp_path):
        """Short-arch names NOT in the tier1_map (e.g. typo, or some
        future arch we haven't yet wired) are ignored even if the
        source recovery/bin had them.  Guards against an owner
        dropping a hand-built file into recovery/bin/<short> and
        being surprised it shipped without the cross-compile audit
        trail.

        Phase 21.12 promoted both macOS arches into the map; the
        only remaining unmapped names are typos or never-supported
        arches.  We use ``sparc64-linux`` here as an example —
        it's NOT in the map, so the bundler ignores it.
        """
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "sparc64-linux": "lcsas-restore",
            "ppc64-bsd": "lcsas-restore",
        })
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        # No rust-triple dirs populated.
        bin_root = recovery_dst / "bin"
        if bin_root.exists():
            assert not any(bin_root.iterdir())

    def test_macos_targets_now_mapped(self, tmp_path):
        """Phase 21.12 promotion guard: both macOS short-arch builds
        land at the right rust-triple paths."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "x86_64-macos": "lcsas-restore",
            "aarch64-macos": "lcsas-restore",
        })
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        assert (recovery_dst / "bin" / "x86_64-apple-darwin" / "lcsas-restore").is_file()
        assert (recovery_dst / "bin" / "aarch64-apple-darwin" / "lcsas-restore").is_file()

    def test_armv7_now_mapped(self, tmp_path):
        """Phase 21.11 promotion guard: armv7 source → armv7-unknown-
        linux-gnueabihf rust-triple landing on the meta disc.
        Symmetric with test_linux_targets_mapped_and_copied but
        ensures the new armv7 mapping specifically works."""
        from lcsas.meta.builder import MetaVolumeBuilder

        src = self._make_source_recovery(tmp_path, {
            "armv7": "lcsas-restore",
        })
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()

        b = MetaVolumeBuilder(out, recovery_dir=src)
        b._bundle_tier1_binaries(recovery_dst)

        dst = recovery_dst / "bin" / "armv7-unknown-linux-gnueabihf" / "lcsas-restore"
        assert dst.is_file()

    def test_orchestration_includes_tier1_and_manifest(self, tmp_path, monkeypatch):
        """End-to-end: _bundle_recovery_toolchain_artifacts runs
        _bundle_upstream_binaries → _bundle_tier1_binaries →
        _regenerate_recovery_manifest in that order.  The merged
        manifest must register the tier-1 binaries we put under
        bin/<rust-triple>/lcsas-restore[.exe]."""
        from lcsas.meta.builder import MetaVolumeBuilder

        # Synthesize an upstream cache with one target + a tier-1
        # build for the SAME target.
        cache = tmp_path / "cache"
        target = "x86_64-unknown-linux-musl"

        # Use the REAL recovery/ source tree so copytree finds
        # everything else (MANIFEST.sha256, etc.), but ALSO pre-seed
        # a fake bin/x86_64/lcsas-restore so the tier-1 bundler has
        # something to copy.  We do this by symlinking the real
        # tree and adding our fake binary on top.
        import shutil
        real_recovery = Path(__file__).resolve().parents[2] / "recovery"
        src_recovery = tmp_path / "source_recovery"
        shutil.copytree(real_recovery, src_recovery, symlinks=True)
        fake_bin_dir = src_recovery / "bin" / "x86_64"
        fake_bin_dir.mkdir(parents=True, exist_ok=True)
        fake_bin = fake_bin_dir / "lcsas-restore"
        fake_bin.write_text("#!/bin/sh\nfake C89 binary\n")
        fake_bin.chmod(0o755)
        # The fake upstream archives are pinned in the copy (#832).
        add_upstream(cache, src_recovery, target)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))

        out = tmp_path / "meta"
        out.mkdir()
        b = MetaVolumeBuilder(
            out,
            project_root=real_recovery.parent,
            recovery_dir=src_recovery,
        )
        b._bundle_recovery_toolchain_artifacts()

        # All three tier binaries landed under the rust-triple path.
        target_dir = out / "recovery" / "bin" / target
        assert (target_dir / "lcsas-restore").is_file(), "tier 1 missing"
        assert (target_dir / "rustic-static").is_file(), "tier 2 missing"
        assert (target_dir / "python" / "bin" / "python3").is_file(), "tier 3 missing"

        # And the merged manifest registers tier 1 too.
        manifest = (out / "recovery" / "MANIFEST.sha256").read_text()
        assert f"./bin/{target}/lcsas-restore" in manifest


# ────────────────────────────────────────────────────────────────────
#  _regenerate_recovery_manifest — Phase 21.4
# ────────────────────────────────────────────────────────────────────


class TestRegenerateRecoveryManifest:
    """Tests for the merged-manifest step that integrates bundled
    upstream binaries into recovery/MANIFEST.sha256 on the meta disc.
    """

    def _seed_meta_recovery(self, tmp_path, *, with_manifest=True):
        """Build a synthetic meta disc recovery/ subtree.

        Returns (output, recovery_dst).  The source recovery/MANIFEST
        carries one pre-existing entry so we can assert it survives.
        """
        out = tmp_path / "meta"
        out.mkdir()
        recovery_dst = out / "recovery"
        recovery_dst.mkdir()
        if with_manifest:
            # Pre-existing entry (mimics a file authored by us — must
            # survive the merge step).
            (recovery_dst / "VERSION").write_text("1.0.0\n")
            import hashlib
            sha = hashlib.sha256(b"1.0.0\n").hexdigest()
            (recovery_dst / "MANIFEST.sha256").write_text(
                f"{sha}  ./VERSION\n"
            )
        return out, recovery_dst

    def _add_bundled_binary(self, recovery_dst, target, rel_path, content=b"\xca\xfe"):
        """Drop a synthetic bundled file under bin/<target>/<rel_path>."""
        dst = recovery_dst / "bin" / target / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)
        return dst

    def test_no_manifest_gets_one_computed(self, tmp_path):
        """#894: with no recovery/MANIFEST.sha256 in the tree, the step
        computes one from the files there (it used to skip)."""
        import hashlib

        from lcsas.meta.builder import MetaVolumeBuilder

        out, recovery_dst = self._seed_meta_recovery(tmp_path, with_manifest=False)
        (recovery_dst / "VERSION").write_text("1.0.0\n")
        b = MetaVolumeBuilder(out)
        b._regenerate_recovery_manifest(recovery_dst)
        sha = hashlib.sha256(b"1.0.0\n").hexdigest()
        assert (recovery_dst / "MANIFEST.sha256").read_text() == (
            f"{sha}  ./VERSION\n"
        )

    def test_existing_entries_preserved(self, tmp_path):
        """Source-tree entries (./VERSION) survive even when there are
        no bundled binaries to merge."""
        from lcsas.meta.builder import MetaVolumeBuilder

        out, recovery_dst = self._seed_meta_recovery(tmp_path)
        b = MetaVolumeBuilder(out)
        b._regenerate_recovery_manifest(recovery_dst)

        content = (recovery_dst / "MANIFEST.sha256").read_text()
        assert "./VERSION" in content

    def test_bundled_binaries_added(self, tmp_path):
        """After bundling a per-target file under bin/<target>/, the
        manifest regen picks it up with the correct SHA-256."""
        from lcsas.meta.builder import MetaVolumeBuilder

        out, recovery_dst = self._seed_meta_recovery(tmp_path)
        self._add_bundled_binary(
            recovery_dst, "x86_64-unknown-linux-musl",
            "rustic-static", content=b"fake rustic body",
        )
        b = MetaVolumeBuilder(out)
        b._regenerate_recovery_manifest(recovery_dst)

        import hashlib
        expected_sha = hashlib.sha256(b"fake rustic body").hexdigest()
        content = (recovery_dst / "MANIFEST.sha256").read_text()
        assert (
            f"{expected_sha}  ./bin/x86_64-unknown-linux-musl/rustic-static"
            in content
        )
        # Source entry unchanged.
        assert "./VERSION" in content

    def test_idempotent(self, tmp_path):
        """Running the regen twice with no intervening change produces
        byte-identical output."""
        from lcsas.meta.builder import MetaVolumeBuilder

        out, recovery_dst = self._seed_meta_recovery(tmp_path)
        self._add_bundled_binary(
            recovery_dst, "aarch64-apple-darwin", "rustic-static",
            content=b"darwin arm rustic",
        )
        b = MetaVolumeBuilder(out)
        b._regenerate_recovery_manifest(recovery_dst)
        first = (recovery_dst / "MANIFEST.sha256").read_text()
        b._regenerate_recovery_manifest(recovery_dst)
        second = (recovery_dst / "MANIFEST.sha256").read_text()
        assert first == second

    def test_stale_bin_entries_replaced(self, tmp_path):
        """If MANIFEST already carries an entry under ./bin/, regen drops
        the old one and writes the current SHA — no stale row survives.
        """
        import hashlib

        from lcsas.meta.builder import MetaVolumeBuilder

        out, recovery_dst = self._seed_meta_recovery(tmp_path)
        # Pre-seed a stale bin entry that doesn't match what we'll bundle.
        old_text = (recovery_dst / "MANIFEST.sha256").read_text()
        (recovery_dst / "MANIFEST.sha256").write_text(
            old_text +
            "deadbeef" * 8 + "  ./bin/x86_64-unknown-linux-musl/rustic-static\n"
        )

        # Now bundle a file with DIFFERENT content.
        self._add_bundled_binary(
            recovery_dst, "x86_64-unknown-linux-musl",
            "rustic-static", content=b"the real binary",
        )
        b = MetaVolumeBuilder(out)
        b._regenerate_recovery_manifest(recovery_dst)

        content = (recovery_dst / "MANIFEST.sha256").read_text()
        # Stale row is gone.
        assert "deadbeef" * 8 not in content
        # Real SHA is present.
        real_sha = hashlib.sha256(b"the real binary").hexdigest()
        assert (
            f"{real_sha}  ./bin/x86_64-unknown-linux-musl/rustic-static"
            in content
        )

    def test_orchestration_writes_merged_manifest(self, tmp_path, monkeypatch):
        """End-to-end: _bundle_recovery_toolchain_artifacts (the public
        orchestrator) calls into the merger and produces a manifest
        covering both source files AND per-target bundled binaries.
        """
        from lcsas.meta.builder import MetaVolumeBuilder

        repo_root = Path(__file__).resolve().parents[2]
        # A copy of the real recovery/ tree, so the fake archives can be
        # pinned in its UPSTREAM.sha256 (#832).
        src_recovery = tmp_path / "source_recovery"
        shutil.copytree(repo_root / "recovery", src_recovery, symlinks=True)

        cache_root = tmp_path / "cache"
        # One target with rustic + python.
        target = "x86_64-unknown-linux-musl"
        add_upstream(cache_root, src_recovery, target)
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache_root))

        out = tmp_path / "meta"
        out.mkdir()
        b = MetaVolumeBuilder(
            out,
            project_root=repo_root,
            recovery_dir=src_recovery,
        )
        b._bundle_recovery_toolchain_artifacts()

        manifest_text = (out / "recovery" / "MANIFEST.sha256").read_text()
        # Source entry survived (./.gitattributes is in the real
        # recovery/ tree on every checkout).
        assert "./.gitattributes" in manifest_text
        # Bundled rustic entry written.
        assert (
            f"./bin/{target}/rustic-static" in manifest_text
        )
        # Bundled python tree entry written.
        assert (
            f"./bin/{target}/python/bin/python3" in manifest_text
        )


# ────────────────────────────────────────────────────────────────────
#  START_HERE.txt — one generator for both variants (UX-05)
# ────────────────────────────────────────────────────────────────────


def _survivability_config(base: Path) -> LCSASConfig:
    """A production-shaped config exercising every survivability field."""
    return LCSASConfig(
        mirror_base_path=base / "mirror",
        staging_path=base / "staging",
        db_path=base / "db.db",
        archive_owner="Alice Archivist",
        archive_description="family photo and document backups",
        key_storage_hints="Check the fire safe.\nCheck the bank deposit box.",
        technical_contact="Bob the IT person <bob@example.org>",
        key_split=True,
        key_threshold=2,
        key_shares=5,
        repositories={
            "family": RepositoryConfig(
                name="family",
                mirror_path=base / "mirror" / "family",
            ),
        },
    )


class TestMetaStartHereVariants:
    """UX-05: production (config) builds must get the per-OS START_HERE.

    Before the fix, the config branch reused the DATA-disc generator,
    whose text claimed Linux was required, carried no runnable command,
    and pointed at RESTORE_INSTRUCTIONS.txt — a file the meta builder
    never writes.  These tests run a partial build (only the steps that
    produce START_HERE.txt and the files it references), skipping the
    ~200 MB tool bundling so they stay always-on (no rustic/xorriso).
    """

    @pytest.fixture(scope="class")
    def meta_tree(self, tmp_path_factory):
        base = tmp_path_factory.mktemp("meta_start_here")
        out = base / "meta"
        out.mkdir()
        builder = MetaVolumeBuilder(out, config=_survivability_config(base))
        # Same relative order as build(): the recovery toolchain bundle
        # must land before _write_restore_script so the root restore.sh
        # is the POSIX driver and recovery/docs/ exists on the tree.
        builder._bundle_docs()
        builder._bundle_keyshare_combiner()
        builder._bundle_recovery_toolchain_artifacts()
        builder._write_restore_script()
        builder._write_start_here()
        yield out, builder
        shutil.rmtree(str(base), ignore_errors=True)

    def test_start_here_with_config_has_os_dispatch(self, meta_tree):
        """The config (production) variant must carry the per-OS dispatch,
        a path-qualified restore.sh command, the owner string, and no
        Linux-only claim."""
        out, builder = meta_tree
        content = (out / "START_HERE.txt").read_text(encoding="utf-8")
        flat = " ".join(content.split())

        assert "restore.bat" in content, "Windows route missing"
        assert re.search(r"sh +/\S+/restore\.sh", flat), (
            "no runnable restore.sh command with a path separator — a "
            "bare 'sh restore.sh' fails from a Terminal opened in $HOME"
        )
        assert "Alice Archivist" in content, "owner survivability field missing"
        assert "computer running Linux," not in flat, (
            "data-disc Linux-only claim leaked into the meta START_HERE"
        )
        assert "RESTORE_INSTRUCTIONS.txt" not in content, (
            "META text references RESTORE_INSTRUCTIONS.txt, which is "
            "only written to data discs"
        )

        # The no-config render keeps the same structure minus the
        # config fields.
        bare = builder._render_meta_start_here(None)
        for marker in (
            ">>> Windows 10 or 11 <<<",
            ">>> macOS <<<",
            ">>> Linux <<<",
            ">>> No working computer at all <<<",
        ):
            assert marker in content, f"config variant missing {marker!r}"
            assert marker in bare, f"no-config variant missing {marker!r}"
        assert "Alice Archivist" not in bare

    def test_start_here_windows_block_warns_about_a_click(self, meta_tree):
        """#613: a click inside the console window pauses the restore
        (QuickEdit: the title starts with "Select"), and the Windows block
        of START_HERE.txt, the first thing a reader reads, said nothing.
        It now says not to click and how to go on, in both variants."""
        out, builder = meta_tree
        content = (out / "START_HERE.txt").read_text(encoding="utf-8")
        bare = builder._render_meta_start_here(None)
        for text in (content, bare):
            block = text[text.index(">>> Windows 10 or 11 <<<"):text.index(">>> macOS <<<")]
            flat = " ".join(block.split())
            assert "Do not click inside its black window: a click pauses the restore" in flat
            assert '(the title starts with "Select")' in flat
            assert "Press Esc to let it go on." in flat
            assert flat.index("restore.bat") < flat.index("Do not click")

    def test_start_here_tells_heir_what_to_do_when_blocked(self, meta_tree):
        """UX_CONCERNS 004 (#490): a quarantined macOS copy or a noexec /
        FAT copy on Linux refuses to run the binaries.  Both variants carry
        the copy-then-run workaround, using the disc's own label."""
        out, builder = meta_tree
        content = (out / "START_HERE.txt").read_text(encoding="utf-8")
        bare = builder._render_meta_start_here(None)
        # Always LCSAS_META, whatever the label_prefix (#588).
        for text, label in ((content, "LCSAS_META"), (bare, "LCSAS_META")):
            assert "IF THE COMPUTER REFUSES TO RUN IT" in text
            for cmd in (
                f"cp -R /Volumes/{label} ~/lcsas-meta",
                "xattr -dr com.apple.quarantine ~/lcsas-meta",
                f"cp -R /media/$USER/{label} ~/lcsas-meta",
                "chmod -R u+x ~/lcsas-meta/recovery/bin",
            ):
                assert cmd in text, f"missing workaround command {cmd!r}"
            # #1001: the copy is started like the disc, with no flag (a
            # copy run where it is asks for the folder too).
            lines = [line.strip() for line in text.splitlines()]
            assert lines.count("sh ~/lcsas-meta/restore.sh") == 2, text
        # The copied tree must actually hold what the commands touch.
        assert (out / "restore.sh").is_file()
        assert (out / "recovery" / "bin").is_dir()

    def test_config_summary_points_at_a_file_on_the_meta_disc(self, meta_tree):
        """#966 item 8: the META disc's CONFIG_SUMMARY.txt said "See
        RESTORE_INSTRUCTIONS.txt", a file only data discs have.  Every
        file it names is on the META disc; a data disc's still names
        RESTORE_INSTRUCTIONS.txt, which it has."""
        from lcsas.staging.metadata import HolographicInjector

        out, builder = meta_tree
        content = (out / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8")
        assert "RESTORE_INSTRUCTIONS.txt" not in content, content
        named = re.findall(r"[A-Z][A-Z0-9_]*\.txt", content)
        assert named, content
        for name in named:
            assert (out / name).is_file(), f"CONFIG_SUMMARY.txt names {name}"
        data = out.parent / "data_disc"
        data.mkdir(exist_ok=True)
        HolographicInjector(data).write_config_summary(builder._config)
        on_data = (data / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8")
        assert "See RESTORE_INSTRUCTIONS.txt instead." in on_data
        # #1032 Q7a: only the data disc lists the backup sets.
        assert "BACKUP SETS" in on_data
        assert "BACKUP SETS" not in content, content

    def test_start_here_one_linux_mount_path(self, meta_tree):
        """#966 item 8: START_HERE.txt switched between
        /media/$USER/LCSAS_META and /mnt.  Every command uses the first;
        /mnt is the one fallback, for a disc that does not open by
        itself, and says to use it in place of the first everywhere."""
        out, builder = meta_tree
        for text in ((out / "START_HERE.txt").read_text(encoding="utf-8"),
                     builder._render_meta_start_here(None)):
            flat = " ".join(text.split())
            assert "sh /mnt/" not in flat
            assert "sh /media/$USER/LCSAS_META/restore.sh" in flat
            assert ("sudo mount /dev/sr0 /mnt and then use /mnt in place of "
                    "/media/$USER/LCSAS_META in every command on this page"
                    ) in flat, flat

    def test_start_here_points_at_repairing_a_damaged_disc(self, meta_tree):
        """#966 item 8: nothing on the META disc's first page said where
        a disc that will not read is repaired."""
        out, builder = meta_tree
        restore_txt = (out / "recovery" / "docs" / "RESTORE.txt").read_text(
            encoding="utf-8")
        assert "\nREPAIRING A DAMAGED DISC\n" in restore_txt
        for text in ((out / "START_HERE.txt").read_text(encoding="utf-8"),
                     builder._render_meta_start_here(None)):
            flat = " ".join(text.split())
            assert ('"REPAIRING A DAMAGED DISC" in recovery/docs/RESTORE.txt'
                    in flat), flat

    def test_start_here_references_only_files_present(self, meta_tree):
        """Generic guard: every file START_HERE.txt names must exist on
        the built meta tree (catches the RESTORE_INSTRUCTIONS.txt class
        of dangling reference)."""
        out, _builder = meta_tree
        content = (out / "START_HERE.txt").read_text(encoding="utf-8")

        refs: set[str] = set()
        for pattern in (
            # Doc paths: recovery/docs/RESTORE.txt, docs/SHARE_FORMAT.md,
            # and bare UPPER_CASE.txt files at the disc root.
            r"(?:[A-Za-z0-9_./-]+/)?[A-Z][A-Z0-9_]*\.(?:txt|md)",
            r"(?:[A-Za-z0-9_./$-]+/)?restore\.(?:sh|bat)",
            r"combine_shares\.py",
            r"python_reader\.py",
        ):
            refs.update(re.findall(pattern, content))
        assert refs, "expected START_HERE.txt to reference on-disc files"

        missing = []
        for ref in sorted(refs):
            rel = ref.lstrip("/")
            # Mount-prefixed commands (/Volumes/<LABEL>/restore.sh,
            # /media/$USER/<LABEL>/restore.sh, /mnt/restore.sh) all
            # resolve to the disc root.
            if rel.endswith(("restore.sh", "restore.bat")):
                rel = rel.rsplit("/", 1)[-1]
            if not (out / rel).exists():
                missing.append(ref)
        assert not missing, (
            f"START_HERE.txt references files absent from the meta tree: {missing}"
        )

    def test_pages_point_at_the_newest_data_disc_not_the_split(self, meta_tree):
        """#1032 Q7a: the META disc's pages carry no split section, set
        list or share-card commands, split or not: they point at the
        highest-numbered data disc's START_HERE.txt and PASSWORD_INFO.txt,
        which have them.  What stays is archive-wide: where the password
        is kept and the technical contact.  No restore.sh flag on either
        page is one restore.sh does not accept (UX-02 contract)."""
        out, builder = meta_tree
        content = (out / "START_HERE.txt").read_text(encoding="utf-8")
        info = (out / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
        config = _survivability_config(out)
        assert config.key_split
        single_key = dataclasses.replace(config, key_split=False)
        # Split or not, the pages are the same.
        assert builder._render_meta_start_here(single_key) == content
        assert builder._render_meta_password_info(single_key) == info

        for name, text in (("START_HERE.txt", content),
                           ("PASSWORD_INFO.txt", info)):
            flat = " ".join(text.split())
            assert "SHARE CARDS" not in text, name
            assert "combine_shares.py" not in text, name
            assert "lcsas-shares" not in text, name
            assert "Backup set" not in text, name  # no set list
            assert ("Use the highest-numbered data disc you have: it "
                    "knows every backup set.") in flat, (name, text)
            assert "Check the fire safe." in text, name
        assert "START_HERE.txt at the top of that disc" in " ".join(
            content.split())
        assert "PASSWORD_INFO.txt at the top of that disc" in " ".join(
            info.split())
        assert config.technical_contact in content

        accepted = _accepted_flags()
        for name, text in (("START_HERE.txt", content),
                           ("PASSWORD_INFO.txt", info)):
            flag_refs = {
                flag
                for line in text.splitlines()
                if "restore.sh" in line
                for flag in re.findall(r"--[a-z][a-z-]*", line)
            }
            phantom = flag_refs - accepted
            assert not phantom, (
                f"META {name} tells the heir to use restore.sh flag(s) "
                f"{sorted(phantom)} that restore.sh does not accept"
            )

        # The pointer is on the no-config page too.
        bare = " ".join(builder._render_meta_start_here(None).split())
        assert ("Use the highest-numbered data disc you have: it knows "
                "every backup set.") in bare


# ── RST-04: loud failure when native zstandard is unbundleable ───


class TestZstdBundleGuard:
    """`_bundle_tools` must fail loud when native zstandard is absent.

    The native ``zstandard`` C extension is the FAST tier-3 path; the
    pure-Python decoder (lcsas.restore._zstd_pure) always ships, so the
    failure is about not silently shipping a slow-only disc when the
    owner could have had the fast path.
    """

    @staticmethod
    def _patch_heavy(monkeypatch):
        """No-op the binary/python bundling so the test stays light."""
        monkeypatch.setattr(ToolBundler, "bundle_binary", lambda self, t: None)
        monkeypatch.setattr(ToolBundler, "bundle_python", lambda self: None)

    def test_build_fails_when_zstandard_unbundleable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from lcsas.meta.builder import MetaBuildError

        self._patch_heavy(monkeypatch)
        # Pretend NOTHING is installed on the build host.
        monkeypatch.setattr(
            ToolBundler, "_find_installed_package", staticmethod(lambda name: None)
        )
        builder = MetaVolumeBuilder(tmp_path / "meta")
        with pytest.raises(MetaBuildError, match="zstandard"):
            builder._bundle_tools()

    def test_allow_no_zstd_suppresses_the_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        self._patch_heavy(monkeypatch)
        monkeypatch.setattr(
            ToolBundler, "_find_installed_package", staticmethod(lambda name: None)
        )
        builder = MetaVolumeBuilder(tmp_path / "meta", allow_no_zstd=True)
        # Should not raise; records that native zstd was not bundled.
        builder._bundle_tools()
        assert builder._native_zstd_bundled is False

    def test_volume_info_records_zstd_capability(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        self._patch_heavy(monkeypatch)
        monkeypatch.setattr(
            ToolBundler, "_find_installed_package", staticmethod(lambda name: None)
        )
        builder = MetaVolumeBuilder(tmp_path / "meta", allow_no_zstd=True)
        (tmp_path / "meta").mkdir()
        builder._bundle_tools()
        builder._write_volume_info()
        info = json.loads(
            (tmp_path / "meta" / "volume_info.json").read_text()
        )
        zstd = info["zstd_support"]
        # Pure-Python tier-3 zstd always available; native absent here.
        assert zstd["pure_python_zstd"] is True
        assert zstd["native_zstd"] is False
        assert zstd["native_zstd_arch"] is None


# ── Builder private-helper branch coverage (cycle 17) ────────────────
#
# These exercise the small error/edge branches of MetaVolumeBuilder's
# private bundling helpers directly, with crafted tmp fixtures and no
# rustic/xorriso on PATH — they pin the failure/skip paths that the
# full build() integration test never reaches.


class TestPinnedDvdisasterSourceName:
    def test_returns_none_when_manifest_absent(self, tmp_path: Path):
        # No UPSTREAM.sha256 in the recovery dir -> None (builder.py:64).
        assert pinned_dvdisaster_source_name(tmp_path) is None

    def test_skips_malformed_and_non_dvdisaster_lines(self, tmp_path: Path):
        # A comment, a blank line, a single-field (malformed) line, and a
        # valid non-dvdisaster pin -> the loop falls through to None
        # (builder.py:71 the <2-parts continue, builder.py:75 the return).
        (tmp_path / "UPSTREAM.sha256").write_text(
            "# a comment\n"
            "\n"
            "onlyonefield\n"
            "deadbeef  rustic/bin/rustic\n"
        )
        assert pinned_dvdisaster_source_name(tmp_path) is None

    def test_returns_basename_for_dvdisaster_pin(self, tmp_path: Path):
        (tmp_path / "UPSTREAM.sha256").write_text(
            "deadbeef  dvdisaster/src/dvdisaster-0.79.5.tar.bz2\n"
        )
        assert (
            pinned_dvdisaster_source_name(tmp_path)
            == "dvdisaster-0.79.5.tar.bz2"
        )


class TestGetToolVersionFailure:
    def test_unknown_when_binary_unrunnable(self, tmp_path: Path):
        # subprocess.run on a nonexistent path raises FileNotFoundError
        # (an OSError) for both --version and bare version attempts, so
        # the helper returns "unknown" (builder.py:175-177).
        assert _get_tool_version(tmp_path / "nope" / "ghost-bin") == "unknown"


class TestBuilderProperties:
    def test_output_and_project_root_properties(self, tmp_path: Path):
        b = MetaVolumeBuilder(tmp_path / "out", project_root=tmp_path)
        assert b.output_dir == tmp_path / "out"   # builder.py:1732
        assert b.project_root == tmp_path.resolve()


class TestMissingRequiredContents:
    def test_empty_output_reports_tools_dir_missing(self, tmp_path: Path):
        # tools is a directory-contract entry: an empty output tree makes
        # it (and every file entry) missing — hits the tools is_dir guard
        # (builder.py:1785) plus the file elif.
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        missing = b.missing_required_contents()
        assert "tools" in missing


class TestBundleDvdisasterSource:
    def _builder(self, tmp_path: Path, *, allow: bool) -> MetaVolumeBuilder:
        recovery = tmp_path / "recovery"
        recovery.mkdir()
        # UPSTREAM.sha256 present but with NO dvdisaster/src pin.
        (recovery / "UPSTREAM.sha256").write_text(
            "deadbeef  rustic/bin/rustic\n"
        )
        out = tmp_path / "out"
        out.mkdir()
        return MetaVolumeBuilder(
            out,
            project_root=tmp_path,
            recovery_dir=recovery,
            allow_no_dvdisaster_source=allow,
        )

    def test_returns_when_unpinned_and_allowed(self, tmp_path: Path):
        # name is None + allow flag -> silent return (builder.py:1929-1930).
        b = self._builder(tmp_path, allow=True)
        b._bundle_dvdisaster_source()  # must not raise
        assert not (tmp_path / "out" / "tools" / "src").exists()

    def test_raises_when_unpinned_and_not_allowed(self, tmp_path: Path):
        # name is None + not allowed -> MetaBuildError (builder.py:1931).
        b = self._builder(tmp_path, allow=False)
        with pytest.raises(MetaBuildError, match="no dvdisaster source"):
            b._bundle_dvdisaster_source()


class TestBundleSourceAndDocs:
    def test_bundle_source_overwrites_existing_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # project_root with a src/ dir and a top-level file item; running
        # twice exercises the rmtree-of-existing-dir branch (builder.py:1878)
        # and the file-item branch (builder.py:1889-1891).
        proj = tmp_path / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "a.py").write_text("x = 1\n")
        (proj / "afile.txt").write_text("hello\n")
        monkeypatch.setattr(_builder_mod, "_SOURCE_ITEMS", ("src", "afile.txt"))
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=proj)
        b._bundle_source()
        b._bundle_source()  # second pass hits the rmtree-existing branch
        assert (out / "lcsas" / "src" / "a.py").read_text() == "x = 1\n"
        assert (out / "lcsas" / "afile.txt").read_text() == "hello\n"

    def test_bundle_docs_overwrites_existing_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # docs/ dir copied twice -> rmtree-existing branch (builder.py:1900).
        proj = tmp_path / "proj"
        (proj / "docs").mkdir(parents=True)
        (proj / "docs" / "guide.md").write_text("# guide\n")
        monkeypatch.setattr(_builder_mod, "_DOC_ITEMS", ("docs",))
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=proj)
        b._bundle_docs()
        b._bundle_docs()
        assert (out / "source" / "docs" / "guide.md").read_text() == "# guide\n"
        assert not (out / "docs").exists()


class TestBundleRecoveryToolchainArtifacts:
    def test_returns_when_recovery_dir_absent(self, tmp_path: Path):
        # recovery_dir is not a directory -> silent return (builder.py:2053).
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(
            out, project_root=tmp_path, recovery_dir=tmp_path / "ghost"
        )
        b._bundle_recovery_toolchain_artifacts()  # must not raise
        assert not (out / "recovery").exists()

    def test_overwrites_existing_recovery_dst(self, tmp_path: Path):
        # An existing output recovery/ tree is rmtree'd then recopied
        # (builder.py:2057).
        recovery = tmp_path / "recovery"
        (recovery / "scripts").mkdir(parents=True)
        (recovery / "scripts" / "restore.sh").write_text("#!/bin/sh\n")
        out = tmp_path / "out"
        (out / "recovery").mkdir(parents=True)
        (out / "recovery" / "stale.txt").write_text("old\n")
        b = MetaVolumeBuilder(
            out, project_root=tmp_path, recovery_dir=recovery
        )
        b._bundle_recovery_toolchain_artifacts()
        # Stale file gone (tree was replaced), real script present.
        assert not (out / "recovery" / "stale.txt").exists()
        assert (out / "recovery" / "scripts" / "restore.sh").is_file()


# ── recovery/ bundling: tracked files only (#562) ────────────────────

_REAL_RECOVERY = Path(__file__).resolve().parents[2] / "recovery"
_HEX_JUNK = "0123456789abcdef0123456789abcdef01234567"
# A tracked, hex-named fixture outside fuzz/: the fallback filter must
# not mistake it for fuzzer output.
_FIXTURE_INDEX = "b847b092ac89785623bfdf15ce02ce96de3656f321b1f2d8d8b4a9c0da325962"

# Files the fixture tracks in git, as recovery/ does.  real_tree.json is a
# curated corpus input that is NOT named seed_*.
_AUTHORED = {
    "Makefile": b"all:\n",
    "VERSION": b"1.0\n",
    "scripts/restore.sh": b"#!/bin/sh\necho restore\n",
    "scripts/restore.bat": b"@echo off\r\n",
    "docs/TIERS.txt": b"tiers\n",
    "fuzz/corpus/json/seed_object": b"{}",
    "fuzz/corpus/tree/real_tree.json": b'{"nodes": []}',
    "fuzz/crashes/json/.gitkeep": b"",
    f"tests/fixtures/repo/index/{_FIXTURE_INDEX}": b"index",
}

# Untracked files a local `make audit-gate` and builds leave behind; none
# may reach the meta disc.
_JUNK = (
    f"fuzz/corpus/json/{_HEX_JUNK}",
    "fuzz/corpus/tree/deadbeefcafef00d",
    "fuzz/crashes/json/crash_0001",
    "scripts/__pycache__/helper.cpython-312.pyc",
    "build/x86_64/main.o",
)

_CURATED = (
    "fuzz/corpus/json/seed_object",
    "fuzz/corpus/tree/real_tree.json",
    "fuzz/crashes/json/.gitkeep",
    f"tests/fixtures/repo/index/{_FIXTURE_INDEX}",
)


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


# A developer's global ignore file (core.excludesFile) must not change
# what these tests see; only the repository's own .gitignore files count.
_NO_GLOBAL_EXCLUDES = ("-c", "core.excludesFile=/dev/null")


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", *_NO_GLOBAL_EXCLUDES, *args], cwd=cwd, env=_clean_git_env(),
        check=True, capture_output=True,
    )


def _make_recovery_source(root: Path) -> Path:
    """Write an authored recovery/ tree under *root*, manifests included.

    MANIFEST.sha256 follows the recovery/Makefile curation rule (every
    authored file except bin/ and the two manifests); docs/MANIFEST.sha256
    covers docs/ as the Makefile's find sweep does.
    """
    rec = root / "recovery"
    files = dict(_AUTHORED)
    # The real ignore rules, so the fixture's git sees what recovery/'s does.
    files["fuzz/.gitignore"] = (_REAL_RECOVERY / "fuzz" / ".gitignore").read_bytes()
    files[".gitignore"] = (_REAL_RECOVERY / ".gitignore").read_bytes()
    for rel, data in files.items():
        (rec / rel).parent.mkdir(parents=True, exist_ok=True)
        (rec / rel).write_bytes(data)
    (rec / "scripts" / "restore.sh").chmod(0o755)
    (rec / "docs" / "MANIFEST.sha256").write_text(
        f"{_sha256(_AUTHORED['docs/TIERS.txt'])}  ./TIERS.txt\n"
    )
    (rec / "MANIFEST.sha256").write_text("".join(
        f"{_sha256(data)}  ./{rel}\n" for rel, data in sorted(files.items())
    ))
    from tests.unit.test_meta_root_manifest_1074 import (
        SHORT_ARCH,
        minimal_header,
    )

    # The committed tier-1 programs; a strict verify reads their headers
    # (#1074).
    for short, target in SHORT_ARCH.items():
        exe = ".exe" if "windows" in target else ""
        (rec / "bin" / short).mkdir(parents=True)
        for name in ("lcsas-restore", "lcsas-shares", "lcsas-ecc"):
            (rec / "bin" / short / f"{name}{exe}").write_bytes(
                minimal_header(target) + name.encode())
    return rec


def _add_untracked(rec: Path) -> None:
    """Drop the junk, a stray note, and an untracked file under bin/."""
    for rel in (*_JUNK, "notes.txt", "bin/x86_64/untracked-helper"):
        (rec / rel).parent.mkdir(parents=True, exist_ok=True)
        (rec / rel).write_bytes(b"untracked\n")


def _stub_required_contents(out: Path) -> None:
    """Lay down the required meta disc files the build did not: those
    outside recovery/, and the upstream programs under recovery/bin/."""
    from lcsas.meta.required_contents import required_meta_paths

    for rel in required_meta_paths():
        path = out / rel
        if rel == "tools":
            path.mkdir(parents=True, exist_ok=True)
        elif not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"contract-stub\n")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
class TestRecoveryBundleTrackedOnly:
    """Issue #562: a meta build from a checkout with fuzzer output in
    recovery/fuzz/corpus/ must not carry it, and must pass a strict
    verify."""

    def test_git_checkout_bundles_only_tracked_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        from lcsas.cli.main import main

        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "no-cache"))
        proj = tmp_path / "proj"
        rec = _make_recovery_source(proj)
        _git("init", "-q", cwd=proj)
        _git("add", "-A", cwd=proj)
        _add_untracked(rec)

        out = tmp_path / "meta"
        b = MetaVolumeBuilder(out, project_root=proj, recovery_dir=rec)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_recovery_toolchain_artifacts()
        assert "cannot list the tracked files" not in caplog.text

        bundled = out / "recovery"
        for rel in (*_JUNK, "notes.txt"):
            assert not (bundled / rel).exists(), f"untracked {rel} bundled"
        for rel in _CURATED:
            assert (bundled / rel).is_file(), f"tracked {rel} not bundled"
        assert (bundled / "docs" / "MANIFEST.sha256").is_file()
        # The tracked script keeps its exec bit (copy2, not a bare copy).
        assert os.access(bundled / "scripts" / "restore.sh", os.X_OK)
        # bin/ too: the committed programs, under their rust triple only
        # (#1228), and no untracked file (#1223).
        from lcsas.meta.required_contents import APPROVED_TARGETS
        assert {p.name for p in (bundled / "bin").iterdir()} == set(
            APPROVED_TARGETS)
        assert (bundled / "bin" / "x86_64-unknown-linux-musl"
                / "lcsas-restore").is_file()
        assert not list(bundled.rglob("untracked-helper"))

        assert b.unlisted_recovery_files() == []
        _stub_required_contents(out)
        b._regenerate_recovery_manifest(bundled)
        # #1074: the disc root's manifest, as build() writes it last.
        from lcsas.meta.builder import ROOT_MANIFEST, root_manifest
        (out / ROOT_MANIFEST).write_text(root_manifest(out))
        caplog.clear()
        assert main(["meta", "verify", str(out), "--strict"]) == 0, caplog.text
        assert "EXTRA" not in caplog.text

    def test_an_untracked_tier1_program_is_not_bundled(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ):
        """#1223: a program built by hand under an approved name is not
        the committed one; it stays off the disc and is named."""
        proj = tmp_path / "proj"
        rec = _make_recovery_source(proj)
        _git("init", "-q", cwd=proj)
        _git("add", "-A", cwd=proj)
        _git("rm", "-q", "--cached", "recovery/bin/armv7/lcsas-ecc",
             cwd=proj)
        dst = tmp_path / "meta" / "recovery"
        dst.mkdir(parents=True)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            MetaVolumeBuilder(
                tmp_path / "meta", project_root=proj, recovery_dir=rec,
            )._bundle_tier1_binaries(dst)
        armv7 = dst / "bin" / "armv7-unknown-linux-gnueabihf"
        assert (armv7 / "lcsas-restore").is_file()
        assert not (armv7 / "lcsas-ecc").exists()
        assert "recovery/bin/armv7/lcsas-ecc" in caplog.text

    def test_a_changed_tier1_program_is_named(self, tmp_path: Path):
        """#1223: what bin-parity compared is the commit, so any
        difference from it is reported, staged or not."""
        proj = tmp_path / "proj"
        rec = _make_recovery_source(proj)
        b = MetaVolumeBuilder(tmp_path / "meta", project_root=proj,
                              recovery_dir=rec)
        _git("init", "-q", cwd=proj)
        _git("add", "-A", cwd=proj)
        _git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "commit", "-q", "-m", "x", cwd=proj)
        assert b.changed_tier1_binaries() == []
        (rec / "docs" / "TIERS.txt").write_text("edited\n")
        (rec / "bin" / "x86_64" / "notes").write_text("untracked\n")
        assert b.changed_tier1_binaries() == []
        (rec / "bin" / "x86_64" / "lcsas-restore").write_bytes(b"rebuilt")
        (rec / "bin" / "aarch64" / "lcsas-ecc").unlink()
        _git("add", "recovery/bin/x86_64/lcsas-restore", cwd=proj)
        assert b.changed_tier1_binaries() == [
            "recovery/bin/aarch64/lcsas-ecc",
            "recovery/bin/x86_64/lcsas-restore",
        ]

    def test_outside_git_no_program_is_called_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        rec = _make_recovery_source(tmp_path / "proj")
        assert MetaVolumeBuilder(
            tmp_path / "meta", recovery_dir=rec,
        ).changed_tier1_binaries() == []

    def test_outside_git_skips_fuzzer_output_and_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "no-cache"))
        # Keep git from finding any git repository above the fixture.
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        proj = tmp_path / "proj"
        rec = _make_recovery_source(proj)
        _add_untracked(rec)

        out = tmp_path / "meta"
        b = MetaVolumeBuilder(out, project_root=proj, recovery_dir=rec)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_recovery_toolchain_artifacts()
        assert "cannot list the tracked files" in caplog.text
        assert "Any other file there goes on the disc" in caplog.text

        bundled = out / "recovery"
        for rel in _JUNK:
            assert not (bundled / rel).exists(), f"{rel} bundled"
        for rel in _CURATED:
            assert (bundled / rel).is_file(), f"curated {rel} dropped"
        # Without git, a stray file that is not known debris still goes on
        # the disc, and the manifests computed from the tree list it
        # (#894); the warning above is all that names it.
        assert (bundled / "notes.txt").is_file()
        assert "./notes.txt" in (bundled / "MANIFEST.sha256").read_text()
        assert b.unlisted_recovery_files() == []

    def test_unlisted_recovery_files_empty_without_manifest(
        self, tmp_path: Path,
    ):
        out = tmp_path / "meta"
        (out / "recovery").mkdir(parents=True)
        (out / "recovery" / "stray.txt").write_text("x\n")
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        assert b.unlisted_recovery_files() == []

    def test_fallback_filter_matches_fuzz_gitignore(self):
        """The fallback's fuzzer-output rule must agree with git's reading
        of recovery/fuzz/.gitignore, and drop no tracked file."""
        from pathlib import PurePosixPath

        tracked, why = _builder_mod._git_tracked_files(_REAL_RECOVERY)
        if tracked is None:
            pytest.skip(f"recovery/ is not a git checkout: {why}")
        dropped = [
            rel for rel in tracked
            if _builder_mod._is_fuzz_output(PurePosixPath(rel))
        ]
        assert not dropped, f"fallback would drop tracked files: {dropped}"

        for rel in (
            f"fuzz/corpus/json/{_HEX_JUNK}",
            "fuzz/corpus/zstd/0a1b2c3d",
            "fuzz/corpus/tree/deadbee",          # only 7 hex digits
            "fuzz/corpus/json/seed_object",
            "fuzz/corpus/tree/real_tree.json",
            "fuzz/corpus/rs03/bare_header.bin",
            "fuzz/crashes/json/crash_0001",
            "fuzz/crashes/json/a1",
            "fuzz/crashes/json/.gitkeep",
            f"tests/fixtures/repo/index/{_FIXTURE_INDEX}",
        ):
            proc = subprocess.run(
                ["git", "-C", str(_REAL_RECOVERY), *_NO_GLOBAL_EXCLUDES,
                 "check-ignore", "--no-index", "-q", rel],
                env=_clean_git_env(), capture_output=True, check=False,
            )
            assert proc.returncode in (0, 1), proc.stderr
            git_ignores = proc.returncode == 0
            ours = _builder_mod._is_fuzz_output(PurePosixPath(rel))
            assert ours == git_ignores, (
                f"{rel}: git ignores={git_ignores}, fallback skips={ours}"
            )


def _make_src_and_docs(proj: Path) -> None:
    """A project root's src/ and docs/, with one dev-only doc."""
    for rel, text in (
        ("src/lcsas/__init__.py", "x = 1\n"),
        ("docs/guide.md", "# Guide\n"),
        ("docs/development/recovery/AUDIT_NOTES.md", "dev only\n"),
    ):
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(text)


def _add_untracked_src_and_docs(proj: Path) -> None:
    (proj / "src" / "lcsas" / "scratch.py").write_text("stray = 1\n")
    (proj / "docs" / "private-notes.md").write_text("stray\n")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
class TestSourceAndDocsTrackedOnly:
    """security-10 (#1223): src/ and docs/ go on the META disc as
    recovery/ does, git-tracked files only; an untracked file in the work
    tree stays off the disc."""

    def test_git_checkout_bundles_only_tracked_src_and_docs(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ):
        proj = tmp_path / "proj"
        _make_src_and_docs(proj)
        _git("init", "-q", cwd=proj)
        _git("add", "-A", cwd=proj)
        _add_untracked_src_and_docs(proj)

        out = tmp_path / "meta"
        b = MetaVolumeBuilder(out, project_root=proj)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_source()
            b._bundle_docs()
        assert "git cannot say which files" not in caplog.text

        assert (out / "lcsas" / "src" / "lcsas" / "__init__.py").is_file()
        assert (out / "source" / "docs" / "guide.md").is_file()
        assert not (out / "lcsas" / "src" / "lcsas" / "scratch.py").exists()
        assert not (out / "source" / "docs" / "private-notes.md").exists()
        # Tracked, but dev-only (#724): stays off the disc too.
        assert not (out / "source" / "docs" / "development").exists()

    def test_outside_git_copies_the_tree_and_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        proj = tmp_path / "proj"
        _make_src_and_docs(proj)
        _add_untracked_src_and_docs(proj)

        out = tmp_path / "meta"
        b = MetaVolumeBuilder(out, project_root=proj)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_source()
            b._bundle_docs()
        assert "git cannot say which files" in caplog.text
        # Without git there is no telling: the stray files go on.
        assert (out / "lcsas" / "src" / "lcsas" / "scratch.py").is_file()
        assert (out / "source" / "docs" / "private-notes.md").is_file()
        # The whole-tree copy leaves an empty development/ behind, as it
        # did before; the dev-only folder itself stays off.
        assert not (
            out / "source" / "docs" / "development" / "recovery"
        ).exists()


def test_meta_build_warns_about_files_the_manifest_omits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Issue #562 option 3: `meta build` names the files a strict verify
    would call EXTRA, at build time."""
    from lcsas.cli.main import main

    def fake_build(self: MetaVolumeBuilder) -> Path:
        rec = self.output_dir / "recovery"
        rec.mkdir(parents=True)
        version = b"1.0\n"
        (rec / "VERSION").write_bytes(version)
        (rec / "stowaway.txt").write_bytes(b"x\n")
        (rec / "MANIFEST.sha256").write_text(f"{_sha256(version)}  ./VERSION\n")
        return self.output_dir

    monkeypatch.setattr(MetaVolumeBuilder, "build", fake_build)
    monkeypatch.setattr(
        MetaVolumeBuilder, "missing_required_contents", lambda self: [],
    )
    monkeypatch.setattr(
        MetaVolumeBuilder, "missing_recommended_contents", lambda self: [],
    )
    caplog.clear()
    assert main(["meta", "build", "--output", str(tmp_path / "meta")]) == 0
    assert "does not list" in caplog.text
    assert "stowaway.txt" in caplog.text


class TestRegenerateRecoveryManifestFromTree:
    def test_old_rows_and_comments_give_way_to_the_tree(self, tmp_path: Path):
        # #894: the manifest is computed from the files in the tree, so a
        # comment, a row for a file not there and a stale ./bin/ row are
        # all gone, and every file there has its row.
        out = tmp_path / "out"
        recovery_dst = out / "recovery"
        (recovery_dst / "bin" / "x86_64").mkdir(parents=True)
        (recovery_dst / "bin" / "x86_64" / "lcsas-restore").write_bytes(b"ELF")
        (recovery_dst / "scripts").mkdir()
        (recovery_dst / "scripts" / "restore.sh").write_bytes(b"#!/bin/sh\n")
        (recovery_dst / "MANIFEST.sha256").write_text(
            "# recovery manifest\n"
            "abc123  ./scripts/gone.sh\n"
            "stale99  ./bin/x86_64/old-binary\n"
        )
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        b._regenerate_recovery_manifest(recovery_dst)
        script_sha = _sha256(b"#!/bin/sh\n")
        assert (recovery_dst / "MANIFEST.sha256").read_text() == (
            f"{script_sha}  ./scripts/restore.sh\n"
            f"{_sha256(b'ELF')}  ./bin/x86_64/lcsas-restore\n"
        )

    def test_docs_manifest_lists_docs_relative_paths(self, tmp_path: Path):
        out = tmp_path / "out"
        docs = out / "recovery" / "docs"
        (docs / "sub").mkdir(parents=True)
        (docs / "RESTORE.txt").write_bytes(b"read me\n")
        (docs / "sub" / "b.txt").write_bytes(b"b\n")
        (docs / "MANIFEST.sha256").write_text("stale  ./gone.txt\n")
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        b._regenerate_recovery_manifest(out / "recovery")
        recover_sha, b_sha = _sha256(b"read me\n"), _sha256(b"b\n")
        assert (docs / "MANIFEST.sha256").read_text() == (
            f"{recover_sha}  ./RESTORE.txt\n"
            f"{b_sha}  ./sub/b.txt\n"
        )
        top = (out / "recovery" / "MANIFEST.sha256").read_text()
        assert "./docs/RESTORE.txt" in top
        assert "MANIFEST.sha256" not in top

    def test_rows_sort_as_c_locale_sort_does(self, tmp_path: Path):
        # Source rows sort by whole path ("a-b/x" before "a/x", as
        # LC_ALL=C sort does); bin/ rows come after them, folder by folder.
        out = tmp_path / "out"
        rec = out / "recovery"
        for rel in ("a/x", "a-b/x", "Z", "bin/t-1/f", "bin/t/f"):
            (rec / rel).parent.mkdir(parents=True, exist_ok=True)
            (rec / rel).write_bytes(rel.encode())
        MetaVolumeBuilder(out, project_root=tmp_path)._regenerate_recovery_manifest(rec)
        listed = [
            ln.split("  ", 1)[1]
            for ln in (rec / "MANIFEST.sha256").read_text().splitlines()
        ]
        assert listed == ["./Z", "./a-b/x", "./a/x", "./bin/t/f", "./bin/t-1/f"]


class TestBundleMetadata:
    def test_returns_when_catalog_absent(self, tmp_path: Path):
        # catalog_db_path set but the file does not exist -> return
        # (builder.py:2369).
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(
            out, project_root=tmp_path, catalog_db_path=tmp_path / "ghost.db"
        )
        b._bundle_metadata()  # must not raise
        assert not (out / "metadata").exists()

    def test_copies_per_repo_rustic_metadata(self, tmp_path: Path):
        # A catalog with one repository whose mirror has config/keys
        # files and an index/ dir -> the copy loop runs (builder.py:2385-2396).
        mirror = tmp_path / "mirror" / "family"
        mirror.mkdir(parents=True)
        (mirror / "config").write_text("repo-config\n")
        (mirror / "keys").write_text("key-material\n")
        (mirror / "index").mkdir()
        (mirror / "index" / IDX0).write_text("idx\n")
        # snapshots intentionally absent -> exercises the skip path too.

        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)"
        )
        conn.execute(
            "INSERT INTO repositories VALUES (?, ?)",
            ("family", str(mirror)),
        )
        # A second repo whose mirror_path is not a directory -> skipped
        # (builder.py:2387), proving a stale catalog row can't crash the
        # bundle.
        conn.execute(
            "INSERT INTO repositories VALUES (?, ?)",
            ("gone", str(tmp_path / "no-such-mirror")),
        )
        conn.commit()
        conn.close()

        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(
            out, project_root=tmp_path, catalog_db_path=db
        )
        b._bundle_metadata()
        repo_dst = out / "metadata" / "family"
        assert (repo_dst / "config").read_text() == "repo-config\n"
        assert (repo_dst / "keys").read_text() == "key-material\n"
        assert (repo_dst / "index" / IDX0).read_text() == "idx\n"
        assert not (repo_dst / "snapshots").exists()

    # ── #435: an unreachable mirror is skipped, but never silently ──

    def _two_repo_catalog(self, tmp_path: Path) -> tuple[Path, Path]:
        """A catalog with one reachable repo ('family') and one absent ('gone')."""
        mirror = tmp_path / "mirror" / "family"
        (mirror / "keys").mkdir(parents=True)
        (mirror / "keys" / K0).write_text("key-material\n")
        (mirror / "config").write_text("repo-config\n")

        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)"
        )
        conn.execute(
            "INSERT INTO repositories VALUES (?, ?)", ("family", str(mirror))
        )
        conn.execute(
            "INSERT INTO repositories VALUES (?, ?)",
            ("gone", str(tmp_path / "no-such-mirror")),
        )
        conn.commit()
        conn.close()
        return db, mirror

    def test_unreachable_mirror_warns_and_others_still_bundle(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """AC 1+4: the skip names the repo AND the path, and does not stop
        the reachable repo from getting its keys."""
        db, _mirror = self._two_repo_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_metadata()

        warning = "\n".join(
            r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING
        )
        assert "gone" in warning
        assert str(tmp_path / "no-such-mirror") in warning
        # The reachable repo is unaffected by its neighbour's absence.
        assert (out / "metadata" / "family" / "keys" / K0).is_file()
        assert not (out / "metadata" / "gone").exists()

    def test_metadata_results_report_both_outcomes(self, tmp_path: Path):
        """AC 2: the build can state which repos got their keys."""
        db, mirror = self._two_repo_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()

        by_id = {r.repo_id: r for r in b.metadata_results}
        assert set(by_id) == {"family", "gone"}
        assert by_id["family"].bundled is True
        assert "keys" in by_id["family"].parts
        assert by_id["gone"].bundled is False
        assert by_id["gone"].detail
        assert by_id["gone"].mirror_path == str(tmp_path / "no-such-mirror")

    def test_volume_info_records_unbundled_repos(self, tmp_path: Path):
        """AC 2: the record survives onto the disc, not just into the log."""
        db, _mirror = self._two_repo_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()
        b._write_volume_info()

        info = json.loads((out / "volume_info.json").read_text())
        assert [e["repo_id"] for e in info["repo_metadata"]["bundled"]] == [
            "family"
        ]
        not_bundled = info["repo_metadata"]["not_bundled"]
        assert [e["repo_id"] for e in not_bundled] == ["gone"]
        assert not_bundled[0]["reason"]
        # #1201: the building computer's paths stay off discs (#958);
        # the log and the build summary name the mirror for the owner.
        assert "mirror_path" not in not_bundled[0]
        assert str(tmp_path / "no-such-mirror") not in (
            out / "volume_info.json").read_text()

    def test_null_mirror_path_is_skipped_not_fatal(self, tmp_path: Path):
        """A NULL mirror_path column would raise TypeError in Path()."""
        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)"
        )
        conn.execute("INSERT INTO repositories VALUES (?, ?)", ("null", None))
        conn.commit()
        conn.close()

        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()  # must not raise
        assert [r.bundled for r in b.metadata_results] == [False]

    def test_results_reset_between_runs(self, tmp_path: Path):
        """Two builds on one builder must not accumulate stale rows."""
        db, _mirror = self._two_repo_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()
        b._bundle_metadata()
        assert len(b.metadata_results) == 2

    # ── #437: the two facts the key gate needs ────────────────────

    def _gate_catalog(
        self, tmp_path: Path, *, retired: bool = False,
        volume_status: str = "BURNED", link: bool = True,
    ) -> Path:
        """A real (schema-current) catalog: repo 'family', mirror absent."""
        from lcsas.db.connection import get_connection
        from lcsas.db.packs import register_pack
        from lcsas.db.repos import register_repo, set_repo_status
        from lcsas.db.schema import create_all
        from lcsas.db.volume_packs import bulk_link_packs
        from lcsas.db.volumes import create_volume

        db = tmp_path / "gate.db"
        conn = get_connection(db)
        create_all(conn)
        register_repo(conn, "family", "Family", str(tmp_path / "no-mirror"))
        pack = register_pack(
            conn, sha256="e" * 64, size_bytes=512, repo_id="family"
        )
        vol = create_volume(
            conn, label="V9", uuid="u-9", media_type="BD25",
            capacity_bytes=25_000_000_000, status=volume_status,
        )
        if link:
            bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
        if retired:
            set_repo_status(conn, "family", "retired")
        conn.commit()
        conn.close()
        return db

    def _only_result(self, tmp_path: Path, db: Path):
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()
        results = b.metadata_results
        assert len(results) == 1
        return results[0]

    def test_reports_packs_on_discs(self, tmp_path: Path):
        r = self._only_result(tmp_path, self._gate_catalog(tmp_path))
        assert r.bundled is False
        assert r.retired is False
        assert r.packs_on_discs == 1

    def test_reports_retired(self, tmp_path: Path):
        r = self._only_result(
            tmp_path, self._gate_catalog(tmp_path, retired=True)
        )
        assert r.retired is True

    def test_destroyed_volumes_do_not_count(self, tmp_path: Path):
        """Same filter as the tier-1 C reader's frozen surface."""
        r = self._only_result(
            tmp_path, self._gate_catalog(tmp_path, volume_status="DESTROYED")
        )
        assert r.packs_on_discs == 0

    def test_unlinked_packs_do_not_count(self, tmp_path: Path):
        """A pack registered but never burned is not on a disc."""
        r = self._only_result(
            tmp_path, self._gate_catalog(tmp_path, link=False)
        )
        assert r.packs_on_discs == 0

    def test_tolerates_a_pre_v10_catalog_with_no_status_column(
        self, tmp_path: Path
    ):
        """Disc-borne and legacy catalogs are never migrated in place, so
        the status probe must default rather than let the query raise."""
        db, _mirror = self._two_repo_catalog(tmp_path)  # repositories only
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()  # must not raise
        assert all(r.retired is False for r in b.metadata_results)

    def test_tolerates_a_catalog_with_no_pack_tables(self, tmp_path: Path):
        """A catalog oddity must never block a meta disc build: a minimal
        catalog carrying `repositories` alone yields 0, not an exception."""
        db, _mirror = self._two_repo_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()  # must not raise
        assert all(r.packs_on_discs == 0 for r in b.metadata_results)

    def test_volume_info_records_acknowledgement(self, tmp_path: Path):
        db = self._gate_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(
            out, project_root=tmp_path, catalog_db_path=db,
            allow_missing_metadata=True,
        )
        b._bundle_metadata()
        b._write_volume_info()
        info = json.loads((out / "volume_info.json").read_text())
        assert info["repo_metadata"]["acknowledged"] is True
        entry = info["repo_metadata"]["not_bundled"][0]
        assert entry["packs_on_discs"] == 1
        assert entry["retired"] is False

    def test_volume_info_acknowledged_defaults_false(self, tmp_path: Path):
        db = self._gate_catalog(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        b._bundle_metadata()
        b._write_volume_info()
        info = json.loads((out / "volume_info.json").read_text())
        assert info["repo_metadata"]["acknowledged"] is False


class TestBoundedMirrorProbe:
    """#435: the reachability probe is bounded, so a hung mount cannot
    stall `meta build` forever (the same failure mode as #427)."""

    def test_answers_true_and_false(self, tmp_path: Path):
        assert _is_dir_bounded(tmp_path) is True
        assert _is_dir_bounded(tmp_path / "nope") is False
        f = tmp_path / "file"
        f.write_text("x")
        assert _is_dir_bounded(f) is False

    def test_returns_none_when_probe_blocks(self, tmp_path: Path):
        """A stat() that never returns (stale mount) yields None inside the
        bound rather than blocking the build."""

        class _BlockingPath:
            def is_dir(self) -> bool:
                time.sleep(30)
                return True

        start = time.monotonic()
        result = _is_dir_bounded(_BlockingPath(), timeout=0.2)  # type: ignore[arg-type]
        elapsed = time.monotonic() - start
        assert result is None
        assert elapsed < 5, f"probe was not bounded: {elapsed:.1f}s"

    @pytest.mark.skipif(
        not Path("/proc/self/fd").is_dir(), reason="needs /proc"
    )
    def test_probe_runs_detached_in_a_child_process(self, tmp_path: Path):
        """Pins the two properties that make an abandoned probe harmless,
        both learned the hard way against a real hung FUSE mount:

        * it runs in a **child process**, not a thread — a daemon thread
          blocked in stat() never reaches a GIL checkpoint, so CPython 3.12
          cannot finalize and the hang merely moves to process exit;
        * its **stdio is detached** — an abandoned child holding the write
          end of our stdout keeps any downstream pipe (`| tee`, CI log
          capture) waiting for EOF long after the build has finished.
        """
        evidence = tmp_path / "probe-evidence.json"

        class _ReportingPath:
            def is_dir(self) -> bool:  # runs inside the forked child
                evidence.write_text(json.dumps({
                    "pid": os.getpid(),
                    "stdout": os.readlink("/proc/self/fd/1"),
                    "stderr": os.readlink("/proc/self/fd/2"),
                }))
                return True

        assert _is_dir_bounded(_ReportingPath(), timeout=10) is True  # type: ignore[arg-type]
        seen = json.loads(evidence.read_text())
        assert seen["pid"] != os.getpid(), "probe ran in this process"
        assert seen["stdout"] == os.devnull
        assert seen["stderr"] == os.devnull

    def test_process_can_still_exit_after_an_abandoned_probe(self):
        """An abandoned probe must not extend the interpreter's life.

        (Cheap behavioural companion to the test above: a blocking probe
        that IS killable is reaped here.  The uninterruptible case — a
        stat() the kernel will not abort — cannot be produced without a
        FUSE mount, so it lives in the manual validation recorded on #435,
        not in this tier.)
        """
        snippet = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2] / 'src')!r})\n"
            "from lcsas.meta.builder import _is_dir_bounded\n"
            "class P:\n"
            "    def is_dir(self):\n"
            "        time.sleep(300)\n"
            "print(_is_dir_bounded(P(), timeout=0.2))\n"
        )
        start = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True, text=True, timeout=30,
        )
        elapsed = time.monotonic() - start
        assert proc.stdout.strip() == "None", proc.stderr
        assert elapsed < 15, f"interpreter did not exit promptly: {elapsed:.1f}s"

    def test_oserror_is_unreachable_not_a_traceback(self, tmp_path: Path):
        """ESTALE is not in pathlib's ignored-errno set, so is_dir() can
        raise; that means 'cannot read', same decision as False."""

        class _StalePath:
            def is_dir(self) -> bool:
                raise OSError(116, "Stale file handle")

        assert _is_dir_bounded(_StalePath(), timeout=5) is False  # type: ignore[arg-type]

    def test_hung_mirror_is_skipped_with_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """AC 3, end to end: a mirror whose probe never answers is reported
        as unbundled instead of hanging the build."""
        db = tmp_path / "catalog.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)"
        )
        conn.execute(
            "INSERT INTO repositories VALUES (?, ?)",
            ("stale", str(tmp_path / "hung-mount")),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(
            _builder_mod, "_is_dir_bounded", lambda *_a, **_k: None
        )
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
        with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
            b._bundle_metadata()
        assert [r.bundled for r in b.metadata_results] == [False]
        assert "stale" in caplog.text
        assert not (out / "metadata" / "stale").exists()


class TestWriteRestoreScriptFallback:
    def test_no_recovery_driver_fails_loud(self, tmp_path: Path):
        # No recovery/scripts/restore.sh in the output: there is no
        # legacy fallback any more (#689); the builder raises and writes
        # no restore.sh.
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        with pytest.raises(MetaBuildError, match="restore driver"):
            b._write_restore_script()
        assert not (out / "restore.sh").exists()

    def test_build_sha_unknown_when_git_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # A bundled recovery driver is present, but git rev-parse raises ->
        # the SHA falls back to "unknown" (builder.py:2429-2430).
        out = tmp_path / "out"
        (out / "recovery" / "scripts").mkdir(parents=True)
        (out / "recovery" / "scripts" / "restore.sh").write_text(
            "#!/bin/sh\n# build @@BUILD_SHA@@ @@BUILD_DATE@@\n"
        )

        def _boom(*_a, **_k):
            raise OSError("git unavailable")

        monkeypatch.setattr(subprocess, "check_output", _boom)
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        b._write_restore_script()
        text = (out / "restore.sh").read_text()
        assert "unknown" in text                  # SHA placeholder filled
        assert "@@BUILD_SHA@@" not in text         # placeholder replaced


class TestBundleUpstreamBinariesStaging:
    def test_returns_when_cache_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "ghost"))
        out = tmp_path / "out"
        out.mkdir()
        b = MetaVolumeBuilder(out, project_root=tmp_path)
        b._bundle_upstream_binaries(out / "recovery")  # cache missing -> noop
        assert not (out / "recovery" / "bin").exists()

    def test_stages_stock_restic_per_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Stock restic is bundled per-target so the standard-tools tier works
        # offline: the pinned restic/<target>/*.bz2 (or the Windows .zip)
        # -> the builder stages it to recovery/bin/<target>/restic[.exe].
        cache = tmp_path / "cache"
        pins = tmp_path / "pins"
        unix_target = "x86_64-unknown-linux-musl"
        win_target = "x86_64-pc-windows-gnu"
        for target in (unix_target, win_target):
            add_upstream(cache, pins, target,
                         rustic=False, python=False, restic=True)

        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
        out = tmp_path / "out"
        recovery_dst = out / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(out, project_root=tmp_path, recovery_dir=pins)
        b._bundle_upstream_binaries(recovery_dst)

        unix_bin = recovery_dst / "bin" / unix_target / "restic"
        win_bin = recovery_dst / "bin" / win_target / "restic.exe"
        assert unix_bin.is_file(), "stock restic not staged for the unix target"
        assert win_bin.is_file(), "stock restic.exe not staged for the windows target"
        assert os.access(unix_bin, os.X_OK), "staged restic is not executable"
        # restic is kept under its own name, distinct from rustic-static.
        assert unix_bin.read_bytes() == b"\x7fELF fake restic"
        assert win_bin.read_bytes() == b"MZ fake restic"

    def test_stages_linux_tree_and_windows_flat_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Pin and cache two python archives:
        #  * a Linux one holding the usual python/ tree,
        #  * a Windows one with a flat install (python.exe at the top, no
        #    python/ prefix): all of it lands under bin/<target>/python/.
        # The Windows one is pinned under the MSVC triple exactly as the
        # real fetch does (PBS ships no windows-gnu python); the builder's
        # PYTHON_TRIPLE_OVERRIDE remaps the gnu target's lookup (#404).
        cache = tmp_path / "cache"
        pins = tmp_path / "pins"
        add_upstream(cache, pins, "x86_64-unknown-linux-musl", rustic=False)
        add_upstream(cache, pins, "x86_64-pc-windows-gnu", rustic=False,
                     python_flat=True)
        win = cache / "python" / "x86_64-pc-windows-msvc"
        # Files beside the archive that no archive holds stay off the disc.
        (win / "vcruntime.dll").write_bytes(b"\x00")
        (win / ".extracted").write_text("marker\n")

        monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
        out = tmp_path / "out"
        recovery_dst = out / "recovery"
        recovery_dst.mkdir(parents=True)
        b = MetaVolumeBuilder(out, project_root=tmp_path, recovery_dir=pins)

        b._bundle_upstream_binaries(recovery_dst)
        b._bundle_upstream_binaries(recovery_dst)  # re-run -> rmtree branches

        lin_dst = recovery_dst / "bin" / "x86_64-unknown-linux-musl" / "python"
        assert (lin_dst / "bin" / "python3").is_file()

        win_dst = recovery_dst / "bin" / "x86_64-pc-windows-gnu" / "python"
        assert (win_dst / "python.exe").is_file()
        assert (win_dst / "Lib" / "os.py").is_file()
        # Only what the archive holds: no stray cache file, no tarball,
        # no extraction marker.
        assert sorted(
            p.relative_to(win_dst).as_posix() for p in win_dst.rglob("*")
        ) == ["Lib", "Lib/os.py", "python.exe"]


# ── ToolBundler edge-branch coverage (cycle 19) ──────────────────────


class TestBundlerEdgeBranches:
    def test_get_shared_libs_bare_absolute_path_lib(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # ldd output where a bundleable lib appears as a BARE absolute path
        # (no "=>", like the loader line) -> the elif branch appends it
        # (bundler.py:87-90).  The real loader is glibc-filtered, so this
        # path only fires for a synthetic non-glibc bare-path entry.
        from lcsas.meta import bundler as _bnd

        fake_so = tmp_path / "libwidget.so.1"
        fake_so.write_bytes(b"\x7fELF")

        class _Result:
            stdout = f"\t{fake_so} (0x00007f0000000000)\n"

        monkeypatch.setattr(_bnd.subprocess, "run", lambda *a, **k: _Result())
        libs = get_shared_libs(tmp_path / "anybin")
        assert fake_so.resolve() in libs

    def test_get_python_paths_sysconfig_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # base_prefix with no lib/<ver>/os.py -> fall through to the
        # sysconfig stdlib path (bundler.py:114-120).
        from lcsas.meta import bundler as _bnd

        monkeypatch.setattr(
            _bnd.sys, "base_prefix", "/nonexistent-prefix-xyz"
        )
        _exe, stdlib = get_python_paths()
        assert (stdlib / "os.py").is_file()

    def test_find_installed_package_single_file_module(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # A bundleable name that imports to a single-file MODULE (has
        # __file__, no __path__) -> returns its parent (bundler.py:338-339).
        name = sorted(ToolBundler._BUNDLEABLE_PACKAGES)[0]
        fake = _types.ModuleType(name)
        fake.__file__ = "/tmp/fake_pkg/mod.py"  # no __path__
        monkeypatch.setattr(_importlib, "import_module", lambda _n: fake)
        assert ToolBundler._find_installed_package(name) == Path("/tmp/fake_pkg")

    def test_find_installed_package_no_path_no_file(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # Module with neither __path__ nor __file__ -> None (bundler.py:341).
        name = sorted(ToolBundler._BUNDLEABLE_PACKAGES)[0]
        fake = _types.ModuleType(name)
        fake.__dict__.pop("__file__", None)
        monkeypatch.setattr(_importlib, "import_module", lambda _n: fake)
        assert ToolBundler._find_installed_package(name) is None

    def test_find_installed_package_rejects_unlisted(self):
        with pytest.raises(ValueError, match="not in the allowed bundle list"):
            ToolBundler._find_installed_package("requests")


def test_meta_label_is_lcsas_meta_whatever_the_prefix(tmp_path):
    """#588: with label_prefix = "DRILL" the estate card and the meta
    disc's START_HERE.txt must name only LCSAS_META for the meta disc."""
    import re
    from dataclasses import replace

    from lcsas.cli.main import _estate_card_text

    config = replace(_survivability_config(tmp_path), label_prefix="DRILL")
    start_here = MetaVolumeBuilder(
        tmp_path / "meta", config=config,
    )._render_meta_start_here(config)
    card = _estate_card_text(
        owner="O", description="D", technical_contact="T",
        repositories=["family"], key_storage_hints="H",
        key_split=True, key_threshold=2, key_shares=5,
        label_prefix="DRILL", disc_count=2, card_date="2026-11-03",
    )
    for text in (start_here, card):
        labels = set(re.findall(r"\b[A-Z0-9]+_META\b", text))
        assert labels == {"LCSAS_META"}, labels
    assert "labeled DRILL_*" in card  # data discs keep the prefix
