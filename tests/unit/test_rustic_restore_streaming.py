"""#1096 item 5: ``restore`` streams rustic's output and has no timeout.

A multi-TB restore runs for many hours: it must not be killed at a
fixed deadline (it was, at 6 h), and the owner must see rustic's
progress while it runs, not all at once when it exits.  These use a
fake rustic that prints over time.
"""

from __future__ import annotations

import io
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from lcsas.rustic.wrapper import SubprocessRusticRunner

_FAKE = """\
#!{python}
import os, sys, time
argv_file = os.environ.get("FAKE_RUSTIC_ARGV")
if argv_file:
    with open(argv_file, "w") as f:
        f.write("\\n".join(sys.argv[1:]))
mode = os.environ.get("FAKE_RUSTIC_MODE", "ok")
if mode == "stream":
    # One line, then wait for the test to see it before going on.
    print("restoring 1/2", flush=True)
    sentinel = os.environ["FAKE_RUSTIC_SENTINEL"]
    deadline = time.monotonic() + 10
    while not os.path.exists(sentinel):
        if time.monotonic() > deadline:
            print("nobody saw line 1 while rustic ran", flush=True)
            sys.exit(3)
        time.sleep(0.05)
    print("restored 2/2", file=sys.stderr, flush=True)
elif mode == "slow":
    print("working", flush=True)
    time.sleep(float(os.environ.get("FAKE_RUSTIC_SLEEP", "30")))
elif mode == "fail":
    pw = sys.argv[sys.argv.index("--password-file") + 1]
    print(f"error: wrong password in {{pw}}", file=sys.stderr, flush=True)
    sys.exit(2)
"""


@pytest.fixture()
def fake_rustic(tmp_path: Path) -> str:
    path = tmp_path / "rustic"
    path.write_text(textwrap.dedent(_FAKE).format(python=sys.executable))
    path.chmod(0o755)
    return str(path)


def _args(tmp_path: Path) -> tuple[Path, Path, Path]:
    pw = tmp_path / "repo.password"
    pw.write_text("pw\n")
    return tmp_path / "repo", pw, tmp_path / "target"


class _Watcher(io.StringIO):
    """An output that, on seeing line 1, lets the fake rustic go on."""

    def __init__(self, sentinel: Path) -> None:
        super().__init__()
        self.sentinel = sentinel
        self.seen_at: float | None = None

    def write(self, s: str) -> int:
        if "restoring 1/2" in s and self.seen_at is None:
            self.seen_at = time.monotonic()
            self.sentinel.touch()
        return super().write(s)


def test_output_is_shown_while_rustic_runs(tmp_path, fake_rustic, monkeypatch):
    sentinel = tmp_path / "seen"
    monkeypatch.setenv("FAKE_RUSTIC_MODE", "stream")
    monkeypatch.setenv("FAKE_RUSTIC_SENTINEL", str(sentinel))
    out = _Watcher(sentinel)
    repo, pw, target = _args(tmp_path)
    SubprocessRusticRunner(fake_rustic, output=out).restore(
        "snap1", repo, pw, target,
    )
    # Line 1 reached the owner before rustic exited (it waits for that),
    # and stderr comes through too.
    assert out.seen_at is not None
    assert out.getvalue() == "restoring 1/2\nrestored 2/2\n"


def test_output_goes_to_stderr_by_default(tmp_path, fake_rustic, monkeypatch,
                                          capsys):
    monkeypatch.setenv("FAKE_RUSTIC_MODE", "slow")
    monkeypatch.setenv("FAKE_RUSTIC_SLEEP", "0")
    repo, pw, target = _args(tmp_path)
    SubprocessRusticRunner(fake_rustic).restore("snap1", repo, pw, target)
    assert "working" in capsys.readouterr().err


def test_restore_has_no_timeout_by_default(tmp_path, fake_rustic,
                                           monkeypatch):
    """No deadline is set at all: the restore runs as long as rustic."""
    import lcsas.rustic.wrapper as wrapper

    def _no_timer(*_a: object, **_k: object) -> None:
        raise AssertionError("restore set a timeout")

    monkeypatch.setattr(wrapper.threading, "Timer", _no_timer)
    monkeypatch.setattr(wrapper.subprocess, "run", _no_timer)
    monkeypatch.setenv("FAKE_RUSTIC_MODE", "slow")
    monkeypatch.setenv("FAKE_RUSTIC_SLEEP", "0.5")
    repo, pw, target = _args(tmp_path)
    SubprocessRusticRunner(fake_rustic, output=io.StringIO()).restore(
        "snap1", repo, pw, target,
    )


def test_a_set_timeout_kills_rustic(tmp_path, fake_rustic, monkeypatch):
    monkeypatch.setenv("FAKE_RUSTIC_MODE", "slow")
    repo, pw, target = _args(tmp_path)
    runner = SubprocessRusticRunner(
        fake_rustic, restore_timeout=0.5, output=io.StringIO(),
    )
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        runner.restore("snap1", repo, pw, target)
    assert time.monotonic() - started < 20


@pytest.mark.parametrize("name", ["repo.password", "family.txt"])
def test_failure_masks_the_password_path(tmp_path, fake_rustic, monkeypatch, name):
    monkeypatch.setenv("FAKE_RUSTIC_MODE", "fail")
    out = io.StringIO()
    repo, _pw, target = _args(tmp_path)
    pw = tmp_path / name  # #1228: masked whatever its name
    pw.write_text("pw\n")
    with pytest.raises(subprocess.CalledProcessError) as info:
        SubprocessRusticRunner(fake_rustic, output=out).restore(
            "snap1", repo, pw, target,
        )
    exc = info.value
    assert exc.returncode == 2
    for text in (out.getvalue(), exc.stderr, exc.output, " ".join(exc.cmd)):
        assert str(pw) not in text
    assert "wrong password in ***" in exc.stderr


def test_restore_command_line(tmp_path, fake_rustic, monkeypatch):
    argv = tmp_path / "argv"
    monkeypatch.setenv("FAKE_RUSTIC_ARGV", str(argv))
    repo, pw, target = _args(tmp_path)
    SubprocessRusticRunner(fake_rustic, output=io.StringIO()).restore(
        "snap1", repo, pw, target,
    )
    assert argv.read_text().splitlines() == [
        "-r", str(repo), "--password-file", str(pw),
        "restore", "snap1", str(target),
    ]


_ENV_FAKE = """\
#!{python}
import os
print("interval=" + os.environ.get("RUSTIC_PROGRESS_INTERVAL", "unset"))
"""


@pytest.mark.parametrize("owner,expect", [(None, "30s"), ("5m", "5m")])
def test_rustic_logs_progress_into_the_pipe(tmp_path, monkeypatch, owner,
                                            expect):
    """rustic draws no progress bar into a pipe: without an interval a
    multi-hour restore prints nothing while it restores file contents.
    The owner's own RUSTIC_PROGRESS_INTERVAL wins."""
    fake = tmp_path / "rustic"
    fake.write_text(_ENV_FAKE.format(python=sys.executable))
    fake.chmod(0o755)
    if owner is None:
        monkeypatch.delenv("RUSTIC_PROGRESS_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("RUSTIC_PROGRESS_INTERVAL", owner)
    out = io.StringIO()
    repo, pw, target = _args(tmp_path)
    SubprocessRusticRunner(str(fake), output=out).restore(
        "snap1", repo, pw, target,
    )
    assert out.getvalue() == f"interval={expect}\n"
