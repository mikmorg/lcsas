"""``lcsas burn-iso --verify`` reads the disc back and compares it with the
ISO (#664), and ``--verify-only`` does that for a disc burned earlier (#673).

The "drive" is a plain file that holds the burned image: the real
``read_device_sha256`` reads it as it would read ``/dev/srN``.  Only the
xorriso calls are mocked (burn, ``-check_media``, the volume ID and the
blank check), so the host's optical drive is never touched.

#1318: straight after a burn, a drive that shows no disc, or not one of
the image's size, has not loaded the new disc: that is no failed disc, so
no FAILED receipt is written and the message names ``--verify-only``.
The tray is opened and closed before the read-back, on a real drive only.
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
        assert "does not match the ISO" in capsys.readouterr().out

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
        text = " ".join(capsys.readouterr().out.split())
        assert "did not show the disc it has just burned" in text
        assert "Short read" in text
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
        text = " ".join(capsys.readouterr().out.split())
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
        text = " ".join(capsys.readouterr().out.split())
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
        text = " ".join(capsys.readouterr().out.split())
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
        """--verify-only is unchanged by #1318: the disc was loaded by the
        owner, so a drive that ends early is a failed check, with its
        receipt."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes()[: 32 * _SECTOR])
        out = tmp_path / "receipts"

        with _drive():
            assert _run(iso, device, out, "--verify-only") == 1

        receipt = _receipt(out)
        assert receipt["verify_only"] is True
        assert receipt["verify_passed"] is False
        assert receipt["device_sha256"] is None
        text = " ".join(capsys.readouterr().out.split())
        assert "Verify: FAIL" in text
        assert "did not show the disc" not in text

    def test_a_disc_that_shows_no_volume_id_fails_and_is_recorded(
        self, tmp_path, iso,
    ):
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""):
            assert _run(iso, device, out, "--verify-only") == 1

        assert _receipt(out)["verify_passed"] is False

    def test_cannot_be_combined_with_no_verify(self, tmp_path, iso, capsys):
        with _drive() as mocks:
            rc = _run(iso, tmp_path / "drive.img", tmp_path / "receipts",
                      "--verify-only", "--no-verify")

        assert rc == 1
        mocks["burn_iso"].assert_not_called()
        assert not (tmp_path / "receipts").exists()
        assert "--verify-only" in capsys.readouterr().out


class TestTrayCycle:
    """#1318: the tray is opened and closed between the burn and the
    read-back, and the read-back waits for the drive to show the disc."""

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

    def test_tray_is_cycled_after_the_burn_and_before_the_read_back(
        self, tmp_path, iso, tray,
    ):
        done, _state = tray
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive() as mocks:
            mocks["burn_iso"].side_effect = lambda *a, **k: done.append("burn")
            mocks["read_disc_volume_id"].side_effect = (
                lambda **k: (done.append("volume id"), _LABEL)[1])
            assert _run(iso, device, out) == 0

        assert done[:3] == ["burn", f"eject {device}", f"close {device}"]
        assert "volume id" in done[3:]
        assert _receipt(out)["verify_passed"] is True

    def test_it_waits_until_the_drive_shows_the_disc(self, tmp_path, iso, tray):
        """The drive shows nothing for the first two questions."""
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"
        answers = iter(["", "", _LABEL, _LABEL])

        with _drive() as mocks:
            mocks["read_disc_volume_id"].side_effect = lambda **k: next(answers)
            assert _run(iso, device, out) == 0

        assert mocks["read_disc_volume_id"].call_count == 4
        assert _receipt(out)["verify_passed"] is True

    def test_a_tray_that_does_not_close_by_itself_is_said(
        self, tmp_path, iso, tray, capsys,
    ):
        _done, state = tray
        state["closes"] = False
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())

        with _drive():
            assert _run(iso, device, tmp_path / "receipts") == 0

        text = " ".join(capsys.readouterr().out.split())
        assert "does not close by itself: push it closed now" in text

    def test_a_drive_with_no_motorised_tray_is_read_as_it_is(
        self, tmp_path, iso, tray, capsys,
    ):
        done, state = tray
        state["opens"] = False
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())

        with _drive():
            assert _run(iso, device, tmp_path / "receipts") == 0

        assert done == [f"eject {device}"]
        text = capsys.readouterr().out
        assert "Opened and closed the tray" not in text
        assert "push it closed" not in text

    def test_the_wait_ends_and_the_read_back_says_what_to_do(
        self, tmp_path, iso, tray, monkeypatch, capsys,
    ):
        """The drive never shows the disc: the wait runs out, and the
        read-back gives the --verify-only step, not a failed disc."""
        from lcsas.cli.commands import burn as burn_cmd

        monkeypatch.setattr(burn_cmd, "_RELOAD_WAIT_S", 0.0)
        device = tmp_path / "drive.img"
        device.write_bytes(iso.read_bytes())
        out = tmp_path / "receipts"

        with _drive(disc_id=""):
            assert _run(iso, device, out) == 1

        assert not out.exists() or not list(out.iterdir())
        assert "--verify-only added" in " ".join(capsys.readouterr().out.split())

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
