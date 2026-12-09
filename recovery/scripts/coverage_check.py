#!/usr/bin/env python3
"""Check per-file line coverage against a minimum threshold.

Reads the coverage.json produced by `make coverage-c` and exits non-zero
if any .c file under recovery/src/lcsas-restore/ falls below --threshold,
or any .c file under recovery/src/lcsas-ecc/ (but its main.c) falls below
--ecc-threshold (#1102).  Either set of files missing from the report
fails closed: a gcovr filter or path drift must not switch a floor off.

lcsas-ecc has its own floor because its codec is only driven by the C
unit test (tests/test_ecc.c) and the coverage fault-inject sweep: its
figure is not the tier-1 reader's, and the reader's CI delta (#373:
Python tests run in CI only) does not apply to it.  Its main.c (the
CLI) is run by no coverage-c step, so it is reported, not gated.
lcsas-keyshare stays ungated on purpose (#488).

Usage:
    python3 recovery/scripts/coverage_check.py [--threshold N] [--ecc-threshold N]
    python3 recovery/scripts/coverage_check.py --threshold 95
"""
import argparse
import json
import os
import sys
from pathlib import Path

#: The per-file lcsas-ecc floor (#1102).  Measured 2026-12-09 at c48f7de5
#: from tests/test_ecc.c alone (no fault-inject sweep, so a lower bound
#: of what coverage-c gets): rs03.c 77.96% of 617 lines, gf256.c 77.08%
#: of 48.  CI confirmed it (audit-gate run 48247769483, 7642b74b): rs03.c
#: 79.1%, gf256.c 77.1%.  Re-baseline from the "src/lcsas-ecc" rows the
#: audit-gate log prints, a little below; never raise it to chase one run.
ECC_THRESHOLD = 75.0

#: (directory in the report, files in it that are reported but not gated)
RESTORE_DIR = "src/lcsas-restore/"
ECC_DIR = "src/lcsas-ecc/"
ECC_UNGATED = {"main.c"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--threshold",
        type=float,
        default=95.0,
        help="minimum per-file line coverage %% (default: 95)",
    )
    parser.add_argument(
        "--ecc-threshold",
        type=float,
        default=ECC_THRESHOLD,
        help=f"minimum per-file line coverage %% of src/lcsas-ecc/*.c but main.c "
        f"(default: {ECC_THRESHOLD:g})",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="path to coverage.json (default: recovery/build/coverage.json)",
    )
    parser.add_argument(
        "--exclude",
        default="",
        help="comma-separated basenames to skip for threshold check (still reported)",
    )
    args = parser.parse_args()
    excluded = set(args.exclude.split(",")) if args.exclude else set()

    repo_root = Path(__file__).resolve().parents[2]
    json_path = Path(args.json_path) if args.json_path else repo_root / "recovery" / "build" / "coverage.json"

    if not json_path.exists():
        print(f"[coverage_check] ERROR: {json_path} not found — run `make -C recovery coverage-c` first", file=sys.stderr)
        return 1

    with open(json_path) as f:
        data = json.load(f)

    # gcovr JSON summary format: top-level line_percent + per-file list in "files"
    files = data.get("files", [])
    if not files:
        print("[coverage_check] ERROR: no file entries in coverage.json", file=sys.stderr)
        return 1

    failures = []
    # (display name, line %, threshold or None when not gated)
    rows: list[tuple[str, float, float | None]] = []
    found = {RESTORE_DIR: 0, ECC_DIR: 0}
    for entry in files:
        filename = entry.get("filename", "")
        # filenames may be relative (e.g. "src/lcsas-restore/aes.c") or absolute
        if RESTORE_DIR in filename:
            group = RESTORE_DIR
        elif ECC_DIR in filename:
            group = ECC_DIR
        else:
            continue
        # Normalise to a short relative display name
        try:
            short = str(Path(filename).relative_to(repo_root))
        except ValueError:
            short = filename
        basename = Path(filename).name
        line_pct = entry.get("line_percent", 0.0)
        threshold: float | None
        if group == RESTORE_DIR:
            # --exclude names lcsas-restore files only: three tools have a main.c.
            threshold = None if basename in excluded else args.threshold
        else:
            threshold = None if basename in ECC_UNGATED else args.ecc_threshold
        found[group] += threshold is not None
        rows.append((short, line_pct, threshold))
        if threshold is not None and line_pct < threshold:
            failures.append((short, line_pct, threshold))

    if rows:
        max_name = max(len(r[0]) for r in rows)
        print(f"\n{'File':<{max_name}}  {'Line%':>7}  {'Status':>12}")
        print("-" * (max_name + 24))
        for name, pct, thr in sorted(rows):
            if thr is None:
                status = "EXCLUDED"
            elif pct >= thr:
                status = "OK"
            else:
                status = f"FAIL (<{thr:g}%)"
            print(f"{name:<{max_name}}  {pct:>6.1f}%  {status:>12}")
        print()

    # Every problem is reported, not just the first.
    failed = False
    if failures:
        failed = True
        print(f"[coverage_check] FAIL: {len(failures)} file(s) below their threshold:",
              file=sys.stderr)
        for name, pct, thr in failures:
            print(f"  {name}: {pct:.1f}% (below {thr:g}% threshold)", file=sys.stderr)
    if not found[RESTORE_DIR]:
        failed = True
        print(
            "[coverage_check] ERROR: no src/lcsas-restore/*.c files found "
            "in report — gcovr filter/path drift has emptied the coverage "
            "report; the threshold gate cannot run. Failing closed.",
            file=sys.stderr,
        )
    if not found[ECC_DIR]:
        failed = True
        print(
            "[coverage_check] ERROR: no src/lcsas-ecc/*.c files (but main.c) "
            "found in report — the lcsas-ecc floor (#1102) cannot run. "
            "Failing closed.",
            file=sys.stderr,
        )
    if failed:
        return 1

    overall = data.get("line_percent", 0.0)
    print(
        f"[coverage_check] PASS: {found[RESTORE_DIR]} lcsas-restore files >= "
        f"{args.threshold:g}%, {found[ECC_DIR]} lcsas-ecc files >= "
        f"{args.ecc_threshold:g}%  (overall: {overall:.1f}%)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
