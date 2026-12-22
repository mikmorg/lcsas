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
from unittest.mock import patch

import pytest

from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.cli.main import main
from lcsas.db.sessions import get_session
from lcsas.db.volume_copies import has_verified_disc_at
from lcsas.exceptions import BurnError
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
        patch(f"{_ORCH}._write_durable_receipts", side_effect=receipt_write),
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
    # The only volume is burned: the session is complete, not "a burn
    # failed" PARTIAL that no re-run would clear.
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
        patch(f"{_ORCH}._write_durable_receipts",
              side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        one["orch"].burn_session(one["session_id"], location="Home",
                                 device="/dev/sr0", interactive=False)
    assert "Error during exception cleanup" not in caplog.text
    assert "was burned and verified, and is recorded at Home" in caplog.text
    assert _status(one, one["volume_id"]) == "VERIFIED"


def test_the_end_of_session_receipt_copies_failing_is_reported(one):
    with (
        patch.object(BurnOrchestrator, "_write_receipts",
                     side_effect=_disk_full),
        pytest.raises(BurnError, match="Every disc of this burn is recorded"),
    ):
        one["orch"].burn_session(one["session_id"], location="Home",
                                 skip_burn=True, interactive=False)
    assert _status(one, one["volume_id"]) == "VERIFIED"
