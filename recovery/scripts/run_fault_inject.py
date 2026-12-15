#!/usr/bin/env python3
"""Sweep N=1..total across malloc_inject.so to catch fault-handling crashes.

For each test binary under recovery/build/test_*:
  1. Run with LD_PRELOAD=malloc_inject.so to count total allocations.
  2. For N in 1..total, run with LCSAS_FAIL_AT=N and check for crash signals.
     Any exit code in {139, -11, 134, -6} (SEGV/ABORT) = FAIL.
     Hang past TIMEOUT seconds = FAIL.
  3. Report binaries with crashes.

Runs of a binary that touches no fixed path (CONCURRENT_SAFE) are swept
several at a time (--jobs, default: the CPU count, at most 4); every
other target is swept one run at a time, because its runs share fixed
/tmp paths or an output folder.

When `--coverage` is passed (or the test binaries are coverage-instrumented),
each run accumulates .gcda data, so the final `gcovr` report covers every
malloc-failure branch swept.

Usage:
    python3 recovery/scripts/run_fault_inject.py
    python3 recovery/scripts/run_fault_inject.py --binaries test_repo,test_catalog
    python3 recovery/scripts/run_fault_inject.py --max-sweep 200  (smoke run)
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CRASH_RCS = {-11, 139, -6, 134, -7, -8, -9}  # SEGV / ABORT / KILL / BUS / FPE
# Per-run limit.  test_ecc alone takes ~19 s on a GitHub runner, and a
# clean count run there passed 30 s (2026-11-11), so allow more.
TIMEOUT_SEC = int(os.environ.get("LCSAS_FAULT_INJECT_TIMEOUT", "120"))
# Test binaries whose runs may overlap: they write no fixed path (test_ecc
# uses only tmpfile(); the others do no file I/O).  test_ecc is the
# slowest target (~19 s a run on CI), and sweeping it one run at a time
# took the CI sweep past its hour (#1249).  test_catalog, test_repo,
# test_disc_locator, test_tree and the lcsas-restore runs use fixed /tmp
# paths or one restore folder, so they stay one run at a time.
CONCURRENT_SAFE = frozenset({
    "test_ecc", "test_sha256", "test_aes", "test_poly1305", "test_pbkdf2",
    "test_scrypt", "test_b64", "test_hex", "test_path", "test_json",
    "test_json_decode_string", "test_zstd", "test_keyshare",
})


def find_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "recovery" / "Makefile").exists():
            return parent
    raise RuntimeError("could not locate repo root")


def count_allocations(lib: Path, argv: list[str]) -> int:
    env = os.environ.copy()
    env["LD_PRELOAD"] = str(lib)
    res = subprocess.run(argv, env=env, capture_output=True,
                          text=True, timeout=TIMEOUT_SEC)
    m = re.search(r"total allocations: (\d+)", res.stderr)
    return int(m.group(1)) if m else 0


def sweep(lib: Path, argv: list[str], total: int, max_n: int,
          jobs: int = 1) -> list[tuple[int, int, str]]:
    """Return list of (N, rc, stderr_excerpt) for any crash, in N order."""
    base = os.environ.copy()
    base["LD_PRELOAD"] = str(lib)
    base["LCSAS_FAIL_QUIET"] = "1"
    n_iter = min(total, max_n)

    def one(n: int) -> tuple[int, int, str] | None:
        env = dict(base, LCSAS_FAIL_AT=str(n))
        try:
            res = subprocess.run(argv, env=env,
                                  capture_output=True, text=True,
                                  timeout=TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return (n, -1, "TIMEOUT")
        if res.returncode in CRASH_RCS:
            return (n, res.returncode, res.stderr[:400])
        return None

    ns = range(1, n_iter + 1)
    if jobs <= 1:
        results = [one(n) for n in ns]
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(one, ns))
    return [r for r in results if r is not None]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--binaries", default="",
                    help="comma-separated test binary basenames (default: all test_*)")
    p.add_argument("--max-sweep", type=int, default=10000,
                    help="maximum N to sweep per binary (default: 10000)")
    p.add_argument("--jobs", type=int,
                    default=min(4, os.cpu_count() or 1),
                    help="runs at a time for a binary in CONCURRENT_SAFE "
                         "(default: the CPU count, at most 4)")
    args = p.parse_args()

    root = find_repo_root()
    build = root / "recovery" / "build"
    lib = build / "malloc_inject.so"
    if not lib.exists():
        print(f"[fault-inject] ERROR: {lib} not built — run:", file=sys.stderr)
        print("  cc -shared -fPIC -O0 -g -D_GNU_SOURCE \\", file=sys.stderr)
        print("     recovery/scripts/malloc_inject.c \\", file=sys.stderr)
        print(f"     -o {lib.relative_to(root)} -ldl", file=sys.stderr)
        return 1

    # Each "target" is (display_name, argv).  Adds lcsas-restore against
    # the generated fixture so the sweep also boosts production-code
    # coverage of repo.c / tree.c / disc_locator.c / main.c.
    targets: list[tuple[str, list[str]]] = []
    if args.binaries:
        for b in args.binaries.split(","):
            targets.append((b, [str(build / b)]))
    else:
        for b in sorted(build.glob("test_*")):
            if b.is_file() and os.access(b, os.X_OK) and "." not in b.name:
                targets.append((b.name, [str(b)]))
        # Plus lcsas-restore against the fixture, if it exists.
        restore = build / "lcsas-restore"
        fixture = root / "recovery" / "tests" / "fixtures" / "repo"
        if (restore.is_file() and fixture.is_dir()
                and (fixture / "keys").is_dir()):
            pwfile = build / "fault_inject_pw.txt"
            pwfile.write_text("test")
            target_dir = build / "fault_inject_restore"
            cache_dir = build / "fault_inject_cache"
            # Add three lcsas-restore invocations covering different
            # branches: list-snapshots (small), full restore (heavy),
            # full restore w/ cache (drain_disc + cache_bytes_used).
            targets.append(("lcsas-restore --list-snapshots", [
                str(restore),
                "--repo", str(fixture),
                "--password-file", str(pwfile),
                "--list-snapshots",
            ]))
            targets.append(("lcsas-restore restore", [
                str(restore),
                "--repo", str(fixture),
                "--password-file", str(pwfile),
                "--restore-folder", str(target_dir),
            ]))
            targets.append(("lcsas-restore restore w/ cache", [
                str(restore),
                "--repo", str(fixture),
                "--password-file", str(pwfile),
                "--restore-folder", str(target_dir),
                "--meta-disc", "/tmp/_fi_meta",
            ]))

    total_crashes = 0
    print(f"[fault-inject] sweeping {len(targets)} targets (max N={args.max_sweep})")
    for name, argv in targets:
        t0 = time.time()
        total = count_allocations(lib, argv)
        if total == 0:
            print(f"  {name:45s}  no allocations counted — skipped")
            continue
        n_iter = min(total, args.max_sweep)
        jobs = args.jobs if name in CONCURRENT_SAFE else 1
        crashes = sweep(lib, argv, total, args.max_sweep, jobs)
        elapsed = time.time() - t0
        status = "OK" if not crashes else f"FAIL ({len(crashes)} crashes)"
        print(f"  {name:45s}  total={total:5d}  swept={n_iter:5d}  "
              f"{elapsed:5.1f}s  {status}")
        for n, rc, err in crashes[:5]:
            print(f"    alloc #{n}  rc={rc}  stderr: {err[:120]!r}")
        if crashes:
            total_crashes += len(crashes)

    print()
    if total_crashes:
        print(f"[fault-inject] FAIL: {total_crashes} crash(es) across all targets", file=sys.stderr)
        return 1
    print(f"[fault-inject] PASS: 0 crashes across all targets")
    return 0


if __name__ == "__main__":
    sys.exit(main())
