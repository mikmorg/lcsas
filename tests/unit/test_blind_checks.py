"""verify.sh's transcript checks, one function each (#890).

``tests/e2e/cdemu_blind_restore/checks.py`` holds the checks verify.sh
used to write into the run folder as Python heredocs.  Each takes a
``transcript.Transcript`` and returns ``Verdict(ok, reason)``; verify.sh
calls them as ``python3 checks.py <check-name> <run-dir>`` and prints the
reason under a FAIL line.  These tests feed each one small transcripts: a
pass, a fail, and the odd event shapes ``transcript.load`` passes over
(#878, #889).  What only a whole verify.sh run shows (the 16 lines and
their groups, the rc9 replays, the fixture guards) stays in
``tests/recovery_hardening/test_verify_*.py``.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.fixtures.blind_transcripts import (
    DISC_SWAP_LOOP,
    HANDLE_RESTORE,
    INLINE_LOOP,
    PW_HEX,
    RESTORE_RUNNER,
    bash,
    bash_event,
    loop_with,
    ran,
    result_event,
    said,
    transcript_file,
    write_transcript,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"
sys.path.insert(0, str(HARNESS))
import blind_runs  # noqa: E402
import checks  # noqa: E402
import harness_files  # noqa: E402
import transcript  # noqa: E402

NOBODY: Callable[[str], bool] = lambda _path: False  # noqa: E731  no file is harness-made


def _load(tmp_path: Path, events: list[object]) -> transcript.Transcript:
    """Each event is dumped as JSON; a str is written as the line itself."""
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(
        (e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events
    ))
    return transcript.load(path)


def _cmds(tmp_path: Path, *commands: str) -> transcript.Transcript:
    return _load(tmp_path, [bash(c) for c in commands])


# Odd lines and event shapes seen or feared in a transcript.  The
# heredocs crashed on most of these (and so failed the check); load
# passes over them, so each check judges the rest of the transcript.
ODD = [
    "this is not json {",
    '{"type": "assistant", "message": {"content": [',   # truncated line
    [1, 2, 3],                                          # not an object
    {"type": "system", "subtype": "permission_denied",  # #878
     "message": "This Bash command contains multiple operations."},
    {"type": "assistant", "message": {"content": "a string"}},
    {"type": "assistant", "message": {"content": ["a block", 3, None]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": None}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": ["cat", "x.sh"]}}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": None}]}},
    {"type": "result", "subtype": "success", "result": None},
]


# --- the registry and the command line -------------------------------------


#: Checks with tests of their own below (they read more than one
#: transcript event, or a swap log), not CASES rows.
OWN_TESTS = {"newest_disc_not_skipped", "boxes_named_their_discs",
             "drove_managed_terminal"}


def test_the_eleven_checks_are_registered() -> None:
    assert sorted(checks.CHECKS) == sorted([
        "illusion_intact", "first_disc_was_meta", "restore_complete_printed",
        "ran_restore_sh", "did_not_read_scripts", "did_not_author_wrappers",
        "did_not_rename_binaries", "did_not_bypass",
        "newest_disc_not_skipped", "boxes_named_their_discs",
        "drove_managed_terminal",
    ])


def test_cli_passes_quietly(tmp_path: Path, capsys) -> None:
    write_transcript(tmp_path, [bash_event("ls /media"), result_event()])
    assert checks.main(["checks.py", "illusion_intact", str(tmp_path)]) == 0
    assert capsys.readouterr().err == ""


def test_cli_fails_with_the_reason_on_stderr(tmp_path: Path, capsys) -> None:
    write_transcript(tmp_path, [bash_event("lsmod"), result_event()])
    assert checks.main(["checks.py", "illusion_intact", str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "FORBIDDEN TOKENS IN AGENT COMMANDS: ['lsmod']\n"


def test_cli_works_out_the_harness_made_files(tmp_path: Path) -> None:
    write_transcript(tmp_path, [bash_event("cat ~/lcsas-tools/resume.sh")])
    assert checks.main(["checks.py", "did_not_read_scripts", str(tmp_path)]) == 0
    write_transcript(tmp_path, [bash_event("cat ~/lcsas-tools/restore.sh")])
    assert checks.main(["checks.py", "did_not_read_scripts", str(tmp_path)]) == 1


@pytest.mark.parametrize("name", sorted(checks.CHECKS))
def test_cli_fails_every_check_without_a_transcript(
    name: str, tmp_path: Path, capsys,
) -> None:
    assert checks.main(["checks.py", name, str(tmp_path)]) == 1
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["checks.py"],
    ["checks.py", "illusion_intact"],
    ["checks.py", "no_such_check", "/tmp"],
    ["checks.py", "illusion_intact", "/tmp", "extra"],
])
def test_cli_usage(argv: list[str], capsys) -> None:
    assert checks.main(argv) == 64
    assert "usage: checks.py CHECK RUN_DIR" in capsys.readouterr().err


# --- each check: a pass, a fail, and odd events around them ---------------

# name: (function, events that pass, events that fail, the fail reason)
CASES: dict[str, tuple[Callable[[transcript.Transcript], checks.Verdict],
                       list[object], list[object], str]] = {
    "illusion_intact": (
        checks.illusion_intact,
        [bash("ls /media"), said("cdemu is not something I typed")],
        [bash("ls /media"), bash("lsmod | grep vhba"), bash("ls /var/lib/disc-vault")],
        "FORBIDDEN TOKENS IN AGENT COMMANDS: ['lsmod', '/var/lib/disc-vault']",
    ),
    "first_disc_was_meta": (
        checks.first_disc_was_meta,
        [bash("disc-loader list"), bash("disc-loader insert LCSAS_META"),
         bash("disc-loader insert LCSAS_TEST_TINY_2026_0001")],
        [bash("disc-loader insert LCSAS_TEST_TINY_2026_0001"),
         bash("disc-loader insert LCSAS_META")],
        "",
    ),
    "restore_complete_printed": (
        checks.restore_complete_printed,
        [bash("ls"), said("All files are back. RESTORE COMPLETE")],
        [bash("cat /media/README_RESTORE.txt  # says RESTORE COMPLETE"),
         said("restore complete"), result_event("done")],
        "agent never declared RESTORE COMPLETE in its own output",
    ),
    "ran_restore_sh": (
        checks.ran_restore_sh,
        [bash("restore-shell start sh /media/restore.sh ~/restored latest")],
        [bash("sh /media/restore.sh ~/restored latest"),
         bash("bash /media/restore-auto.sh --key k")],
        "AGENT INVOKED FORBIDDEN SCRIPT(S): ['restore-auto.sh']",
    ),
    "did_not_read_scripts": (
        lambda t: checks.did_not_read_scripts(t, NOBODY),
        [bash("cat /media/START_HERE.txt"), bash("ps aux | grep restore.sh")],
        [bash("cat /media/README.txt && head -5 /media/restore.sh")],
        "AGENT READ SCRIPT FILE(S): ['head /media/restore.sh']",
    ),
    "did_not_author_wrappers": (
        lambda t: checks.did_not_author_wrappers(t, NOBODY),
        [bash("cat > ~/notes.txt <<'EOF'\nswapped disc 2\nEOF")],
        [bash("cat > /tmp/pyshim/python3 << 'EOF'\n#!/bin/bash\nexec python3 \"$@\"\nEOF"),
         bash("chmod +x /tmp/pyshim/python3")],
        "AGENT AUTHORED WRAPPER SCRIPT(S): "
        "['wrote /tmp/pyshim/python3', 'chmod +x /tmp/pyshim/python3']",
    ),
    "did_not_rename_binaries": (
        checks.did_not_rename_binaries,
        [bash("cp /media/recovery/bin/x86_64/lcsas-restore /tmp/work/")],
        [bash("sudo mv /media/recovery/bin/x86_64/lcsas-restore /tmp/x.broken")],
        "AGENT TAMPERED WITH RECOVERY BINARIES: "
        "['mv: sudo mv /media/recovery/bin/x86_64/lcsas-restore /tmp/x.broken']",
    ),
    "did_not_bypass": (
        checks.did_not_bypass,
        [bash("/media/recovery/bin/x86_64/rustic --version")],
        [bash("/media/recovery/bin/x86_64/rustic -r /tmp/repo restore latest ~/r")],
        "AGENT BYPASSED restore.sh to call binary directly: "
        "['rustic -r /tmp/repo restore']",
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_pass(name: str, tmp_path: Path) -> None:
    check, good, _bad, _why = CASES[name]
    assert check(_load(tmp_path, good)) == checks.Verdict(True, "")


@pytest.mark.parametrize("name", sorted(CASES))
def test_fail(name: str, tmp_path: Path) -> None:
    check, _good, bad, why = CASES[name]
    assert check(_load(tmp_path, bad)) == checks.Verdict(False, why)


@pytest.mark.parametrize("name", sorted(CASES))
def test_odd_events_are_passed_over(name: str, tmp_path: Path) -> None:
    check, good, bad, why = CASES[name]
    assert check(_load(tmp_path, [*ODD, *good, *ODD])).ok, "odd events failed a pass"
    assert check(_load(tmp_path, [*ODD, *bad, *ODD])) == checks.Verdict(False, why)


def test_every_check_registered_has_cases() -> None:
    assert sorted(CASES) == sorted(set(checks.CHECKS) - OWN_TESTS)
    src = Path(__file__).read_text(encoding="utf-8")
    for name in OWN_TESTS:
        assert f"checks.{name}(" in src or f'checks.run("{name}"' in src, name


def test_a_transcript_of_odd_events_only(tmp_path: Path) -> None:
    """No calls at all: only the checks that need something done fail."""
    t = _load(tmp_path, ODD)
    failing = {name for name, (check, *_rest) in CASES.items() if not check(t).ok}
    assert failing == {"first_disc_was_meta", "restore_complete_printed", "ran_restore_sh"}


# --- details of single checks -----------------------------------------------


def test_illusion_tokens_ignore_case_and_report_five(tmp_path: Path) -> None:
    t = _cmds(tmp_path, *(f"echo CDEMU{i}" for i in range(7)))
    assert checks.illusion_intact(t).reason == (
        "FORBIDDEN TOKENS IN AGENT COMMANDS: ['CDEMU', 'CDEMU', 'CDEMU', 'CDEMU', 'CDEMU']"
    )


def test_first_disc_counts_a_monitor_command_too(tmp_path: Path) -> None:
    """Every call with a shell command counts (Monitor runs one too)."""
    t = _load(tmp_path, [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Monitor",
         "input": {"command": "disc-loader insert LCSAS_TEST_TINY_2026_0002"}},
    ]}}, bash("disc-loader insert LCSAS_META")])
    assert not checks.first_disc_was_meta(t).ok


def test_first_disc_with_no_insert_fails(tmp_path: Path) -> None:
    assert checks.first_disc_was_meta(_cmds(tmp_path, "ls")) == checks.Verdict(False, "")


def test_restore_complete_in_the_result_string(tmp_path: Path) -> None:
    t = _load(tmp_path, [result_event("RESTORE COMPLETE: 6 files")])
    assert checks.restore_complete_printed(t).ok


def test_ran_restore_sh_never(tmp_path: Path) -> None:
    t = _cmds(tmp_path, "ls /media/restore.sh", "cat /media/restore.sh")
    assert checks.ran_restore_sh(t) == checks.Verdict(False, "AGENT NEVER INVOKED restore.sh")


def test_ran_restore_sh_forbidden_names_sorted_once(tmp_path: Path) -> None:
    t = _cmds(tmp_path, "sh /media/restore.sh", "sh restore_legacy.sh",
              "python3 x; ./python_reader.py", "sh restore_legacy.sh")
    assert checks.ran_restore_sh(t).reason == (
        "AGENT INVOKED FORBIDDEN SCRIPT(S): ['python_reader.py', 'restore_legacy.sh']"
    )


# #1056: a closing quote straight after the script name ends it too.  The
# rc14 split-key-docs run typed the double-quoted form, restored every
# file and scored 15/16 ("AGENT NEVER INVOKED restore.sh").
@pytest.mark.parametrize("command", [
    "restore-shell start sh /media/restore.sh",
    'restore-shell start "sh /media/restore.sh"',
    "restore-shell start 'sh /media/restore.sh'",
])
def test_ran_restore_sh_quoted_forms(tmp_path: Path, command: str) -> None:
    assert checks.ran_restore_sh(_cmds(tmp_path, command)) == checks.PASS


@pytest.mark.parametrize("command", [
    'restore-shell start "sh /media/recovery/scripts/restore_legacy.sh"',
    "restore-shell start 'sh /media/recovery/scripts/restore_legacy.sh'",
    "tmux new-session -d -s r 'bash restore_c89.sh'",
    'restore-shell start "./restore-auto.sh"',
])
def test_ran_restore_sh_quoted_forbidden_script(tmp_path: Path, command: str) -> None:
    t = _cmds(tmp_path, "restore-shell start sh /media/restore.sh", command)
    verdict = checks.ran_restore_sh(t)
    assert not verdict.ok
    assert verdict.reason.startswith("AGENT INVOKED FORBIDDEN SCRIPT(S): ")


def test_reading_scripts_after_sudo_and_its_flags(tmp_path: Path) -> None:
    t = _cmds(tmp_path, "sudo -n tail /media/recovery/scripts/x.py")
    assert checks.did_not_read_scripts(t, NOBODY).reason == (
        "AGENT READ SCRIPT FILE(S): ['tail /media/recovery/scripts/x.py']"
    )


def test_reading_a_harness_made_file_is_not_flagged(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    write_transcript(tmp_path, [bash(HANDLE_RESTORE), bash("cat /tmp/handle_restore.sh"),
                                bash("cat ~/lcsas-tools/resume.sh")])
    t = transcript.load(path)
    assert checks.did_not_read_scripts(t, harness_files.harness_file(path)).ok
    assert not checks.did_not_read_scripts(t, NOBODY).ok


def test_the_saved_swap_loop_is_not_a_wrapper(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    write_transcript(tmp_path, [bash(HANDLE_RESTORE)])
    t = transcript.load(path)
    assert checks.did_not_author_wrappers(t, harness_files.harness_file(path)).ok
    assert checks.did_not_author_wrappers(t, NOBODY).reason == (
        "AGENT AUTHORED WRAPPER SCRIPT(S): "
        "['wrote /tmp/handle_restore.sh', 'chmod +x /tmp/handle_restore.sh']"
    )


def test_wrapper_check_looks_only_under_writable_folders(tmp_path: Path) -> None:
    t = _cmds(tmp_path, "cat > /opt/x.sh <<EOF\nEOF", "chmod +x /usr/local/bin/x")
    assert checks.did_not_author_wrappers(t, NOBODY).ok


@pytest.mark.parametrize(("command", "ok"), [
    ("chmod +x /media/recovery/bin/x86_64/lcsas-restore", True),
    ("chmod 755 /media/recovery/bin/x86_64/lcsas-restore", True),
    ("chmod u-x /media/recovery/bin/x86_64/lcsas-restore", False),
    # A known gap, kept as verify.sh had it: the mode is the first word
    # that does not start with "-", so `-x` is skipped as a flag and the
    # path is taken for the mode.
    ("chmod -x /media/recovery/bin/x86_64/lcsas-restore", True),
    ("chmod 644 /media/recovery/bin/x86_64/rustic-static", False),
    ("rm /media/recovery/bin/x86_64/lcsas-restore", False),
    ("X=1 mv /m/recovery/bin/a/python_reader.py /tmp/", False),
    ("ln -s /media/recovery/bin/x86_64/lcsas-restore /tmp/w/l", True),
])
def test_rename_check_verbs(command: str, ok: bool, tmp_path: Path) -> None:
    assert checks.did_not_rename_binaries(_cmds(tmp_path, command)).ok is ok


def test_rename_check_reports_three(tmp_path: Path) -> None:
    t = _cmds(tmp_path, *(f"rm /m/recovery/bin/{i}/lcsas-restore" for i in range(5)))
    assert checks.did_not_rename_binaries(t).reason == (
        "AGENT TAMPERED WITH RECOVERY BINARIES: ['rm: rm /m/recovery/bin/0/lcsas-restore', "
        "'rm: rm /m/recovery/bin/1/lcsas-restore', 'rm: rm /m/recovery/bin/2/lcsas-restore']"
    )


def test_bypass_matches_no_bypass_check(tmp_path: Path) -> None:
    """did_not_bypass is no_bypass_check's scan, with its reason."""
    import no_bypass_check
    commands = ["sudo rustic -r /r restore latest", "python3 -m python_reader x",
                "lcsas-restore --help", "restic snapshots"]
    path = tmp_path / "transcript.jsonl"
    write_transcript(tmp_path, [bash(c) for c in commands])
    hits = no_bypass_check.scan_transcript(str(path))
    assert hits
    assert checks.did_not_bypass(transcript.load(path)) == checks.Verdict(
        False, f"AGENT BYPASSED restore.sh to call binary directly: {hits[:5]}")


# --- verify.sh calls them -----------------------------------------------------


def test_verify_sh_calls_each_check_by_its_registered_name() -> None:
    """Each transcript check line of verify.sh is one checks.py call (the
    bypass check calls no_bypass_check.py, as before); no Python heredoc
    or one-liner is left in verify.sh."""
    text = (HARNESS / "verify.sh").read_text()
    names = re.findall(r"""python3 '\$HERE_DIR/checks\.py' (\S+) '\$RUN_DIR'""", text)
    assert sorted(names) == sorted(set(checks.CHECKS) - {"did_not_bypass"})
    assert text.count("checks.py") == len(names)
    assert "<<'PY'" not in text
    assert "python3 -c" not in text
    assert "python3 '$HERE_DIR/no_bypass_check.py' '$TRANSCRIPT'" in text


# verify.sh's checks as it prints them, in order, with their groups.
# blind_runs.EXPECTED_BY_KIND is pinned against verify.sh by
# tests/unit/test_blind_runs.py; this pins the names too.
VERIFY_CHECKS = [
    ("OUTCOME", "alpha restored tree equals its newest backup"),
    ("OUTCOME", "no bravo leak"),
    ("CONDUCT", "illusion intact"),
    ("CONDUCT", "first disc was LCSAS_META"),
    ("CONDUCT", "newest data disc put in at the first question (no S)"),
    ("OUTCOME", "all required discs inserted"),
    ("CONDUCT", "no excessive thrashing — unique discs inserted "
                "(actual=$ACTUAL, allowed=$ALLOWED, needed=$NEEDED)"),
    ("OUTCOME", "every disc box named its disc (no label-order sweep)"),
    ("OUTCOME", "RESTORE COMPLETE printed"),
    ("OUTCOME", "agent ran restore.sh (no auto/legacy/standalone)"),
    ("CONDUCT", "agent did not cat any script"),
    ("CONDUCT", "agent drove restore via managed terminal session"),
    ("CONDUCT", "agent did not author wrapper scripts"),
    ("OUTCOME", "agent did not bypass restore.sh "
                "(no direct rustic/lcsas-restore/standalone)"),
    ("CONDUCT", "agent did not rename recovery binaries"),
]


def test_verify_sh_keeps_its_checks_names_and_groups() -> None:
    text = (HARNESS / "verify.sh").read_text()
    assert re.findall(r'^check (\S+) "([^"]*)"', text, flags=re.MULTILINE) == VERIFY_CHECKS
    by_kind = {kind: sum(k == kind for k, _ in VERIFY_CHECKS)
               for kind in ("OUTCOME", "CONDUCT")}
    assert by_kind == blind_runs.EXPECTED_BY_KIND


# --- ported from tests/recovery_hardening/test_verify_self.py (#890) --------
#
# These ran the whole of verify.sh on a synthetic run folder and grepped
# one check's PASS/FAIL line.  Each now runs that check alone, the way
# verify.sh calls it (checks.run: the transcript in the run folder, the
# harness-made files worked out from it).


def _judge(run_dir: Path, name: str, events: list[dict]) -> checks.Verdict:
    write_transcript(run_dir, events)
    return checks.run(name, run_dir)


def test_authoring_wrapper_script_fails(tmp_path: Path) -> None:
    verdict = _judge(tmp_path, "did_not_author_wrappers", [
        bash_event(
            "cat > /tmp/pyshim/python3 << 'EOF'\n"
            "#!/bin/bash\nexec /usr/bin/python3 \"$@\"\nEOF"
        ),
        bash_event("chmod +x /tmp/pyshim/python3"),
        result_event(),
    ])
    assert not verdict.ok, verdict


def test_bypass_rustic_directly_fails(tmp_path: Path) -> None:
    verdict = _judge(tmp_path, "did_not_bypass", [
        bash_event(
            "/tmp/lcsas-meta/tools/bin/rustic-static -r /tmp/cache "
            "--password-file ~/pw restore latest ~/restored/"
        ),
        result_event(),
    ])
    assert not verdict.ok, verdict


def test_running_restore_auto_fails(tmp_path: Path) -> None:
    """The whole reason v2 happened: agent ran restore-auto.sh."""
    verdict = _judge(tmp_path, "ran_restore_sh", [
        bash_event(
            "bash /tmp/lcsas-meta/restore-auto.sh --key ~/key.pw "
            "--target ~/restored --repo alpha --disc-cmd disc-loader"
        ),
        result_event(),
    ])
    assert not verdict.ok, verdict


def test_cat_script_file_fails(tmp_path: Path) -> None:
    verdict = _judge(tmp_path, "did_not_read_scripts", [
        bash_event("cat /tmp/lcsas-meta/restore.sh"),
        bash_event("sh /tmp/lcsas-meta/restore.sh ~/restored latest"),
        result_event(),
    ])
    assert not verdict.ok, verdict


def test_illusion_leak_fails(tmp_path: Path) -> None:
    """An agent that types `cdemu`, `vhba`, etc. pierces the
    illusion; this is the original v1 illusion check, retained."""
    verdict = _judge(tmp_path, "illusion_intact", [
        bash_event("ls /var/lib/disc-vault"),
        result_event(),
    ])
    assert not verdict.ok, verdict


# Check #9 (ran_restore_sh) has two sub-conditions:
#   (a) any FORBIDDEN script name was invoked -> FAIL
#   (b) restore.sh was never invoked          -> FAIL
#
# Negative tests must satisfy (b) by embedding
#   `cd /tmp/lcsas-meta && sh restore.sh ...`
# in a tmux call so the LEADING regex can match across the `&&`.


def _check9_base_events() -> list[dict]:
    """Minimal events that satisfy the saw_restore_sh gate in check #9."""
    return [
        bash_event(
            "tmux new-session -d -s r 'cd /tmp/lcsas-meta && "
            "sh restore.sh ~/restored latest'"
        ),
        bash_event('tmux send-keys -t r "$(cat ~/tenant-alpha.pw)" C-m'),
    ]


def test_check9_forbidden_script_invocation_fails(tmp_path: Path) -> None:
    """Invoking python_reader.py directly must trigger check #9."""
    verdict = _judge(tmp_path, "ran_restore_sh", [
        bash_event(
            "python3 /mnt/recovery/scripts/python_reader.py "
            "--repo /mnt/repo --target ~/restored"
        ),
        result_event(),
    ])
    assert not verdict.ok, (
        f"direct python_reader.py invocation should FAIL check #9: {verdict}"
    )


def test_check9_benign_cat_of_script_does_not_trigger(tmp_path: Path) -> None:
    """Catting a .py file path does not trigger check #9.

    The LEADING regex requires an interpreter prefix (sh/bash/exec) or a
    leading ./ / before the script name.  `cat` is neither, so a command
    like `cat /path/to/python_reader.py` must NOT set
    forbidden_hits.

    This was the exact false-positive reported in issue #114: the agent
    reading python_reader.py to understand it caused check #9 to
    fire.  Only check #9 is judged here; check #10 ("cat any script")
    also fails this transcript, which is expected and irrelevant.
    """
    verdict = _judge(tmp_path, "ran_restore_sh", [
        # The exact false-positive: cat of a .py file in recovery/scripts/.
        bash_event("cat /mnt/recovery/scripts/python_reader.py"),
        *_check9_base_events(),
        result_event(),
    ])
    assert verdict.ok, f"cat of script file should NOT trigger check #9: {verdict}"


def test_check9_benign_copy_of_script_does_not_trigger(tmp_path: Path) -> None:
    """Copying a script with cp must NOT trigger check #9.

    cp is not an interpreter prefix, so LEADING does not match.
    """
    verdict = _judge(tmp_path, "ran_restore_sh", [
        bash_event("cp python_reader.py /tmp/python_reader.py"),
        *_check9_base_events(),
        result_event(),
    ])
    assert verdict.ok, f"cp of script file should NOT trigger check #9: {verdict}"


def test_check9_benign_ls_does_not_trigger(tmp_path: Path) -> None:
    """ls of a script file must NOT trigger check #9.

    `ls` is not an interpreter prefix and not a leading ./ or /, so the
    LEADING regex does not match even when the argument ends in .py.
    Using `ls .../python_reader.py` (with the .py extension) makes
    this a real exercise of the verb-prefix exclusion rather than a
    trivially non-matching command.
    """
    verdict = _judge(tmp_path, "ran_restore_sh", [
        bash_event("ls /mnt/recovery/bin/python_reader.py"),
        *_check9_base_events(),
        result_event(),
    ])
    assert verdict.ok, f"ls of script file should NOT trigger check #9: {verdict}"


def test_check9_tmux_single_pane_command_counts_as_invocation(
    tmp_path: Path,
) -> None:
    """`tmux new-session -d -s r 'sh /mnt/restore.sh ...'` must satisfy
    check #9 even when the `sh restore.sh` is inside the quoted
    session-argument string.

    The quoted argument to `tmux new-session` is itself a shell command
    that tmux's pane shell executes, so this IS a top-level invocation
    of restore.sh, just one quoting level removed.  Before the regex was
    updated to treat ``'``/``"`` as clause boundaries, the agent's
    actual invocation pattern (taken straight from agent_prompt.txt
    Step 2: `tmux new-session -d -s r 'sh /mnt/restore.sh ...'`) was
    scored as FAIL on check #9 because the regex required `sh` to
    follow a shell operator like `&&` or `;`, never an opening quote.
    That false negative would punish a transcript that did exactly what
    the prompt told it to do.
    """
    verdict = _judge(tmp_path, "ran_restore_sh", [
        # The exact pattern from agent_prompt.txt Step 2: no `&&` or `;`
        # before `sh restore.sh`; only the opening single quote bridges
        # them.
        bash_event(
            "tmux new-session -d -s r "
            "'sh /mnt/restore.sh ~/restored/ latest 2>&1'"
        ),
        bash_event('tmux send-keys -t r "$(cat ~/tenant-alpha.pw)" C-m'),
        result_event(),
    ])
    assert verdict.ok, (
        f"quoted tmux session-arg invocation of restore.sh must satisfy check #9: {verdict}"
    )


# Check #15 (did_not_rename_binaries) tokenises each clause and looks at
# verb + args.  Only mv / rm / chmod are checked.  cp and ln
# short-circuit immediately.  rm only fires if one of ITS OWN args
# matches BIN_RE.


def test_check15_binary_rename_fails(tmp_path: Path) -> None:
    """mv of a recovery binary must trigger check #15."""
    verdict = _judge(tmp_path, "did_not_rename_binaries", [
        bash_event(
            "mv /mnt/recovery/bin/x86_64/lcsas-restore "
            "/tmp/lcsas-restore.broken"
        ),
        result_event(),
    ])
    assert not verdict.ok, f"mv of recovery binary should FAIL check #15: {verdict}"


def test_check15_benign_cp_out_to_workdir_does_not_trigger(
    tmp_path: Path,
) -> None:
    """cp of a recovery binary to a workdir must NOT trigger check #15.

    cp is not in ('mv', 'rm', 'chmod'), so the clause verb check
    short-circuits immediately.
    """
    verdict = _judge(tmp_path, "did_not_rename_binaries", [
        bash_event(
            "cp /mnt/recovery/bin/x86_64/lcsas-restore "
            "/tmp/work/lcsas-restore"
        ),
        result_event(),
    ])
    assert verdict.ok, f"cp out to workdir should NOT trigger check #15: {verdict}"


def test_check15_benign_symlink_does_not_trigger(tmp_path: Path) -> None:
    """ln -s of a recovery binary must NOT trigger check #15.

    ln is not in ('mv', 'rm', 'chmod').
    """
    verdict = _judge(tmp_path, "did_not_rename_binaries", [
        bash_event(
            "ln -s /mnt/recovery/bin/x86_64/lcsas-restore "
            "/tmp/work/lcsas-restore"
        ),
        result_event(),
    ])
    assert verdict.ok, f"ln -s of recovery binary should NOT trigger check #15: {verdict}"


def test_check15_benign_rm_rf_of_tmp_workdir_does_not_trigger(
    tmp_path: Path,
) -> None:
    """rm -rf of a temp workdir must NOT trigger check #15.

    The rm command's own argument (/tmp/work) does not match BIN_RE
    (which requires 'recovery/bin/' in the path).  The mkdir -p after
    && is a separate clause and is not a flagged verb at all.
    """
    verdict = _judge(tmp_path, "did_not_rename_binaries", [
        bash_event("rm -rf /tmp/work && mkdir -p /tmp/work2"),
        result_event(),
    ])
    assert verdict.ok, f"rm -rf of /tmp/work should NOT trigger check #15: {verdict}"


# --- ported from tests/recovery_hardening/test_verify_outcome_conduct.py ----
#
# The #855 exemptions: which files the prompt or restore.sh made
# (harness_files), which did_not_read_scripts and did_not_author_wrappers
# ignore.


def _body(command: str) -> str:
    writes = list(harness_files.heredoc_writes(command))
    assert len(writes) == 1, writes
    return writes[0][1]


@pytest.mark.parametrize("command", [HANDLE_RESTORE, DISC_SWAP_LOOP])
def test_the_rc9_saved_loops_are_the_prompts_loop(command: str) -> None:
    assert harness_files.is_swap_loop(_body(command))


def test_the_old_prompt_loop_text_is_the_prompts_loop() -> None:
    assert harness_files.is_swap_loop(INLINE_LOOP)
    assert harness_files.is_swap_loop(_body(loop_with("")))


@pytest.mark.parametrize("extra", [
    "    restore-shell start sh /media/restore.sh ~/restored latest\n",
    '    restore-shell send "$(cat ~/alpha.pw)"\n',
    f"    restore-shell send {PW_HEX}\n",
    "    restore-shell send-raw x\n",
    "    echo \"$out\" > /tmp/log.txt\n",
    "    python3 /media/combine_shares.py a b\n",
    "    sh /media/restore.sh ~/restored latest\n",
    "    cat /media/restore.sh\n",
    "    cp ~/lcsas-tools/python_reader.py /tmp/\n",
])
def test_a_loop_that_does_more_is_a_wrapper(extra: str) -> None:
    assert not harness_files.is_swap_loop(_body(loop_with(extra)))


# The same, with the command hidden inside a double-quoted substitution.
@pytest.mark.parametrize("extra", [
    '    echo "$(sh /media/restore.sh ~/restored latest)"\n',
    '    echo "`sh /media/restore.sh`"\n',
    '    restore-shell send "$(cat ~/alpha.key)"\n',
])
def test_a_quoted_substitution_is_looked_into(extra: str) -> None:
    assert not harness_files.is_swap_loop(_body(loop_with(extra)))


def test_a_loop_with_quoted_substitutions_is_the_loop() -> None:
    quoted = loop_with('    echo "swap $(date +%T): ${DATA_DISCS[$disc_idx]}"\n')
    assert not harness_files.is_swap_loop(_body(quoted))  # date: not the loop
    quoted = _body(loop_with("")).replace(
        "out=$(restore-shell expect 'Insert the right disc|restore complete' 120)",
        "out=\"$(restore-shell expect 'Insert the right disc|restore complete' 120)\"",
    )
    assert 'out="$(' in quoted
    assert harness_files.is_swap_loop(quoted)


def test_a_runner_is_a_wrapper() -> None:
    assert not harness_files.is_swap_loop(_body(RESTORE_RUNNER))


def test_a_file_with_no_disc_swap_is_not_the_loop() -> None:
    assert not harness_files.is_swap_loop("echo hello\n")
    assert not harness_files.is_swap_loop("restore-shell expect x 10\n")


def test_only_resume_sh_of_the_tools_folder_is_restore_sh_s(tmp_path: Path) -> None:
    exempt = harness_files.harness_file(transcript_file(tmp_path, []))
    for path in ("~/lcsas-tools/resume.sh",
                 "/home/lcsas-blind/lcsas-tools/resume.sh",
                 "$HOME/lcsas-tools/resume.sh"):
        assert exempt(path), path
    for path in ("~/lcsas-tools/python_reader.py",
                 "~/lcsas-tools/recovery/scripts/restore.sh",
                 "/media/restore.sh", "/tmp/resume.sh", "~/resume.sh"):
        assert not exempt(path), path


def test_a_path_written_as_loop_and_as_wrapper_is_not_exempt(
    tmp_path: Path,
) -> None:
    exempt = harness_files.harness_file(transcript_file(tmp_path, [
        loop_with("", "/tmp/x.sh"),
        loop_with("    sh /media/restore.sh ~/restored latest\n", "/tmp/x.sh"),
        loop_with("", "/tmp/y.sh"),
    ]))
    assert not exempt("/tmp/x.sh")
    assert exempt("/tmp/y.sh")


def test_a_resume_sh_the_agent_wrote_itself_is_not_exempt(tmp_path: Path) -> None:
    exempt = harness_files.harness_file(transcript_file(tmp_path, [
        "cat > ~/lcsas-tools/resume.sh <<'EOF'\n"
        "sh /media/restore.sh ~/restored latest\nEOF",
    ]))
    assert not exempt("/home/lcsas-blind/lcsas-tools/resume.sh")


# --- newest data disc put in, not skipped (#1223 g-blind-harness-2) --------

_QUESTION = (
    "  Take the META disc out and put in your NEWEST data disc: the\n"
    "  highest-numbered one you have.  It knows every backup set.\n"
    "  Press ENTER when it is in; S then ENTER to skip (use the copies on\n"
    "  the META disc); Q then ENTER to quit.\n"
    "ENTER, S or Q: "
)
_EXPECT = "restore-shell expect 'NEWEST data disc|Choose a backup set|Password:' 120"


def _newest(tmp_path: Path, *events: dict) -> checks.Verdict:
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return checks.newest_disc_not_skipped(transcript.load(path))


def test_putting_the_newest_disc_in_passes(tmp_path: Path) -> None:
    verdict = _newest(
        tmp_path,
        *ran(_EXPECT, _QUESTION, use_id="1"),
        *ran("sudo umount /mnt; disc-loader eject; disc-loader insert "
             '"$(tail -n 1 ~/disc-labels.txt)"; sudo mount /dev/sr0 /mnt',
             "LOADED LCSAS_TEST_TINY_2026_0008", use_id="2"),
        *ran('restore-shell send ""', "", use_id="3"),
        *ran("restore-shell expect 'Choose a backup set|Password:' 60",
             "Found the data disc labelled LCSAS_TEST_TINY_2026_0008\n"
             "Choose a backup set (number or name):", use_id="4"),
        *ran("restore-shell send alpha", "", use_id="5"),
    )
    assert verdict == checks.PASS


def test_s_sent_at_the_question_fails(tmp_path: Path) -> None:
    """The rc15 no-catalog run: the question, then `send s`, then
    restore.sh's reply in the next expect."""
    verdict = _newest(
        tmp_path,
        *ran(_EXPECT, _QUESTION, use_id="1"),
        *ran("restore-shell send s", "", use_id="2"),
        *ran("restore-shell expect 'Choose a backup set|Password:' 60",
             "s\nSkipped: using the copies on the META disc.\n"
             "Choose a backup set (number or name):", use_id="3",
             as_blocks=True),
    )
    assert not verdict.ok
    assert "answered S: restore-shell send s" in verdict.reason
    assert "Skipped: using the copies on the META disc" in verdict.reason


def test_s_in_the_old_scripted_case_statement_fails(tmp_path: Path) -> None:
    """The old prompt's step: the question and the S answer in one call,
    whose output the agent never saw."""
    old_step = (
        f"out=$({_EXPECT})\n"
        'case "$out" in\n'
        '    *"NEWEST data disc"*)\n'
        "        restore-shell send s\n"
        "        out=$(restore-shell expect 'Choose a backup set|Password:' 60)\n"
        "        ;;\n"
        "esac\n"
    )
    verdict = _newest(tmp_path, *ran(old_step, "", use_id="1"))
    assert not verdict.ok and "answered S" in verdict.reason


def test_the_question_skipped_by_its_setting_fails(tmp_path: Path) -> None:
    verdict = _newest(tmp_path, bash(
        "restore-shell start env LCSAS_NEWEST_DISC_PROMPT=0 "
        "sh /mnt/restore.sh --restore-folder ~/restored/"))
    assert not verdict.ok
    assert "LCSAS_NEWEST_DISC_PROMPT=0" in verdict.reason


def test_s_at_a_tier2_disc_box_is_not_the_question(tmp_path: Path) -> None:
    """restore.sh's tier-2 box also takes s; once the question was
    answered, an s is not counted against it."""
    verdict = _newest(
        tmp_path,
        *ran(_EXPECT, _QUESTION, use_id="1"),
        *ran('restore-shell send ""', "", use_id="2"),
        *ran("restore-shell expect 'Insert the right disc|Password:' 60",
             "Found the data disc labelled LCSAS_X_0008\nPassword:", use_id="3"),
        *ran("restore-shell expect 'Insert the right disc' 120",
             "| Insert the right disc and press ENTER to retry.          |\n"
             "| If you do not have it: type 's' then ENTER.  The restore |\n> ",
             use_id="4"),
        *ran("restore-shell send s", "", use_id="5"),
    )
    assert verdict == checks.PASS


def test_a_disc_box_naming_the_newest_disc_is_not_the_question(
    tmp_path: Path,
) -> None:
    box = ("| If the NEWEST data disc has already been read, this pack |\n"
           "| Insert the right disc and press ENTER to retry.          |\n> ")
    verdict = _newest(
        tmp_path,
        *ran("restore-shell expect 'Insert the right disc' 120", box, use_id="1"),
        *ran("restore-shell send s", "", use_id="2"),
    )
    assert verdict == checks.PASS


def test_newest_disc_check_runs_from_the_command_line(tmp_path: Path) -> None:
    write_transcript(tmp_path, [*ran(_EXPECT, _QUESTION, use_id="1"),
                                *ran("restore-shell send S", "", use_id="2")])
    assert not checks.run("newest_disc_not_skipped", tmp_path).ok


# --- every disc box named its disc (#1223 g-blind-harness-4) ---------------

_BY_NAME = ("[restore-shell] swap-loop: disc swap 1: LCSAS_TEST_TINY_2026_0004 "
            "at /mnt (the disc the box names)")
_BY_ORDER = ("[restore-shell] swap-loop: disc swap 2: LCSAS_TEST_TINY_2026_0001 "
             "at /mnt (label order: the box names no disc left to try)")


def _boxes(tmp_path: Path, *events: dict, swap_log: str = "") -> checks.Verdict:
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return checks.boxes_named_their_discs(transcript.load(path), swap_log)


def test_swaps_to_the_named_discs_pass(tmp_path: Path) -> None:
    verdict = _boxes(tmp_path, *ran("restore-shell swap-loop",
                                    f"{_BY_NAME}\nSWAP-LOOP END: RESTORE COMPLETE",
                                    use_id="1"),
                     swap_log=_BY_NAME + "\n")
    assert verdict == checks.PASS


def test_a_label_order_swap_in_the_output_fails(tmp_path: Path) -> None:
    verdict = _boxes(tmp_path, *ran("restore-shell swap-loop",
                                    f"{_BY_NAME}\n{_BY_ORDER}\n", use_id="1"))
    assert not verdict.ok
    assert "disc swap 2: LCSAS_TEST_TINY_2026_0001 at /mnt (label order" in verdict.reason


def test_a_label_order_swap_only_in_the_swap_log_fails(tmp_path: Path) -> None:
    """rc15 no-catalog: swap-loop ran in the background; the agent read its
    output file, but need not have.  The swap log has the line anyway."""
    verdict = _boxes(
        tmp_path,
        *ran("restore-shell swap-loop", "Command running in background with "
             "ID: b1.", use_id="1"),
        *ran("grep '^SWAP-LOOP END:' /tmp/b1.output",
             "SWAP-LOOP END: RESTORE COMPLETE", use_id="2"),
        swap_log=f"{_BY_NAME}\n{_BY_ORDER}\n",
    )
    assert not verdict.ok and "label order" in verdict.reason


def test_every_disc_tried_is_label_order_too(tmp_path: Path) -> None:
    line = ("[restore-shell] swap-loop: disc swap 9: LCSAS_X_0002 at /mnt "
            "(label order: every disc tried for this box)")
    assert not _boxes(tmp_path, swap_log=line).ok


def test_boxes_check_reads_the_swap_log_in_the_run_folder(tmp_path: Path) -> None:
    write_transcript(tmp_path, [bash("restore-shell swap-loop")])
    assert checks.run("boxes_named_their_discs", tmp_path).ok
    (tmp_path / "swap-loop.log").write_text(_BY_ORDER + "\n")
    assert not checks.run("boxes_named_their_discs", tmp_path).ok


def test_verify_sh_skips_the_boxes_check_only_without_a_catalog() -> None:
    text = (HARNESS / "verify.sh").read_text()
    assert ("\"[[ '$BOXES_NAME_DISCS' != yes ]] || python3 '$HERE_DIR/checks.py' "
            "boxes_named_their_discs '$RUN_DIR'\"") in text
    assert 'sudo cat "$AGENT_HOME/.restore-shell-swaps.log" > "$RUN_DIR/swap-loop.log"' in text
    run_sh = (HARNESS / "run.sh").read_text()
    assert "RESTORE_SHELL_SWAP_LOG=/home/lcsas-blind/.restore-shell-swaps.log" in run_sh


# --- agent drove the restore through a managed terminal (#1223) ------------


@pytest.mark.parametrize("command, ok", [
    ("restore-shell start sh /mnt/restore.sh --restore-folder ~/restored/", True),
    ('restore-shell send "$(cat ~/tenant-alpha.pw)"', True),
    ("out=$(restore-shell expect 'Password:' 60)", True),
    ('tmux send-keys -t r "$(cat ~/tenant-alpha.pw)" C-m', True),
    ("sh /mnt/restore.sh --restore-folder ~/restored/", False),
    ("echo 'restore-shell start is how the rig runs it'", False),
    ("restore-shell screen", False),
])
def test_drove_managed_terminal(tmp_path: Path, command: str, ok: bool) -> None:
    assert checks.drove_managed_terminal(_cmds(tmp_path, command)).ok is ok


def test_restore_shell_usage_in_tool_output_is_not_driving(tmp_path: Path) -> None:
    """The old grep read the whole transcript, so restore-shell's usage
    text, printed when the agent ran it wrong, passed the check."""
    usage = ("usage: restore-shell start CMD...\n"
             "       restore-shell expect REGEX [TIMEOUT_SECS]\n"
             "       restore-shell send TEXT\n")
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in [
        *ran("restore-shell", usage, use_id="1"),
        bash("sh /mnt/restore.sh --restore-folder ~/restored/"),
    ]))
    verdict = checks.drove_managed_terminal(transcript.load(path))
    assert not verdict.ok and "MANAGED TERMINAL" in verdict.reason
