"""#1115: a failure after the disc is recorded leaves the volume alone.

``burn_session`` commits the burn's outcome (VERIFIED and the disc row)
and then writes the burn receipt.  When that write failed (a full disk),
the exception cleanup tried VERIFIED -> STAGING, the lifecycle refused,
and the log said "Error during exception cleanup" above the real error,
as if the catalog were broken.  Now the volume stays as recorded and the
error says the disc is recorded, which step failed, and what to run.
"""

from __future__ import annotations

import errno
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.burn.receipt import BurnReceipt
from lcsas.cli.main import main
from lcsas.db.sessions import get_session
from lcsas.db.volume_copies import has_verified_disc_at
from lcsas.iso.xorriso import MediaStatus, SubprocessXorrisoRunner
from tests.unit.test_burn_keeps_status import _setup
from tests.unit.tiny_media import tiny_pack_size

_ORCH = "lcsas.burn.orchestrator.BurnOrchestrator"
_RUNNER = "lcsas.iso.xorriso.SubprocessXorrisoRunner"


def _disk_full(*_a, **_kw):
    raise OSError(errno.ENOSPC, "No space left on device", "receipts/x.json")


@pytest.fixture
def one(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["volume_id"] = manifest.volume_id
    env["label"] = manifest.volume_label
    yield env
    env["conn"].close()


@pytest.fixture
def two(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    assert len(env["manifests"]) == 2
    yield env
    env["conn"].close()


def _status(env, volume_id: int) -> str:
    row = env["conn"].execute("SELECT status FROM volumes WHERE volume_id = ?",
                              (volume_id,)).fetchone()
    return str(row[0])


def _cli_burn(env, *, receipt_write=_disk_full) -> int:
    """``lcsas burn`` through main(): a real orchestrator, the drive and
    the post-burn read-back mocked, the receipt write failing."""
    with (
        patch(f"{_RUNNER}.burn_iso", return_value=None),
        patch(f"{_RUNNER}.media_status", return_value=MediaStatus.BLANK),
        patch(f"{_ORCH}._verify_burned_disc", return_value=True),
        patch(f"{_ORCH}._write_durable_receipt", side_effect=receipt_write),
    ):
        # Any existing path passes the CLI's device check.
        return main(["--config", env["cfg"], "burn", "--session",
                     env["session_id"], "--location", "Home",
                     "--device", env["db"], "--no-prompt"])


def test_a_failed_receipt_write_leaves_the_disc_recorded(one, caplog):
    caplog.set_level(logging.INFO)
    assert _cli_burn(one) == 1
    text = caplog.text
    assert "Error during exception cleanup" not in text
    assert (f"The disc of {one['label']} was burned and verified, and is "
            f"recorded at Home in the catalog. Then writing its burn "
            f"receipt failed: ") in text
    assert "No space left on device" in text
    assert "--verify-only" in text and "--emit-receipt" in text
    assert _status(one, one["volume_id"]) == "VERIFIED"
    assert has_verified_disc_at(one["conn"], one["volume_id"], "Home")
    # The only volume is burned: the session is complete.
    assert get_session(one["conn"], one["session_id"]).status == "COMPLETE"


def test_a_failed_receipt_mid_session_says_burn_the_rest(two, caplog):
    first, second = two["manifests"]
    assert _cli_burn(two) == 1
    text = caplog.text
    assert "Error during exception cleanup" not in text
    assert f"The disc of {first.volume_label} was burned and verified" in text
    assert f"lcsas burn --session {two['session_id']} --location Home" in text
    assert _status(two, first.volume_id) == "VERIFIED"
    assert _status(two, second.volume_id) == "STAGING"
    assert get_session(two["conn"], two["session_id"]).status == "PARTIAL"


def test_ctrl_c_after_the_record_keeps_it_too(one, caplog):
    one["orch"]._xorriso = SubprocessXorrisoRunner()
    with (
        patch(f"{_RUNNER}.burn_iso", return_value=None),
        patch(f"{_RUNNER}.media_status", return_value=MediaStatus.BLANK),
        patch(f"{_ORCH}._verify_burned_disc", return_value=True),
        patch(f"{_ORCH}._write_durable_receipt",
              side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        one["orch"].burn_session(one["session_id"], location="Home",
                                 device="/dev/sr0", interactive=False)
    assert "Error during exception cleanup" not in caplog.text
    assert "was burned and verified, and is recorded at Home" in caplog.text
    assert _status(one, one["volume_id"]) == "VERIFIED"


def test_each_receipt_is_written_and_said_once(two, caplog):
    """#1216: the receipts were written a second time at the end of the
    burn, and again into the staging folder; an error there turned a good
    burn into exit 1.  Fails if either comes back."""
    caplog.set_level(logging.INFO)
    with patch.object(BurnReceipt, "write", autospec=True,
                      side_effect=BurnReceipt.write) as write:
        receipts = two["orch"].burn_session(
            two["session_id"], location="Home", skip_burn=True,
            interactive=False)
    assert len(receipts) == 2
    assert [c.args[0].volume_label for c in write.call_args_list] == [
        r.volume_label for r in receipts]
    said = [m for m in caplog.messages if m.startswith("Burn receipt: ")]
    assert len(said) == 2
    folder = Path(get_session(two["conn"], two["session_id"]).staging_dir)
    assert folder.is_dir()
    assert not (folder / "receipts").exists()


@pytest.mark.parametrize("when", ["at the prompt", "during the burn"])
def test_ctrl_c_before_the_second_disc(two, caplog, capsys, when):
    """#1216: a Ctrl-C at the prompt for the second disc left the session
    STAGED, one during its burn PARTIAL, and status then said that "at
    least one burn failed verification".  The first disc is burned and
    the second is not: PARTIAL both times, and nothing failed."""
    calls = []

    def stop(*_a, **_kw):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt

    target = "_ask_for_blank" if when == "at the prompt" else None
    two["orch"]._xorriso = SubprocessXorrisoRunner()
    with (
        patch(f"{_RUNNER}.burn_iso",
              side_effect=None if target else stop, return_value=None),
        patch(f"{_RUNNER}.media_status", return_value=MediaStatus.BLANK),
        patch(f"{_ORCH}._verify_burned_disc", return_value=True),
        patch(f"{_ORCH}._ask_for_blank",
              side_effect=stop if target else None, return_value=None),
        pytest.raises(KeyboardInterrupt),
    ):
        two["orch"].burn_session(two["session_id"], location="Home",
                                 device="/dev/sr0", interactive=False)
    assert get_session(two["conn"], two["session_id"]).status == "PARTIAL"
    second = two["manifests"][1].volume_label
    capsys.readouterr()
    caplog.clear()
    caplog.set_level(logging.INFO)
    assert main(["--config", two["cfg"], "status"]) == 0
    assert "failed verification" not in caplog.text
    assert f"waiting to be burned (their ISOs are in the staging area): " \
        f"{second}." in caplog.text
