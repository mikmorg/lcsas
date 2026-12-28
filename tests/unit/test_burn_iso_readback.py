"""``lcsas burn-iso --verify`` reads the disc back and compares it with the
ISO (#664), and ``--verify-only`` does that for a disc burned earlier (#673).

The "drive" is a plain file that holds the burned image: the real
``read_device_sha256`` reads it as it would read ``/dev/srN``.  Only the
xorriso calls are mocked (burn, ``-check_media``, the volume ID and the
blank check), so the host's optical drive is never touched.

#1318: straight after a burn, a drive that shows no disc, or not one of
the image's size, has not loaded the new disc: that is no failed disc, so
no FAILED receipt is written and the message names ``--verify-only``.
The disc is read at once; only when the drive does not show it is the
tray opened and closed (on a real drive only) and the disc read once
more.  Most slim drives are closed by hand, so the tray is not opened
after every burn.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.commands.burn import _is_block_device as _real_is_block_device
from lcsas.cli.main import main
from lcsas.iso.xorriso import MediaStatus

_RUNNER = "lcsas.iso.xorriso.SubprocessXorrisoRunner"
_LABEL = "VOL_READBACK_0001"
_SECTOR = 2048


@pytest.fixture
def iso(tmp_path) -> Path:
    """A sector-aligned image of 64 sectors with varied content."""
    path = tmp_path / "staged" / f"{_LABEL}.iso"
    path.parent.mkdir()
    path.write_bytes(bytes(i % 251 for i in range(64 * _SECTOR)))
    return path


@contextlib.contextmanager
def _drive(*, check_media: bool = True,
           disc_id: str = _LABEL) -> Iterator[dict[str, MagicMock]]:
    with contextlib.ExitStack() as stack:
        mocks = {
            name: stack.enter_context(patch(f"{_RUNNER}.{name}", **kw))
            for name, kw in (
                ("burn_iso", {}),
                ("verify_disc", {"return_value": check_media}),
                ("read_disc_volume_id", {"return_value": disc_id}),
                ("media_status", {"return_value": MediaStatus.BLANK}),
            )
        }
        yield mocks


def _run(iso: Path, device: Path, out: Path, *extra: str) -> int:
    # #1318: the ISO has no .iso.staged file beside it.
    return main([
        "burn-iso", str(iso), "--device", str(device), "--label", _LABEL,
        "--emit-receipt", str(out), "--location", "Offsite_Safe",
        "--allow-no-staged-file", *extra,
    ])


def _receipt(out: Path) -> dict[str, object]:
    data = json.loads((out / f"{_LABEL}_Offsite_Safe.json").read_text())
    assert isinstance(data, dict)
    return data


class TestBurnIsoReadBack:
    def test_matching_disc_passes_and_records_the_hash_read_back(self, tmp_path, iso):
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out) == 0

        receipt = _receipt(out)
        want = hashlib.sha256(iso.read_bytes()).hexdigest()
        assert receipt["verify_passed"] is True
        assert receipt["iso_sha256"] == want
        assert receipt["device_sha256"] == want
        assert receipt["verify_only"] is False

    def test_disc_that_differs_from_the_iso_fails(self, tmp_path, iso, capsys):
        """The review's experiment: part of the image zeroed.  -check_media
        and the volume ID still pass (mocked True here); the read-back
        does not."""
        data = bytearray(iso.read_bytes())
        data[20 * _SECTOR:40 * _SECTOR] = bytes(20 * _SECTOR)
        device = tmp_path / "drive.img"
        device.write_bytes(bytes(data))
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out) == 1

        receipt = _receipt(out)
        assert receipt["verify_passed"] is False
        assert receipt["device_sha256"] == hashlib.sha256(bytes(data)).hexdigest()
        assert receipt["device_sha256"] != receipt["iso_sha256"]
        assert "does not match the ISO" in capsys.readouterr().err

    def test_reads_exactly_the_iso_length(self, tmp_path, iso):
        """A drive reports more than the image (padding after it): only the
        ISO's own length is read and hashed."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes() + b"\xff" * (8 * _SECTOR))
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out) == 0

        assert _receipt(out)["device_sha256"] == _receipt(out)["iso_sha256"]

    def test_disc_shorter_than_the_iso_is_not_called_bad(
        self, tmp_path, iso, capsys,
    ):
        """#1318: straight after the burn, a drive that ends before the
        image's length reports another size than the disc just written
        has (many keep the blank's until the tray is cycled).  Exit 1,
        the step to take, and no FAILED receipt: imported, it would put
        the volume back in the pool."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes()[: 32 * _SECTOR])
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out) == 1

        assert not out.exists() or not list(out.iterdir())
        text = " ".join(capsys.readouterr().err.split())
        assert "did not show the disc it has just burned" in text
        # #1303: no tray step was made, so no word of a truncated burn.
        assert (f"just burned: it shows only {32 * _SECTOR:,} bytes of it"
                ) in text
        assert "truncated" not in text
        assert "That does not say the disc is bad" in text
        assert ("Open and close the tray, wait until the drive is quiet, "
                "then run the same command again with --verify-only added"
                ) in text
        assert "No receipt was written." in text
        assert "Verify: NOT DONE" in text
        assert "Verify: FAIL" not in text
        assert "do not keep it with the others" not in text

    def test_drive_that_shows_no_disc_after_the_burn_is_not_called_bad(
        self, tmp_path, iso, capsys,
    ):
        """#1318: no volume ID could be read: the drive shows no disc."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""), patch(
            "lcsas.burn.device_verify.read_device_sha256",
        ) as reader:
            assert _run(iso, device, out) == 1

        reader.assert_not_called()
        assert not out.exists() or not list(out.iterdir())
        text = " ".join(capsys.readouterr().err.split())
        assert "it reports no disc, or one with no volume ID" in text
        assert "--verify-only added" in text
        assert "Verify: FAIL" not in text

    def test_nothing_read_at_all_after_the_burn_is_not_called_bad(
        self, tmp_path, iso, capsys,
    ):
        """#1318: the first read fails (no medium): nothing was read."""
        from lcsas.burn.device_verify import ReadBackError

        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(), patch(
            "lcsas.burn.device_verify.read_device_sha256",
            side_effect=ReadBackError("[Errno 123] No medium found",
                                      offset=0, short=False),
        ):
            assert _run(iso, device, out) == 1

        assert not out.exists() or not list(out.iterdir())
        text = " ".join(capsys.readouterr().err.split())
        assert "No medium found" in text
        assert "--verify-only added" in text

    def test_read_error_after_data_was_read_is_a_failed_disc(
        self, tmp_path, iso, capsys,
    ):
        """A read that got data and then failed says something about the
        disc: FAILED receipt, as before #1318."""
        from lcsas.burn.device_verify import ReadBackError

        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(), patch(
            "lcsas.burn.device_verify.read_device_sha256",
            side_effect=ReadBackError("[Errno 5] Input/output error",
                                      offset=20 * _SECTOR, short=False),
        ):
            assert _run(iso, device, out) == 1

        assert _receipt(out)["verify_passed"] is False
        text = " ".join(capsys.readouterr().err.split())
        assert "Verify: FAIL" in text
        assert "--verify-only added" not in text
        assert "do not keep it with the others" in text

    def test_unreadable_disc_is_not_read_back(self, tmp_path, iso):
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        # #1081: no -check_media pass; the read-back is what finds an
        # unreadable disc, and the receipt records no read-back hash.
        with _drive() as mocks, patch(
            "lcsas.burn.device_verify.read_device_sha256",
            side_effect=OSError("read error at offset 0"),
        ) as reader:
            assert _run(iso, device, out) == 1

        reader.assert_called_once()
        mocks["verify_disc"].assert_not_called()
        receipt = _receipt(out)
        assert receipt["verify_passed"] is False
        assert receipt["device_sha256"] is None

    def test_wrong_disc_is_not_read_back(self, tmp_path, iso):
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id="SOME_OTHER_VOLUME"), patch(
            "lcsas.burn.device_verify.read_device_sha256",
        ) as reader:
            assert _run(iso, device, out) == 1

        reader.assert_not_called()
        assert _receipt(out)["device_sha256"] is None

    def test_read_back_without_a_receipt_still_sets_the_exit_code(self, tmp_path, iso):
        data = bytearray(iso.read_bytes())
        data[-1] ^= 0xFF
        device = tmp_path / "drive.img"
        device.write_bytes(bytes(data))

        with _drive():
            assert main(["burn-iso", str(iso), "--device", str(device),
                         "--label", _LABEL, "--allow-no-staged-file"]) == 1

    def test_no_verify_reads_nothing_back(self, tmp_path, iso):
        out = tmp_path / "receipts"
        with _drive() as mocks, patch(
            "lcsas.burn.device_verify.read_device_sha256",
        ) as reader:
            # #1009: burn-iso refuses a drive path that does not exist.
            drive = tmp_path / "drive.img"
            drive.touch()
            assert _run(iso, drive, out, "--no-verify") == 0

        reader.assert_not_called()
        mocks["verify_disc"].assert_not_called()
        receipt = _receipt(out)
        assert receipt["verify_passed"] is None
        assert receipt["device_sha256"] is None


class TestVerifyOnly:
    def test_checks_the_disc_without_burning(self, tmp_path, iso):
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            assert _run(iso, device, out, "--verify-only") == 0

        mocks["burn_iso"].assert_not_called()
        # The disc already holds data: the blank check must not refuse it.
        mocks["media_status"].assert_not_called()
        receipt = _receipt(out)
        assert receipt["verify_only"] is True
        assert receipt["verify_passed"] is True
        assert receipt["device_sha256"] == receipt["iso_sha256"]

    def test_a_disc_that_differs_fails(self, tmp_path, iso):
        data = bytearray(iso.read_bytes())
        data[40 * _SECTOR] ^= 0x01
        device = tmp_path / "drive.img"
        device.write_bytes(bytes(data))
        out = tmp_path / "receipts"

        with _drive() as mocks:
            assert _run(iso, device, out, "--verify-only") == 1

        mocks["burn_iso"].assert_not_called()
        assert _receipt(out)["verify_passed"] is False

    def test_a_short_disc_fails_and_is_recorded(self, tmp_path, iso, capsys):
        """The disc was loaded by the owner and the drive shows it (its
        volume ID was read), so a read that ends early is a failed check,
        with its receipt."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes()[: 32 * _SECTOR])
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out, "--verify-only") == 1

        receipt = _receipt(out)
        assert receipt["verify_only"] is True
        assert receipt["verify_passed"] is False
        assert receipt["device_sha256"] is None
        text = " ".join(capsys.readouterr().err.split())
        assert "Verify: FAIL" in text
        assert "(truncated burn?)" in text  # #1303: a real failure
        assert "did not show the disc" not in text

    def test_a_drive_that_shows_no_disc_has_checked_nothing(
        self, tmp_path, iso, capsys,
    ):
        """An empty tray, or a drive that has not noticed the disc: no
        volume ID.  It wrote a FAILED receipt; imported, that counted
        against the disc in service, or put the volume back in the pool,
        and the routine said to discard the disc.  Now: NOT DONE, what
        to do, exit 1 and no receipt."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""), patch(
            "lcsas.burn.device_verify.read_device_sha256",
        ) as reader:
            assert _run(iso, device, out, "--verify-only") == 1

        reader.assert_not_called()
        assert not out.exists() or not list(out.iterdir())
        text = " ".join(capsys.readouterr().err.split())
        assert (
            f"The drive {device} shows no disc (no volume ID could be "
            f"read), so nothing was checked. That does not say the disc is "
            f"bad. Check that the disc is in the drive, open and close the "
            f"tray, wait until the drive is quiet, then run the same "
            f"command again. No receipt was written. If the drive, and "
            f"another one, still shows no disc with the disc in it, the "
            f"disc cannot be read: record that on the server with 'lcsas "
            f"verify {_LABEL} --mark-failed --location Offsite_Safe'."
        ) in text
        assert "Verify: NOT DONE" in text
        assert "Verify: FAIL" not in text
        assert "Wrong disc?" not in text

    def test_another_disc_in_the_drive_fails_and_is_recorded(
        self, tmp_path, iso, capsys,
    ):
        """A disc is seen, and it is not this volume's: a failed check,
        with its receipt, as before."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id="VOL_OTHER_0009"):
            assert _run(iso, device, out, "--verify-only") == 1

        assert _receipt(out)["verify_passed"] is False
        text = " ".join(capsys.readouterr().err.split())
        assert "identifies as 'VOL_OTHER_0009'" in text
        assert "Verify: FAIL" in text

    def test_cannot_be_combined_with_no_verify(self, tmp_path, iso, capsys):
        with _drive() as mocks:
            rc = _run(iso, tmp_path / "drive.img", tmp_path / "receipts",
                      "--verify-only", "--no-verify")

        assert rc == 2
        mocks["burn_iso"].assert_not_called()
        assert not (tmp_path / "receipts").exists()
        assert "--verify-only" in capsys.readouterr().err


class TestTrayCycle:
    """#1318: the disc is read at once after the burn.  Only when the
    drive does not show it is the tray opened and closed, the drive
    waited for, and the disc read once more."""

    @pytest.fixture
    def tray(self, monkeypatch):
        """A drive with a tray: what was done to it, in order."""
        from lcsas.burn import operator
        from lcsas.cli.commands import burn as burn_cmd

        done: list[str] = []
        state = {"opens": True, "closes": True}

        def eject(device: str) -> bool:
            done.append(f"eject {device}")
            return state["opens"]

        def close(device: str) -> bool:
            done.append(f"close {device}")
            return state["closes"]

        monkeypatch.setattr(burn_cmd, "_is_block_device", lambda _d: True)
        monkeypatch.setattr(operator, "eject_tray", eject)
        monkeypatch.setattr(operator, "close_tray", close)
        monkeypatch.setattr(burn_cmd, "_RELOAD_POLL_S", 0.0)
        return done, state

    @staticmethod
    def _answers(mocks: dict[str, MagicMock], done: list[str],
                 *volume_ids: str) -> None:
        """The drive's answers to "which disc is in you?", in order."""
        answers = iter(volume_ids)

        def volume_id(**_kw: object) -> str:
            done.append("volume id")
            return next(answers)

        mocks["burn_iso"].side_effect = lambda *a, **k: done.append("burn")
        mocks["read_disc_volume_id"].side_effect = volume_id

    def test_a_disc_the_drive_shows_is_read_at_once_with_no_tray_cycle(
        self, tmp_path, iso, tray, capsys,
    ):
        """The usual drive: no eject, so nothing to push closed."""
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            self._answers(mocks, done, _LABEL)
            assert _run(iso, device, out) == 0

        assert done == ["burn", "volume id"]
        assert _receipt(out)["verify_passed"] is True
        text = capsys.readouterr().out
        assert "the tray of" not in text
        assert "does not show the new disc yet" not in text
        assert "once more" not in text

    def test_tray_is_cycled_when_the_new_disc_is_not_seen(
        self, tmp_path, iso, tray, capsys,
    ):
        """The drive shows nothing at first: eject, close, wait until it
        shows the disc, then the read-back once more, which passes."""
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            self._answers(mocks, done, "", _LABEL, _LABEL)
            assert _run(iso, device, out) == 0

        assert done == ["burn", "volume id", f"eject {device}",
                        f"close {device}", "volume id", "volume id"]
        assert _receipt(out)["verify_passed"] is True
        got = capsys.readouterr()
        out_text = " ".join(got.out.split())
        err_text = " ".join(got.err.split())
        assert (f"The drive {device} does not show the new disc yet (it "
                f"reports no disc, or one with no volume ID).") in out_text
        assert (f"Opened and closed the tray of {device}, so that the "
                f"drive reads the new disc afresh.") in out_text
        assert "Reading the disc once more ..." in out_text
        assert "Verify: PASS" in out_text
        assert "did not show the disc it has just burned" not in err_text

    def test_the_tray_step_does_not_call_the_disc_truncated(
        self, tmp_path, iso, tray, monkeypatch, capsys,
    ):
        """#1303: the drive still shows the blank's size, so the first
        read ends early.  The normal tray step says that, not "truncated
        burn?"; a disc that ends early after the step still gets it."""
        from lcsas.cli.commands import burn as burn_cmd

        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes()[: 32 * _SECTOR])

        def loaded(dev: str) -> bool:
            done.append(f"close {dev}")
            device.write_bytes(iso.read_bytes())
            return True

        monkeypatch.setattr("lcsas.burn.operator.close_tray", loaded)
        with _drive():
            assert _run(iso, device, tmp_path / "receipts") == 0
        got = capsys.readouterr()
        out_text = " ".join(got.out.split())
        err_text = " ".join(got.err.split())
        assert (f"does not show the new disc yet (it shows only "
                f"{32 * _SECTOR:,} bytes of it)") in out_text
        assert "some drives need the tray opened and closed first" in out_text
        assert "truncated" not in out_text + err_text
        assert "Verify: PASS" in out_text

        # Still short after the tray step: the full words.
        monkeypatch.setattr("lcsas.burn.operator.close_tray", lambda _d: True)
        monkeypatch.setattr(burn_cmd, "_RELOAD_WAIT_S", 0.0)
        device.write_bytes(iso.read_bytes()[: 32 * _SECTOR])
        with _drive():
            assert _run(iso, device, tmp_path / "again") == 1
        got = capsys.readouterr()
        assert "Reading the disc once more" in got.out
        assert "(truncated burn?)" not in got.out
        # Said once: after the second read, not after the first.
        assert got.err.count("(truncated burn?)") == 1

    def test_it_waits_until_the_drive_shows_the_disc(self, tmp_path, iso, tray):
        """After the tray cycle the drive shows nothing for the first two
        questions."""
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            self._answers(mocks, done, "", "", "", _LABEL, _LABEL)
            assert _run(iso, device, out) == 0

        # The first read, three questions while it waits, the second read.
        assert mocks["read_disc_volume_id"].call_count == 5
        assert _receipt(out)["verify_passed"] is True

    def test_a_tray_that_does_not_close_by_itself_is_said(
        self, tmp_path, iso, tray, capsys,
    ):
        done, state = tray
        state["closes"] = False
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())

        with _drive() as mocks:
            self._answers(mocks, done, "", _LABEL, _LABEL)
            assert _run(iso, device, tmp_path / "receipts") == 0

        text = " ".join(capsys.readouterr().out.split())
        assert ("does not close by itself: push it closed now, with the "
                "disc in it.") in text

    def test_a_tray_that_does_not_open_by_command_ends_not_done(
        self, tmp_path, iso, tray, capsys,
    ):
        """No tray cycle is possible, so there is no second read: the
        owner opens and closes it and runs --verify-only."""
        done, state = tray
        state["opens"] = False
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            self._answers(mocks, done, "")
            assert _run(iso, device, out) == 1

        assert done == ["burn", "volume id", f"eject {device}"]
        assert not out.exists() or not list(out.iterdir())
        got = capsys.readouterr()
        out_text = " ".join(got.out.split())
        err_text = " ".join(got.err.split())
        assert "Opened and closed the tray" not in out_text
        assert "push it closed" not in out_text
        assert "once more" not in out_text
        assert "--verify-only added" in err_text
        assert "Verify: NOT DONE" in err_text

    def test_a_disc_still_not_seen_after_the_cycle_ends_not_done(
        self, tmp_path, iso, tray, monkeypatch, capsys,
    ):
        """The drive never shows the disc: one tray cycle, the wait runs
        out, one more read, then the --verify-only step.  Not a failed
        disc: no receipt."""
        from lcsas.cli.commands import burn as burn_cmd

        done, _state = tray
        monkeypatch.setattr(burn_cmd, "_RELOAD_WAIT_S", 0.0)
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""):
            assert _run(iso, device, out) == 1

        assert done == [f"eject {device}", f"close {device}"]
        assert not out.exists() or not list(out.iterdir())
        got = capsys.readouterr()
        out_text = " ".join(got.out.split())
        err_text = " ".join(got.err.split())
        assert "Reading the disc once more ..." in out_text
        assert "did not show the disc it has just burned" in err_text
        assert "--verify-only added" in err_text
        assert "Verify: NOT DONE" in err_text
        assert "Verify: FAIL" not in err_text

    def test_a_disc_that_differs_fails_at_once_and_the_tray_stays_shut(
        self, tmp_path, iso, tray,
    ):
        """Data was read and is wrong: a failed disc, with its receipt,
        as before.  A tray cycle would say nothing new."""
        done, _state = tray
        data = bytearray(iso.read_bytes())
        data[20 * _SECTOR:40 * _SECTOR] = bytes(20 * _SECTOR)
        device = tmp_path / "drive.img"
        device.write_bytes(bytes(data))
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out) == 1

        assert done == []
        assert _receipt(out)["verify_passed"] is False

    @pytest.mark.parametrize("extra", ["--verify-only", "--no-verify"])
    def test_no_tray_cycle_without_a_burn_or_without_a_read_back(
        self, tmp_path, iso, tray, extra,
    ):
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())

        with _drive():
            assert _run(iso, device, tmp_path / "receipts", extra) == 0

        assert done == []

    def test_verify_only_on_a_drive_with_no_disc_has_no_tray_cycle(
        self, tmp_path, iso, tray, capsys,
    ):
        """--verify-only checks a disc the owner loaded: the tray is not
        opened.  A drive that shows no disc has checked nothing: NOT
        DONE and no receipt (TestVerifyOnly has the words)."""
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""):
            assert _run(iso, device, out, "--verify-only") == 1

        assert done == []
        assert not out.exists() or not list(out.iterdir())
        text = capsys.readouterr().err
        assert "Verify: NOT DONE" in text
        assert "Verify: FAIL" not in text

    def test_a_plain_file_has_no_tray(self, tmp_path, iso, monkeypatch):
        """Only a block device is a drive: the stand-in files of the other
        tests, and an image file, are never given to ``eject``."""
        from lcsas.burn import operator
        from lcsas.cli.commands.burn import _reload_disc

        def never(_device: str) -> bool:
            raise AssertionError("eject was run for a plain file")

        monkeypatch.setattr(operator, "eject_tray", never)
        monkeypatch.setattr("lcsas.cli.commands.burn._is_block_device",
                            _real_is_block_device)
        device = tmp_path / "drive.img"
        device.write_bytes(b"")
        assert _reload_disc(MagicMock(), str(device)) is False
        assert _reload_disc(MagicMock(), str(tmp_path / "none")) is False
