"""#1152: ``catalog import-receipts`` warns of a disc burned after a
password split from a session staged before it.

``burn`` refuses that burn (#1141, #1144), but ``burn-iso`` opens no
catalog, so the disc exists when its receipt arrives.  The owner chose
to warn: the disc is recorded, the import says the split text and the
fix of a burned volume (``disc deprecate``, then ``stage
--for-location``), and the exit code is unchanged.

A split before the stage, or after the disc was burned (a receipt
replayed onto a rebuilt catalog), is not warned of.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from lcsas.burn.receipt import BurnReceipt, receipt_now
from lcsas.cli.main import main
from tests.unit.test_burn_keeps_status import _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, BEFORE, _split

#: The session was staged then; a split at SPLIT is after the stage and
#: before every receipt's burn date (now).
STAGED = "2020-01-01T00:00:00.000+00:00"
SPLIT = "2021-06-01T00:00:00.000+00:00"
HEAD = "was staged before the password of 'Family' was split"


def _env(tmp_path, monkeypatch, *, pack_size: int = 50) -> dict:
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=pack_size)
    env["conn"].execute("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    env["conn"].commit()
    env["labels"] = [m.volume_label for m in env["manifests"]]
    return env


@pytest.fixture
def one(tmp_path, monkeypatch):
    """One volume staged for Home, never burned in this catalog."""
    env = _env(tmp_path, monkeypatch)
    yield env
    env["conn"].close()


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Two volumes of one session staged for Home."""
    env = _env(tmp_path, monkeypatch, pack_size=400_000)
    assert len(env["labels"]) == 2
    yield env
    env["conn"].close()


def _receipt(env: dict, label: str, *, verify_passed: bool | None = True,
             burn_date: str | None = None) -> Path:
    """The receipt ``burn-iso --emit-receipt`` writes for *label*'s ISO."""
    sha, size = env["conn"].execute(
        "SELECT sv.iso_sha256, sv.iso_size_bytes FROM session_volumes sv "
        "JOIN volumes v USING (volume_id) WHERE v.label = ?", (label,),
    ).fetchone()
    path = Path(env["db"]).parent / "incoming" / f"{label}_Home.json"
    BurnReceipt(
        volume_label=label, session_id=env["session_id"], location="Home",
        device="/dev/sr0", burn_date=burn_date or receipt_now(),
        iso_sha256=sha, iso_size_bytes=size, verify_passed=verify_passed,
    ).write(path)
    return path


def _import(env: dict, caplog, *receipts: Path) -> tuple[int, str]:
    caplog.clear()
    with caplog.at_level(logging.INFO):
        code = main(["--config", env["cfg"], "catalog", "import-receipts",
                     *map(str, receipts)])
    return code, "\n".join(r.getMessage() for r in caplog.records)


def _discs(env: dict, label: str) -> list[tuple[str, str]]:
    return [tuple(r) for r in env["conn"].execute(
        "SELECT vc.location, vc.status FROM volume_copies vc "
        "JOIN volumes v USING (volume_id) WHERE v.label = ?", (label,))]


def _warnings(caplog) -> list[str]:
    """The import's own split warnings (a failed disc's message names
    the split too, but does not start with WARNING:)."""
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING
            and r.getMessage().startswith("WARNING: ")
            and HEAD in r.getMessage()]


@pytest.mark.parametrize("verify_passed,status", [(True, "VERIFIED"),
                                                  (None, "BURNED")])
def test_a_disc_burned_after_the_split_is_recorded_with_a_warning(
        one, caplog, verify_passed, status):
    sid, [label] = one["session_id"], one["labels"]
    _split(one, when=SPLIT)
    code, _ = _import(one, caplog,
                      _receipt(one, label, verify_passed=verify_passed))
    assert code == 0
    assert _discs(one, label) == [("Home", "ACTIVE")]
    assert one["conn"].execute(
        "SELECT status FROM volumes WHERE label = ?", (label,),
    ).fetchone()[0] == status
    [warning] = _warnings(caplog)
    assert warning.startswith(
        f"WARNING: Burn session {sid} ({label}) {HEAD} (2021-06-01): its "
        "discs do not show that split, so an heir reading them would not "
        "know which share cards rebuild the password.")
    assert (f"record its disc at Home as deprecated ('lcsas disc "
            f"deprecate {label} Home'), then stage the packs again with "
            f"'lcsas stage --for-location Home'") in warning
    assert "lcsas burn --session" not in warning
    assert "session abort" not in warning


def test_no_split_no_warning(one, caplog):
    [label] = one["labels"]
    code, _ = _import(one, caplog, _receipt(one, label))
    assert code == 0
    assert _discs(one, label) == [("Home", "ACTIVE")]
    assert _warnings(caplog) == []


@pytest.mark.parametrize("when", [BEFORE, AFTER],
                         ids=["split before the stage",
                              "split after the burn"])
def test_a_split_outside_stage_to_burn_is_not_warned_of(one, caplog, when):
    """A split before the stage is on the discs.  A split after the burn
    (a receipt replayed onto a rebuilt catalog, or imported late) is like
    any disc burned before it: ``burn`` would not have refused."""
    [label] = one["labels"]
    _split(one, when=when)
    code, _ = _import(one, caplog, _receipt(one, label))
    assert code == 0
    assert _discs(one, label) == [("Home", "ACTIVE")]
    assert _warnings(caplog) == []


def test_a_failed_disc_gets_the_fix_once(one, caplog):
    """A failing receipt records no disc; its own message (reburn_hint)
    already gives the split's fix, so there is no second warning."""
    sid, [label] = one["session_id"], one["labels"]
    _split(one, when=SPLIT)
    code, text = _import(one, caplog,
                         _receipt(one, label, verify_passed=False))
    assert code == 0
    assert _discs(one, label) == []
    assert text.count(HEAD) == 1
    assert f"'lcsas session abort {sid}'" in text
    assert _warnings(caplog) == []


def test_one_warning_for_the_session_after_every_receipt(two, caplog):
    """Two receipts of one session in one run: one warning naming both
    discs, said after both are recorded, so it does not tell the owner
    to abort the session for a volume whose receipt came second."""
    sid, labels = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    code, _ = _import(two, caplog, *(_receipt(two, lb) for lb in labels))
    assert code == 0
    for label in labels:
        assert _discs(two, label) == [("Home", "ACTIVE")]
    [warning] = _warnings(caplog)
    assert f"Burn session {sid} ({', '.join(labels)}) {HEAD}" in warning
    assert "Those volumes were burned before" in warning
    for label in labels:
        assert f"'lcsas disc deprecate {label} Home'" in warning
    assert "session abort" not in warning


def test_a_volume_still_unburned_puts_the_abort_first(two, caplog):
    sid, (first, second) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    code, _ = _import(two, caplog, _receipt(two, first))
    assert code == 0
    [warning] = _warnings(caplog)
    assert f"Burn session {sid} ({first}) {HEAD}" in warning
    assert f"First run 'lcsas session abort {sid}'." in warning
    assert f"'lcsas disc deprecate {first} Home'" in warning
    assert second not in warning


def test_a_receipt_imported_again_says_nothing_more(one, caplog):
    [label] = one["labels"]
    _split(one, when=SPLIT)
    receipt = _receipt(one, label)
    assert _import(one, caplog, receipt)[0] == 0
    assert len(_warnings(caplog)) == 1
    code, text = _import(one, caplog, receipt)
    assert code == 0
    assert "already imported" in text
    assert _warnings(caplog) == []
