#!/usr/bin/env python3
"""GATE-08: rebuild-and-diff gate for the committed recovery/bin artifacts.

The meta disc bundles the *committed* binaries in ``recovery/bin/<arch>/``.
Almost every other gate builds a *fresh* binary from source, so a C fix can
land, pass every source-level gate, and still ship an *unfixed* committed
binary on every meta disc.  This gate closes that hole: for each committed
artifact it does a clean cross-rebuild with the pinned toolchain
(``recovery/TOOLCHAIN``) and ``SOURCE_DATE_EPOCH``, then byte-compares the
rebuild against the committed file.

zig+musl Linux targets are byte-reproducible; the gate enforces byte-identity
on them.  zig's Mach-O (macOS) and PE (Windows) linkers are not reproducible
with the current toolchain -- those targets are listed in
``recovery/BIN_PARITY_EXEMPT`` (each with a tracking issue), still clean-rebuilt
to prove they compile+link, but not byte-compared.  The exemption is printed
loudly so it can never rot silently.

TARGETS below is the one table of the shipped programs and how each is built
(#1223): nothing else builds a file under ``recovery/bin/``.

Pure stdlib; the heavy lifting is `make` invocations.

Usage:
    python3 scripts/bin_parity.py                 rebuild and compare all
    python3 scripts/bin_parity.py --only ARCH     only bin/ARCH/
    python3 scripts/bin_parity.py --write         rebuild, and replace the
                                                  files under bin/
    make -C recovery bin-parity                   the CI gate
    make -C recovery tier1-bins [ONLY=ARCH]       the same as --write

It also works on a copy of a META disc's recovery/ folder, where bin/'s
folders have the long platform names (TRIPLES) and there is no git.
"""
from __future__ import annotations

import argparse
import filecmp
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

RECOVERY = Path(__file__).resolve().parents[1]
BIN = RECOVERY / "bin"
PARITY_BUILD = RECOVERY / "build" / "parity"
# Each rebuilt binary is kept here at bin/'s layout (rebuild() empties
# the per-arch build dir for the next tool of that arch).  CI uploads it
# when parity fails, so a C change's binaries can be taken from the run
# instead of cross-built locally (bin-parity.yml).
PARITY_OUT = RECOVERY / "build" / "parity-out"
EXEMPT_FILE = RECOVERY / "BIN_PARITY_EXEMPT"
SOURCE_DATE_EPOCH = "1735689600"  # matches repro-check; keep in sync.

ZIG_CC = "python3 -m ziglang cc"
VENDOR_CFLAGS = (
    "-std=gnu99 -O2 -DNDEBUG "
    "-Wno-deprecated-declarations -Wno-unused-function"
)


# bin/'s folder names: ours, and the platform name `lcsas meta build` gives
# the same folder on a META disc (tier1_map in src/lcsas/meta/builder.py).
TRIPLES: dict[str, str] = {
    "x86_64": "x86_64-unknown-linux-musl",
    "aarch64": "aarch64-unknown-linux-musl",
    "armv7": "armv7-unknown-linux-gnueabihf",
    "x86_64-macos": "x86_64-apple-darwin",
    "aarch64-macos": "aarch64-apple-darwin",
    "x86_64-windows": "x86_64-pc-windows-gnu",
}


@dataclass(frozen=True)
class Target:
    """One committed binary: how to rebuild it and where it lives in bin/."""

    arch: str  # bin/<arch>/ subdir
    exe: str  # file name within that subdir (incl. .exe on windows)
    zig_target: str  # zig cc -target <...>
    static: bool  # pass LDFLAGS=-static (Linux musl only)
    bin_ext: str = ""  # ".exe" for windows targets
    vendor_cflags: str | None = None  # override for cross targets

    @property
    def committed(self) -> Path:
        short = BIN / self.arch / self.exe
        on_disc = BIN / TRIPLES[self.arch] / self.exe
        if not short.is_file() and on_disc.is_file():
            return on_disc
        return short

    @property
    def build_dir(self) -> Path:
        return PARITY_BUILD / self.arch

    @property
    def rebuilt(self) -> Path:
        return self.build_dir / self.exe


# Every shipped program: what it is built for, and how.
TARGETS: list[Target] = [
    # ── Linux musl (byte-reproducible) ──
    Target("x86_64", "lcsas-restore", "x86_64-linux-musl", static=True),
    Target("x86_64", "lcsas-shares", "x86_64-linux-musl", static=True),
    Target("x86_64", "lcsas-ecc", "x86_64-linux-musl", static=True),
    Target("aarch64", "lcsas-restore", "aarch64-linux-musl", static=True),
    Target("aarch64", "lcsas-shares", "aarch64-linux-musl", static=True),
    Target("aarch64", "lcsas-ecc", "aarch64-linux-musl", static=True),
    Target("armv7", "lcsas-restore", "arm-linux-musleabihf", static=True),
    Target("armv7", "lcsas-shares", "arm-linux-musleabihf", static=True),
    Target("armv7", "lcsas-ecc", "arm-linux-musleabihf", static=True),
    # ── macOS Mach-O (exempt; see BIN_PARITY_EXEMPT) ──
    Target("x86_64-macos", "lcsas-restore", "x86_64-macos", static=False),
    Target("x86_64-macos", "lcsas-shares", "x86_64-macos", static=False),
    Target("x86_64-macos", "lcsas-ecc", "x86_64-macos", static=False),
    Target("aarch64-macos", "lcsas-restore", "aarch64-macos", static=False),
    Target("aarch64-macos", "lcsas-shares", "aarch64-macos", static=False),
    Target("aarch64-macos", "lcsas-ecc", "aarch64-macos", static=False),
    # ── Windows PE (exempt; see BIN_PARITY_EXEMPT) ──
    Target(
        "x86_64-windows", "lcsas-restore.exe", "x86_64-windows-gnu",
        static=False, bin_ext=".exe",
    ),
    Target(
        "x86_64-windows", "lcsas-shares.exe", "x86_64-windows-gnu",
        static=False, bin_ext=".exe",
    ),
    Target(
        "x86_64-windows", "lcsas-ecc.exe", "x86_64-windows-gnu",
        static=False, bin_ext=".exe",
    ),
]

_EXEMPT_RE = re.compile(r"^(?P<path>\S+)\s+issue=#(?P<issue>\d+)\b")


def load_exempt() -> dict[str, str]:
    """rel-path -> 'issue=#N' for every exempt target."""
    out: dict[str, str] = {}
    if not EXEMPT_FILE.is_file():
        return out
    for raw in EXEMPT_FILE.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = _EXEMPT_RE.match(s)
        if not m:
            raise SystemExit(
                f"BIN_PARITY_EXEMPT: unparseable line (need "
                f"'<path> issue=#N ...'): {raw!r}"
            )
        out[m.group("path")] = f"issue=#{m.group('issue')}"
    return out


def rebuild(t: Target) -> None:
    """Clean cross-rebuild a single committed artifact into build/parity/."""
    if t.build_dir.exists():
        shutil.rmtree(t.build_dir)
    t.build_dir.mkdir(parents=True, exist_ok=True)
    cc = f"{ZIG_CC} -target {t.zig_target}"
    args = [
        "make",
        f"BUILD={t.build_dir}",
        f"CC={cc}",
    ]
    if t.static:
        # --strip-debug (#408): unstripped output embeds machine paths in
        # DWARF — zig's bundled-musl sources at the ziglang INSTALL path,
        # the checkout dir, and stale zig-cache comp dirs — so bytes were
        # only reproducible on the machine (and cache) that built them.
        # Link-time strip removes musl's DWARF too (compile -g0 would not)
        # and makes output byte-identical across checkout path, ziglang
        # install path, and cache state (all three proven empirically).
        args.append("LDFLAGS=-static -Wl,--strip-debug")
    elif "windows" in t.zig_target:
        # PE (#320 promotion): zig's per-run debug-directory checksum lived
        # in the stripped sections; with --strip-debug back-to-back builds
        # are byte-identical, so Windows targets are byte-gated too.
        args.append("LDFLAGS=-Wl,--strip-debug")
    elif "macos" in t.zig_target:
        # Mach-O (#320 promotion): LC_UUID is a content hash — with debug
        # stripped (-S is ld64's spelling) the content is stable and so is
        # the UUID; back-to-back builds are byte-identical.
        args.append("LDFLAGS=-Wl,-S")
    else:
        args.append("LDFLAGS=")
    args.append(f"VENDOR_CFLAGS={t.vendor_cflags or VENDOR_CFLAGS}")
    if t.bin_ext:
        args.append(f"BIN_EXT={t.bin_ext}")
    args.append(str(t.rebuilt))
    env = dict(os.environ, SOURCE_DATE_EPOCH=SOURCE_DATE_EPOCH)
    subprocess.run(args, cwd=RECOVERY, env=env, check=True)
    keep = PARITY_OUT / t.arch / t.exe
    keep.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(t.rebuilt, keep)


@dataclass
class Result:
    mismatches: list[str] = field(default_factory=list)
    exempt_seen: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def uncommitted_changes(paths: list[str]) -> str | None:
    """git's list of uncommitted changes under *paths* (relative to
    recovery/), "" when there are none.  None when git cannot say: it is
    not installed, or it tracks nothing there (a copy taken off a META
    disc, even one inside some other checkout)."""
    def git(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(RECOVERY), *args, "--", *paths],
                capture_output=True, text=True, check=False,
            )
        except OSError:
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    if not git("ls-files"):
        return None
    return git("status", "--porcelain")


def write(targets: list[Target]) -> int:
    """Rebuild *targets* and put them in bin/, in place of what is there."""
    changed = 0
    for t in targets:
        rel = f"{t.arch}/{t.exe}"
        print(f"[bin-parity] rebuild {rel} (-target {t.zig_target})")
        rebuild(t)
        dest = t.committed
        if dest.is_file() and filecmp.cmp(t.rebuilt, dest, shallow=False):
            print(f"[bin-parity] same    {rel}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(t.rebuilt, dest)
        changed += 1
        print(f"[bin-parity] WROTE   {rel}")
    print(f"[bin-parity] {changed} of {len(targets)} file(s) under bin/ "
          "changed; commit them with the source change")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rebuild the shipped tier-1 programs and compare them "
                    "with the files under recovery/bin/.")
    parser.add_argument(
        "--only", metavar="ARCH", choices=sorted(TRIPLES),
        help="only this target: " + ", ".join(sorted(TRIPLES)))
    parser.add_argument(
        "--write", action="store_true",
        help="replace the files under bin/ with the rebuilt ones")
    args = parser.parse_args(argv)
    targets = [t for t in TARGETS if args.only in (None, t.arch)]
    if args.write:
        return write(targets)
    exempt = load_exempt()
    result = Result()

    # Build-recipe sanity: every exempt entry must name a real target,
    # else the exemption is dead and silently protects nothing.
    known = {f"{t.arch}/{t.exe}" for t in TARGETS}
    for path in exempt:
        if path not in known:
            raise SystemExit(
                f"BIN_PARITY_EXEMPT names '{path}', which is not a "
                f"committed target. Known: {sorted(known)}"
            )

    for t in targets:
        rel = f"{t.arch}/{t.exe}"
        if not t.committed.is_file():
            result.missing.append(rel)
            print(f"[bin-parity] MISSING committed artifact: {rel}")
            continue
        print(f"[bin-parity] rebuild {rel} (-target {t.zig_target})")
        rebuild(t)
        if rel in exempt:
            # Exempt: prove it builds, skip byte-compare, announce loudly.
            result.exempt_seen.append(rel)
            print(
                f"[bin-parity] EXEMPT  {rel}  ({exempt[rel]}) -- "
                f"rebuilt OK, byte-compare skipped (non-reproducible toolchain)"
            )
            continue
        if filecmp.cmp(t.rebuilt, t.committed, shallow=False):
            print(f"[bin-parity] OK      {rel}  byte-identical")
        else:
            result.mismatches.append(rel)
            print(
                f"[bin-parity] STALE   {rel}  committed binary != clean "
                f"rebuild -- take it from this run's artifact, or rebuild "
                f"it with `make -C recovery tier1-bins ONLY={t.arch}`"
            )

    # Catch locally-rebuilt-but-uncommitted drift in the tracked bins.
    git_dirty = uncommitted_changes(
        ["bin"] if args.only is None else [f"bin/{args.only}"])
    if git_dirty is None:
        print("[bin-parity] not a git checkout: uncommitted changes were "
              "not looked for")

    print("")
    if result.exempt_seen:
        print(
            f"[bin-parity] {len(result.exempt_seen)} target(s) EXEMPT from "
            f"byte-identity (tracked in BIN_PARITY_EXEMPT):"
        )
        for rel in result.exempt_seen:
            print(f"               - {rel}  ({exempt[rel]})")

    failed = False
    if result.missing:
        failed = True
        print(f"[bin-parity] FAIL: {len(result.missing)} committed "
              f"artifact(s) missing: {result.missing}")
    if result.mismatches:
        failed = True
        print(f"[bin-parity] FAIL: {len(result.mismatches)} committed "
              f"binary(ies) do not match a clean rebuild: {result.mismatches}")
    if git_dirty:
        failed = True
        print("[bin-parity] FAIL: recovery/bin has uncommitted changes "
              "(locally rebuilt but not committed):")
        print(git_dirty)

    if failed:
        return 1
    n_gated = len(targets) - len(result.exempt_seen)
    tree = "" if git_dirty is None else ", working tree clean"
    print(f"[bin-parity] PASS: {n_gated} target(s) byte-identical to source, "
          f"{len(result.exempt_seen)} exempt{tree}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
