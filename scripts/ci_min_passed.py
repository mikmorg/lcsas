#!/usr/bin/env python3
"""Skip-rot floor: fail if a junit run reports fewer passed tests than a floor.

CI installs qemu-user-static + wine so the aarch64/armv7/windows
committed-binary hardening tests actually execute (they skip everywhere
but the dev VM otherwise).  A regression that turns real assertions into
silent skips — an uninstalled dep, a broken fixture, a `pytest.skip` that
swallows a whole module — would keep the suite "green" while quietly
eroding coverage.  This guard counts *passed* tests in the junit XML and
fails the build if it drops below an explicit floor.

passed = sum over <testsuite>(tests - failures - errors - skipped).

Four checks, because a floor alone drifts (#1099, #366 again): the suite
grew from ~550 to 1666 hardening tests under a floor of 540, so about
1100 of them could have turned into skips with CI green.

--min-passed N    fewer than N passed fails.  Catches a lost file or a
                  collection that stopped; set ~2% below a good run.
                  More than 5% above N fails too (#1223: the floors
                  drifted again within five days of the #1099
                  re-baseline): "floor stale: set --min-passed M", M
                  the floor this run's re-baseline would set.  The PR
                  that grows a suite by 5% re-baselines in the same
                  diff.  A floor at the printed re-baseline is never
                  stale, so on a small job (where 2% below rounds to
                  one test below) one test of slack is not stale.
--max-skipped N   more than N skipped fails.  Growth adds passes, not
                  skips, so this one does not drift: a test turning into a
                  skip fails here however large the suite has become.  A PR
                  that adds an opt-in test raises it, on purpose, in the
                  same diff.  A ceiling more than SKIP_SLACK (2) above
                  the skips fails too (#1223: the unit ceiling stayed 10
                  over 3 skips, so seven tests could have turned into
                  skips unseen): "ceiling stale: set --max-skipped M".
                  An xfail is not a skip here: junit files it
                  as one (``<skipped type="pytest.xfail">``), but it ran
                  and failed as expected, and a strict one fails the job
                  (XPASS) the day its bug is fixed.  Xfails are counted
                  and printed apart (#1160: characterization tests).
--max-xfailed N   more than N xfailed fails (#1223).  Xfails left the
                  skip count, so nothing else bounded them: a PR could
                  xfail dozens of tests with only the floor noticing.
                  Like a new skip, a new xfail raises it in the same
                  diff, and a fixed one lowers it: a ceiling above the
                  xfails is stale and fails (an xfail is strict, so its
                  count does not vary from run to run).  pyproject sets
                  xfail_strict, so each one also fails the job (XPASS)
                  the day it starts passing.
--require ID      the test with pytest node id ID (path::[Class::]name)
                  must be in the file and must have passed.  For the
                  few tests a job exists to run.

Every run prints the counts and the values a re-baseline would use, so a
re-baseline is a copy from a good run's log (never raise a floor or lower
a ceiling to chase a flake).
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def count_passed(junit_path: Path) -> int:
    """Return the number of passed testcases across all suites in a junit file."""
    root = ET.parse(junit_path).getroot()
    # The root may be <testsuites> (multiple suites) or a bare <testsuite>.
    suites = root.iter("testsuite")
    total_passed = 0
    for suite in suites:
        tests = int(suite.get("tests", "0"))
        failures = int(suite.get("failures", "0"))
        errors = int(suite.get("errors", "0"))
        skipped = int(suite.get("skipped", "0"))
        total_passed += tests - failures - errors - skipped
    return total_passed


XFAIL_TYPE = "pytest.xfail"


def _is_xfail(case: ET.Element) -> bool:
    return any(child.tag == "skipped" and child.get("type") == XFAIL_TYPE
               for child in case)


def count_xfailed(junit_path: Path) -> int:
    """Return the number of xfailed testcases across all suites.

    pytest's junit writer files an xfail as ``<skipped type="pytest.xfail">``
    and counts it in its suite's ``skipped`` attribute.
    """
    root = ET.parse(junit_path).getroot()
    return sum(1 for case in root.iter("testcase") if _is_xfail(case))


def count_skipped(junit_path: Path) -> int:
    """Return the number of skipped testcases across all suites, xfails
    left out (:func:`count_xfailed` counts those)."""
    root = ET.parse(junit_path).getroot()
    filed = sum(int(s.get("skipped", "0")) for s in root.iter("testsuite"))
    return max(0, filed - count_xfailed(junit_path))


def junit_key(node_id: str) -> tuple[str, str]:
    """(classname, name) pytest's junit writer gives the test *node_id*.

    ``tests/a/test_b.py::TestC::test_d[x]`` -> ``("tests.a.test_b.TestC", "test_d[x]")``.
    """
    parts = node_id.split("::")
    if len(parts) < 2 or not parts[0].endswith(".py"):
        raise ValueError(f"not a pytest node id (path.py::[Class::]name): {node_id!r}")
    module = parts[0][: -len(".py")].replace("/", ".")
    return ".".join([module, *parts[1:-1]]), parts[-1]


def outcomes(junit_path: Path) -> dict[tuple[str, str], str]:
    """{(classname, name): 'passed' | 'failed' | 'error' | 'skipped' | 'xfailed'}
    of every testcase."""
    root = ET.parse(junit_path).getroot()
    found: dict[tuple[str, str], str] = {}
    for case in root.iter("testcase"):
        tags = {child.tag for child in case}
        if "error" in tags:
            outcome = "error"
        elif "failure" in tags:
            outcome = "failed"
        elif _is_xfail(case):
            outcome = "xfailed"
        elif "skipped" in tags:
            outcome = "skipped"
        else:
            outcome = "passed"
        found[(case.get("classname", ""), case.get("name", ""))] = outcome
    return found


def rebaseline_floor(passed: int) -> int:
    """The floor a re-baseline from this run would set: ~2% below, and
    never 0 while the run passed anything (a 1-test job keeps 1)."""
    return max(1, passed * 98 // 100) if passed else 0


def rebaseline(passed: int, skipped: int) -> str:
    """The values a re-baseline from this run would set."""
    return f"--min-passed {rebaseline_floor(passed)} --max-skipped {skipped}"


STALE_PERCENT = 105


def floor_is_stale(passed: int, floor: int) -> bool:
    """True when *passed* is more than 5% above *floor* (#1223).

    A floor this far below the suite lets 5% of it turn into skips or
    vanish with CI green.  The second condition keeps the printed
    re-baseline from ever being stale itself: on a small job 2% below
    rounds to one test below (13 -> 12), which is more than 5%.
    """
    return (passed * 100 > floor * STALE_PERCENT
            and rebaseline_floor(passed) > floor)


#: How far a skip ceiling may stand above the skips of a run.  A few
#: skips depend on the runner's image, so the count can move by one or two.
SKIP_SLACK = 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path, help="path to a pytest junit XML file")
    parser.add_argument(
        "--min-passed",
        type=int,
        required=True,
        help="fail if passed test count is below this floor",
    )
    parser.add_argument(
        "--max-skipped",
        type=int,
        default=None,
        help="fail if more than this many tests skipped (xfails not counted), "
             f"or if this is more than {SKIP_SLACK} above the skips",
    )
    parser.add_argument(
        "--max-xfailed",
        type=int,
        default=None,
        help="fail if more, or fewer, than this many tests xfailed",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NODE_ID",
        help="fail unless this test (path.py::[Class::]name) passed; repeatable",
    )
    args = parser.parse_args(argv)

    if not args.junit.is_file():
        print(f"ci_min_passed: junit file not found: {args.junit}", file=sys.stderr)
        return 2

    passed = count_passed(args.junit)
    skipped = count_skipped(args.junit)
    xfailed = count_xfailed(args.junit)
    print(f"ci_min_passed: passed={passed} skipped={skipped} xfailed={xfailed} "
          f"(a re-baseline from this run: {rebaseline(passed, skipped)} "
          f"--max-xfailed {xfailed})")
    failed = False
    if passed < args.min_passed:
        failed = True
        print(
            f"ci_min_passed: FAIL — passed={passed} < floor={args.min_passed}. "
            f"Skip-rot: a test that used to run is now skipping/erroring, or a "
            f"dep/fixture broke.  Investigate before re-baselining the floor.",
            file=sys.stderr,
        )
    if floor_is_stale(passed, args.min_passed):
        failed = True
        print(
            f"ci_min_passed: FAIL — floor stale: set --min-passed "
            f"{rebaseline_floor(passed)} (passed={passed} is more than 5% "
            f"above floor={args.min_passed}, so that many tests could stop "
            f"running with this job green).  Re-baseline in this PR.",
            file=sys.stderr,
        )
    if args.max_skipped is not None and skipped > args.max_skipped:
        failed = True
        print(
            f"ci_min_passed: FAIL — skipped={skipped} > ceiling={args.max_skipped}. "
            f"A test that used to run here now skips (see the -rs summary for "
            f"why), or a new test skips in this job: then raise the ceiling in "
            f"the same PR and say where it runs.",
            file=sys.stderr,
        )
    if args.max_skipped is not None and args.max_skipped > skipped + SKIP_SLACK:
        failed = True
        print(
            f"ci_min_passed: FAIL — ceiling stale: set --max-skipped {skipped} "
            f"(ceiling={args.max_skipped} is more than {SKIP_SLACK} above "
            f"skipped={skipped}, so that many tests could turn into skips "
            f"with this job green).  Re-baseline in this PR.",
            file=sys.stderr,
        )
    if args.max_xfailed is not None and xfailed > args.max_xfailed:
        failed = True
        print(
            f"ci_min_passed: FAIL — xfailed={xfailed} > ceiling="
            f"{args.max_xfailed}.  A test here is newly marked xfail: if "
            f"that is deliberate (a known bug, its issue named), raise the "
            f"ceiling in the same PR.",
            file=sys.stderr,
        )
    if args.max_xfailed is not None and args.max_xfailed > xfailed:
        failed = True
        print(
            f"ci_min_passed: FAIL — ceiling stale: set --max-xfailed {xfailed} "
            f"(ceiling={args.max_xfailed}, xfailed={xfailed}).  A known bug "
            f"was fixed or its test is gone: lower the ceiling in this PR.",
            file=sys.stderr,
        )
    if args.require:
        seen = outcomes(args.junit)
        for node_id in args.require:
            got = seen.get(junit_key(node_id), "not in the junit file")
            if got != "passed":
                failed = True
                print(f"ci_min_passed: FAIL — required test {node_id}: {got}",
                      file=sys.stderr)
    if failed:
        return 1

    print(f"ci_min_passed: OK — passed={passed} >= floor={args.min_passed}"
          + ("" if args.max_skipped is None
             else f", skipped={skipped} <= ceiling={args.max_skipped}")
          + (f", {len(args.require)} required test(s) passed" if args.require else "")
          + ("" if args.max_xfailed is None
             else f", xfailed={xfailed} <= ceiling={args.max_xfailed}")
          + (f", xfailed={xfailed} (not counted as skips)"
             if xfailed and args.max_xfailed is None else ""))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
