"""Unit tests for scripts/ci_min_passed.py — the CI skip-rot floor.

The floor script parses a pytest junit XML and exits non-zero when the
passed-test count drops below a declared minimum, so a regression that
silently turns assertions into skips can't keep CI green (GATE-02).
"""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "scripts" / "ci_min_passed.py"

_spec = importlib.util.spec_from_file_location("ci_min_passed", _SCRIPT)
assert _spec is not None and _spec.loader is not None
_cmp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_cmp)


def _write_junit(
    path: Path, *, tests: int, failures: int = 0, errors: int = 0, skipped: int = 0
) -> Path:
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        f'<testsuite name="pytest" errors="{errors}" failures="{failures}" '
        f'skipped="{skipped}" tests="{tests}" time="1.0">'
        "</testsuite></testsuites>"
    )
    return path


def test_count_passed_subtracts_skips_and_failures(tmp_path: Path) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=20, failures=1, errors=1, skipped=3)
    assert _cmp.count_passed(f) == 15


def test_count_passed_bare_testsuite_root(tmp_path: Path) -> None:
    f = tmp_path / "bare.xml"
    f.write_text(
        '<testsuite name="pytest" errors="0" failures="0" '
        'skipped="2" tests="10" time="1.0"></testsuite>'
    )
    assert _cmp.count_passed(f) == 8


def test_count_passed_multiple_suites_summed(tmp_path: Path) -> None:
    f = tmp_path / "multi.xml"
    f.write_text(
        '<testsuites name="pytest tests">'
        '<testsuite name="a" errors="0" failures="0" skipped="1" tests="5"/>'
        '<testsuite name="b" errors="0" failures="0" skipped="0" tests="4"/>'
        "</testsuites>"
    )
    assert _cmp.count_passed(f) == 8


def test_at_floor_passes(tmp_path: Path) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=15)
    rc = _cmp.main([str(f), "--min-passed", "15"])
    assert rc == 0


def test_below_floor_fails(tmp_path: Path) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=20, skipped=10)
    rc = _cmp.main([str(f), "--min-passed", "15"])
    assert rc == 1


def test_above_floor_passes(tmp_path: Path) -> None:
    # 50 is within 5% of 48 (#1223: further above is a stale floor).
    f = _write_junit(tmp_path / "j.xml", tests=50)
    rc = _cmp.main([str(f), "--min-passed", "48"])
    assert rc == 0


def test_missing_file_errors(tmp_path: Path) -> None:
    rc = _cmp.main([str(tmp_path / "nope.xml"), "--min-passed", "1"])
    assert rc == 2


def test_min_passed_required(tmp_path: Path) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=5)
    with pytest.raises(SystemExit):
        _cmp.main([str(f)])


# --- #1099: a skip ceiling and required tests, so the floor cannot drift --


def _write_cases(path: Path) -> Path:
    """A junit file as pytest writes it: 2 passed, 1 skipped, 1 xfail, 1 failed."""
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">'
        '<testsuite name="pytest" errors="0" failures="1" skipped="2" tests="5">'
        '<testcase classname="tests.integration.test_ecc_repair" name="test_a"/>'
        '<testcase classname="tests.unit.test_x.TestY" name="test_b[p-1]"/>'
        '<testcase classname="tests.integration.test_ecc_repair" name="test_c">'
        '<skipped type="pytest.skip" message="no runnable lcsas-ecc"/></testcase>'
        '<testcase classname="tests.unit.test_x" name="test_d">'
        '<skipped type="pytest.xfail" message="known"/></testcase>'
        '<testcase classname="tests.unit.test_x" name="test_e">'
        '<failure message="boom"/></testcase>'
        "</testsuite></testsuites>"
    )
    return path


def test_count_skipped_leaves_xfail_out(tmp_path: Path) -> None:
    """junit files the xfail as a skip (suite skipped="2"); it is counted
    apart, and still not as a pass."""
    f = _write_cases(tmp_path / "j.xml")
    assert _cmp.count_skipped(f) == 1
    assert _cmp.count_xfailed(f) == 1
    assert _cmp.count_passed(f) == 2


def _write_xfails(path: Path, *, skips: int, xfails: int, passes: int) -> Path:
    """A junit file in the exact shape pytest 9 writes an xfail."""
    cases = (
        [f'<testcase classname="tests.unit.t" name="p{i}" time="0.1" />'
         for i in range(passes)]
        + [f'<testcase classname="tests.unit.t" name="s{i}" time="0.0">'
           '<skipped type="pytest.skip" message="no tool">t.py:1: no tool'
           '</skipped></testcase>' for i in range(skips)]
        + [f'<testcase classname="tests.unit.t" name="x{i}" time="0.1">'
           '<skipped type="pytest.xfail" message="#1157: known bug" />'
           '</testcase>' for i in range(xfails)]
    )
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">'
        f'<testsuite name="pytest" errors="0" failures="0" '
        f'skipped="{skips + xfails}" tests="{passes + skips + xfails}">'
        + "".join(cases) + "</testsuite></testsuites>"
    )
    return path


def test_xfails_do_not_count_against_the_skip_ceiling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1162: 12 strict xfails (#1160's characterization tests) plus 3 real
    skips must pass a ceiling of 5; the summary names the xfails."""
    f = _write_xfails(tmp_path / "j.xml", skips=3, xfails=12, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20", "--max-skipped", "5"]) == 0
    out = capsys.readouterr().out
    assert "passed=20 skipped=3 xfailed=12 " in out
    assert "--min-passed 19 --max-skipped 3" in out
    assert "xfailed=12 (not counted as skips)" in out
    # Real skips still fail the ceiling, and xfails are still not passes.
    f = _write_xfails(tmp_path / "k.xml", skips=11, xfails=12, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20", "--max-skipped", "5"]) == 1
    assert _cmp.main([str(f), "--min-passed", "21"]) == 1


def test_skip_ceiling_fails_above_and_passes_at(tmp_path: Path) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=100, skipped=5)
    assert _cmp.main([str(f), "--min-passed", "93", "--max-skipped", "4"]) == 1
    assert _cmp.main([str(f), "--min-passed", "93", "--max-skipped", "5"]) == 0


def test_skip_ceiling_catches_rot_a_drifted_floor_misses(tmp_path: Path) -> None:
    """#1099: 1100 of 1666 tests turning into skips passed a floor of 540."""
    # 558 passed: well inside 5% of 540, so the stale check stays out of
    # this test's way.
    f = _write_junit(tmp_path / "j.xml", tests=1700, skipped=1142)
    assert _cmp.main([str(f), "--min-passed", "540"]) == 0  # the old gate
    assert _cmp.main([str(f), "--min-passed", "540", "--max-skipped", "45"]) == 1


def test_junit_key_maps_node_ids() -> None:
    assert _cmp.junit_key("tests/integration/test_ecc_repair.py::test_a") == (
        "tests.integration.test_ecc_repair", "test_a")
    assert _cmp.junit_key("tests/unit/test_x.py::TestY::test_b[p-1]") == (
        "tests.unit.test_x.TestY", "test_b[p-1]")
    with pytest.raises(ValueError):
        _cmp.junit_key("test_a")


def test_require_passes_only_for_a_passed_test(tmp_path: Path) -> None:
    f = _write_cases(tmp_path / "j.xml")
    base = [str(f), "--min-passed", "1"]
    assert _cmp.main([*base, "--require",
                      "tests/integration/test_ecc_repair.py::test_a"]) == 0
    assert _cmp.main([*base, "--require",
                      "tests/unit/test_x.py::TestY::test_b[p-1]"]) == 0
    # Skipped, xfailed, failed, or not there at all: each fails the job.
    for node in ("tests/integration/test_ecc_repair.py::test_c",
                 "tests/unit/test_x.py::test_d",
                 "tests/unit/test_x.py::test_e",
                 "tests/unit/test_x.py::test_gone"):
        assert _cmp.main([*base, "--require", node]) == 1, node


def test_output_names_the_rebaseline(tmp_path: Path,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    f = _write_junit(tmp_path / "j.xml", tests=1000, skipped=7)
    assert _cmp.main([str(f), "--min-passed", "973"]) == 0
    assert "--min-passed 973 --max-skipped 7" in capsys.readouterr().out


# --- #1223 tests-ci-10: a floor more than 5% below the suite is stale -----


def test_a_floor_more_than_5_percent_below_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The floors drifted again within five days of the #1099 re-baseline
    (unit 5350 under 7033 passed): a floor more than 5% below the passed
    count fails, naming the value to set."""
    f = _write_junit(tmp_path / "j.xml", tests=1000)
    assert _cmp.main([str(f), "--min-passed", "952"]) == 1  # 1000 > 999.6
    assert "floor stale: set --min-passed 980" in capsys.readouterr().err
    assert _cmp.main([str(f), "--min-passed", "953"]) == 0  # 1000 <= 1000.65
    # The #1099 drift itself: 7033 passed over a floor of 5350.
    f = _write_junit(tmp_path / "u.xml", tests=7033)
    assert _cmp.main([str(f), "--min-passed", "5350"]) == 1
    assert "floor stale: set --min-passed 6892" in capsys.readouterr().err


def test_the_printed_rebaseline_is_never_stale() -> None:
    """A floor copied from the printed re-baseline must pass the staleness
    check, small jobs included: 2% below 13 rounds to 12, more than 5%
    below, and must still not be called stale."""
    for n in range(10001):
        floor = _cmp.rebaseline_floor(n)
        assert not _cmp.floor_is_stale(n, floor), (n, floor)
        assert not _cmp.floor_is_stale(n, n), n
    assert _cmp.floor_is_stale(4, 2)
    assert not _cmp.floor_is_stale(4, 3)
    assert not _cmp.floor_is_stale(13, 12)
    assert _cmp.floor_is_stale(13, 11)


def test_rebaseline_never_suggests_a_zero_floor_for_a_passing_job() -> None:
    # 1 * 98 // 100 == 0: a floor that would accept a job running nothing.
    assert _cmp.rebaseline(1, 0) == "--min-passed 1 --max-skipped 0"
    assert _cmp.rebaseline(32, 1) == "--min-passed 31 --max-skipped 1"
    assert _cmp.rebaseline(0, 3) == "--min-passed 0 --max-skipped 3"


# --- #1223 x-rc16-diff-6: an xfail ceiling, as a skip has --------------


def test_xfail_ceiling_fails_above_and_passes_at(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Xfails left the skip count (#1162), so nothing bounded them: a PR
    could xfail dozens of tests with only the floor noticing."""
    f = _write_xfails(tmp_path / "j.xml", skips=3, xfails=15, passes=20)
    base = [str(f), "--min-passed", "20", "--max-skipped", "3"]
    assert _cmp.main([*base, "--max-xfailed", "14"]) == 1
    assert "xfailed=15 > ceiling=14" in capsys.readouterr().err
    assert _cmp.main([*base, "--max-xfailed", "15"]) == 0
    out = capsys.readouterr().out
    assert "--min-passed 19 --max-skipped 3 --max-xfailed 15" in out
    assert "xfailed=15 <= ceiling=15" in out
    # Without the flag the xfails are only counted, as before.
    assert _cmp.main(base) == 0


def test_xfail_ceiling_zero_catches_a_first_xfail(tmp_path: Path) -> None:
    f = _write_xfails(tmp_path / "j.xml", skips=0, xfails=1, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20", "--max-skipped", "0",
                      "--max-xfailed", "0"]) == 1
    f = _write_xfails(tmp_path / "k.xml", skips=0, xfails=0, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20", "--max-skipped", "0",
                      "--max-xfailed", "0"]) == 0


# --- #1223: a ceiling above the run is stale, as a floor below it is ----


@pytest.mark.parametrize("skips, ceiling, rc", [
    (3, 3, 0), (3, 5, 0), (3, 6, 1),
    (3, 10, 1),  # the unit ceiling as it stood until rc18
    (0, 0, 0), (0, 2, 0), (0, 3, 1),
])
def test_a_skip_ceiling_more_than_two_above_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    skips: int, ceiling: int, rc: int,
) -> None:
    f = _write_xfails(tmp_path / "j.xml", skips=skips, xfails=0, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20",
                      "--max-skipped", str(ceiling)]) == rc
    said = f"ceiling stale: set --max-skipped {skips} " in capsys.readouterr().err
    assert said == bool(rc)


@pytest.mark.parametrize("xfails, ceiling, rc", [
    (1, 1, 0), (1, 2, 1), (0, 0, 0), (0, 1, 1),
])
def test_an_xfail_ceiling_above_the_xfails_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    xfails: int, ceiling: int, rc: int,
) -> None:
    f = _write_xfails(tmp_path / "j.xml", skips=0, xfails=xfails, passes=20)
    assert _cmp.main([str(f), "--min-passed", "20",
                      "--max-xfailed", str(ceiling)]) == rc
    said = f"ceiling stale: set --max-xfailed {xfails} " in capsys.readouterr().err
    assert said == bool(rc)


# --- #1228: a deleted test must not stay required by a workflow -----------


def _defines(node_id: str) -> bool:
    """Whether the test file of *node_id* defines the test it names."""
    file, *names = node_id.split("::")
    path = REPO_ROOT / file
    if not path.is_file():
        return False
    body: list[ast.stmt] = ast.parse(path.read_text(encoding="utf-8")).body
    for name in names:
        found = [n for n in body if isinstance(
            n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == name]
        if not found:
            return False
        body = found[0].body
    return True


def test_every_required_test_exists() -> None:
    """Else its CI job is red on every run, which no local run shows."""
    required: list[tuple[str, str]] = []
    for workflow in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        # target-fs.yml names its one file once, as f=tests/...
        for file in re.findall(r"^\s*f=(tests/\S+)$", text, re.M):
            text = text.replace("$f::", f"{file}::")
        ids = re.findall(r"""--require[ =]["']?([^\s"'\[]+::[^\s"'\[]+)""", text)
        required += [(workflow.name, node_id) for node_id in ids]
    assert {name for name, _ in required} >= {"test.yml", "target-fs.yml"}, (
        "the pattern no longer finds --require")
    assert [r for r in required if not _defines(r[1])] == []
