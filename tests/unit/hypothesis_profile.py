"""Hypothesis settings shared by the property tests (#1104).

Not a test module (no ``test_`` prefix).  Importing it loads the profile:

- ``lcsas-ci`` (the default): at most 200 examples a test, no deadline
  (shared CI runners stall), no example database (no ``.hypothesis/``
  folder in the tree), and the failing example printed in full so a red
  CI run can be replayed by hand.
- ``LCSAS_HYPOTHESIS_EXAMPLES=N`` (``lcsas-long``): N examples a test.
  opt-in-gates.yml's property-long job runs it every Monday; by hand,
  e.g. ``LCSAS_HYPOTHESIS_EXAMPLES=20000 pytest tests/unit/test_property_*.py``.

With ``CI`` set, Hypothesis loads its own ``ci`` profile first, and a
profile inherits from the one loaded: ``lcsas-ci`` is derandomized there,
so CI tries the same 200 examples at each push and a PR cannot go red by
chance.  The long run turns that off (#1223): it looks for new examples.

A test whose examples are slow asks for fewer with :func:`examples`; a
long run still gives it N.
"""

from __future__ import annotations

import os

from hypothesis import HealthCheck, settings

_LONG = os.environ.get("LCSAS_HYPOTHESIS_EXAMPLES", "")
LONG_RUN: int | None = int(_LONG) if _LONG.isdigit() and int(_LONG) > 0 else None

settings.register_profile(
    "lcsas-ci",
    max_examples=200,
    deadline=None,
    database=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "lcsas-long",
    parent=settings.get_profile("lcsas-ci"),
    max_examples=LONG_RUN or 200,
    derandomize=False,
)
settings.load_profile("lcsas-long" if LONG_RUN else "lcsas-ci")


def examples(n: int) -> settings:
    """Settings for a test that runs *n* examples in CI (its examples are
    slow), and the long run's count when one is asked for."""
    return settings(max_examples=LONG_RUN or n)
