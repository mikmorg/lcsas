"""Tests for lcsas.log."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lcsas.log import get_logger, log_to_stderr, setup_logging

_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _run(code: str, redirect: str = "") -> subprocess.CompletedProcess[str]:
    """Run *code* in a new Python whose streams the shell sets up with
    *redirect*, so real pipes and closed streams are tested."""
    script = (f"import sys; sys.path.insert(0, {_SRC!r})\n"
              "from lcsas.log import get_logger, setup_logging\n"
              "setup_logging(); lg = get_logger()\n" + code)
    return subprocess.run(
        ["sh", "-c", f'"$0" -c "$1" {redirect}', sys.executable, script],
        capture_output=True, text=True, timeout=60, check=False)


class TestStreams:
    """#1221: warnings and errors went to stdout with everything else."""

    @pytest.mark.parametrize(("level", "stream"), [
        (logging.DEBUG, "out"), (logging.INFO, "out"),
        (logging.WARNING, "err"), (logging.ERROR, "err"),
        (logging.CRITICAL, "err")])
    def test_the_level_picks_the_stream(self, capsys, level, stream):
        setup_logging(verbose=True)
        try:
            get_logger().log(level, "a line")
        finally:
            setup_logging()
        captured = capsys.readouterr()
        want = {"out": "", "err": ""} | {stream: "a line\n"}
        assert {"out": captured.out, "err": captured.err} == want

    def test_merged_streams_keep_the_order(self):
        """``2>&1 | tee``, as lcsas-stage-all runs it: stdout is a pipe,
        so ``print`` is held back and must be written out first."""
        done = _run("print('one'); lg.warning('two'); lg.info('three')\n"
                    "print('four'); lg.error('five')", "2>&1")
        assert done.stdout.split() == ["one", "two", "three", "four", "five"]
        assert done.stderr == ""

    def test_a_closed_stdout_keeps_the_warnings(self):
        done = _run("lg.info('lost'); lg.warning('kept')", ">&-")
        assert done.stderr == "kept\n"

    def test_a_command_with_stdout_closed_succeeds_quietly(self, tmp_path):
        """``main`` wrote out stdout after the command without looking
        whether it was there: ``>&-`` made a good command exit 1."""
        catalog = str(tmp_path / "catalog.db")
        env = {**os.environ, "PYTHONPATH": _SRC, "HOME": str(tmp_path)}
        for command in ('init --catalog "$1"',
                        '--catalog "$1" location list >&-'):
            done = subprocess.run(
                ["sh", "-c", f'"$0" -m lcsas {command}', sys.executable,
                 catalog],
                env=env, capture_output=True, text=True, timeout=60,
                check=False)
            assert done.returncode == 0, done.stderr
        assert (done.stdout, done.stderr) == ("", "")

    def test_a_reader_that_left_stdout_keeps_the_warnings(self):
        """``lcsas ... | head``: the pipe of stdout breaks, stderr goes on
        and says nothing of the pipe (#968)."""
        done = _run(
            "import os\n"
            "r, w = os.pipe(); os.close(r); os.dup2(w, 1)\n"
            "print('lost'); lg.warning('one'); lg.info('lost')\n"
            "lg.warning('two')")
        assert done.returncode == 0
        assert done.stderr == "one\ntwo\n"

    def test_a_reader_that_left_stderr_keeps_the_rest(self):
        done = _run(
            "import os\n"
            "r, w = os.pipe(); os.close(r); os.dup2(w, 2)\n"
            "lg.warning('lost'); lg.info('one')\n"
            "lg.error('lost'); lg.info('two')")
        assert done.returncode == 0
        assert done.stdout == "one\ntwo\n"


class TestLogToStderr:
    def test_info_goes_to_stderr_inside_and_stdout_after(self, capsys):
        setup_logging()
        logger = get_logger()
        before = logger.handlers[:]
        with log_to_stderr():
            logger.info("inside the block")
            logger.error("an error inside")
        logger.info("after the block")
        logger.error("an error after")
        captured = capsys.readouterr()
        assert captured.err == "inside the block\nan error inside\nan error after\n"
        assert captured.out == "after the block\n"
        assert logger.handlers == before

    def test_handlers_restored_on_error(self):
        setup_logging()
        before = get_logger().handlers[:]
        with pytest.raises(RuntimeError), log_to_stderr():
            raise RuntimeError("boom")
        assert get_logger().handlers == before
