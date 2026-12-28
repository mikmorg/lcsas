"""#968 items 8 to 10: Ctrl-C and a closed stdout end a command quietly.

- Ctrl-C printed a Python traceback after ``stage``'s own message, and
  after "Ctrl-C safely cancels THIS command" for a command waiting on the
  catalog lock.  It now exits 130 with no traceback.
- Any command piped into ``head`` printed "--- Logging error ---
  BrokenPipeError" per log line.  A closed stdout is now silenced once.
- On TEST_TINY an interrupt before the first volume printed no plain
  "nothing was staged" line.

Each command runs as the owner runs it: ``python -m lcsas`` in its own
process, a real SIGINT, a real pipe; real rustic and xorriso behind it.
"""
from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lcsas.db.connection import locked_connection
from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _env(inst: ScratchInstall) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": _SRC,
            "TMPDIR": str(inst.root / "tmp"), "HOME": str(inst.root / "tmp")}


def _default_sigint() -> None:
    """In the child: Ctrl-C as in a terminal, even when the test run
    itself was started with SIGINT ignored (a background job of a
    non-interactive shell), which Python would otherwise keep."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _spawn(inst: ScratchInstall, *argv: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "lcsas", "--config", str(inst.config), *argv],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, env=_env(inst), preexec_fn=_default_sigint,
    )


def _interrupt_after(proc: subprocess.Popen[str], marker: str) -> str:
    """SIGINT *proc* as soon as it prints a line holding *marker*; return
    everything it printed."""
    assert proc.stdout is not None
    seen: list[str] = []
    for line in proc.stdout:
        seen.append(line)
        if marker in line:
            proc.send_signal(signal.SIGINT)
            break
    rest, _ = proc.communicate(timeout=120)
    return "".join(seen) + (rest or "")


@pytest.fixture
def inst(tmp_path: Path) -> ScratchInstall:
    inst = ScratchInstall(tmp_path, repos=("alpha",))
    inst.backup("alpha", "f1.bin", size=60000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    return inst


def test_ctrl_c_while_waiting_on_the_lock_exits_130_quietly(
    inst: ScratchInstall,
) -> None:
    with locked_connection(inst.db):
        proc = _spawn(inst, "scan")
        out = _interrupt_after(proc, "Ctrl-C safely cancels THIS command")
    assert "Traceback" not in out, out
    assert "KeyboardInterrupt" not in out, out
    assert proc.returncode == 130, out


def test_ctrl_c_before_the_first_volume_says_nothing_was_staged(
    inst: ScratchInstall,
) -> None:
    """The interrupt lands in the stage's checks, after the metadata
    reserve is measured and before the burn session exists."""
    # The "Disc metadata:" line is shown with --verbose only (#1009).
    proc = _spawn(inst, "--verbose", "stage")
    out = _interrupt_after(proc, "Disc metadata:")
    assert "Traceback" not in out, out
    assert "KeyboardInterrupt" not in out, out
    assert proc.returncode == 130, out
    assert "Interrupted: nothing was staged." in out, out
    assert inst.sessions() == []
    assert inst.labels() == []


def _closed_reader_run(inst: ScratchInstall, *argv: str) -> tuple[int, str]:
    """Run with stdout a pipe whose read end is already closed, as
    ``| head`` leaves it once head has read its lines."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "lcsas", "--config", str(inst.config),
             *argv],
            stdout=write_fd, stderr=subprocess.PIPE, text=True,
            env=_env(inst), timeout=300,
        )
    finally:
        os.close(write_fd)
    return proc.returncode, proc.stderr


@pytest.mark.parametrize("argv", [["repo", "list"], ["status"], ["scan"]])
def test_closed_stdout_is_not_reported_per_line(
    inst: ScratchInstall, argv: list[str],
) -> None:
    rc, err = _closed_reader_run(inst, *argv)
    assert "Logging error" not in err, err
    assert "BrokenPipeError" not in err, err
    assert "Traceback" not in err, err
    assert "Exception ignored" not in err, err
    assert rc == 0, err


def test_closed_stdout_lets_stage_finish(inst: ScratchInstall) -> None:
    """A stage whose reader went away still stages: silenced, not
    stopped half way."""
    rc, err = _closed_reader_run(inst, "stage")
    assert "BrokenPipeError" not in err, err
    assert rc == 0, err
    assert len(inst.sessions()) == 1
    assert len(inst.labels()) == 1


def test_closed_stdout_under_print_is_quiet(inst: ScratchInstall) -> None:
    """``password split`` reports with print() as well as the log: the
    closed pipe is still met once and quietly, after the shares exist."""
    rc, err = _closed_reader_run(
        inst, "password", "split", "--repo", "alpha",
        "--output", str(inst.root / "shares"),
    )
    assert "BrokenPipeError" not in err, err
    assert "Unexpected error" not in err, err
    assert "Exception ignored" not in err, err
    assert rc in (0, 141), err
    assert len(list((inst.root / "shares").glob("alpha-share-*-card.txt"))) == 5


# ── Ctrl-C in the middle of ``restore exec`` (docs sweep, doc-4) ─────


class _Terminal:
    """``lcsas`` with a terminal for its questions: ``restore exec`` asks
    for a disc only when a person can answer."""

    def __init__(self, inst: ScratchInstall, *argv: str) -> None:
        self._keys, stdin = os.openpty()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "lcsas", "--config", str(inst.config),
                 *argv],
                stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=_env(inst), preexec_fn=_default_sigint,
            )
        finally:
            os.close(stdin)
        self.out = ""

    def until(self, pattern: str, seconds: float = 120) -> re.Match[str]:
        """Read on until what was printed since the last match has
        *pattern*; a prompt ends with no newline, so by bytes."""
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        seen = ""
        deadline = time.monotonic() + seconds
        while True:
            found = re.search(pattern, seen)
            if found:
                return found
            left = deadline - time.monotonic()
            ready = select.select([fd], [], [], max(left, 0))[0]
            chunk = os.read(fd, 4096).decode() if ready else ""
            assert chunk, f"no {pattern!r} in: {self.out}"
            seen += chunk
            self.out += chunk

    def type(self, line: str) -> None:
        os.write(self._keys, f"{line}\n".encode())

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        rest, _ = self.proc.communicate(timeout=120)
        self.out += (rest or b"").decode()
        os.close(self._keys)


@pytest.mark.parametrize("keep_cache", [False, True])
def test_ctrl_c_during_restore_exec_leaves_no_cache_behind(
    tmp_path: Path, keep_cache: bool,
) -> None:
    """One disc is read, the restore waits for the next one, and Ctrl-C
    comes: exit 130, nothing in the restore folder, and the temporary
    cache (as large as the backup) is gone from the staging area.  A cache
    named with ``--cache-dir`` stays, so that a new run need not read that
    disc again."""
    inst = ScratchInstall(tmp_path / "install", repos=("alpha",))
    # Two packs that do not fit on one TEST_TINY disc.
    for name in ("one.bin", "two.bin"):
        inst.backup("alpha", name, size=700_000)
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    (session,) = inst.sessions()
    inst.mark_burned(session)
    discs = inst.disc_trees()
    assert len(discs) == 2, sorted(discs)

    target = tmp_path / "restored"
    cache = tmp_path / "cache"
    flags = ["--cache-dir", str(cache)] if keep_cache else []
    asks = r"Mount disc '(\w+)' and enter mount path [^:]*: "
    term = _Terminal(inst, "restore", "exec", "--repo", "alpha", *flags,
                     "latest", str(target))
    try:
        first = term.until(asks)[1]
        term.type(str(discs[first]))
        second = term.until(asks)[1]
        assert second != first, term.out
        temporary = list(inst.staging.glob("lcsas-restore-*"))
        folder = cache if keep_cache else temporary[0]
        assert len(temporary) == (0 if keep_cache else 1), temporary
        copied = [p for p in (folder / "data").rglob("*") if p.is_file()]
        assert copied, "no pack was copied before the interrupt"
        term.proc.send_signal(signal.SIGINT)
        term.proc.wait(timeout=120)
    finally:
        term.close()

    assert term.proc.returncode == 130, term.out
    assert "Traceback" not in term.out, term.out
    assert "KeyboardInterrupt" not in term.out, term.out
    assert list(inst.staging.glob("lcsas-restore-*")) == []
    assert not [p for p in target.rglob("*") if p.is_file()]
    if keep_cache:
        assert all(p.is_file() for p in copied)
