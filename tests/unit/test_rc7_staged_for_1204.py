"""A session staged by LCSAS v1.0.0-rc7 or older still waiting (#1204).

Up to rc7, ``stage --for-location L`` recorded the ``[defaults]``
location on the staged volumes, not L, and kept L nowhere.  After an
upgrade, such a volume is found by the form of its timestamps (the
volume and its burn session rows both have SQLite's ``CURRENT_TIMESTAMP``
text, which no release since rc8 writes, #730).  Its location is not
known, so nothing is guessed:

- ``status`` shows it "(for a location not known)" and names the burn
  with ``--location <location>``; in ``--json`` ``staged_for`` is null;
- ``burn`` without ``--location`` refuses it, with ``--location`` it
  records the discs there, and so do a receipt and ``verify``;
- ``stage --for-location`` refuses while it holds packs the stage would
  take, for the location it records too.

The rc7 stage is made by a real stage (fake xorriso) for Bank_Box whose
rows are then put back as rc7 wrote them: the [defaults] location and
``CURRENT_TIMESTAMP`` text.
"""

from __future__ import annotations

import json
import logging
import shlex
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.burn.next_step import ANY_LOCATION, burn_plans
from lcsas.burn.orchestrator import StagedForUnknownError
from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.first_disc import (
    first_disc_refusal,
    staged_elsewhere,
    staged_for,
    staged_for_unknown,
    staged_for_unknown_ids,
)
from lcsas.db.volumes import get_volume_by_id
from tests.unit.test_stage_cli_checks import _counts, _fake_create_iso
from tests.unit.test_stage_cli_checks import _setup as _stage_setup
from tests.unit.unverified_stage import STAGE
from tests.unit.volume_status import force_status

#: As SQLite's CURRENT_TIMESTAMP writes it: what rc7 stored.
RC7_TIME = "2026-11-09 10:00:00"
HEAD = "was staged by LCSAS v1.0.0-rc7 or older"


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _stage(cfg: Path, location: str) -> int:
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        return main(["--config", str(cfg), *STAGE, "--for-location",
                     location])


def _as_rc7_wrote_it(db: Path) -> None:
    """The rows of the staged session as rc7 wrote them: the [defaults]
    location (Home) and CURRENT_TIMESTAMP text."""
    conn = get_connection(db)
    try:
        conn.execute("UPDATE volumes SET location = 'Home', created_at = ?",
                     (RC7_TIME,))
        conn.execute("UPDATE burn_sessions SET created_at = ?", (RC7_TIME,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def staged(tmp_path, caplog):
    """A catalog with one session staged for Bank_Box by this release;
    [defaults] location is Home."""
    cfg, db = _stage_setup(tmp_path)
    cfg.write_text(cfg.read_text().replace(
        "[defaults]\n", '[defaults]\nlocation = "Home"\n', 1))
    assert _stage(cfg, "Bank_Box") == 0, _messages(caplog)
    conn = get_connection(db)
    try:
        sid, vid, label = conn.execute(
            "SELECT sv.session_id, v.volume_id, v.label FROM volumes v "
            "JOIN session_volumes sv USING (volume_id)").fetchone()
    finally:
        conn.close()
    caplog.clear()
    return {"cfg": cfg, "db": db, "sid": str(sid), "vid": int(vid),
            "label": str(label), "globals": f" --config {shlex.quote(str(cfg))}"}


@pytest.fixture
def rc7(staged):
    """The same session, as rc7 recorded it."""
    _as_rc7_wrote_it(staged["db"])
    return staged


# -- finding it ----------------------------------------------------------------

def test_a_stage_by_this_release_records_its_location(staged):
    conn = get_connection(staged["db"])
    try:
        assert staged_for_unknown_ids(conn) == set()
        vol = get_volume_by_id(conn, staged["vid"])
        assert staged_for(conn, vol) == "Bank_Box"
        assert staged_elsewhere(conn, vol, "Home")
        [plan] = burn_plans(conn)
        assert plan.location == "Bank_Box" and not plan.location_unknown
    finally:
        conn.close()


def test_an_rc7_stage_is_found_by_both_of_its_timestamps(rc7):
    conn = get_connection(rc7["db"])
    try:
        assert staged_for_unknown_ids(conn) == {rc7["vid"]}
        vol = get_volume_by_id(conn, rc7["vid"])
        assert staged_for_unknown(conn, vol)
        assert staged_for(conn, vol) is None
        [plan] = burn_plans(conn)
        assert plan.location == ANY_LOCATION and plan.location_unknown
        assert plan.waiting == (rc7["label"],)

        # One row in the new form is a later release's: not rc7's stage.
        new = "2026-11-12T10:00:00.000+00:00"
        conn.execute("UPDATE volumes SET created_at = ?", (new,))
        assert staged_for_unknown_ids(conn) == set()
        conn.execute("UPDATE volumes SET created_at = ?", (RC7_TIME,))
        conn.execute("UPDATE burn_sessions SET created_at = ?", (new,))
        assert staged_for_unknown_ids(conn) == set()
        conn.execute("UPDATE burn_sessions SET created_at = ?", (RC7_TIME,))
        assert staged_for_unknown_ids(conn) == {rc7["vid"]}
        # Once burned it waits no more, but its first disc is still
        # checked against no location until it is verified.
        force_status(conn, rc7["vid"], "BURNED")
        assert staged_for_unknown_ids(conn) == set()
        burned = get_volume_by_id(conn, rc7["vid"])
        assert not staged_for_unknown(conn, burned)
        assert staged_for(conn, burned) is None
        force_status(conn, rc7["vid"], "VERIFIED")
        assert staged_for(conn, get_volume_by_id(conn, rc7["vid"])) is None
        conn.rollback()
    finally:
        conn.close()


def test_the_first_disc_checks_have_no_location_to_compare(rc7):
    """A receipt, ``verify --disc --location`` and ``burn --location``
    record the first disc where they say: never refused as "staged for
    Home", the location rc7 recorded whatever it was staged for."""
    conn = get_connection(rc7["db"])
    try:
        vol = get_volume_by_id(conn, rc7["vid"])
        for location in ("Bank_Box", "Home"):
            assert not staged_elsewhere(conn, vol, location)
            assert first_disc_refusal(conn, vol, location,
                                      check_hash=False) is None
    finally:
        conn.close()


# -- burn ------------------------------------------------------------------------

@pytest.mark.parametrize("named", [False, True])
def test_burn_without_location_is_refused(rc7, caplog, named):
    session = ["--session", rc7["sid"]] if named else []
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(rc7["cfg"]), "burn", *session,
                     "--dry-run"]) == 1
    text = _messages(caplog)
    assert (f"Burn session {rc7['sid']} ({rc7['label']}) {HEAD}, which "
            "recorded the [defaults] location on every volume it staged, "
            "even with --for-location, so the location its discs are for "
            "is not known. If it was staged without --for-location, its "
            "discs are for Home.") in text
    assert (f"Name the location when you burn them: lcsas{rc7['globals']} "
            f"burn --session {rc7['sid']} --location <location>. Nothing "
            "was burned.") in text
    assert "(the discs would be recorded there)" not in text
    assert "Location: Home" not in text


def test_burn_with_location_records_the_discs_there(rc7, caplog):
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(rc7["cfg"]), "burn", "--location",
                     "Bank_Box", "--dry-run"]) == 0
    text = _messages(caplog)
    assert "; for location Bank_Box)." in text
    assert "  Location: Bank_Box (the discs would be recorded there)" in text
    assert "--allow-other-location" not in text


def test_burn_picking_the_session_says_its_location_is_not_known(rc7, caplog):
    with caplog.at_level(logging.INFO, logger="lcsas"):
        main(["--config", str(rc7["cfg"]), "burn", "--dry-run"])
    assert (f"({rc7['label']}; for a location not known)."
            in _messages(caplog))


# -- status ----------------------------------------------------------------------

def test_status_says_the_location_is_not_known(rc7, caplog, capsys):
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(rc7["cfg"]), "status"]) == 0
    text = _messages(caplog)
    assert "(for a location not known)" in text
    assert "(for Home)" not in text
    assert f"lcsas burn --session {rc7['sid']} --location <location>" in text
    assert (f"WARNING: Burn session {rc7['sid']} ({rc7['label']}) {HEAD}"
            in text)
    assert ("If it was staged without --for-location, its discs are for "
            "Home.") in text
    assert (f"Name the location when you burn them: lcsas{rc7['globals']} "
            f"burn --session {rc7['sid']} --location <location>.") in text

    capsys.readouterr()
    assert main(["--config", str(rc7["cfg"]), "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    [vol] = [v for v in doc["volumes"] if v["label"] == rc7["label"]]
    assert vol["staged_for"] is None
    assert doc["staged_for_unknown"] == [rc7["label"]]
    assert doc["waiting"] == [rc7["label"]]
    assert all(not loc["waiting"] for loc in doc["locations"].values())


def test_status_of_a_stage_by_this_release_is_unchanged(staged, caplog,
                                                        capsys):
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(staged["cfg"]), "status"]) == 0
    text = _messages(caplog)
    assert "(for Bank_Box)" in text
    assert "not known" not in text
    capsys.readouterr()
    assert main(["--config", str(staged["cfg"]), "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["staged_for_unknown"] == []
    [vol] = doc["volumes"]
    assert vol["staged_for"] == "Bank_Box"


# -- stage -----------------------------------------------------------------------

@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("location", ["Bank_Box", "Home"])
def test_stage_for_a_location_refuses_while_it_waits(rc7, caplog, dry_run,
                                                     location):
    """For Bank_Box (where it really is for) it would master a second set
    of discs; for Home (the location rc7 recorded) nothing says it is
    for Home, so it holds nothing back there either."""
    before = _counts(rc7["db"])
    g = rc7["globals"]
    with caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(rc7["cfg"]), *STAGE, "--for-location",
                   location, *(["--dry-run"] if dry_run else [])])
    assert rc == 1
    text = _messages(caplog)
    assert f"Burn session {rc7['sid']} ({rc7['label']}) {HEAD}" in text
    assert (f"Staging for {location} now could put the same packs on a "
            "second set of discs.") in text
    assert f"(lcsas{g} burn --session {rc7['sid']} --location <location>)" \
        in text
    assert f"(lcsas{g} catalog import-receipts <receipt files>)" in text
    assert (f"or, only if no disc of it was burned, discard it (lcsas{g} "
            f"session abort {rc7['sid']}).") in text
    assert "Then stage again. Nothing was staged." in text
    assert "[DRY RUN]" not in text
    assert _counts(rc7["db"]) == before


def test_the_refusal_names_the_session_through_the_api(rc7):
    """``stage`` refuses on every caller's path, a dry run too."""
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.settings import load_config

    config = load_config(rc7["cfg"])
    conn = get_connection(rc7["db"])
    try:
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock())
        with pytest.raises(StagedForUnknownError) as raised:
            orch.stage(for_location="Bank_Box", dry_run=True)
    finally:
        conn.close()
    assert raised.value.sessions == {rc7["sid"]: [rc7["label"]]}
    assert raised.value.location == "Bank_Box"
    assert str(raised.value).endswith("Nothing was staged.")


def test_after_the_session_is_aborted_the_stage_runs(rc7, caplog):
    assert main(["--config", str(rc7["cfg"]), "session", "abort", "--yes",
                 rc7["sid"]]) == 0, _messages(caplog)
    assert _counts(rc7["db"])[0] == 0
    caplog.clear()
    assert _stage(rc7["cfg"], "Bank_Box") == 0, _messages(caplog)
    conn = get_connection(rc7["db"])
    try:
        assert [r[0] for r in conn.execute(
            "SELECT location FROM volumes")] == ["Bank_Box"]
        assert staged_for_unknown_ids(conn) == set()
    finally:
        conn.close()


# -- the other cases: the step status names (review of #1247) ----------------

def _staging_dir(db: Path) -> Path:
    conn = get_connection(db)
    try:
        return Path(conn.execute(
            "SELECT staging_dir FROM burn_sessions").fetchone()[0])
    finally:
        conn.close()


def _status_and_stage(env, caplog) -> tuple[str, str]:
    """The text of ``status``, then of ``stage --for-location Bank_Box
    --dry-run`` (refused, nothing changed)."""
    cfg = str(env["cfg"])
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", cfg, "status"]) == 0
    status = _messages(caplog)
    caplog.clear()
    before = _counts(env["db"])
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", cfg, *STAGE, "--for-location",
                     "Bank_Box", "--dry-run"]) == 1
    stage = _messages(caplog)
    assert _counts(env["db"]) == before
    assert (f"Burn session {env['sid']} ({env['label']}) {HEAD}" in stage)
    assert "Nothing was staged." in stage
    return status, stage


def _plain_burn(env, caplog, *extra: str) -> str:
    """The text of ``burn --dry-run`` with no --location (refused)."""
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(env["cfg"]), "burn", *extra,
                     "--dry-run"]) == 1
    text = _messages(caplog)
    assert f"Burn session {env['sid']} ({env['label']}) {HEAD}" in text
    assert "Nothing was burned." in text
    assert "(the discs would be recorded there)" not in text
    return text


def test_iso_gone_names_reconcile_not_a_burn(rc7, caplog):
    for iso in _staging_dir(rc7["db"]).glob("*.iso"):
        iso.unlink()
    status, stage = _status_and_stage(rc7, caplog)
    g = rc7["globals"]
    assert "'lcsas catalog reconcile --fix' deletes them" in status
    assert "Name the location when you burn them" not in status
    assert ("Its ISO images are gone, so it cannot be burned: if the discs "
            "were burned on another computer, import their receipts "
            f"(lcsas{g} catalog import-receipts <receipt files>); otherwise "
            f"lcsas{g} catalog reconcile --fix deletes its volumes from the "
            "catalog and returns the packs to the unarchived pool.") in stage
    assert "burn --session" not in stage
    assert "Then stage again. Nothing was staged." in stage


@pytest.mark.parametrize("how", ["killed", "incomplete"])
def test_unfinished_stage_names_abort_not_a_burn(rc7, caplog, how):
    if how == "killed":
        (_staging_dir(rc7["db"]) / "session.json").unlink()
    else:
        conn = get_connection(rc7["db"])
        conn.execute("UPDATE session_volumes SET iso_sha256 = ''")
        conn.commit()
        conn.close()
    status, stage = _status_and_stage(rc7, caplog)
    g = rc7["globals"]
    assert f"lcsas session abort {rc7['sid']}" in status \
        or "Run 'lcsas session abort <id>' for session" in status
    assert ("Its stage did not finish, so do not burn it: discard the "
            f"session (lcsas{g} session abort {rc7['sid']}).") in stage
    assert "burn --session" not in stage
    assert "Then stage again. Nothing was staged." in stage


def test_a_burned_unrecorded_disc_names_verify(rc7, caplog):
    conn = get_connection(rc7["db"])
    conn.execute(
        "INSERT INTO volume_events (volume_id, event_type, location, detail) "
        "VALUES (?, 'VERIFY_PASS', 'Bank_Box', 'Disc verify')", (rc7["vid"],))
    conn.commit()
    conn.close()
    status, stage = _status_and_stage(rc7, caplog)
    g = rc7["globals"]
    assert "were burned, but no disc of them is recorded" in status
    assert ("A disc of it may have been burned, but none is recorded: for "
            f"each disc you hold, run lcsas{g} verify {rc7['label']} --disc "
            "--location <where it is kept>, or import its burn receipt "
            f"(lcsas{g} catalog import-receipts <receipt files>).") in stage
    assert "session abort" not in stage
    assert "burn --session" not in stage
    assert "Then stage again. Nothing was staged." in stage
    # Plain burn names the same step, never a burn (review of #1247).
    for extra in ((), ("--session", rc7["sid"])):
        burn = _plain_burn(rc7, caplog, *extra)
        assert (f"lcsas{g} verify {rc7['label']} --disc --location <where "
                "it is kept>") in burn
        assert "Name the location when you burn them" not in burn
        assert "burn --session" not in burn


def test_staged_before_a_split_no_line_names_a_burn(rc7, caplog):
    """#1150: 'burn' refuses a session staged before a password split, so
    neither status nor stage names that burn; both give the split's fix."""
    from tests.unit.split_rows import write_split_row

    conn = get_connection(rc7["db"])
    write_split_row(conn, "fam", 2, 3, 12345,
                    split_at="2026-11-10T00:00:00.000+00:00")
    conn.close()
    status, stage = _status_and_stage(rc7, caplog)
    burns = [_plain_burn(rc7, caplog, *extra)
             for extra in ((), ("--session", rc7["sid"]))]
    for text in (status, stage, *burns):
        assert "was staged before the password of 'fam' was split" in text
        assert f"burn --session {rc7['sid']}" not in text
        assert "Name the location when you burn them" not in text
    assert "(for a location not known)" in status
    # The split's fix already says to stage again: not said twice.
    assert "Then stage again." not in stage
    assert stage.rstrip().endswith(
        "then 'lcsas stage --for-location <location>'. Nothing was staged.")
