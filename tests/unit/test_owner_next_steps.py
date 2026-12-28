"""#1009: the owner's commands name the next step, as a full command.

``burn`` takes the one session waiting to be burned, says what a dry run
would do, and stops cleanly with no drive; ``status`` prints the burn
command and the remedy for packs on one disc; the messages that said the
opposite of the catalog's state are worded to match it.

The catalog is a real file; only xorriso and the device reader are faked
(the fixtures of ``test_burn_keeps_status``).
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.burn.next_step import (
    burn_plans,
    off_disc_clause,
    stageable_pack_count,
)
from lcsas.cli.common import _no_drive_message
from lcsas.cli.main import main
from lcsas.db.sessions import create_session
from lcsas.iso.xorriso import MediaStatus
from lcsas.utils.sizes import size_text
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.tiny_media import tiny_pack_size

_RUNNER = "lcsas.iso.xorriso.SubprocessXorrisoRunner"


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Two staged volumes of one burn session (TEST_TINY is 2 MB)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    assert len(env["manifests"]) == 2
    yield env
    env["conn"].close()


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


# -- sizes and the no-drive text -------------------------------------------

@pytest.mark.parametrize(("n", "text"), [
    (0, "0 bytes"), (999, "999 bytes"), (1024, "1.0 KB"),
    (99_999, "100.0 KB"), (450_000, "0.5 MB"), (3_000_000, "3.0 MB"), (99_000_000, "99.0 MB"),
    (100_000_000, "0.1 GB"), (25_000_000_000, "25.0 GB"),
])
def test_sizes_under_a_tenth_of_a_gigabyte_are_not_zero_gb(n, text):
    assert size_text(n) == text


def test_the_no_drive_text_says_there_is_no_drive():
    text = _no_drive_message("/dev/lcsas-test-no-such-drive")
    assert text.startswith(
        "No optical drive at /dev/lcsas-test-no-such-drive: that path does "
        "not exist.")
    assert "--device" in text and "optical_device in [defaults]" in text
    assert "Insert a disc" not in text
    assert text.endswith("Nothing was burned.")


# -- the waiting session ----------------------------------------------------

def _waiting(conn) -> list:
    """The burn plans of the sessions waiting to be burned."""
    return [plan for plan in burn_plans(conn) if plan.waiting]


def test_one_session_waits_until_it_is_burned(two):
    conn = two["conn"]
    labels = tuple(sorted(m.volume_label for m in two["manifests"]))
    [plan] = _waiting(conn)
    assert plan.session_id == two["session_id"]
    assert plan.waiting == labels
    assert plan.kept == labels

    _burn(two)
    assert _waiting(conn) == []
    # BURN-06: its ISOs are kept for another location.
    [kept] = burn_plans(conn)
    assert kept.session_id == two["session_id"]
    assert kept.waiting == () and kept.kept == labels


def test_a_cleaned_or_killed_session_does_not_wait(two):
    conn = two["conn"]
    staging_dir = Path(conn.execute(
        "SELECT staging_dir FROM burn_sessions WHERE session_id = ?",
        (two["session_id"],)).fetchone()[0])
    (staging_dir / "session.json").unlink()
    assert _waiting(conn) == []
    (staging_dir / "session.json").write_text("{}\n")
    assert len(_waiting(conn)) == 1
    conn.execute("UPDATE burn_sessions SET status = 'CLEANED'")
    conn.commit()
    assert burn_plans(conn) == []


def test_burn_takes_the_one_waiting_session(two, caplog):
    sid = two["session_id"]
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", two["cfg"], "burn", "--location", "Home",
                     "--device", "/dev/lcsas-test-no-such-drive",
                     "--dry-run"]) == 0
    text = _messages(caplog)
    assert f"Burn session {sid} is the one waiting to be burned" in text
    assert f"[DRY RUN] Session {sid}: 2 volume(s)" in text
    assert "  Location: Home (the discs would be recorded there)" in text
    assert ("  Device:   /dev/lcsas-test-no-such-drive  (that path does not "
            "exist now: a burn would stop)") in text
    assert "  Blank discs needed: 2 x TEST_TINY (TEST)" in text
    assert (f"[DRY RUN] Nothing was burned. To burn: lcsas burn --session "
            f"{sid} --location Home") in text


def test_the_picked_session_burns_for_its_staged_location(two, caplog):
    """A session staged --for-location Bank, the config's default
    elsewhere: a bare burn records its discs at Bank (lead review)."""
    sid = two["session_id"]
    conn = two["conn"]
    conn.execute("UPDATE volumes SET location = 'Bank'")
    conn.commit()
    assert "Bank" not in Path(two["cfg"]).read_text()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", two["cfg"], "burn", "--dry-run"]) == 0
    text = _messages(caplog)
    assert (f"Burn session {sid} is the one waiting to be burned ("
            in text)
    assert "; for location Bank)." in text
    assert "  Location: Bank (the discs would be recorded there)" in text
    assert f"To burn: lcsas burn --session {sid} --location Bank" in text

    # #1090: another --location is refused, and wins only with
    # --allow-other-location.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", two["cfg"], "burn", "--location", "Home",
                     "--dry-run"]) == 1
    assert "were staged for Bank, not Home" in _messages(caplog)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", two["cfg"], "burn", "--location", "Home",
                     "--dry-run", "--allow-other-location"]) == 0
    text = _messages(caplog)
    assert "; for location Home)." in text
    assert "  Location: Home (the discs would be recorded there)" in text


def test_dry_run_counts_what_a_burn_would_skip(two, caplog):
    _burn(two)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", two["cfg"], "burn", "--session", "latest",
                     "--location", "Home", "--dry-run"]) == 0
    text = _messages(caplog)
    assert "  Blank discs needed: none" in text
    assert ("  Skipped: 2 volume(s) already have a verified disc at Home "
            "(--reburn burns them again).") in text


def test_with_no_session_waiting_burn_names_the_kept_ones(two, caplog):
    sid = two["session_id"]
    _burn(two)
    caplog.clear()
    assert main(["--config", two["cfg"], "burn", "--location", "Bank",
                 "--dry-run"]) == 1
    text = _messages(caplog)
    assert "No burn session is waiting to be burned." in text
    assert f"lcsas burn --session {sid} --location Bank" in text

    two["conn"].execute("UPDATE burn_sessions SET status = 'CLEANED'")
    two["conn"].commit()
    caplog.clear()
    assert main(["--config", two["cfg"], "burn", "--location", "Bank"]) == 1
    assert ("No burn session is waiting to be burned. Stage one first "
            "with: lcsas stage") in _messages(caplog)


def test_with_several_sessions_waiting_burn_lists_each(two, tmp_path, caplog):
    conn = two["conn"]
    first, second = two["manifests"]
    create_session(conn, media_type="TEST_TINY",
                   staging_dir=str(tmp_path / "other"), session_id="sess-2")
    conn.execute("UPDATE session_volumes SET session_id = 'sess-2' "
                 "WHERE volume_id = ?", (second.volume_id,))
    conn.commit()
    caplog.clear()
    assert main(["--config", two["cfg"], "burn", "--location", "Home"]) == 1
    text = _messages(caplog)
    assert "2 burn sessions are waiting to be burned; name one with " \
           "--session:" in text
    assert f"lcsas burn --session {two['session_id']} --location Home" in text
    assert "lcsas burn --session sess-2 --location Home" in text


def test_burn_with_no_drive_says_there_is_none(two, caplog):
    caplog.clear()
    assert main(["--config", two["cfg"], "burn", "--session",
                 two["session_id"], "--location", "Home", "--device",
                 "/dev/lcsas-test-no-such-drive"]) == 1
    text = _messages(caplog)
    assert "No optical drive at /dev/lcsas-test-no-such-drive" in text
    assert "Insert a disc" not in text


def test_after_a_burn_the_kept_isos_and_the_clean_command(
    two, tmp_path, caplog,
):
    sid = two["session_id"]
    receipts = _burn(two)
    drive = tmp_path / "drive"
    drive.write_bytes(b"")
    with patch("lcsas.burn.orchestrator.BurnOrchestrator.burn_session",
               return_value=receipts):
        caplog.clear()
        assert main(["--config", two["cfg"], "burn", "--session", sid,
                     "--location", "Home", "--device", str(drive),
                     "--no-prompt"]) == 0
    text = _messages(caplog)
    assert (f"The ISOs of burn session {sid} are kept in the staging area"
            in text)
    assert f"lcsas burn --session {sid} --location <location>" in text
    assert f"remove the ISOs with: lcsas stage --clean --session {sid}" in text


# -- status -----------------------------------------------------------------

def test_status_prints_the_burn_command(two, caplog):
    sid = two["session_id"]
    location = two["conn"].execute(
        "SELECT location FROM volumes LIMIT 1").fetchone()[0]
    caplog.clear()
    assert main(["--catalog", two["db"], "status"]) == 0
    text = _messages(caplog)
    assert "Burn them with:" in text
    assert f"    lcsas burn --session {sid} --location {location}" in text
    assert "of their pack(s) are NOT on any disc" in text
    assert "'lcsas burn'," not in text


def test_status_says_packs_on_discs_elsewhere_are_on_discs(two, caplog):
    """A volume staged for one more location holds packs discs at other
    locations already carry: they are not "NOT on any disc"."""
    _burn(two)
    conn = two["conn"]
    labels = [m.volume_label for m in two["manifests"]]
    # Their discs are where they were staged for, as a consolidation's
    # new volumes' packs are on the old discs there (#1009).
    assert off_disc_clause(conn, labels) == (
        "Their packs are already on discs in service at the location they "
        "were staged for (as when consolidating).")
    # Staged for another location, as volumes staged for Bank would be.
    conn.execute("UPDATE volumes SET location = 'Bank'")
    conn.commit()
    assert off_disc_clause(conn, labels).startswith(
        "Their packs are already on discs at other locations")
    # Put them back to waiting, as volumes staged for Bank would be.
    conn.execute("DELETE FROM volume_copies")
    conn.execute("UPDATE volumes SET status = 'STAGING'")
    conn.commit()
    assert off_disc_clause(conn, labels).startswith("Until then ")


def test_status_names_the_next_stage(two, caplog):
    conn = two["conn"]
    from lcsas.db.packs import register_pack
    repo_id = conn.execute("SELECT repo_id FROM repositories").fetchone()[0]
    _burn(two)
    caplog.clear()
    assert main(["--catalog", two["db"], "status"]) == 0
    assert "Nothing waits to be staged or burned. After the next backup, " \
           "run 'lcsas stage'" in _messages(caplog)

    register_pack(conn, sha256="f" * 64, size_bytes=10, repo_id=repo_id)
    conn.commit()
    assert stageable_pack_count(conn) == 1
    caplog.clear()
    assert main(["--catalog", two["db"], "status"]) == 0
    assert ("Next: 1 pack(s) are on no disc and on no staged volume yet: "
            "stage them with 'lcsas stage', then burn.") in _messages(caplog)

    # A retired repository's packs are never staged again (#1020).
    conn.execute("UPDATE repositories SET status = 'retired'")
    conn.commit()
    assert stageable_pack_count(conn) == 0
    # #1217: said, not passed over with "Nothing waits".
    caplog.clear()
    assert main(["--catalog", two["db"], "status"]) == 0
    text = _messages(caplog)
    assert "WARNING: 1 pack(s) of the retired repository '" in text
    assert "Nothing waits to be staged or burned" not in text


def test_one_disc_names_the_two_remedies(two, caplog):
    _burn(two)
    caplog.clear()
    assert main(["--catalog", two["db"], "status"]) == 0
    text = _messages(caplog)
    assert "exist on only one disc. To put them on a second disc" in text
    assert "'lcsas burn --session <id> --location <location>'" in text
    assert "'lcsas stage --for-location <location>'" in text
    assert "lcsas status --redundancy" in text


# -- burn-iso with no drive ---------------------------------------------------

def _iso(tmp_path: Path) -> Path:
    iso = tmp_path / "s" / "VOL_X.iso"
    iso.parent.mkdir()
    iso.write_bytes(b"x" * 4096)
    return iso


def test_burn_iso_with_no_drive_stops_before_the_burn(tmp_path, caplog):
    iso = _iso(tmp_path)
    with patch(f"{_RUNNER}.media_status", return_value=MediaStatus.UNKNOWN), \
            patch(f"{_RUNNER}.burn_iso") as burn:
        caplog.clear()
        assert main(["burn-iso", str(iso), "--device",
                     str(tmp_path / "no-drive"), "--label", "VOL_X"]) == 1
    burn.assert_not_called()
    text = _messages(caplog)
    assert f"No optical drive at {tmp_path / 'no-drive'}" in text
    assert "proceeding anyway" not in text


@pytest.mark.parametrize("mode", ["--no-verify", "--verify-only", None])
def test_burn_iso_refuses_a_missing_drive_up_front(tmp_path, caplog, mode):
    """#1009: with --no-verify the burn used to run, xorriso printing its
    own lines about the missing drive first; the ISO was hashed before
    any of it.  Now nothing runs: no hash, no media check, no burn."""
    iso = _iso(tmp_path)
    gone = tmp_path / "no-drive"
    with patch(f"{_RUNNER}.media_status") as status, \
            patch(f"{_RUNNER}.burn_iso") as burn, \
            patch("lcsas.utils.hashing.sha256_file") as hashed:
        caplog.clear()
        assert main(["burn-iso", str(iso), "--device", str(gone),
                     "--label", "VOL_X", *([mode] if mode else [])]) == 1
    burn.assert_not_called()
    status.assert_not_called()
    hashed.assert_not_called()
    text = _messages(caplog)
    assert f"No optical drive at {gone}: that path does not exist" in text
    assert "Unexpected error" not in text


def test_burn_iso_failure_is_one_error(tmp_path, caplog):
    iso = _iso(tmp_path)
    drive = tmp_path / "drive"
    drive.write_bytes(b"")
    failed = subprocess.CalledProcessError(5, ["xorriso"], stderr="boom")
    with patch(f"{_RUNNER}.burn_iso", side_effect=failed):
        caplog.clear()
        assert main(["burn-iso", str(iso), "--no-verify", "--device",
                     str(drive), "--label", "VOL_X",
                     "--allow-no-staged-file"]) == 1
        text = " ".join(_messages(caplog).split())
        assert ("The burn to " + str(drive) + " failed (xorriso exit 5"
                ) in text
        # #1314: what to do with the disc, as after a failed read-back.
        assert ("No receipt was written. If the drive wrote anything, that "
                "disc is spoiled: do not write a label on it and do not "
                "keep it with the others. Run the same command again with "
                "a new blank.") in text
        caplog.clear()
        assert main(["burn-iso", str(iso), "--no-verify", "--device",
                     str(tmp_path / "gone"), "--label", "VOL_X"]) == 1
        assert "No optical drive at" in _messages(caplog)
    assert "Unexpected error" not in _messages(caplog)


# -- the receipt is unaffected ------------------------------------------------

def test_burn_iso_with_a_drive_still_writes_the_receipt(tmp_path):
    iso = _iso(tmp_path)
    out = tmp_path / "r.json"
    drive = tmp_path / "drive"
    drive.write_bytes(b"")
    with patch(f"{_RUNNER}.burn_iso"):
        assert main(["burn-iso", str(iso), "--no-verify", "--emit-receipt",
                     str(out), "--location", "Home", "--label", "VOL_X",
                     "--allow-no-staged-file", "--device", str(drive)]) == 0
    assert json.loads(out.read_text())["verify_passed"] is None


# -- stage ------------------------------------------------------------------

def test_stage_ends_with_the_burn_command_and_sizes_in_mb(two, tmp_path, caplog):
    from types import SimpleNamespace

    from lcsas.burn.orchestrator import StageResult
    from lcsas.config.media import MediaType

    iso = tmp_path / "S" / "VOL_NEW.iso"
    iso.parent.mkdir()
    iso.write_bytes(b"\x00" * 3_000)
    result = StageResult(
        session_id="S", media_type=MediaType.TEST_TINY,
        staging_dir=iso.parent,
        manifests=[SimpleNamespace(iso_path=iso, selected_packs=[1, 2, 3],
                                   extra_copies=[],
                                   volume_label="VOL_NEW",
                                   media_type=MediaType.TEST_TINY)],
    )
    with patch("lcsas.burn.orchestrator.BurnOrchestrator.stage",
               return_value=result), \
            patch("lcsas.cli.commands.stage._sync_mirrors_before_stage",
                  return_value=True):
        caplog.clear()
        assert main(["--config", two["cfg"], "stage", "--for-location", "Bank",
                     "--allow-no-password-hint"]) == 0
    text = _messages(caplog)
    assert "Session: S" in text
    # #1312: with the volume's own media type.
    assert f"  {iso}  (3.0 KB, 3 packs) on TEST_TINY" in text
    assert "0.0 GB" not in text
    assert ("Next: burn the discs with: lcsas burn --session S --location "
            "Bank") in text
