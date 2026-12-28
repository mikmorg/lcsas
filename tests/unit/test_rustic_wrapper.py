"""Tests for rustic/wrapper.py — SubprocessRusticRunner."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.rustic.wrapper import SubprocessRusticRunner


@pytest.fixture
def runner():
    return SubprocessRusticRunner()


@pytest.fixture
def custom_runner():
    return SubprocessRusticRunner(rustic_binary="/usr/local/bin/custom_rustic")


REPO = Path("/tmp/test_repo")
PW = Path("/tmp/password.txt")


class TestRun:
    """Test the internal _run method command construction."""

    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_basic_command_construction(self, mock_run, runner):
        """Verify correct command line assembly."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        runner._run(["snapshots", "--json"], REPO, PW)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd == ["rustic", "-r", str(REPO), "--password-file", str(PW), "snapshots", "--json"]

    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_custom_binary(self, mock_run, custom_runner):
        """Custom binary path is used in command."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        custom_runner._run(["init"], REPO, PW)

        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "/usr/local/bin/custom_rustic"

    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_check_raises_on_failure(self, mock_run, runner):
        """CalledProcessError propagates when check=True."""
        mock_run.side_effect = subprocess.CalledProcessError(
            1, "rustic", stderr="fatal: unable to open repo"
        )
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            runner._run(["init"], REPO, PW, check=True)
        assert "unable to open repo" in str(exc_info.value.stderr)

    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_capture_output(self, mock_run, runner):
        """verify capture_output=True and text=True are passed."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="output", stderr=""
        )
        result = runner._run(["snapshots"], REPO, PW)
        kwargs = mock_run.call_args[1]
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        assert result.stdout == "output"


class TestSnapshots:
    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_snapshots_parse(self, mock_run, runner):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout='[{"id":"snap1","time":"2026-01-01","hostname":"box","paths":["/home"],"tags":[]}]',
            stderr="",
        )
        snaps = runner.snapshots(REPO, PW)
        assert len(snaps) == 1
        assert snaps[0].snapshot_id == "snap1"


class TestRestore:
    @patch("lcsas.rustic.wrapper.SubprocessRusticRunner._run_streaming")
    def test_restore_command(self, mock_stream, runner):
        # #1096: restore streams rustic's output (_run_streaming).
        target = Path("/restore/target")
        runner.restore("snap1", REPO, PW, target)

        cmd = mock_stream.call_args[0][0]
        assert "restore" in cmd
        assert "snap1" in cmd
        assert str(target) in cmd


class TestPasswordPathMasking:
    """Tests for password-path masking in exceptions (R3-H6)."""

    # #1228: the name of the file says nothing: only one ending in .key,
    # .password and the like was masked in the command.
    @pytest.mark.parametrize("name", ["family.txt", "family.key", "file"])
    @patch("lcsas.rustic.wrapper.subprocess.run")
    def test_password_path_is_in_no_message(self, mock_run, runner, name, caplog):
        """Not in the raised command, stdout or stderr, nor in the log."""
        pw_file = Path("/very/secret/folder") / name

        def _fail(cmd, **_kwargs):
            raise subprocess.CalledProcessError(
                1, cmd, output=f"read {pw_file}\n",
                stderr=f"fatal error with password file {pw_file}",
            )

        mock_run.side_effect = _fail
        with (
            caplog.at_level(logging.DEBUG, logger="lcsas"),
            pytest.raises(subprocess.CalledProcessError) as exc_info,
        ):
            runner._run(["snapshots"], REPO, pw_file)

        exc = exc_info.value
        assert exc.cmd == [
            "rustic", "-r", str(REPO), "--password-file", "***", "snapshots"]
        assert exc.stderr == "fatal error with password file ***"
        assert exc.output == "read ***\n"
        assert "fatal error with password file ***" in caplog.text
        assert str(pw_file) not in caplog.text
        assert str(pw_file) not in str(exc)
