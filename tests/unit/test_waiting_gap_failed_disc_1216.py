"""#1216: the refusal of a stage while a session waits (#946), when the
session waits because a disc of it failed its check.

It says which disc failed and that the ISO is kept to burn it again, and
offers the abort only as far as ``session abort`` allows it.
"""

from __future__ import annotations

import hashlib

import pytest

from lcsas.burn.orchestrator import WaitingSessionGapError
from tests.unit.test_session_pipeline import _wire_drive_identity
from tests.unit.test_stage_full_copy_1292 import HOME, _env


def _burned(tmp_path, monkeypatch, *passed: bool):
    """One volume staged for HOME for each of *passed*, all burned there;
    the disc of each passes its check or not.  The rest of the three
    packs is still to be staged."""
    orch, conn, _order, _home = _env(tmp_path, monkeypatch)
    _wire_drive_identity(orch._xorriso)
    results = iter(passed)

    def read_back(_device: str, length: int) -> str:
        return (hashlib.sha256(b"\0" * length).hexdigest()
                if next(results) else "0" * 64)

    orch._device_reader = read_back
    session = orch.stage(max_volumes=len(passed))
    receipts = orch.burn_session(session.session_id, HOME)
    assert [r.verify_passed for r in receipts] == list(passed)
    return (orch, conn, session.session_id,
            [m.volume_label for m in session.manifests])


def _refusal(orch, for_location: str | None) -> str:
    with pytest.raises(WaitingSessionGapError) as excinfo:
        orch.stage(for_location=for_location)
    return str(excinfo.value)


def _failed(label: str) -> str:
    return (f"The last disc of {label} failed its check, and the ISO is "
            f"kept to burn it again.")


@pytest.mark.parametrize("for_location", [None, HOME])
def test_the_only_disc_failed(tmp_path, monkeypatch, for_location) -> None:
    orch, _conn, sid, [label] = _burned(tmp_path, monkeypatch, False)
    text = _refusal(orch, for_location)
    assert (f"Session {sid} ({label}) is staged and waits to be burned. "
            f"{_failed(label)} Staging now would leave") in text
    assert f"Burn it first (lcsas burn --session {sid} --location {HOME})" in (
        text)
    assert "Only if" not in text
    assert text.endswith(f" Or discard it (lcsas session abort {sid}). Then "
                         f"stage again.")
    # The abort it offers works, and the stage then takes every pack.
    orch.abort_session(sid)
    assert len(orch.stage(for_location=for_location).manifests) == 3


@pytest.mark.parametrize("for_location", [None, HOME])
def test_one_failed_and_one_was_not_checked(tmp_path, monkeypatch,
                                            for_location) -> None:
    orch, conn, sid, [bad, other] = _burned(
        tmp_path, monkeypatch, False, False)
    # Take the second failure away: that volume only waits.
    conn.execute(
        "DELETE FROM volume_events WHERE event_type = 'VERIFY_FAIL' AND "
        "volume_id = (SELECT volume_id FROM volumes WHERE label = ?)",
        (other,))
    conn.commit()
    text = _refusal(orch, for_location)
    assert _failed(bad) in text
    assert (f"Only if no good disc of it was burned, you can discard it "
            f"(lcsas session abort {sid}). Then stage again.") in text


@pytest.mark.parametrize("for_location", [None, HOME])
def test_no_abort_is_offered_when_it_is_refused(tmp_path, monkeypatch,
                                                for_location) -> None:
    """The other volume of the session has a disc in service there."""
    orch, _conn, sid, [_good, bad] = _burned(
        tmp_path, monkeypatch, True, False)
    text = _refusal(orch, for_location)
    assert _failed(bad) in text
    assert f"lcsas burn --session {sid} --location {HOME}" in text
    assert "session abort" not in text
    assert text.endswith("Then stage again.")
