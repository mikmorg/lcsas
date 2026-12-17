"""#1248: plain ``lcsas burn`` names no burn of a killed stage.

A session whose stage was killed (its staging folder has no
session.json) keeps its ISOs, so ``burn`` with no ``--session`` lists it
among the sessions that keep ISOs.  ``burn --session S`` refuses it
(#862), so the list gives the abort step, never ``lcsas burn --session
S`` (#1150's rule; O1 S4/S5 made the picker print each refusal's fix).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tests.unit.test_burn_plan_characterization import _run, _text
from tests.unit.test_burn_plan_execution import (
    _burned,
    _killed,
    _killed_fix,
    _waiting,
)


@pytest.mark.parametrize("base", [_burned, _waiting],
                         ids=["burned", "never-burned"])
def test_the_picker_gives_a_killed_stage_its_abort_step(
        tmp_path, monkeypatch, caplog, base: Callable[..., dict]) -> None:
    env = base(tmp_path, monkeypatch)
    _killed(env)
    env["conn"].commit()
    rc, lines = _run(["--config", env["cfg"], "burn", "--device", env["db"],
                      "--no-prompt"], caplog)
    text = _text(lines)
    assert rc == 1
    assert f"  {_killed_fix(env['session_id'])}" in text
    assert not any("lcsas burn --session" in line for line in text)
