"""Tests for subprocess timeout handling across xorriso, dvdisaster, and rustic."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.iso.xorriso import SubprocessXorrisoRunner
from lcsas.rustic.wrapper import SubprocessRusticRunner

REPO = Path("/tmp/test_repo")
PW = Path("/tmp/password.txt")


class TestXorrisoTimeouts:
    @patch("lcsas.iso.xorriso.subprocess.Popen")
    def test_create_iso_timeout_raises_runtime_error(self, mock_popen, tmp_path):
        """create_iso raises RuntimeError and removes temp file when process times out."""

        def _popen_factory(cmd, **kwargs):
            mock_proc = MagicMock()
            mock_proc.communicate.side_effect = subprocess.TimeoutExpired(cmd, 7200)
            mock_proc.kill.return_value = None
            return mock_proc

        mock_popen.side_effect = _popen_factory
        runner = SubprocessXorrisoRunner()
        source = tmp_path / "source"
        source.mkdir()
        output = tmp_path / "output.iso"

        with pytest.raises(RuntimeError, match="timed out"):
            runner.create_iso(source, output, "TEST_VOL", timeout=7200)

        # Temp file must be cleaned up
        assert not output.with_suffix(".iso.tmp").exists()
        assert not output.exists()

    @patch("lcsas.iso.xorriso._run_streaming")
    def test_burn_iso_timeout_raises_runtime_error(self, mock_run, tmp_path):
        """burn_iso raises RuntimeError when the process times out."""
        mock_run.side_effect = subprocess.TimeoutExpired(["xorriso"], 14400)
        runner = SubprocessXorrisoRunner()
        iso = tmp_path / "test.iso"
        iso.write_bytes(b"ISO")

        with pytest.raises(RuntimeError, match="timed out"):
            runner.burn_iso(iso, "/dev/sr0", timeout=14400)

    @patch("lcsas.iso.xorriso.subprocess.run")
    def test_verify_disc_timeout_raises_runtime_error(self, mock_run):
        """verify_disc raises RuntimeError when the process times out."""
        mock_run.side_effect = subprocess.TimeoutExpired(["xorriso"], 3600)
        runner = SubprocessXorrisoRunner()

        with pytest.raises(RuntimeError, match="timed out"):
            runner.verify_disc("/dev/sr0", timeout=3600)



class TestRusticTimeouts:
    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_run_timeout_raises_runtime_error(self, mock_run):
        """_run raises RuntimeError when rustic process times out."""
        mock_run.side_effect = subprocess.TimeoutExpired(["rustic"], 3600)
        runner = SubprocessRusticRunner()

        with pytest.raises(RuntimeError, match="timed out"):
            runner._run(["snapshots"], REPO, PW)

    @patch("lcsas.rustic.wrapper.SubprocessRusticRunner._run_streaming")
    def test_restore_has_no_timeout(self, mock_stream):
        """#1096: restore() sets no timeout (a multi-TB restore was killed
        at 6 h); tests/unit/test_rustic_restore_streaming.py runs it."""
        runner = SubprocessRusticRunner()
        runner.restore("snap1", REPO, PW, Path("/restore/target"))

        assert mock_stream.call_args[1]["timeout"] is None

    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_snapshots_uses_default_timeout(self, mock_run):
        """Non-restore operations use the default 3600s timeout."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="[]", stderr=""
        )
        runner = SubprocessRusticRunner()
        runner.snapshots(REPO, PW)

        kwargs = mock_run.call_args[1]
        assert kwargs["timeout"] == 3600


@pytest.mark.parametrize(("expected", "limit"), [
    (0, 7200), (700_000_000, 7200), (100_000_000_000, 23122)])
def test_the_iso_time_limit_grows_with_the_image(tmp_path, expected, limit):
    """Two hours for any image needed 14 MB/s for a 100 GB one."""
    source = tmp_path / "src"
    source.mkdir()
    with patch("lcsas.iso.xorriso.subprocess.Popen") as popen:
        popen.return_value.communicate.side_effect = [
            subprocess.TimeoutExpired("xorriso", limit), ("", "")]
        with pytest.raises(RuntimeError, match=f"after {limit}s"):
            SubprocessXorrisoRunner().create_iso(
                source, tmp_path / "o.iso", "V", expected_bytes=expected)
        first = popen.return_value.communicate.call_args_list[0]
    assert first.kwargs["timeout"] == limit
