"""test_meta_dev_docs_off_disc.py -- developer-process records stay off the meta disc (#724).

FAILURE MODE CAUGHT
-------------------
recovery/docs/ held nine developer-process records (audit ledgers, a
Windows design plan, the owner's readiness checklist, two redirect stubs)
next to RESTORE.txt.  Every meta disc burned them, so a non-technical heir
browsing the disc met hundreds of lines of developer noise.

recovery/ also held CLAUDE.md and four fault-injection and benchmark
tools, and bin/ carried each tier-1 program twice, under the repository's
short name and under the rust triple (#1228).

WHAT THIS GATE ASSERTS
----------------------
  * None of these files is anywhere in a built meta tree, whether
    recovery/ is copied from a git checkout or from a plain folder.
  * The audit-gate files that stay in recovery/docs/ have no row in
    either on-disc manifest, and every row left points at a real file
    with the listed hash, so `meta verify` and an heir's `sha256sum -c`
    still pass.
  * The other records live in docs/development/recovery/ and the two
    stubs are gone, so no reference can point at the old place.
"""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

from lcsas.meta.builder import (
    DEV_ONLY_RECOVERY_FILES,
    SHORT_ARCH_BIN_DIRS,
    MetaVolumeBuilder,
)
from lcsas.meta.required_contents import APPROVED_TARGETS

REPO_ROOT = Path(__file__).resolve().parents[2]

DEV_RECORDS = (
    "WINDOWS_RECOVERY_PLAN.txt",
    "MULTI_DISC_DESIGN_2026.txt",
    "AUDIT.md",
    "EXEMPTIONS.md",
    "STATUS_LEDGER.md",
    "UX_CONCERNS.txt",
    "READINESS_CHECKLIST.txt",
    "SANITIZER_SUPPRESSIONS.txt",
    "DEFERRED_WORK.txt",
    "AUDIT_FINDINGS.md",
)
MOVED = ("UX_CONCERNS.txt", "READINESS_CHECKLIST.txt")
#: Early designs, kept as written: they are dated, and not current.
HISTORY = ("WINDOWS_RECOVERY_PLAN.txt", "MULTI_DISC_DESIGN_2026.txt")
DEV_TOOLS = (
    "CLAUDE.md",
    "malloc_inject.c",
    "run_coverage_fault_inject.sh",
    "run_fault_inject.py",
    "scaling_bench.py",
    "check_vendored.sh",
)
DELETED = ("DEFERRED_WORK.txt", "AUDIT_FINDINGS.md")


def _build_docs_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery_dir: Path,
) -> Path:
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "empty-cache"))
    out = tmp_path / "meta"
    out.mkdir()
    builder = MetaVolumeBuilder(
        out, project_root=REPO_ROOT, recovery_dir=recovery_dir,
    )
    builder._bundle_docs()
    builder._bundle_recovery_toolchain_artifacts()
    return out


def _check_manifest(manifest: Path) -> None:
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        sha, rel = line.split("  ", 1)
        if rel.startswith("./bin/"):
            continue  # built binaries: covered by the bin tests
        name = rel.rsplit("/", 1)[-1]
        assert name not in DEV_RECORDS + DEV_TOOLS, f"{manifest.name} still lists {rel}"
        path = manifest.parent / rel
        assert path.is_file(), f"{manifest} lists {rel}, absent on the disc"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha, rel


@pytest.mark.parametrize("from_git", [True, False], ids=["git", "plain-folder"])
def test_no_developer_record_on_the_disc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_git: bool,
) -> None:
    recovery_dir = REPO_ROOT / "recovery"
    if not from_git:
        # Outside git the builder copies the whole folder; the exclusion
        # must hold there too.
        recovery_dir = tmp_path / "plain-recovery"
        shutil.copytree(REPO_ROOT / "recovery", recovery_dir, symlinks=True,
                        ignore=shutil.ignore_patterns("build", "bin"))
    out = _build_docs_and_recovery(tmp_path, monkeypatch, recovery_dir)

    found = sorted(
        p.relative_to(out).as_posix() for p in out.rglob("*")
        if p.name in DEV_RECORDS + DEV_TOOLS
    )
    assert found == [], f"developer records on the meta disc: {found}"
    assert not (out / "source" / "docs" / "development" / "recovery").exists()
    # The heir manuals are still there.
    assert (out / "recovery" / "docs" / "RESTORE.txt").is_file()
    assert (out / "source" / "docs" / "development" / "roadmap.md").is_file()

    _check_manifest(out / "recovery" / "MANIFEST.sha256")
    _check_manifest(out / "recovery" / "docs" / "MANIFEST.sha256")


def test_records_live_where_the_references_point() -> None:
    dev_dir = REPO_ROOT / "docs" / "development" / "recovery"
    for name in MOVED:
        assert (dev_dir / name).is_file(), name
        assert not (REPO_ROOT / "recovery" / "docs" / name).exists(), name
    for name in HISTORY:
        # docs/history/ goes on the META disc with the rest of docs/, so
        # these two are not there.
        text = (dev_dir / "history" / name).read_text(encoding="utf-8")
        assert text.startswith("Kept as written: a dated record"), name
        assert not (REPO_ROOT / "recovery" / "docs" / name).exists(), name
        assert not (dev_dir / name).exists(), name
    for name in DELETED:
        assert not (REPO_ROOT / "recovery" / "docs" / name).exists(), name
    # The audit-gate family stays where the audit gate reads it.
    for rel in DEV_ONLY_RECOVERY_FILES:
        assert (REPO_ROOT / "recovery" / rel).is_file(), rel
    assert {r.rsplit("/", 1)[-1] for r in DEV_ONLY_RECOVERY_FILES} | set(
        MOVED
    ) | set(HISTORY) | set(DELETED) == set(DEV_RECORDS + DEV_TOOLS)


@pytest.mark.parametrize("from_git", [True, False], ids=["git", "plain-folder"])
def test_the_disc_has_each_program_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_git: bool,
) -> None:
    """recovery/bin/ on the disc holds the approved rust triples and
    nothing else, and the manifest agrees (#1228)."""
    recovery_dir = REPO_ROOT / "recovery"
    if not from_git:
        recovery_dir = tmp_path / "plain-recovery"
        shutil.copytree(REPO_ROOT / "recovery", recovery_dir, symlinks=True,
                        ignore=shutil.ignore_patterns("build"))
    out = _build_docs_and_recovery(tmp_path, monkeypatch, recovery_dir)
    bin_dir = out / "recovery" / "bin"
    assert {p.name for p in bin_dir.iterdir()} == set(APPROVED_TARGETS)
    rows = {
        line.split("  ", 1)[1].split("/")[2]
        for line in (out / "recovery" / "MANIFEST.sha256").read_text(
            encoding="utf-8").splitlines()
        if "  ./bin/" in line
    }
    assert rows == set(APPROVED_TARGETS)


def test_the_short_names_are_the_ones_bin_parity_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folders left off the disc, the builder's map and bin_parity.py's
    name the same six."""
    spec = importlib.util.spec_from_file_location(
        "bin_parity", REPO_ROOT / "recovery" / "scripts" / "bin_parity.py")
    assert spec is not None and spec.loader is not None
    bin_parity = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "bin_parity", bin_parity)
    spec.loader.exec_module(bin_parity)
    assert {f"bin/{short}" for short in bin_parity.TRIPLES} == set(
        SHORT_ARCH_BIN_DIRS)
    assert set(bin_parity.TRIPLES.values()) == set(APPROVED_TARGETS)
    committed = REPO_ROOT / "recovery" / "bin"
    assert {f"bin/{p.name}" for p in committed.iterdir()
            if p.is_dir()} == set(SHORT_ARCH_BIN_DIRS)
