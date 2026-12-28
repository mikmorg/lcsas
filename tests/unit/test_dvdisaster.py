"""Tests for DVDisaster wrapper (mocked subprocess)."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from lcsas.config.media import MediaType
from lcsas.ecc.dvdisaster import (
    MIN_EFFECTIVE_REDUNDANCY_PCT,
    RS03_MEDIUM_LADDER_BYTES,
    RS03_MEDIUM_SECTORS,
    LcsasEccRunner,
    SubprocessDVDisasterRunner,
    _log_effective_redundancy,
    rs03_augment_timeout,
    rs03_check_timeout,
    rs03_pad_target_bytes,
    rs03_redundancy_pct,
    rs03_staged_image_bytes,
    smallest_fitting_medium_bytes,
)
from lcsas.exceptions import EccImageError


class TestEffectiveRedundancyWarning:
    """Issue #371: a volume packed nearly to the medium ceiling gets
    almost no RS03 parity.  That dilution must surface as a WARNING, not
    a buried INFO line."""

    def test_thin_redundancy_warns(self, caplog):
        # padded only 1% above the data → below the floor.
        iso = 100_000_000
        with caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"):
            _log_effective_redundancy(int(iso * 1.01), iso)
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warnings, "thin redundancy did not warn"
        assert "thin bit-rot protection" in warnings[0].getMessage()

    def test_adequate_redundancy_is_info_only(self, caplog):
        iso = 100_000_000
        pct = MIN_EFFECTIVE_REDUNDANCY_PCT + 10
        with caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"):
            _log_effective_redundancy(int(iso * (1 + pct / 100)), iso)
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
        infos = [r for r in caplog.records if r.levelname == "INFO"]
        assert infos and "effective redundancy" in infos[0].getMessage()

    def test_floor_boundary_at_exactly_floor_is_info(self, caplog):
        iso = 100_000_000
        padded = int(iso * (1 + MIN_EFFECTIVE_REDUNDANCY_PCT / 100))
        with caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"):
            _log_effective_redundancy(padded, iso)
        # exactly-at-floor is acceptable (>= floor) → INFO, not WARNING.
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_lcsas_ecc_tool_label_in_message(self, caplog):
        iso = 100_000_000
        with caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"):
            _log_effective_redundancy(int(iso * 1.20), iso, tool=" (lcsas-ecc)")
        assert any("(lcsas-ecc)" in r.getMessage() for r in caplog.records)


class TestDVDisasterMocked:
    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_args(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=0)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)  # dummy ISO file

        runner.augment_iso(iso, redundancy_pct=20)

        args = mock_run.call_args[0][0]
        assert "dvdisaster" in args[0]
        assert "-mRS03" in args
        assert "-c" in args
        # BURN-07: -n must NOT be passed for RS03 augmented images.  Per the
        # dvdisaster manual, "Setting the redundancy is not possible due to
        # constraints in the format. The codec will automatically choose the
        # size of the smallest fitting medium." — a -n here is a placebo at
        # best (and would mean 20 *roots*, not 20%, in ECC-file mode).
        # Re-adding it must be a deliberate act.
        assert "-n" not in args
        assert "20" not in args
        # augment_iso now works on a temp copy then renames; verify the
        # original path is not passed (temp copy is).
        # Just verify dvdisaster was called.

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_success(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=0)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        assert runner.verify_iso(iso) is True

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_failure(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=1)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        assert runner.verify_iso(iso) is False

    @pytest.mark.parametrize("check", ["verify_iso", "repair_iso"])
    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_an_image_with_no_ecc_data_is_no_pass(self, mock_run, tmp_path,
                                                  check):
        """#1216: ``dvdisaster -t`` exits 0 for an image that holds no
        error-correction data, and that was reported as a pass.  The text
        is dvdisaster 0.79.10's, read in English whatever the locale."""
        mock_run.return_value = MagicMock(returncode=0, stdout=(
            "test.iso: present, contains 512 medium sectors.\n"
            "- good image       : all sectors present\n"
            "- image md5sum     : b6d81b360a5672d80c27430f39153e2c\n\n"
            "medium.ecc: not present\n"))
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        with pytest.raises(EccImageError, match="no error-correction data"):
            getattr(SubprocessDVDisasterRunner(), check)(iso)
        env = mock_run.call_args.kwargs["env"]
        assert env["LC_ALL"] == "C" and "PATH" in env

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_clean_exit_then_verifies_clean(self, mock_run, tmp_path):
        # repair_iso runs `-f` then re-verifies (issue #305). `-f` exits 0,
        # the confirming `-t` verify reports clean -> True.
        mock_run.side_effect = [MagicMock(returncode=0), MagicMock(returncode=0)]
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        assert runner.repair_iso(iso) is True

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_nonzero_exit_but_image_recovered(self, mock_run, tmp_path):
        # The #305 scenario: `-f` exits NONZERO even though it successfully
        # corrected the errors; the confirming `-t` verify reports the image
        # is now clean. repair_iso must trust the verify, not the exit code.
        mock_run.side_effect = [MagicMock(returncode=1), MagicMock(returncode=0)]
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        assert runner.repair_iso(iso) is True

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_unrecoverable(self, mock_run, tmp_path):
        # `-f` exits nonzero AND the confirming `-t` verify still reports
        # corruption (damage beyond ECC capacity) -> False.
        mock_run.side_effect = [MagicMock(returncode=1), MagicMock(returncode=13)]
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)
        assert runner.repair_iso(iso) is False

    def test_check_binary_raises_when_not_on_path(self):
        """check_binary raises RuntimeError when dvdisaster is not on PATH."""
        runner = SubprocessDVDisasterRunner()
        with (
            patch("shutil.which", return_value=None),
            pytest.raises(RuntimeError, match="dvdisaster"),
        ):
            runner.check_binary()

    def test_check_binary_passes_when_on_path(self):
        """check_binary succeeds silently when dvdisaster exists on PATH."""
        runner = SubprocessDVDisasterRunner()
        with patch("shutil.which", return_value="/usr/bin/dvdisaster"):
            assert runner.check_binary() is None  # should not raise

    def test_augment_raises_when_insufficient_disk_space(self, tmp_path):
        """augment_iso raises OSError when there is not enough free disk space."""
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "big.iso"
        iso.write_bytes(b"\x00" * 1024)  # 1 KiB ISO

        # Simulate a disk with only 512 bytes free (less than ISO + 1 MiB margin)
        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=512),
            ),
            pytest.raises(OSError, match="Insufficient disk space"),
        ):
            runner.augment_iso(iso)

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_budgets_the_padded_medium_not_the_raw_iso(
        self, mock_run, tmp_path,
    ):
        """#485: free space between the raw ISO and the padded RS03 image
        must be refused up front, before the temp copy or dvdisaster."""
        from lcsas.ecc.dvdisaster import smallest_fitting_medium_bytes

        iso = tmp_path / "part-filled.iso"
        iso.write_bytes(b"\x00" * 1024)
        padded = smallest_fitting_medium_bytes(1024)
        free = 1024 + 2 * 1_048_576          # plenty for a raw-size copy
        assert free < padded                 # but far short of the pad
        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=free),
            ),
            pytest.raises(OSError, match=f"{padded + 1_048_576:,} bytes needed"),
        ):
            SubprocessDVDisasterRunner().augment_iso(iso)
        mock_run.assert_not_called()
        assert not iso.with_suffix(".iso.ecc.tmp").exists()

    def test_augment_iso_beyond_every_medium_is_refused(self, tmp_path):
        iso = tmp_path / "huge.iso"
        iso.write_bytes(b"\x00" * 1024)
        with (
            patch(
                "lcsas.ecc.dvdisaster.smallest_fitting_medium_bytes",
                side_effect=ValueError("image exceeds the largest RS03 medium"),
            ),
            pytest.raises(OSError, match="largest RS03 medium"),
        ):
            SubprocessDVDisasterRunner().augment_iso(iso)

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_succeeds_when_sufficient_disk_space(self, mock_run, tmp_path):
        """augment_iso proceeds normally when disk space is adequate."""
        mock_run.return_value = MagicMock(returncode=0)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)

        # Simulate 1 GiB free — more than enough
        with patch(
            "lcsas.ecc.dvdisaster.shutil.disk_usage",
            return_value=MagicMock(free=1_073_741_824),
        ):
            runner.augment_iso(iso)  # should not raise

        mock_run.assert_called_once()

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_called_process_error_propagates(self, mock_run, tmp_path):
        """augment_iso propagates CalledProcessError from dvdisaster."""
        import subprocess as sp
        mock_run.side_effect = sp.CalledProcessError(1, "dvdisaster")
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)

        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=1_073_741_824),
            ),
            pytest.raises(sp.CalledProcessError),
        ):
            runner.augment_iso(iso)

        # Temp file must be cleaned up on failure
        assert not iso.with_suffix(".iso.ecc.tmp").exists()

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_timeout_raises(self, mock_run, tmp_path):
        """augment_iso raises RuntimeError when dvdisaster times out."""
        import subprocess as sp
        mock_run.side_effect = sp.TimeoutExpired("dvdisaster", 7200)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)

        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=1_073_741_824),
            ),
            pytest.raises(RuntimeError, match="timed out"),
        ):
            runner.augment_iso(iso, timeout=1)

        # Temp file must be cleaned up on timeout
        assert not iso.with_suffix(".iso.ecc.tmp").exists()

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_timeout_raises(self, mock_run, tmp_path):
        """verify_iso raises RuntimeError when dvdisaster times out."""
        import subprocess as sp
        mock_run.side_effect = sp.TimeoutExpired("dvdisaster", 3600)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)

        with pytest.raises(RuntimeError, match="timed out"):
            runner.verify_iso(iso, timeout=1)

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_timeout_raises(self, mock_run, tmp_path):
        """repair_iso raises RuntimeError when dvdisaster times out."""
        import subprocess as sp
        mock_run.side_effect = sp.TimeoutExpired("dvdisaster", 3600)
        runner = SubprocessDVDisasterRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"\x00" * 1024)

        with pytest.raises(RuntimeError, match="timed out"):
            runner.repair_iso(iso, timeout=1)

    def test_augment_missing_file_raises(self, tmp_path):
        """augment_iso raises FileNotFoundError for a missing ISO."""
        runner = SubprocessDVDisasterRunner()
        with pytest.raises(FileNotFoundError, match="ISO file not found"):
            runner.augment_iso(tmp_path / "absent.iso")

    def test_verify_missing_file_raises(self, tmp_path):
        """verify_iso raises FileNotFoundError for a missing ISO."""
        runner = SubprocessDVDisasterRunner()
        with pytest.raises(FileNotFoundError, match="ISO file not found"):
            runner.verify_iso(tmp_path / "absent.iso")

    def test_repair_missing_file_raises(self, tmp_path):
        """repair_iso raises FileNotFoundError for a missing ISO."""
        runner = SubprocessDVDisasterRunner()
        with pytest.raises(FileNotFoundError, match="ISO file not found"):
            runner.repair_iso(tmp_path / "absent.iso")


class TestSmallestFittingMedium:
    """RS03 rung choice, mirroring dvdisaster's CalcRS03Layout (#732).

    These used to pin a simpler model (smallest nominal medium that holds
    the image).  dvdisaster really moves up a rung once the image would
    keep fewer than 8 parity roots, and uses the defect-management BD
    sizes; the exact sizes below match real dvdisaster output
    (tests/integration/test_ecc_repair.py).
    """

    S = 2048
    CD_AUG = 735_836_160          # 255 x 1409 sectors (observed)
    DVD_AUG = 4_700_160_000       # 255 x 9000 sectors (observed)
    DVD9_AUG = 8_543_324_160      # 255 x 16359 sectors
    BD_AUG = 24_219_924_480       # 255 x 46377 sectors (BD_SL_SIZE)
    # Fewest data sectors that leave < 8 roots on the CD rung:
    # ds + 2 > 246 x 1409.
    CD_EDGE = 246 * 1409 - 1

    def test_small_images_go_on_the_cd_rung(self):
        assert smallest_fitting_medium_bytes(1) == self.CD_AUG
        assert smallest_fitting_medium_bytes(1000 * self.S) == self.CD_AUG

    def test_rung_changes_at_eight_roots_not_at_the_medium_size(self):
        last_cd = (self.CD_EDGE - 1) * self.S
        assert smallest_fitting_medium_bytes(last_cd) == self.CD_AUG
        assert smallest_fitting_medium_bytes(last_cd + 1) == self.DVD_AUG
        # Well under the CD's nominal 737 MB, yet already on DVD.
        assert smallest_fitting_medium_bytes(self.CD_EDGE * self.S) == (
            self.DVD_AUG
        )

    def test_bd_rung_uses_the_defect_management_size(self):
        assert smallest_fitting_medium_bytes(10 * 10**9) == self.BD_AUG
        assert RS03_MEDIUM_LADDER_BYTES[3] > self.BD_AUG   # fits a BD25

    def test_every_rung_fits_its_nominal_medium(self):
        for rung, nominal in enumerate(RS03_MEDIUM_LADDER_BYTES):
            per_layer = RS03_MEDIUM_SECTORS[rung] // 255
            assert 255 * per_layer * self.S <= nominal

    def test_beyond_the_largest_medium_fails_loud(self):
        with pytest.raises(ValueError, match="largest medium"):
            smallest_fitting_medium_bytes(RS03_MEDIUM_LADDER_BYTES[-1])

    def test_ladder_is_sector_aligned_and_ascending(self):
        for size in RS03_MEDIUM_LADDER_BYTES:
            assert size % 2048 == 0
        assert list(RS03_MEDIUM_LADDER_BYTES) == sorted(
            set(RS03_MEDIUM_LADDER_BYTES)
        )
        assert list(RS03_MEDIUM_SECTORS) == sorted(set(RS03_MEDIUM_SECTORS))


class TestPadTarget:
    """#732: pad a part-filled ISO so its RS03 parity clears the floor."""

    S = 2048
    BD25 = MediaType.BD25.capacity_bytes
    CD700 = MediaType.CD700.capacity_bytes

    def _sectors(self, n_bytes: float) -> int:
        return int(n_bytes) // self.S * self.S

    def test_no_padding_when_parity_is_already_ample(self):
        for size in (self._sectors(1e8), self._sectors(4.4e9),
                     self._sectors(21e9)):
            assert rs03_pad_target_bytes(size, self.BD25) == size

    def test_thin_dvd_image_moves_up_to_dvd9(self):
        iso = self._sectors(4.5e9)
        assert rs03_redundancy_pct(iso) < MIN_EFFECTIVE_REDUNDANCY_PCT
        target = rs03_pad_target_bytes(iso, self.BD25)
        assert target is not None and target > iso
        # The smallest pad that leaves < 8 roots on DVD (255 x 9000).
        assert target == (246 * 9000 - 1) * self.S
        assert smallest_fitting_medium_bytes(target) == 8_543_324_160
        assert smallest_fitting_medium_bytes(target - self.S) == 4_700_160_000
        assert rs03_redundancy_pct(target) > 80

    def test_thin_dvd9_image_moves_up_to_the_bd_rung(self):
        iso = self._sectors(8.2e9)
        assert rs03_redundancy_pct(iso) < MIN_EFFECTIVE_REDUNDANCY_PCT
        target = rs03_pad_target_bytes(iso, self.BD25)
        assert target is not None
        assert smallest_fitting_medium_bytes(target) == 24_219_924_480

    def test_thin_cd_image_moves_up_on_a_bd25_volume(self):
        iso = self._sectors(0.705e9)
        target = rs03_pad_target_bytes(iso, self.BD25)
        assert target is not None
        assert smallest_fitting_medium_bytes(target) == 4_700_160_000

    def test_no_padding_helps_on_the_media_own_rung(self):
        # Thin on the CD rung of a CD: the next rung does not fit.
        assert rs03_pad_target_bytes(self._sectors(0.705e9), self.CD700) is None
        # Thin on the BD rung of a BD25.
        assert rs03_pad_target_bytes(self._sectors(23.1e9), self.BD25) is None

    def test_image_whose_rung_overflows_the_medium_gets_none(self):
        # dvdisaster would put it on BD dual layer: no fit on a BD25.
        assert rs03_pad_target_bytes(self._sectors(23.5e9), self.BD25) is None

    def test_empty_image_is_not_padded(self):
        assert rs03_pad_target_bytes(0, self.BD25) == 0
        with pytest.raises(ValueError):
            rs03_redundancy_pct(0)

    def test_staged_image_bytes_includes_the_padding(self):
        assert rs03_staged_image_bytes(
            self._sectors(4.5e9), self.BD25) == 8_543_324_160
        assert rs03_staged_image_bytes(
            self._sectors(4.4e9), self.BD25) == 4_700_160_000
        # No padding possible: the unpadded image's size.
        assert rs03_staged_image_bytes(
            self._sectors(23.1e9), self.BD25) == 24_219_924_480


# The sectors of one RS03 layer on a 100 GB medium, and the largest image
# dvdisaster still puts on it (8 roots are left).
_BDXL_LAYER = RS03_MEDIUM_SECTORS[-1] // 255
_FULL_100GB = (246 * _BDXL_LAYER - 2) * 2048


class TestAugmentTimeLimit:
    """#1318: the RS03 step had a fixed two-hour limit.  Its work grows
    with the parity share, so a part-full 100 GB volume, which media_types
    and a minimum fill of 50 make ordinary, is the slowest image there is;
    the stage died after two hours and planned the same volume again."""

    @pytest.mark.parametrize("size", [0, 1024, 600_000_000, 4_000_000_000])
    def test_never_below_the_two_hours_it_was(self, size):
        assert rs03_augment_timeout(size) == 7200

    def test_a_full_100gb_image_gets_at_least_eight_hours(self):
        assert rs03_augment_timeout(_FULL_100GB) >= 8 * 3600

    def test_the_slowest_part_full_image_gets_at_least_a_day(self):
        sizes = range(47_000_000_000, 71_000_000_000, 1_000_000_000)
        assert max(rs03_augment_timeout(s) for s in sizes) >= 24 * 3600
        # Half a 100 GB disc: far more than a full one, not less.
        assert (rs03_augment_timeout(50_000_000_000)
                > 2 * rs03_augment_timeout(_FULL_100GB))

    def test_the_limit_follows_the_parity_share_not_the_size_alone(self):
        half, most = 50_000_000_000, 85_000_000_000
        assert (rs03_augment_timeout(half) > rs03_augment_timeout(most)
                > rs03_augment_timeout(_FULL_100GB))
        # A part-full 25 GB disc gets more than a full one too.
        assert (rs03_augment_timeout(12_000_000_000)
                > rs03_augment_timeout(23_000_000_000))

    def test_an_image_beyond_every_medium_keeps_the_floor(self):
        """The augment itself refuses it; the limit does not raise."""
        assert rs03_augment_timeout(101_000_000_000) == 7200

    @pytest.mark.parametrize("runner_cls",
                             [SubprocessDVDisasterRunner, LcsasEccRunner])
    def test_the_runner_uses_the_limit_of_its_image(self, tmp_path, runner_cls):
        iso = tmp_path / "VOL_HALF.unfinished"
        iso.write_bytes(b"\x00" * 4096)
        size = 50_000_000_000

        def _run(cmd, **kw):
            if "--out" in cmd:  # lcsas-ecc writes the copy itself
                with open(cmd[cmd.index("--out") + 1], "wb") as fh:
                    fh.write(b"\x00" * 4096)
            return MagicMock(returncode=0)

        with (
            patch("lcsas.ecc.dvdisaster.subprocess.run",
                  side_effect=_run) as run,
            patch("lcsas.ecc.dvdisaster._require_augment_space",
                  return_value=size),
        ):
            runner_cls().augment_iso(iso)
        assert run.call_args.kwargs["timeout"] == rs03_augment_timeout(size)
        assert run.call_args.kwargs["timeout"] > 24 * 3600

    @pytest.mark.parametrize("runner_cls",
                             [SubprocessDVDisasterRunner, LcsasEccRunner])
    def test_a_check_and_a_repair_get_time_for_the_image(
        self, tmp_path, runner_cls,
    ):
        """#1226: both stopped a 100 GB image after a fixed hour."""
        assert rs03_check_timeout(4096) == 3600
        assert rs03_check_timeout(_FULL_100GB) > 5 * 3600
        iso = tmp_path / "VOL.iso"
        with open(iso, "wb") as fh:
            fh.truncate(_FULL_100GB)  # sparse
        with patch("lcsas.ecc.dvdisaster.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run:
            assert runner_cls().verify_iso(iso)
            assert (run.call_args_list[0].kwargs["timeout"]
                    == rs03_check_timeout(_FULL_100GB))
            run.reset_mock()
            assert runner_cls().repair_iso(iso)
            assert (run.call_args_list[0].kwargs["timeout"]
                    == rs03_check_timeout(_FULL_100GB, repair=True)
                    > 24 * 3600)

    @patch("lcsas.ecc.dvdisaster._require_augment_space", return_value=4096)
    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_no_thread_option_is_passed(self, mock_run, _space, tmp_path):
        mock_run.return_value = MagicMock(returncode=0)
        iso = tmp_path / "VOL_X.unfinished"
        iso.write_bytes(b"\x00" * 4096)
        SubprocessDVDisasterRunner().augment_iso(iso)
        cmd = mock_run.call_args[0][0]
        assert cmd[1:] == ["-i", str(iso.with_suffix(".iso.ecc.tmp")),
                           "-mRS03", "-c"]

    @patch("lcsas.ecc.dvdisaster._require_augment_space", return_value=4096)
    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_one_line_before_the_step_and_one_after(
        self, mock_run, _space, tmp_path, caplog,
    ):
        """Nothing was printed when RS03 started: hours of silence."""
        mock_run.return_value = MagicMock(returncode=0)
        iso = tmp_path / "ARCHIVE_MD100_2026_0007.unfinished"
        iso.write_bytes(b"\x00" * 4096)
        with caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"):
            SubprocessDVDisasterRunner().augment_iso(iso)
        lines = [r.getMessage() for r in caplog.records]
        [before] = [n for n, line in enumerate(lines) if line.startswith(
            "Adding RS03 error correction to ARCHIVE_MD100_2026_0007 (")]
        assert "this can take hours" in lines[before]
        assert "It is stopped as hung after 2 h 00 min." in lines[before]
        [after] = [n for n, line in enumerate(lines) if line.startswith(
            "RS03 error correction added to ARCHIVE_MD100_2026_0007 in ")]
        assert after > before

    @pytest.mark.parametrize(("runner_cls", "tool"), [
        (SubprocessDVDisasterRunner, "dvdisaster"),
        (LcsasEccRunner, "lcsas-ecc"),
    ])
    def test_the_time_out_says_what_to_do(
        self, tmp_path, caplog, runner_cls, tool,
    ):
        import subprocess as sp

        iso = tmp_path / "VOL_SLOW.unfinished"
        iso.write_bytes(b"\x00" * 4096)
        with (
            patch("lcsas.ecc.dvdisaster.subprocess.run",
                  side_effect=sp.TimeoutExpired(tool, 101_079)),
            patch("lcsas.ecc.dvdisaster._require_augment_space",
                  return_value=4096),
            caplog.at_level(logging.INFO, logger="lcsas.ecc.dvdisaster"),
            pytest.raises(RuntimeError) as raised,
        ):
            runner_cls().augment_iso(iso)
        assert str(raised.value) == (
            f"{tool} timed out after 28 h 04 min during ECC augmentation "
            "of VOL_SLOW. The process was killed. Find what held it up "
            "(another heavy job, a failing disk, too little memory), then "
            "run the same 'lcsas stage' again."
        )
        text = " ".join(caplog.text.split())
        assert (
            f"{tool} timed out: it had not finished adding RS03 error "
            "correction to VOL_SLOW after 28 h 04 min, and was stopped."
        ) in text
        assert "Then run the same 'lcsas stage' again: it plans this " \
               "volume again." in text
        assert "consider a higher timeout" not in text
        assert not iso.with_suffix(".iso.ecc.tmp").exists()


class TestLcsasEccRunner:
    """In-house lcsas-ecc verify/repair runner (FMT-01).

    The exit-code contract (recovery/src/lcsas-ecc/main.c):
      0 ok · 1 damage/uncorrectable · 2 no header · 3 usage/I-O.
    """

    def _iso(self, tmp_path):
        iso = tmp_path / "disc.iso"
        iso.write_bytes(b"\x00" * 1024)
        return iso

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_clean_calls_subcommand(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        runner = LcsasEccRunner()
        iso = self._iso(tmp_path)
        assert runner.verify_iso(iso) is True
        args = mock_run.call_args[0][0]
        assert "lcsas-ecc" in args[0]
        assert args[1] == "verify"
        assert args[2] == str(iso)

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_damage_returns_false(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=1, stderr="DAMAGE")
        runner = LcsasEccRunner()
        assert runner.verify_iso(self._iso(tmp_path)) is False

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_no_header_raises_not_silent_success(self, mock_run, tmp_path):
        # Exit 2 (not an augmented image) must be loud, never reported as
        # "intact" — that would defeat the disc-integrity guard.
        mock_run.return_value = MagicMock(returncode=2, stderr="no RS03 header")
        runner = LcsasEccRunner()
        with pytest.raises(RuntimeError, match="no RS03 ECC header"):
            runner.verify_iso(self._iso(tmp_path))

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_verify_io_error_raises(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=3, stderr="short read")
        runner = LcsasEccRunner()
        with pytest.raises(RuntimeError, match="exit 3"):
            runner.verify_iso(self._iso(tmp_path))

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_success(self, mock_run, tmp_path):
        # Unlike dvdisaster -f, lcsas-ecc fix is authoritative (atomic): a
        # single call, exit 0 == repaired.  No re-verify round trip.
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        runner = LcsasEccRunner()
        iso = self._iso(tmp_path)
        assert runner.repair_iso(iso) is True
        assert mock_run.call_count == 1
        args = mock_run.call_args[0][0]
        assert args[1] == "fix"

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_uncorrectable_returns_false(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=1, stderr="uncorrectable")
        runner = LcsasEccRunner()
        assert runner.repair_iso(self._iso(tmp_path)) is False

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_repair_no_header_raises(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=2, stderr="")
        runner = LcsasEccRunner()
        with pytest.raises(RuntimeError, match="no RS03 ECC header"):
            runner.repair_iso(self._iso(tmp_path))

    def test_augment_invokes_lcsas_ecc(self, tmp_path):
        """FMT-01 phase 2: augment_iso is now implemented (was a decode-only
        NotImplementedError) -- it shells out to ``lcsas-ecc augment`` and
        atomically replaces the original with the augmented image."""
        iso = self._iso(tmp_path)

        def _fake_run(cmd, **kw):
            # The encoder writes the --out path; create it so the atomic
            # rename onto the original succeeds under the mock.
            out = cmd[cmd.index("--out") + 1]
            with open(out, "wb") as fh:
                fh.write(b"\x00" * 4096)
            return MagicMock(returncode=0)

        with (
            patch("lcsas.ecc.dvdisaster.subprocess.run",
                  side_effect=_fake_run) as mock_run,
            patch("lcsas.ecc.dvdisaster.shutil.disk_usage",
                  return_value=MagicMock(free=1_073_741_824)),
        ):
            LcsasEccRunner().augment_iso(iso)  # must not raise
        cmd = mock_run.call_args[0][0]
        assert "augment" in cmd and "--out" in cmd

    def test_lcsas_runner_verify_missing_file_raises(self, tmp_path):
        runner = LcsasEccRunner()
        with pytest.raises(FileNotFoundError):
            runner.verify_iso(tmp_path / "absent.iso")

    def test_lcsas_runner_augment_missing_file_raises(self, tmp_path):
        runner = LcsasEccRunner()
        with pytest.raises(FileNotFoundError, match="ISO file not found"):
            runner.augment_iso(tmp_path / "absent.iso")

    def test_lcsas_runner_repair_missing_file_raises(self, tmp_path):
        runner = LcsasEccRunner()
        with pytest.raises(FileNotFoundError, match="ISO file not found"):
            runner.repair_iso(tmp_path / "absent.iso")

    def test_augment_image_too_large_raises_oserror(self, tmp_path):
        """An ISO larger than the biggest RS03 medium → ValueError inside
        smallest_fitting_medium_bytes, re-raised as OSError so the burn
        pre-flight surfaces it as a disk/IO problem."""
        iso = self._iso(tmp_path)
        runner = LcsasEccRunner()
        with (
            patch(
                "lcsas.ecc.dvdisaster.smallest_fitting_medium_bytes",
                side_effect=ValueError("image exceeds the largest RS03 medium"),
            ),
            pytest.raises(OSError, match="largest RS03 medium"),
        ):
            runner.augment_iso(iso)

    def test_augment_insufficient_disk_space_raises(self, tmp_path):
        """augment_iso budgets the *padded* full-medium size; too little free
        space → OSError before the subprocess is ever launched."""
        iso = self._iso(tmp_path)
        runner = LcsasEccRunner()
        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=512),
            ),
            pytest.raises(OSError, match="Insufficient disk space to augment"),
        ):
            runner.augment_iso(iso)

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_lcsas_runner_augment_timeout_raises(self, mock_run, tmp_path):
        """augment_iso raises RuntimeError when lcsas-ecc times out, and
        cleans up the temp file."""
        import subprocess as sp

        mock_run.side_effect = sp.TimeoutExpired(cmd="lcsas-ecc", timeout=1)
        iso = self._iso(tmp_path)
        runner = LcsasEccRunner()
        with (
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=1_073_741_824),
            ),
            pytest.raises(RuntimeError, match="timed out"),
        ):
            runner.augment_iso(iso, timeout=1)
        assert not iso.with_suffix(".iso.ecc.tmp").exists()

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_augment_nonzero_exit_raises_and_cleans_up(self, mock_run, tmp_path):
        """A non-zero lcsas-ecc augment exit is surfaced via
        _raise_for_ecc_error, and the partial temp file is removed."""
        iso = self._iso(tmp_path)

        def _fake_run(cmd, **kw):
            out = cmd[cmd.index("--out") + 1]
            with open(out, "wb") as fh:
                fh.write(b"\x00" * 4096)
            return MagicMock(returncode=3, stderr="encode error")

        runner = LcsasEccRunner()
        with (
            patch("lcsas.ecc.dvdisaster.subprocess.run", side_effect=_fake_run),
            patch(
                "lcsas.ecc.dvdisaster.shutil.disk_usage",
                return_value=MagicMock(free=1_073_741_824),
            ),
            pytest.raises(RuntimeError, match="lcsas-ecc augment failed"),
        ):
            runner.augment_iso(iso)
        assert not iso.with_suffix(".iso.ecc.tmp").exists()

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_lcsas_runner_repair_timeout_raises(self, mock_run, tmp_path):
        import subprocess as sp

        mock_run.side_effect = sp.TimeoutExpired(cmd="lcsas-ecc", timeout=1)
        runner = LcsasEccRunner()
        with pytest.raises(RuntimeError, match="timed out"):
            runner.repair_iso(self._iso(tmp_path))

    @patch("lcsas.ecc.dvdisaster.subprocess.run")
    def test_lcsas_runner_verify_timeout_raises(self, mock_run, tmp_path):
        import subprocess as sp

        mock_run.side_effect = sp.TimeoutExpired(cmd="lcsas-ecc", timeout=1)
        runner = LcsasEccRunner()
        with pytest.raises(RuntimeError, match="timed out"):
            runner.verify_iso(self._iso(tmp_path))

    def test_satisfies_dvdisaster_protocol(self):
        from lcsas.ecc.dvdisaster import DVDisasterRunner

        runner: DVDisasterRunner = LcsasEccRunner()
        assert hasattr(runner, "augment_iso")
        assert hasattr(runner, "verify_iso")
        assert hasattr(runner, "repair_iso")


class TestSelectEccRunner:
    """select_ecc_runner() picks dvdisaster > lcsas-ecc > None (FMT-01)."""

    @patch("lcsas.ecc.dvdisaster.shutil.which")
    def test_prefers_dvdisaster_when_present(self, mock_which):
        from lcsas.ecc.dvdisaster import select_ecc_runner

        # dvdisaster present (lcsas-ecc would also be, but must not be reached).
        mock_which.side_effect = lambda name: (
            "/usr/bin/dvdisaster" if name == "dvdisaster" else None
        )
        runner = select_ecc_runner()
        assert isinstance(runner, SubprocessDVDisasterRunner)

    @patch("lcsas.ecc.dvdisaster.shutil.which")
    def test_falls_back_to_lcsas_ecc_when_dvdisaster_absent(self, mock_which):
        from lcsas.ecc.dvdisaster import select_ecc_runner

        mock_which.side_effect = lambda name: (
            "/opt/lcsas/lcsas-ecc" if name == "lcsas-ecc" else None
        )
        runner = select_ecc_runner()
        assert isinstance(runner, LcsasEccRunner)

    @patch("lcsas.ecc.dvdisaster.shutil.which")
    def test_returns_none_when_neither_present(self, mock_which):
        from lcsas.ecc.dvdisaster import select_ecc_runner

        mock_which.return_value = None
        assert select_ecc_runner() is None

    @patch("lcsas.ecc.dvdisaster.shutil.which")
    def test_require_augment_accepts_lcsas_ecc(self, mock_which):
        from lcsas.ecc.dvdisaster import select_ecc_runner

        # FMT-01 phase 2: lcsas-ecc can now ENCODE (augment), so with only
        # lcsas-ecc present require_augment=True returns the in-house runner
        # (was None pre-phase-2, when the in-house tool was decode-only).
        mock_which.side_effect = lambda name: (
            "/opt/lcsas/lcsas-ecc" if name == "lcsas-ecc" else None
        )
        runner = select_ecc_runner(require_augment=True)
        assert isinstance(runner, LcsasEccRunner)

    @patch("lcsas.ecc.dvdisaster.shutil.which")
    def test_require_augment_accepts_dvdisaster(self, mock_which):
        from lcsas.ecc.dvdisaster import select_ecc_runner

        mock_which.side_effect = lambda name: (
            "/usr/bin/dvdisaster" if name == "dvdisaster" else None
        )
        runner = select_ecc_runner(require_augment=True)
        assert isinstance(runner, SubprocessDVDisasterRunner)


def test_lcsas_ecc_failure_leaves_out_the_progress_lines(tmp_path) -> None:
    """#1219: lcsas-ecc says how far it is on stderr; the error an owner
    reads holds only what went wrong."""
    iso = tmp_path / "d.iso"
    iso.write_bytes(b"x")
    done = MagicMock(
        returncode=3,
        stderr="lcsas-ecc: checking: 12 %\nlcsas-ecc: out of memory\n")
    with patch("subprocess.run", return_value=done), \
            pytest.raises(RuntimeError) as exc:
        LcsasEccRunner().verify_iso(iso)
    assert str(exc.value).endswith("(exit 3): lcsas-ecc: out of memory")
