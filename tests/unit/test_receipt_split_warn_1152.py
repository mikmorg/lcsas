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

import json
import logging
from pathlib import Path

import pytest

from lcsas.burn.next_step import ABORT_FLAG_WHY
from lcsas.burn.receipt import BurnReceipt, receipt_now
from lcsas.cli.main import main
from lcsas.db.sessions import get_staged_iso
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import get_volume_by_label
from tests.unit.test_burn_keeps_status import _setup
from tests.unit.test_owner_leftovers_1144 import AFTER, BEFORE, _split
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import force_status

#: The session was staged then; a split at SPLIT is after the stage and
#: before every receipt's burn date (now).
STAGED = "2020-01-01T00:00:00.000+00:00"
SPLIT = "2021-06-01T00:00:00.000+00:00"
HEAD = "was staged before the password of 'Family' was split"


def _env(tmp_path, monkeypatch, volumes: int):
    """*volumes* volumes of one session staged for Home, never burned in
    this catalog."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=50 if volumes == 1 else tiny_pack_size(2))
    env["conn"].execute("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    env["conn"].commit()
    env["labels"] = [m.volume_label for m in env["manifests"]]
    assert len(env["labels"]) == volumes
    yield env
    env["conn"].close()


@pytest.fixture
def one(tmp_path, monkeypatch):
    yield from _env(tmp_path, monkeypatch, 1)


@pytest.fixture
def two(tmp_path, monkeypatch):
    yield from _env(tmp_path, monkeypatch, 2)


def _receipt(env: dict, label: str, *, verify_passed: bool | None = True,
             burn_date: str | None = None, location: str = "Home",
             name: str = "") -> Path:
    """The receipt ``burn-iso --emit-receipt`` writes for *label*'s ISO."""
    vol = get_volume_by_label(env["conn"], label)
    assert vol is not None
    staged = get_staged_iso(env["conn"], vol.volume_id)
    assert staged is not None
    sha, size = staged
    path = (Path(env["db"]).parent / "incoming"
            / f"{label}_{location}{name}.json")
    BurnReceipt(
        volume_label=label, session_id=env["session_id"], location=location,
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


def test_a_volume_with_no_disc_yet_puts_its_receipt_before_the_abort(
        two, caplog):
    """The second volume may be on a disc burned with burn-iso whose
    receipt is not imported yet: 'session abort' would delete it, and
    its receipt would then be refused (volume not found)."""
    sid, (first, second) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    code, _ = _import(two, caplog, _receipt(two, first))
    assert code == 0
    [warning] = _warnings(caplog)
    assert f"Burn session {sid} ({first}) {HEAD}" in warning
    receipts = warning.index(
        "If one of them was burned with 'lcsas burn-iso', import its "
        "receipt first: 'lcsas session abort' deletes a volume that has "
        "no disc recorded.")
    # #1318: the first volume's disc is now in service at Home, where
    # the second was to go: the abort is named with the flag it needs.
    abort = warning.index(f"Then run 'lcsas session abort {sid}{FLAG}'.")
    deprecate = warning.index(f"'lcsas disc deprecate {first} Home'")
    assert receipts < abort < deprecate
    assert "First run" not in warning
    assert "This run refused" not in warning
    assert second not in warning
    # status, burn and --dry-run keep their wording (#1147).
    from lcsas.burn.next_step import ANY_LOCATION, RefusalKind, plan_burn
    [kept] = [r for r in plan_burn(two["conn"], sid, ANY_LOCATION).refusals
              if r.kind is RefusalKind.SPLIT_BURNED]
    assert f"First run 'lcsas session abort {sid}{FLAG}'." in kept.fix
    assert "burn-iso" not in kept.fix


def test_a_receipt_refused_in_the_run_comes_before_the_abort(two, caplog):
    """The second receipt names Bank, not the location its volume was
    staged for: refused, with its own fix (import again with
    --allow-other-location).  The warning names it and puts that fix
    before the abort, which would delete its volume."""
    sid, (first, second) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    bank = _receipt(two, second, location="Bank")
    code, text = _import(two, caplog, _receipt(two, first), bank)
    assert code == 1
    assert "import it again with --allow-other-location" in text
    [warning] = _warnings(caplog)
    refused = warning.index(
        f"This run refused the receipt of {second}: do what its message "
        "says before you abort the session.")
    assert refused < warning.index(
        f"Then run 'lcsas session abort {sid}{FLAG}'.")
    # Done in that order, the second disc is recorded and the abort
    # deletes no volume.
    caplog.clear()
    assert main(["--config", two["cfg"], "catalog", "import-receipts",
                 "--allow-other-location", str(bank)]) == 0
    assert _discs(two, second) == [("Bank", "ACTIVE")]
    main(["--config", two["cfg"], "session", "abort", sid, "--yes"])
    assert sorted(r[0] for r in two["conn"].execute(
        "SELECT label FROM volumes")) == sorted(two["labels"])


def test_an_unreadable_burn_date_warns(one, caplog):
    [label] = one["labels"]
    _split(one, when=SPLIT)
    code, _ = _import(one, caplog, _receipt(one, label,
                                            burn_date="not a date"))
    assert code == 0
    assert _discs(one, label) == [("Home", "ACTIVE")]
    assert len(_warnings(caplog)) == 1


def test_only_the_disc_burned_after_the_split_is_named(two, caplog):
    sid, (early, late) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    code, _ = _import(
        two, caplog,
        _receipt(two, early, burn_date="2021-01-01T00:00:00+00:00"),
        _receipt(two, late))
    assert code == 0
    [warning] = _warnings(caplog)
    assert f"Burn session {sid} ({late}) {HEAD}" in warning
    assert "That volume was burned before" in warning
    assert f"'lcsas disc deprecate {late} Home'" in warning
    assert early not in warning


def test_a_volume_burned_twice_in_the_run_is_named_once(one, caplog):
    """Two discs of one volume at Home from the same ISO in one run (a
    re-burn): the volume is named once, with one deprecate step."""
    [label] = one["labels"]
    _split(one, when=SPLIT)
    code, _ = _import(
        one, caplog,
        _receipt(one, label, burn_date="2026-01-01T00:00:00+00:00",
                 name="-1"),
        _receipt(one, label, name="-2"))
    assert code == 0
    assert ("Home", "ACTIVE") in _discs(one, label)
    [warning] = _warnings(caplog)
    assert f"({label}) {HEAD}" in warning
    assert "That volume was burned before" in warning
    assert warning.count("lcsas disc deprecate") == 1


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


# -- #1265: the receipt's own refusal, and the run's warning -------------------

#: The sentence a never-burned volume's split fix leads with in an import,
#: while another volume of the session has no disc recorded (#1265).
RECEIPTS_FIRST = (
    "If a volume of this session that has no disc recorded was burned with "
    "'lcsas burn-iso', import its receipt first: 'lcsas session abort' "
    "deletes such a volume. Then discard the session and stage again: "
    "'lcsas session abort {sid}', then 'lcsas stage --for-location Home'.")
#: #1318: the flag the abort of a fix carries when a volume of the
#: session has a disc in service where its never-burned ones were to go.
FLAG = " --allow-incomplete-location"


def _bad_hash(env: dict, label: str) -> Path:
    """A receipt of *label* whose ISO hash is not the staged one."""
    path = _receipt(env, label, name="-bad")
    path.write_text(path.read_text().replace(
        get_staged_iso(env["conn"], get_volume_by_label(
            env["conn"], label).volume_id)[0], "f" * 64))
    return path


@pytest.mark.parametrize("how", ["mismatch", "failed"])
def test_a_refusal_with_other_volumes_imports_their_receipts_first(
        two, caplog, how):
    """#1265: the split's fix of a receipt refused for its ISO hash, or of
    a disc that failed verification, says to import the other volume's
    receipt before the abort that would delete it."""
    sid, (first, second) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    receipt = (_bad_hash(two, first) if how == "mismatch"
               else _receipt(two, first, verify_passed=False))
    _code, text = _import(two, caplog, receipt)
    assert (f"Burn session {sid} ({first}, {second}) {HEAD} (2021-06-01): "
            f"its discs do not show that split, so an heir reading them "
            f"would not know which share cards rebuild the password. "
            f"{RECEIPTS_FIRST.format(sid=sid)}") in text
    assert "Discard it and stage again" not in text


@pytest.mark.parametrize("how", ["mismatch", "failed"])
def test_a_refusal_with_no_other_volume_keeps_its_fix(one, caplog, how):
    """#1265: with no other volume of the session to import, the fix is
    the split's, as before."""
    sid, [label] = one["session_id"], one["labels"]
    _split(one, when=SPLIT)
    receipt = (_bad_hash(one, label) if how == "mismatch"
               else _receipt(one, label, verify_passed=False))
    _code, text = _import(one, caplog, receipt)
    assert (f"Discard it and stage again: 'lcsas session abort {sid}', then "
            f"'lcsas stage --for-location Home'.") in text
    assert "import its receipt first" not in text


def test_a_refusal_that_gave_the_split_fix_is_not_named_again(two, caplog):
    """#1265: the second receipt is refused for its ISO hash, and its
    message ends with the split's fix (abort, then stage).  The warning
    for the first disc does not tell the owner to do that first, then
    its own abort and stage: the packs would be staged twice."""
    sid, (first, second) = two["session_id"], two["labels"]
    _split(two, when=SPLIT)
    code, text = _import(two, caplog, _receipt(two, first),
                         _bad_hash(two, second))
    assert code == 1
    assert f"'lcsas session abort {sid}{FLAG}'" in text
    [warning] = _warnings(caplog)
    assert "This run refused" not in warning
    assert f"Then run 'lcsas session abort {sid}{FLAG}'." in warning


def test_a_failed_replacement_disc_imports_the_other_receipts_first(
        two, caplog):
    """#1265: the first volume has a disc at Home; a receipt of a new
    disc of it there failed (#1207: the disc on record stays).  Its "To
    try again:" gives the split's fix, and says to import the second
    volume's receipt before the abort that would delete it."""
    sid, (first, second) = two["session_id"], two["labels"]
    vol = get_volume_by_label(two["conn"], first)
    assert vol is not None
    force_status(two["conn"], vol.volume_id, "VERIFIED")
    add_volume_copy(two["conn"], vol.volume_id, "Home")
    two["conn"].commit()
    _split(two, when=SPLIT)
    _code, text = _import(two, caplog, _receipt(
        two, first, verify_passed=False))
    assert "The disc of it already recorded at Home is unchanged" in text
    # #1318: the disc at Home is of the same session: the abort's flag.
    assert (f"To try again: Burn session {sid} ({second}) {HEAD} "
            f"(2021-06-01): its discs do not show that split, so an heir "
            f"reading them would not know which share cards rebuild the "
            f"password. {RECEIPTS_FIRST.format(sid=sid + FLAG)}"
            f"{ABORT_FLAG_WHY}") in text
    assert "Discard it and stage again" not in text


def _readback(path: Path, *, burn_date: str | None = None) -> Path:
    """*path* as ``burn-iso --verify-only --emit-receipt`` writes it."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["verify_only"] = True
    if burn_date is not None:
        raw["burn_date"] = burn_date
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_a_yearly_check_of_a_disc_burned_before_the_split_is_not_warned_of(
        one, caplog):
    """Its receipt carries the date of the check as its burn date, so the
    disc looked burned after the split: the warning said to deprecate a
    good disc.  The next year's check says nothing either."""
    [label] = one["labels"]
    code, _ = _import(one, caplog, _receipt(
        one, label, burn_date="2020-02-01T00:00:00.000+00:00"))
    assert code == 0
    _split(one, when=SPLIT)
    for year in ("2022", "2023"):
        code, _ = _import(one, caplog, _readback(
            _receipt(one, label, name=f"-check-{year}"),
            burn_date=f"{year}-02-01T00:00:00.000+00:00"))
        assert code == 0
        assert _warnings(caplog) == []
        assert ("Home", "ACTIVE") in _discs(one, label)


def test_a_check_that_first_records_the_disc_is_warned_of(one, caplog):
    """Burned after the split with no receipt kept, then read back with
    --verify-only: the import records the disc, so it is judged now."""
    [label] = one["labels"]
    _split(one, when=SPLIT)
    code, _ = _import(one, caplog, _readback(_receipt(one, label)))
    assert code == 0
    assert _discs(one, label) == [("Home", "ACTIVE")]
    assert len(_warnings(caplog)) == 1
