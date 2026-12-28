"""#1098 item 4: ``burn_iso`` shows xorriso's progress while it burns.

It used to capture all output with ``subprocess.run`` and show nothing
for the hours a BD burn takes.  These tests run a stand-in xorriso (a
small Python script, no drive) that prints a cdrecord-style pacifier and
then waits, so the progress must be logged while it is still running.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time

import pytest

from lcsas.iso.xorriso import SubprocessXorrisoRunner

_SCRIPT = """\
import os, sys, time
mode = os.environ["FAKE_MODE"]
go = os.environ["FAKE_GO"]
w = sys.stderr.write
w("Beginning to write data track.\\n")
# cdrecord's pacifier ends its lines in a carriage return.
w("Track 01:   10 of  100 MB written (fifo 100%) [buf  99%]   4.0x.\\r")
w("Track 01:   20 of  100 MB written (fifo 100%) [buf  99%]   4.0x.\\r")
sys.stderr.flush()
end = time.time() + 30
while not os.path.exists(go) and time.time() < end:
    time.sleep(0.02)
if mode == "hang":
    time.sleep(60)
if mode == "close":
    for n in range(1, 9):
        w(f"xorriso : UPDATE : Closing track/session. "
          f"Working since {n} seconds\\n")
    w("xorriso : UPDATE : Thank you for being patient. "
      "Working since 9 seconds.\\n")
if mode == "fail":
    w(":-( No medium found\\n")
    sys.exit(1)
w("xorriso : UPDATE :  100 of  100 MB written (fifo 0%) [buf 0%]\\n")
w("Writing to '/dev/sr9' completed successfully.\\n")
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_xorriso"
    script.write_text(f"#!{sys.executable}\n" + _SCRIPT)
    script.chmod(0o755)
    iso = tmp_path / "VOL_1.iso"
    iso.write_bytes(b"\x00" * 2048)
    go = tmp_path / "go"
    monkeypatch.setenv("FAKE_GO", str(go))
    monkeypatch.setenv("FAKE_MODE", "ok")
    return SubprocessXorrisoRunner(xorriso_binary=str(script)), iso, go


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in list(caplog.records)]


def test_progress_is_logged_while_the_burn_runs(fake, caplog):
    runner, iso, go = fake
    errors: list[BaseException] = []

    def _burn() -> None:
        try:
            runner.burn_iso(iso, "/dev/sr9", timeout=60, progress_interval=0)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    with caplog.at_level(logging.INFO, logger="lcsas"):
        burn = threading.Thread(target=_burn)
        burn.start()
        end = time.monotonic() + 20
        while (time.monotonic() < end and not any(
                "10 of 100 MB written" in m for m in _messages(caplog))):
            time.sleep(0.02)
        running = burn.is_alive()
        go.touch()
        burn.join(30)
    assert not errors, errors
    assert running, "no progress was shown before xorriso finished"
    text = "\n".join(_messages(caplog))
    assert "Burning VOL_1.iso to /dev/sr9: 10 of 100 MB written (10%)" in text
    assert "Beginning to write data track." in text
    assert "completed successfully" in text


def test_progress_lines_are_rate_limited(fake, caplog):
    runner, iso, go = fake
    go.touch()
    with caplog.at_level(logging.INFO, logger="lcsas"):
        runner.burn_iso(iso, "/dev/sr9", timeout=60, progress_interval=3600)
    progress = [m for m in _messages(caplog) if "MB written" in m]
    # Three progress lines came; one interval had not passed after the first.
    assert len(progress) == 1, progress
    assert "10 of 100 MB written (10%)" in progress[0]


def test_the_closing_line_is_not_repeated_every_second(
    fake, caplog, monkeypatch,
):
    """#1303: xorriso repeats "Closing track/session. Working since N
    seconds" every second.  Each step is said at once, then at most
    every ten seconds."""
    from lcsas.iso import xorriso

    assert xorriso._WAITING_INTERVAL_S == 10.0
    monkeypatch.setattr(xorriso, "_WAITING_INTERVAL_S", 3600.0)
    runner, iso, go = fake
    go.touch()
    monkeypatch.setenv("FAKE_MODE", "close")
    with caplog.at_level(logging.INFO, logger="lcsas"):
        runner.burn_iso(iso, "/dev/sr9", timeout=60)
    waiting = [m for m in _messages(caplog) if "Working since" in m]
    assert [m.split("UPDATE : ")[1] for m in waiting] == [
        "Closing track/session. Working since 1 seconds",
        "Thank you for being patient. Working since 9 seconds.",
    ]
    assert "completed successfully" in "\n".join(_messages(caplog))


def test_the_closing_line_comes_again_after_the_interval(
    fake, caplog, monkeypatch,
):
    from lcsas.iso import xorriso

    monkeypatch.setattr(xorriso, "_WAITING_INTERVAL_S", 0.0)
    runner, iso, go = fake
    go.touch()
    monkeypatch.setenv("FAKE_MODE", "close")
    with caplog.at_level(logging.INFO, logger="lcsas"):
        runner.burn_iso(iso, "/dev/sr9", timeout=60)
    assert sum("Closing track/session" in m for m in _messages(caplog)) == 8


def test_a_failed_burn_keeps_its_output_for_the_error(
    fake, caplog, monkeypatch,
):
    runner, iso, go = fake
    go.touch()
    monkeypatch.setenv("FAKE_MODE", "fail")
    with (caplog.at_level(logging.INFO, logger="lcsas"),
          pytest.raises(subprocess.CalledProcessError) as exc):
        runner.burn_iso(iso, "/dev/sr9", timeout=60)
    assert exc.value.returncode == 1
    assert "No medium found" in exc.value.stderr
    # The owner-facing translation still sees the output (#1098 merges
    # stderr into the stream).
    assert "No disc found in drive /dev/sr9" in "\n".join(_messages(caplog))


def test_a_timeout_kills_the_burn(fake, monkeypatch):
    runner, iso, go = fake
    go.touch()
    monkeypatch.setenv("FAKE_MODE", "hang")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out after 2s"):
        runner.burn_iso(iso, "/dev/sr9", timeout=2)
    assert time.monotonic() - started < 20


def test_a_missing_binary_is_named(tmp_path):
    iso = tmp_path / "a.iso"
    iso.write_bytes(b"x")
    runner = SubprocessXorrisoRunner(
        xorriso_binary=str(tmp_path / "no-such-xorriso"))
    with pytest.raises(RuntimeError, match="not found"):
        runner.burn_iso(iso, "/dev/sr9")
    assert not os.path.exists(tmp_path / "no-such-xorriso")
