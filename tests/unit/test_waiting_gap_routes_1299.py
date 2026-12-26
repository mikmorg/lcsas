"""#1299: the refusal of a stage while a burn session waits (#946) names
the import of receipts, and says "for good" only where it is so."""

from __future__ import annotations

import pytest

from lcsas.burn.orchestrator import WaitingSessionGapError
from tests.unit.test_stage_full_copy_1292 import BANK, HOME, _env


def _refusal(orch, **kwargs) -> str:
    with pytest.raises(WaitingSessionGapError) as excinfo:
        orch.stage(**kwargs)
    return str(excinfo.value)


def test_a_location_stage_names_the_receipts_and_not_for_good(
    tmp_path, monkeypatch,
):
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch)
    first = orch.stage(for_location=HOME, max_volumes=2).session_id
    text = _refusal(orch, for_location=HOME)
    assert "off the new discs. Burn it first" in text
    assert "for good" not in text
    assert (f"(lcsas burn --session {first} --location {HOME})") in text
    assert "lcsas catalog import-receipts <receipt files>" in text
    # The abort deletes volumes with no disc recorded: said last, with
    # the condition.
    assert text.index("import-receipts") < text.index("session abort")
    assert "Only if none of its discs was burned" in text


def test_a_plain_stage_still_says_for_good(tmp_path, monkeypatch):
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch)
    orch.stage(max_volumes=2)
    text = _refusal(orch)
    assert "off the new discs for good. Burn it first" in text
    assert "lcsas catalog import-receipts <receipt files>" in text


def test_a_minimum_fill_tail_is_never_refused_for_another_location(
    tmp_path, monkeypatch, caplog,
):
    """The review's case: home waits, and the bank stage's last volume is
    below its minimum fill.  Its packs wait for the next bank stage, and
    the line that says so names --partial; the stage is not refused
    (#1292), so the refusal itself has no --partial to name."""
    orch, _conn, _order, _home = _env(tmp_path, monkeypatch)
    orch.stage(for_location=HOME)
    assert len(orch.stage(for_location=BANK,
                          min_fill_pct=100.0).manifests) == 2
    assert "pass --partial to stage it now" in caplog.text


def test_a_dry_run_is_refused_like_the_stage(tmp_path, monkeypatch, caplog):
    """#1221: it showed a clean plan for a stage that is then refused."""
    orch, conn, _order, _home = _env(tmp_path, monkeypatch)
    # Nothing waits yet: the plan is shown, and nothing is recorded.
    assert orch.stage(for_location=HOME, dry_run=True).session_id == "dry-run"
    orch.stage(for_location=HOME, max_volumes=2)
    before = conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0]
    caplog.clear()
    text = _refusal(orch, for_location=HOME, dry_run=True)
    assert "[DRY RUN]" in caplog.text  # after the plan
    assert text == _refusal(orch, for_location=HOME)
    assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == before
