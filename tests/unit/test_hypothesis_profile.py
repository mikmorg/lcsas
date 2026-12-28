"""The property tests' long run looks for new examples (#1223, tests-ci-12).

With ``CI`` set, Hypothesis loads its own ``ci`` profile, which is
derandomized, and a profile that says nothing inherits that: a long run
in CI would have tried the same examples every week.  Each case runs in
a new process, since importing the profile module loads a profile for
the whole test run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHOW = (
    "from tests.unit import hypothesis_profile\n"
    "from hypothesis import settings\n"
    "slow = hypothesis_profile.examples(7)\n"
    "print(settings.default.derandomize, settings.default.max_examples,\n"
    "      slow.derandomize, slow.max_examples)\n"
)


def _profile(**extra: str) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "LCSAS_HYPOTHESIS_EXAMPLES"}
    env.update(CI="true", PYTHONPATH=os.pathsep.join(
        [str(ROOT), str(ROOT / "src"), env.get("PYTHONPATH", "")]))
    res = subprocess.run([sys.executable, "-c", SHOW], cwd=ROOT, env={**env, **extra},
                         capture_output=True, text=True, timeout=60, check=False)
    assert res.returncode == 0, res.stderr
    return res.stdout.split()


@pytest.mark.parametrize("count", ["2000", "20000"])
def test_the_long_run_in_ci_is_random(count: str) -> None:
    assert _profile(LCSAS_HYPOTHESIS_EXAMPLES=count) == ["False", count, "False", count]


def test_a_push_in_ci_tries_the_same_200_examples() -> None:
    """A PR must not go red by chance, on a bug it did not make."""
    assert _profile() == ["True", "200", "True", "7"]
