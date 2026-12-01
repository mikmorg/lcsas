"""Hardening test #1: meta-disc tier-1 bundling completeness.

`MetaVolumeBuilder._bundle_tier1_binaries` (in
`src/lcsas/meta/builder.py`) maps every approved tier-1 target to a
`(short_arch_dir, exe_name)` pair under `recovery/bin/<short>/`.  At
bundle-time it silently skips any target whose source binary doesn't
exist on disk — the design choice was intentional (a developer can
build one arch and still produce a meta disc), but it lets a "shipping"
meta disc go out without a binary for the operator's actual platform.

This is what happened in the blind run that exposed the production
fragility: Phase 21.x claimed all six targets were bundled, but the
operator's Linux x86_64 host had no `recovery/bin/x86_64/lcsas-restore`
because nobody had built it.  restore.sh fell through tier 1 / tier 2
and tripped over the broken tier-3 path.

This test fails the build if a tier-1 target is "approved" (listed in
`tier1_map`) but missing from `recovery/bin/<short>/`.  Operators who
deliberately want to ship a partial meta disc can list missing arches
in `OPTIONAL_TARGETS` below to silence the gate.

What it catches:
  - Forgetting to run `lcsas recovery build --arch <X>` before
    `lcsas meta build`.
  - A future Phase that adds a new approved target without building
    its binary in CI.
  - Accidental deletion / rename of `recovery/bin/<short>/lcsas-restore`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.meta.required_contents import APPROVED_TARGETS, required_meta_paths
from tests.fixtures.upstream_cache import add_upstream

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_BIN = REPO_ROOT / "recovery" / "bin"


# Targets the codebase claims to support (docs/history/CROSS_PLATFORM_META_RFC.md
# §6 Q6 enumerates these as the six approved triples).  The rust-triple
# column is driven from the single-source-of-truth APPROVED_TARGETS
# (src/lcsas/meta/required_contents.py); the short-arch + exe columns
# mirror `_bundle_tier1_binaries.tier1_map`.
_SHORT_ARCH: dict[str, tuple[str, str]] = {
    "x86_64-unknown-linux-musl":     ("x86_64",        "lcsas-restore"),
    "aarch64-unknown-linux-musl":    ("aarch64",       "lcsas-restore"),
    "armv7-unknown-linux-gnueabihf": ("armv7",         "lcsas-restore"),
    "aarch64-apple-darwin":          ("aarch64-macos", "lcsas-restore"),
    "x86_64-apple-darwin":           ("x86_64-macos",  "lcsas-restore"),
    "x86_64-pc-windows-gnu":         ("x86_64-windows", "lcsas-restore.exe"),
}
APPROVED_TIER1_TARGETS: list[tuple[str, str, str]] = [
    (triple, _SHORT_ARCH[triple][0], _SHORT_ARCH[triple][1])
    for triple in APPROVED_TARGETS
]

# Targets a developer is allowed to skip on a host that lacks the
# cross-toolchain.  Empty by default — zig 0.16+ handles every approved
# triple (Linux musl, macOS via bundled libSystem, Windows-gnu), so
# `snap install zig --classic --beta` is the standard fix.
#
# Set LCSAS_OPTIONAL_ARCHES=arch1,arch2 in your shell to allow a local
# skip of the disk-presence test on a host that lacks a cross-toolchain.
#
# Note: OPTIONAL_TARGETS only gates the *disk-presence* test
# (test_tier1_source_binary_present), which depends on the host having
# built each arch.  The *git-tracked* contract
# (test_tier1_binary_git_tracked) ignores it entirely — tracked-ness is
# a repo property, not a host-toolchain property.  CI enforces the
# six-target contract via the "Meta bundling completeness (six-target
# contract)" step in .github/workflows/test.yml, which runs this whole
# file with LCSAS_OPTIONAL_ARCHES unset.
OPTIONAL_TARGETS: tuple[str, ...] = tuple(
    t.strip() for t in os.environ.get("LCSAS_OPTIONAL_ARCHES", "").split(",")
    if t.strip()
)


def test_tier1_map_matches_approved_targets() -> None:
    """The mapping in `_bundle_tier1_binaries` must match the approved
    list above; if Phase 22 adds a 7th target this test fails loudly
    so we update both places."""
    builder = REPO_ROOT / "src" / "lcsas" / "meta" / "builder.py"
    src = builder.read_text()
    for rust_triple, _short_arch, _exe in APPROVED_TIER1_TARGETS:
        marker = f'"{rust_triple}"'
        assert marker in src, (
            f"Approved tier-1 target {rust_triple!r} is missing from "
            f"`_bundle_tier1_binaries.tier1_map` in "
            f"src/lcsas/meta/builder.py.  Either add it to the map or "
            f"remove it from APPROVED_TIER1_TARGETS in this test."
        )


@pytest.mark.parametrize(
    "rust_triple,short_arch,exe",
    APPROVED_TIER1_TARGETS,
    ids=[t[0] for t in APPROVED_TIER1_TARGETS],
)
def test_tier1_source_binary_present(
    rust_triple: str, short_arch: str, exe: str
) -> None:
    """A pre-built lcsas-restore must exist for every approved target,
    so `lcsas meta build` produces a complete meta disc.

    Skipped (not failed) for targets listed in OPTIONAL_TARGETS — those
    require a cross-toolchain we don't assume every developer has.  CI
    should set OPTIONAL_TARGETS = () and require all six.
    """
    if rust_triple in OPTIONAL_TARGETS:
        pytest.skip(
            f"{rust_triple} is OPTIONAL on this host; build with "
            f"`lcsas recovery build --arch {short_arch}` to enable."
        )
    src_bin = RECOVERY_BIN / short_arch / exe
    assert src_bin.is_file(), (
        f"approved tier-1 target {rust_triple} has no pre-built "
        f"binary at {src_bin}.  `lcsas meta build` will silently "
        f"omit it from the meta disc.  Build it with:\n\n"
        f"    lcsas recovery build --arch {short_arch}\n\n"
        f"(or, for cross-targets without a host toolchain:\n"
        f"    lcsas recovery build --arch {short_arch} "
        f"--cc 'zig cc -target {rust_triple}'  )."
    )


@pytest.mark.parametrize(
    "rust_triple,short_arch,exe",
    APPROVED_TIER1_TARGETS,
    ids=[t[0] for t in APPROVED_TIER1_TARGETS],
)
def test_tier1_binary_git_tracked(
    rust_triple: str, short_arch: str, exe: str
) -> None:
    """Every approved tier-1 binary must be COMMITTED, not merely present:
    a fresh clone builds the meta disc from tracked files only.

    No OPTIONAL_TARGETS escape hatch: tracked-ness is a repo property, not
    a host-toolchain property, so it must hold everywhere a git checkout
    exists.  Skipped only when not in a git work tree (e.g. the LCSAS
    source tree burned onto a meta disc).
    """
    rel = f"recovery/bin/{short_arch}/{exe}"
    if shutil.which("git") is None or subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=REPO_ROOT,
        capture_output=True,
    ).returncode != 0:
        pytest.skip("not a git checkout (e.g. burned source tree)")
    res = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, (
        f"{rel} is not git-tracked; fresh clones will silently build a "
        f"meta disc without the {rust_triple} tier-1 binary. "
        f"Fix: git add -f {rel}"
    )


def test_meta_build_bundles_every_present_target(tmp_path: Path) -> None:
    """End-to-end: build a meta disc, assert that every target whose
    source binary exists shows up in the bundled `bin/<rust-triple>/`
    tree.

    This catches the *bundling* bug — i.e. a source binary exists but
    `_bundle_tier1_binaries` for some reason doesn't copy it onto the
    disc.  Independent of OPTIONAL_TARGETS: we don't require absence
    here, only that whatever was available got bundled.
    """
    from lcsas.meta.builder import MetaVolumeBuilder

    out_dir = tmp_path / "meta_stage"
    out_dir.mkdir()
    # allow_no_dvdisaster_source: this test exercises tier-1 *bundling*, not
    # the FMT-02 source pin, so it must not require the multi-MB dvdisaster
    # source tarball cached (build() raises MetaBuildError otherwise -- #322;
    # matches the other build-based tests in this file).
    builder = MetaVolumeBuilder(
        out_dir, catalog_db_path=None, allow_no_dvdisaster_source=True,
    )
    builder.build()

    bundled_bin = out_dir / "recovery" / "bin"
    assert bundled_bin.is_dir(), (
        "meta build produced no recovery/bin/ tree at all — the "
        "bundling step is silently no-op."
    )

    for rust_triple, short_arch, exe in APPROVED_TIER1_TARGETS:
        src_bin = RECOVERY_BIN / short_arch / exe
        if not src_bin.is_file():
            continue  # nothing to bundle for this arch on this host
        bundled = bundled_bin / rust_triple / exe
        assert bundled.is_file(), (
            f"source binary {src_bin} exists but the bundler "
            f"did not copy it to {bundled} on the meta disc.  "
            f"Inspect `_bundle_tier1_binaries.tier1_map` in "
            f"src/lcsas/meta/builder.py."
        )
        assert bundled.stat().st_mode & 0o111, (
            f"bundled {bundled} is not executable — the +x bit "
            f"was lost during copy."
        )


# FMT-01: lcsas-ecc filename per target (Windows carries .exe).
def _ecc_exe(rust_triple: str) -> str:
    return (
        "lcsas-ecc.exe"
        if rust_triple == "x86_64-pc-windows-gnu"
        else "lcsas-ecc"
    )


@pytest.mark.parametrize(
    "rust_triple,short_arch,exe",
    APPROVED_TIER1_TARGETS,
    ids=[t[0] for t in APPROVED_TIER1_TARGETS],
)
def test_lcsas_ecc_source_binary_present(
    rust_triple: str, short_arch: str, exe: str
) -> None:
    """FMT-01: a pre-built lcsas-ecc must exist for every approved
    target -- it is the bundled "scratched disc" repair tool, REQUIRED
    on every meta volume (not opportunistic like the old dvdisaster)."""
    if rust_triple in OPTIONAL_TARGETS:
        pytest.skip(f"{rust_triple} OPTIONAL on this host")
    src_bin = RECOVERY_BIN / short_arch / _ecc_exe(rust_triple)
    assert src_bin.is_file(), (
        f"approved target {rust_triple} has no pre-built lcsas-ecc at "
        f"{src_bin}; the meta disc would lack the in-house RS03 repair "
        f"tool for this arch.  Build it with `make -C recovery "
        f"ecc-arches`."
    )


@pytest.mark.parametrize(
    "rust_triple,short_arch,exe",
    APPROVED_TIER1_TARGETS,
    ids=[t[0] for t in APPROVED_TIER1_TARGETS],
)
def test_lcsas_ecc_git_tracked(
    rust_triple: str, short_arch: str, exe: str
) -> None:
    """FMT-01: every per-target lcsas-ecc must be COMMITTED so a fresh
    clone bundles a complete repair toolset."""
    rel = f"recovery/bin/{short_arch}/{_ecc_exe(rust_triple)}"
    if shutil.which("git") is None or subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=REPO_ROOT, capture_output=True,
    ).returncode != 0:
        pytest.skip("not a git checkout")
    res = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    assert res.returncode == 0, (
        f"{rel} is not git-tracked; fresh clones build a meta disc "
        f"without the {rust_triple} RS03 repair tool.  Fix: git add -f {rel}"
    )


def test_required_contents_includes_lcsas_ecc_per_target() -> None:
    """FMT-01: the required-contents contract names lcsas-ecc for every
    approved target -- so the post-build gate (missing_required_contents
    / cmd_meta_verify) enforces it, not a silent skip-if-absent."""
    from lcsas.meta.required_contents import required_meta_paths

    paths = set(required_meta_paths())
    for rust_triple, _short, _exe in APPROVED_TIER1_TARGETS:
        rel = f"recovery/bin/{rust_triple}/{_ecc_exe(rust_triple)}"
        assert rel in paths, (
            f"required_meta_paths() omits {rel}; a meta disc missing the "
            f"{rust_triple} lcsas-ecc would pass the completeness gate."
        )


def test_meta_build_bundles_lcsas_ecc_per_target(tmp_path: Path) -> None:
    """End-to-end: a built meta disc carries lcsas-ecc under every
    target whose source binary is present (the bundling side of FMT-01)."""
    from lcsas.meta.builder import MetaVolumeBuilder

    out_dir = tmp_path / "meta_stage"
    out_dir.mkdir()
    # allow_no_dvdisaster_source: this test exercises bundling, not the
    # FMT-02 source-pin gate, so it must run on hosts without the ~600 MB
    # upstream cache fetched.
    MetaVolumeBuilder(
        out_dir, catalog_db_path=None, allow_no_dvdisaster_source=True,
    ).build()

    bundled_bin = out_dir / "recovery" / "bin"
    for rust_triple, short_arch, _exe in APPROVED_TIER1_TARGETS:
        ecc = _ecc_exe(rust_triple)
        if not (RECOVERY_BIN / short_arch / ecc).is_file():
            continue
        bundled = bundled_bin / rust_triple / ecc
        assert bundled.is_file(), (
            f"source lcsas-ecc for {rust_triple} exists but the bundler "
            f"did not copy it to {bundled}.  See _bundle_tier1_binaries "
            f"in src/lcsas/meta/builder.py (FMT-01)."
        )


def test_meta_manifest_pins_lcsas_ecc_per_target(tmp_path: Path) -> None:
    """FMT-01 pinning: every bundled lcsas-ecc binary must have a matching
    ``./bin/<target>/lcsas-ecc`` row in the meta volume's regenerated
    recovery/MANIFEST.sha256, so an heir can ``sha256sum -c`` the in-house
    RS03 repair tool exactly like every other bundled binary.  Our own
    cross-built bins are pinned here (the per-build on-disc manifest), NOT
    in UPSTREAM.sha256 (upstream artifacts only) nor the source-tree
    MANIFEST (which prunes ./bin); this gate is that pin's guarantee."""
    import hashlib

    from lcsas.meta.builder import MetaVolumeBuilder

    out_dir = tmp_path / "meta_stage"
    out_dir.mkdir()
    MetaVolumeBuilder(
        out_dir, catalog_db_path=None, allow_no_dvdisaster_source=True,
    ).build()

    manifest = out_dir / "recovery" / "MANIFEST.sha256"
    assert manifest.is_file(), "meta volume has no recovery/MANIFEST.sha256"
    pinned: dict[str, str] = {}
    for line in manifest.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("  ", 1)
        if len(parts) == 2:
            pinned[parts[1]] = parts[0]

    bundled_bin = out_dir / "recovery" / "bin"
    checked = 0
    for rust_triple, short_arch, _exe in APPROVED_TIER1_TARGETS:
        ecc = _ecc_exe(rust_triple)
        if not (RECOVERY_BIN / short_arch / ecc).is_file():
            continue
        bundled = bundled_bin / rust_triple / ecc
        assert bundled.is_file()
        rel = f"./bin/{rust_triple}/{ecc}"
        assert rel in pinned, (
            f"{rel} is bundled but absent from the meta MANIFEST.sha256 -- "
            f"_regenerate_recovery_manifest must pin every bundled bin (FMT-01)."
        )
        want = hashlib.sha256(bundled.read_bytes()).hexdigest()
        assert pinned[rel] == want, (
            f"MANIFEST hash for {rel} ({pinned[rel]}) != actual bundled "
            f"binary hash ({want}); the pin is stale."
        )
        checked += 1
    assert checked > 0, "no lcsas-ecc bins were bundled -- nothing pinned"


def test_completeness_gate_fails_when_lcsas_ecc_missing(
    tmp_path: Path,
) -> None:
    """FMT-01 fail-loud: deleting one target's lcsas-ecc from a built
    meta tree makes missing_required_contents() report it -- the same
    mechanism that enforces lcsas-restore completeness (RST-05)."""
    from lcsas.meta.builder import MetaVolumeBuilder

    out_dir = tmp_path / "meta_stage"
    out_dir.mkdir()
    builder = MetaVolumeBuilder(
        out_dir, catalog_db_path=None, allow_no_dvdisaster_source=True,
    )
    builder.build()

    # Pick a target whose ecc bin actually got bundled (host-built).
    victim: tuple[str, str] | None = None
    for rust_triple, _short_arch, _exe in APPROVED_TIER1_TARGETS:
        ecc = _ecc_exe(rust_triple)
        bundled = out_dir / "recovery" / "bin" / rust_triple / ecc
        if bundled.is_file():
            victim = (rust_triple, ecc)
            bundled.unlink()
            break
    if victim is None:
        pytest.skip("no lcsas-ecc bundled on this host to delete")

    rust_triple, ecc = victim
    missing = builder.missing_required_contents()
    rel = f"recovery/bin/{rust_triple}/{ecc}"
    assert rel in missing, (
        f"deleting {rel} did not trip the completeness gate; "
        f"missing_required_contents() returned {missing}.  The meta "
        f"build would ship an incomplete repair toolset silently."
    )


# Set LCSAS_META_BUILT_DIR to the output of `lcsas meta build` (a
# fully-provisioned host with the upstream cache fetched + all six
# binaries built) to assert the BUILT output — not just the source tree —
# satisfies the required-contents contract.  Unset by default: most hosts
# lack the ~600 MB upstream cache, so this is a release-prep / meta-gate
# check rather than an every-commit one.
_BUILT_DIR_ENV = os.environ.get("LCSAS_META_BUILT_DIR", "").strip()


@pytest.mark.skipif(
    not _BUILT_DIR_ENV,
    reason="set LCSAS_META_BUILT_DIR=<lcsas meta build output> to run",
)
def test_built_meta_volume_satisfies_required_contents() -> None:
    """Every path in the required-contents contract must exist in a BUILT
    meta-volume — per-target lcsas-restore, rustic, the CPython tree, and
    the root restore artifacts.  Driven entirely from required_meta_paths
    so the test and the builder/verify gates can never drift (RST-05)."""
    built = Path(_BUILT_DIR_ENV).resolve()
    assert built.is_dir(), f"LCSAS_META_BUILT_DIR is not a directory: {built}"

    absent: list[str] = []
    for rel in required_meta_paths():
        path = built / rel
        if rel == "tools":
            if not path.is_dir():
                absent.append(rel)
        elif not path.is_file():
            absent.append(rel)

    assert not absent, (
        "BUILT meta-volume at "
        f"{built} is missing required-contents artifacts:\n"
        + "\n".join(f"  ABSENT {p}" for p in absent)
        + "\n\nRun `make fetch-recovery build-recovery` and rebuild, or "
        "see `make meta-gate`."
    )

    # #1008: the top level is the owner's listing, plus what a config
    # (PASSWORD_INFO.txt, CONFIG_SUMMARY.txt) or a catalog (metadata/)
    # build adds.
    from tests.unit.test_meta_top_level import (
        CATALOG_TOP_LEVEL,
        CONFIG_TOP_LEVEL,
        META_TOP_LEVEL,
        top_level,
    )

    have = top_level(built)
    assert have >= META_TOP_LEVEL, sorted(META_TOP_LEVEL - have)
    extra = have - META_TOP_LEVEL - CONFIG_TOP_LEVEL - CATALOG_TOP_LEVEL
    assert not extra, f"unexpected entries at the META disc's top: {sorted(extra)}"


# ── #404: Windows python lives under the msvc triple in the cache ──────
#
# UPSTREAM.sha256 pins Windows rustic/restic as x86_64-pc-windows-GNU but
# Windows CPython as x86_64-pc-windows-MSVC (python-build-standalone ships
# no gnu build).  The per-target staging loop iterates rust triples keyed
# to rustic, so without PYTHON_TRIPLE_OVERRIDE the Windows python is never
# found on a freshly-fetched cache and a complete meta build fails loud
# (RST-05).  These are the fixture-only guards so `make meta-gate` (which
# needs the ~600 MB cache) isn't the only thing exercising the remap.


def _make_builder(tmp_path: Path) -> MetaVolumeBuilder:
    # #832: the builder unpacks the archives pinned in this folder's
    # UPSTREAM.sha256 (written by add_upstream).
    return MetaVolumeBuilder(
        output_dir=tmp_path / "meta-out", recovery_dir=tmp_path / "pins",
    )


def test_windows_python_staged_from_msvc_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#404: with the cache laid out exactly as fetch_upstream.sh produces
    it (python under the MSVC triple), staging must place the python tree
    under the GNU triple's bin dir alongside rustic."""
    cache = tmp_path / "cache"
    # Pins and caches the python archive under the msvc triple, like
    # fetch_upstream.sh does for the real one.
    add_upstream(cache, tmp_path / "pins", "x86_64-pc-windows-gnu", rustic=False)
    assert (cache / "python" / "x86_64-pc-windows-msvc").is_dir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))

    recovery_dst = tmp_path / "recovery_dst"
    recovery_dst.mkdir()
    _make_builder(tmp_path)._bundle_upstream_binaries(recovery_dst)

    staged = (
        recovery_dst / "bin" / "x86_64-pc-windows-gnu" / "python" / "python.exe"
    )
    assert staged.is_file(), (
        "Windows python was not staged from the msvc cache triple — "
        "PYTHON_TRIPLE_OVERRIDE in MetaVolumeBuilder is broken or gone "
        "(#404); a fresh-cache `lcsas meta build` would fail RST-05 with "
        "[x86_64-pc-windows-gnu] python/python.exe missing."
    )


def test_python_triple_override_only_remaps_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override must not disturb non-Windows targets: a Linux python
    cached under its own (identical) triple still stages normally."""
    cache = tmp_path / "cache"
    add_upstream(cache, tmp_path / "pins", "x86_64-unknown-linux-musl", rustic=False)
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))

    recovery_dst = tmp_path / "recovery_dst"
    recovery_dst.mkdir()
    _make_builder(tmp_path)._bundle_upstream_binaries(recovery_dst)

    staged = (
        recovery_dst
        / "bin"
        / "x86_64-unknown-linux-musl"
        / "python"
        / "bin"
        / "python3"
    )
    assert staged.is_file(), (
        "Linux python failed to stage from its own triple — the #404 "
        "override must remap ONLY x86_64-pc-windows-gnu."
    )
