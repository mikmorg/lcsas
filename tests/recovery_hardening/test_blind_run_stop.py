"""A blind run cut short gives the run lock back (#1030).

The rc13 sweep ran each variant as ``timeout 1080 bash -c 'sudo -E bash
run_variant.sh V; sudo teardown.sh'``.  When split-key-2of5 hit that cap,
the outer ``timeout`` (the invoking user) could not signal the root-owned
``run.sh``, and sudo passed the TERM on to ``run_variant.sh`` alone, which
died at once.  ``run.sh`` lived on, holding the run lock (fd 9 on the
harness directory) until the agent ended, so the next variant failed
"another blind-restore run is already in progress".

These tests run the real ``run.sh`` and ``run_variant.sh`` (copied with the
harness into a temporary directory, so the lock is on the copy) with stand-
ins for ``sudo``, ``pkill``, ``id``, ``disc-loader`` and ``setup.py``.  The
stand-in agent is a ``sleep``.  Each test checks that the lock is free and
the agent is gone once the run is stopped, whichever way it is stopped.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from .conftest import _scaled_timeout

REPO = Path(__file__).resolve().parents[2]
HARNESS = REPO / "tests" / "e2e" / "cdemu_blind_restore"
# A cap long enough for run.sh to reach the agent on a loaded machine.
CAP = 15

pytestmark = pytest.mark.skipif(
    shutil.which("flock") is None or shutil.which("timeout") is None,
    reason="flock(1) and timeout(1) are needed",
)

# Stand-in sudo: logs each call.  The agent launch (`sudo -u lcsas-blind`)
# records its pid and becomes a long sleep (after printing agent.out, when
# a test wrote one, and starting a leftover background sleep); `sudo
# pkill` ends that sleep; `sudo kill` is the real kill; every other call
# (install, ln, cat, the cleanup `bash -c`) does nothing.
SUDO_STUB = """#!/bin/sh
echo "sudo $*" >> "$STUB_DIR/sudo.log"
agent=
while [ $# -gt 0 ]; do
    case "$1" in
        -u) [ "$2" = lcsas-blind ] && agent=1; shift 2 ;;
        -n|-H|-E) shift ;;
        *) break ;;
    esac
done
if [ -n "$agent" ]; then
    echo $$ > "$STUB_DIR/agent.pid"
    # #1289: what the agent "said" (its stream-json events), and a
    # leftover background task that would keep it up.
    if [ -f "$STUB_DIR/agent.out" ]; then
        cat "$STUB_DIR/agent.out"
        if [ -n "${STUB_LEFTOVER_IGNORES_TERM:-}" ]; then
            sh -c 'trap "" TERM; exec sleep 300' &
        else
            sleep 300 &
        fi
        echo $! > "$STUB_DIR/leftover.pid"
    fi
    exec sleep 300
fi
[ "$1" = pkill ] && exec "$STUB_DIR/bin/pkill" "$@"
[ "$1" = kill ] && exec "$@"
exit 0
"""

# Stand-in pkill: `pkill [-9] -u lcsas-blind` ends the stand-in agent only;
# any other use (run_variant.sh's `pkill -KILL -P PID`) is the real pkill.
PKILL_STUB = """#!/bin/sh
[ "$1" = pkill ] && shift
case "$*" in
    "-u lcsas-blind"|"-9 -u lcsas-blind")
        echo "pkill $*" >> "$STUB_DIR/pkill.log"
        pid=$(cat "$STUB_DIR/agent.pid" 2>/dev/null) || exit 1
        if [ "$1" = -9 ]; then kill -KILL "$pid"; else kill -TERM "$pid"; fi 2>/dev/null
        exit 0 ;;
esac
exec /usr/bin/pkill "$@"
"""

ID_STUB = """#!/bin/sh
[ "$1" = lcsas-blind ] && exit 0
exec /usr/bin/id "$@"
"""


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class Rig:
    """A copy of the harness, the stand-ins and the env to run it with."""

    def __init__(self, tmp_path: Path) -> None:
        self.here = tmp_path / "harness"
        shutil.copytree(HARNESS, self.here)
        (self.here / "setup.py").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.stub = tmp_path / "stub"
        (self.stub / "bin").mkdir(parents=True)
        _write_exe(self.stub / "bin" / "sudo", SUDO_STUB)
        _write_exe(self.stub / "bin" / "pkill", PKILL_STUB)
        _write_exe(self.stub / "bin" / "id", ID_STUB)
        _write_exe(self.stub / "bin" / "disc-loader", "#!/bin/sh\nexit 0\n")
        self.runs = tmp_path / "runs"
        self.runs.mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{self.stub / 'bin'}:{os.environ['PATH']}",
            "STUB_DIR": str(self.stub),
            "LCSAS_BLIND_TMPDIR": str(self.runs),
            "RUN_DIR": str(self.runs / "run"),
            # Root's python must leave no __pycache__ pytest cannot remove.
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def agent_pid(self, proc: subprocess.Popen[str] | None = None) -> int:
        """The stand-in agent's pid, once run.sh has started it.  When
        *proc* (the run) ends first, its output is in the failure."""
        path = self.stub / "agent.pid"
        deadline = time.monotonic() + float(_scaled_timeout(20))  # type: ignore[arg-type]
        while time.monotonic() < deadline:
            text = path.read_text().strip() if path.exists() else ""
            if text:
                pid = int(text)
                if _alive(pid):
                    return pid
            if proc is not None and proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise AssertionError(
                    f"the run ended (rc {proc.returncode}) before the "
                    f"stand-in agent started:\n{out}")
            time.sleep(0.1)
        raise AssertionError("run.sh never started the stand-in agent")

    def lock_free(self) -> bool:
        r = subprocess.run(
            ["flock", "-n", str(self.here), "true"], capture_output=True, timeout=10,
        )
        return r.returncode == 0

    def set_cap(self, secs: int) -> None:
        rv = self.here / "run_variant.sh"
        text = rv.read_text(encoding="utf-8")
        assert "\nRUN_CAP=2700\n" in text, "run_variant.sh lost its RUN_CAP=2700 line"
        rv.write_text(text.replace("\nRUN_CAP=2700\n", f"\nRUN_CAP={secs}\n"), encoding="utf-8")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie is gone for our purposes.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _wait_until(cond: Callable[[], bool], secs: float) -> bool:
    deadline = time.monotonic() + float(_scaled_timeout(secs))  # type: ignore[arg-type]
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.2)
    return cond()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    yield r
    # Never leave a stand-in agent behind, whatever the test did.
    for name in ("agent.pid", "leftover.pid"):
        pid_file = r.stub / name
        if pid_file.exists() and pid_file.read_text().strip():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)


def _start(rig: Rig, argv: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        argv, cwd=rig.here, env=rig.env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def test_run_sh_at_its_cap_ends_the_agent_and_frees_the_lock(rig: Rig) -> None:
    """make blind-restore's shape: ``timeout --foreground`` signals run.sh
    alone.  run.sh's trap ends the agent and its exit frees the lock."""
    p = _start(rig, ["timeout", "--foreground", str(CAP), str(rig.here / "run.sh")])
    agent = rig.agent_pid(p)
    assert not rig.lock_free(), "run.sh should hold the run lock while the agent runs"
    out, _ = p.communicate(timeout=_scaled_timeout(30))
    assert p.returncode == 124, out
    assert "run.sh: stopped by SIGTERM; ending the agent" in out
    assert _wait_until(lambda: not _alive(agent), 10), "the agent outlived run.sh"
    assert rig.lock_free(), out


def test_the_agent_never_holds_the_lock(rig: Rig) -> None:
    """Even a run.sh killed outright (no trap) frees the lock: the agent is
    started with fd 9 closed, so it never shares the lock."""
    p = _start(rig, [str(rig.here / "run.sh")])
    agent = rig.agent_pid(p)
    assert not rig.lock_free()
    p.send_signal(signal.SIGKILL)
    p.communicate(timeout=_scaled_timeout(30))
    assert _alive(agent), "the stand-in agent should still be running"
    assert _wait_until(rig.lock_free, 10), "the agent kept the run lock"


def test_run_variant_stopped_by_term_ends_the_run(rig: Rig) -> None:
    """The rc13 shape: TERM reaches run_variant.sh alone (sudo passes it on
    to its command, never to the command's children).  It stops run.sh and
    the agent, and the lock is free before it exits."""
    p = _start(rig, ["bash", str(rig.here / "run_variant.sh"), "default"])
    agent = rig.agent_pid(p)
    assert not rig.lock_free()
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=_scaled_timeout(60))
    assert p.returncode == 143, out
    assert "run_variant.sh: stopped by SIGTERM; ending the run" in out
    assert not _alive(agent), out
    assert rig.lock_free(), out
    assert "SCORE:" not in out


def test_run_variant_at_its_cap_ends_the_agent(rig: Rig) -> None:
    """At run_variant.sh's own cap it exits 124 as before, with the agent
    ended and the lock free."""
    rig.set_cap(CAP)
    p = _start(rig, ["bash", str(rig.here / "run_variant.sh"), "default"])
    agent = rig.agent_pid(p)
    out, _ = p.communicate(timeout=_scaled_timeout(60))
    assert p.returncode == 124, out
    assert not _alive(agent), out
    assert rig.lock_free(), out


def _sudo_works() -> bool:
    if os.geteuid() == 0 or shutil.which("sudo") is None:
        return False
    r = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=30)
    return r.returncode == 0


@pytest.mark.skipif(not _sudo_works(), reason="needs a non-root user with passwordless sudo")
def test_sweep_shape_outer_timeout_over_sudo(rig: Rig) -> None:
    """The incident itself: an unprivileged ``timeout`` around ``sudo bash
    run_variant.sh``.  Before #1030 the root-owned run.sh survived the cap
    and kept the lock; now the lock is free soon after the cap."""
    stub_env = " ".join(
        f"{k}={rig.env[k]}"
        # LD_LIBRARY_PATH: a CI runner's python needs it, and sudo drops it.
        for k in ("PATH", "STUB_DIR", "LCSAS_BLIND_TMPDIR", "PYTHONDONTWRITEBYTECODE",
                  "LD_LIBRARY_PATH")
        if k in rig.env
    )
    # Root must run the stand-in sudo, never the real one: run.sh's real
    # sudo calls would clean the real agent home.
    # The real sudo, by its path: the run's PATH puts the stand-in first.
    real_sudo = shutil.which("sudo")
    assert real_sudo is not None
    which = subprocess.run(
        ["bash", "-c", f"{real_sudo} -n env {stub_env} sh -c 'command -v sudo'"],
        capture_output=True, text=True, timeout=30,
    )
    assert which.stdout.strip() == str(rig.stub / "bin" / "sudo"), which
    script = (
        f"{real_sudo} -n env {stub_env} bash {rig.here / 'run_variant.sh'} default; "
        "echo outer-bash-went-on"
    )
    agent = 0
    try:
        p = _start(rig, ["timeout", "--kill-after=5", str(CAP), "bash", "-c", script])
        agent = rig.agent_pid(p)
        out, _ = p.communicate(timeout=_scaled_timeout(60))
        assert p.returncode in (124, 137), out
        assert _wait_until(rig.lock_free, 40), "a run cut short still holds the lock"
        assert _wait_until(lambda: not _alive(agent), 10), "the agent outlived the run"
    finally:
        if agent:
            subprocess.run(["sudo", "-n", "kill", "-KILL", str(agent)],
                           capture_output=True, timeout=30)
        # Root wrote the run folder, the logs and perhaps more.
        subprocess.run(
            ["sudo", "-n", "rm", "-rf", "--", str(rig.runs), str(rig.stub),
             str(rig.here)],
            capture_output=True, timeout=60,
        )


# --- #1289: the agent's final answer ends the run ---------------------------

def _agent_says(rig: Rig, result: str) -> None:
    """The stand-in agent prints one stream-json 'result' event."""
    event = {"type": "result", "subtype": "success", "result": result,
             "num_turns": 3}
    (rig.stub / "agent.out").write_text(json.dumps(event) + "\n", encoding="utf-8")
    rig.env["FINAL_ANSWER_POLL"] = "1"
    rig.env["FINAL_ANSWER_GRACE"] = "1"


def _leftover_pid(rig: Rig) -> int:
    path = rig.stub / "leftover.pid"
    assert _wait_until(lambda: path.exists() and path.read_text().strip() != "", 10)
    return int(path.read_text().strip())


def test_run_sh_ends_the_agent_after_its_final_answer(rig: Rig) -> None:
    """The #1289 run: the agent said RESTORE COMPLETE, but a background
    wait (`tail -f | grep -m 1`) kept claude up until the sweep's cap, and
    nothing was scored.  run.sh now ends the agent and the task under it,
    and exits 0, so run_variant.sh scores the run."""
    _agent_says(rig, "All 31 files are in ~/restored/.\n\n**RESTORE COMPLETE**")
    p = _start(rig, ["timeout", "--foreground", str(CAP), str(rig.here / "run.sh")])
    agent = rig.agent_pid(p)
    leftover = _leftover_pid(rig)
    out, _ = p.communicate(timeout=_scaled_timeout(30))
    assert p.returncode == 0, out
    assert "run.sh: the agent has given its final answer" in out
    assert "claude exited non-zero" not in out
    assert _wait_until(lambda: not _alive(agent), 10), "the agent outlived run.sh"
    assert _wait_until(lambda: not _alive(leftover), 10), "its background task outlived run.sh"
    assert (rig.runs / "run" / "ended-after-final-answer.txt").is_file()
    assert rig.lock_free(), out


def test_run_sh_kills_a_leftover_task_that_ignores_term(rig: Rig) -> None:
    """A leftover task that ignores TERM outlives its parent, which the
    TERM ends: it hangs under init then, out of the agent's tree, and is
    still KILLed, as one of the processes run.sh saw under the agent."""
    _agent_says(rig, "RESTORE COMPLETE")
    rig.env["STUB_LEFTOVER_IGNORES_TERM"] = "1"
    p = _start(rig, ["timeout", "--foreground", str(CAP), str(rig.here / "run.sh")])
    agent = rig.agent_pid(p)
    leftover = _leftover_pid(rig)
    out, _ = p.communicate(timeout=_scaled_timeout(30))
    assert p.returncode == 0, out
    assert _wait_until(lambda: not _alive(agent), 10), "the agent outlived run.sh"
    assert _wait_until(lambda: not _alive(leftover), 10), (
        "a background task that ignores TERM outlived run.sh")
    assert rig.lock_free(), out


def test_run_sh_leaves_an_agent_that_is_still_waiting(rig: Rig) -> None:
    """A 'result' event alone is no final answer: an agent that started
    its swap-loop in the background ends a stretch with one, and the CLI
    wakes it again when the loop ends.  Such an agent runs on to the cap."""
    _agent_says(rig, "The swap-loop is running in the background; "
                     "waiting for it to finish.")
    p = _start(rig, ["timeout", "--foreground", str(CAP), str(rig.here / "run.sh")])
    rig.agent_pid(p)
    out, _ = p.communicate(timeout=_scaled_timeout(30))
    assert p.returncode == 124, out
    assert "final answer" not in out
    assert not (rig.runs / "run" / "ended-after-final-answer.txt").exists()
    assert rig.lock_free(), out


# --- teardown.sh ends a run that still holds the lock ------------------------

def _teardown_block() -> str:
    text = (HARNESS / "teardown.sh").read_text(encoding="utf-8")
    m = re.search(r"^lock_holders\(\) \{.*?^fi\n", text, re.MULTILINE | re.DOTALL)
    assert m, "teardown.sh lost its lock_holders block"
    return m.group(0)


def test_teardown_ends_a_leftover_lock_holder(tmp_path: Path) -> None:
    here = tmp_path / "harness"
    here.mkdir()
    holder = subprocess.Popen(
        ["bash", "-c", 'exec 9<"$1"; flock -n 9 || exit 3; echo locked; sleep 300 & wait',
         "_", str(here)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        script = tmp_path / "block.sh"
        script.write_text(
            "#!/usr/bin/env bash\nset -uo pipefail\n"
            f'HARNESS="{here}"\n' + _teardown_block(),
            encoding="utf-8",
        )
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=90)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ending a blind run that still holds the run lock" in r.stdout
        holder.wait(timeout=_scaled_timeout(30))
        free = subprocess.run(["flock", "-n", str(here), "true"], timeout=10)
        assert free.returncode == 0, "the lock is still held after teardown"
    finally:
        if holder.poll() is None:
            holder.kill()


def test_background_launches_keep_stdin() -> None:
    """A background job of a non-interactive bash reads /dev/null; the
    two launches made background by #1030 keep the inherited stdin."""
    run = (HARNESS / "run.sh").read_text(encoding="utf-8")
    assert '"$RUN_DIR/agent-stderr.log" 9<&- <&0 &\n' in run
    variant = (HARNESS / "run_variant.sh").read_text(encoding="utf-8")
    assert '"$HERE/run.sh" <&0 &\n' in variant
