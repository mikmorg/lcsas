"""The blind agent's sudoers rule and the harness's sudo calls (#1055).

Ubuntu 26.04's sudo is sudo-rs.  It rejects a wildcard inside a command's
arguments, which stopped setup.py at ``visudo -c``, and it ignores
``sudo -E``, which the ``blind-restore*`` make targets and
``scripts/cdemu_drive.sh`` relied on.  The rule is now a list of exact
command lines (``AGENT_SUDO_COMMANDS``), and the variables a run needs go
through ``sudo env VAR=value``.

* The rule has no wildcard in any command's arguments.
* It still allows every mount / unmount form the agent is told to type:
  the prompts, restore-shell's swap-loop and the on-disc docs.
* Each ``visudo`` on this host (sudo-rs's and classic sudo's) parses it.
* No make target or script calls ``sudo -E`` / ``--preserve-env``.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"

_spec = importlib.util.spec_from_file_location("blind_setup", HARNESS / "setup.py")
assert _spec is not None and _spec.loader is not None
_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_setup)

# sudoers glob characters; sudo-rs allows none of them in arguments.
_WILDCARD = re.compile(r"[*?\[\]]")
# Characters sudoers needs escaped in a command line.
_SUDOERS_SPECIAL = re.compile(r"[,:=\\]")


def _rule_commands(rule: str) -> list[str]:
    head, sep, cmds = rule.partition("NOPASSWD: ")
    assert sep, f"no NOPASSWD: tag in {rule!r}"
    assert head == f"{_setup.AGENT_USER} ALL=(root) "
    return [c.strip() for c in cmds.strip().split(", ")]


def test_rule_lists_exactly_the_agent_commands() -> None:
    rule = _setup._sudoers_rule()
    assert rule.endswith("\n") and rule.count("\n") == 1
    assert _rule_commands(rule) == list(_setup.AGENT_SUDO_COMMANDS)


@pytest.mark.parametrize("command", _setup.AGENT_SUDO_COMMANDS)
def test_rule_command_has_no_argument_wildcard(command: str) -> None:
    path, *args = command.split()
    assert path.startswith("/"), f"{command!r}: the command needs a full path"
    assert not _WILDCARD.search(path), f"{command!r}: wildcard in the path"
    for arg in args:
        assert not _WILDCARD.search(arg), (
            f"{command!r}: wildcard {arg!r} in the arguments; sudo-rs "
            f"rejects it (#1055)")
        assert not _SUDOERS_SPECIAL.search(arg), (
            f"{command!r}: {arg!r} needs sudoers escaping")


# --- every documented form is allowed ----------------------------------------

_MOUNT_DIRS = ("/media", "/mnt")
# `sudo mount ...` / `sudo umount ...` with its options and path arguments.
# MOUNT_DIR and "$mnt" are restore-shell's swap-loop folder.
_SUDO_MOUNT = re.compile(
    r'\bsudo\s+(?P<cmd>u?mount)'
    r'(?P<args>(?:\s+(?:-o\s+[A-Za-z0-9,]+|-[A-Za-z]+|/[A-Za-z0-9_/.-]*'
    r'|"\$mnt"|MOUNT_DIR))*)'
)


def _documented_sources() -> list[Path]:
    return [
        *sorted(HARNESS.glob("agent_prompt*.txt")),
        HARNESS / "restore-shell",
        REPO_ROOT / "recovery" / "docs" / "RESTORE.txt",
        REPO_ROOT / "recovery" / "docs" / "BOOT.txt",
        REPO_ROOT / "recovery" / "scripts" / "restore.sh",
        REPO_ROOT / "src" / "lcsas" / "meta" / "builder.py",
        REPO_ROOT / "src" / "lcsas" / "staging" / "metadata.py",
    ]


def _documented_forms() -> dict[str, set[str]]:
    """Each drive mount / unmount command line the agent may be told to
    type, as the sudoers rule spells it, with the files that name it.
    A mount of an ISO file (`-o loop,ro VOLUME.iso`) is not one: the
    agent has a drive, no image files."""
    forms: dict[str, set[str]] = {}
    for src in _documented_sources():
        for m in _SUDO_MOUNT.finditer(src.read_text()):
            args = m.group("args").split()
            if not args:
                continue
            if m.group("cmd") == "mount" and "/dev/sr0" not in args:
                continue
            for mnt in _MOUNT_DIRS:
                line = " ".join(
                    [f"/usr/bin/{m.group('cmd')}"]
                    + [mnt if a in ('"$mnt"', "MOUNT_DIR") else a for a in args])
                forms.setdefault(line, set()).add(src.name)
    return forms


def test_documented_forms_found() -> None:
    forms = _documented_forms()
    for line in ("/usr/bin/mount /dev/sr0 /mnt",
                 "/usr/bin/mount /dev/sr0 /media",
                 "/usr/bin/mount -o ro /dev/sr0 /mnt",
                 "/usr/bin/umount /media"):
        assert line in forms, f"{line!r} is no longer found; check the regex"


def test_rule_allows_every_documented_form() -> None:
    allowed = set(_setup.AGENT_SUDO_COMMANDS)
    missing = {line: sorted(srcs) for line, srcs in _documented_forms().items()
               if line not in allowed}
    assert not missing, (
        f"the agent is told to type these but the sudoers rule denies "
        f"them: {missing}; add them to AGENT_SUDO_COMMANDS")


# --- each visudo on this host parses the rule --------------------------------

_VISUDOS = (
    "/usr/lib/cargo/bin/visudo",   # sudo-rs (Ubuntu 26.04's default)
    "/usr/sbin/visudo.ws",         # classic sudo beside sudo-rs
    "/usr/sbin/visudo",            # whichever sudo the host has
)


@pytest.mark.parametrize("visudo", _VISUDOS)
def test_visudo_parses_the_rule(visudo: str, tmp_path: Path) -> None:
    if not os.access(visudo, os.X_OK):
        pytest.skip(f"{visudo} not installed")
    rule = tmp_path / "lcsas-blind"
    rule.write_text(_setup._sudoers_rule())
    rule.chmod(0o440)
    r = subprocess.run([visudo, "-c", "-f", str(rule)],
                       capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, f"{visudo} rejects the rule: {r.stdout}{r.stderr}"


# --- no sudo -E --------------------------------------------------------------

# sudo options that take a value as the next word.
_SUDO_VALUE_OPTS = frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t",
                              "-U", "-T"})


def _keeps_caller_env(line: str) -> bool:
    """True if a `sudo` on *line* asks for -E (alone or in a cluster such
    as -nE) or --preserve-env before its command."""
    for m in re.finditer(r"(?<![\w-])sudo(?=\s)", line):
        words = line[m.end():].split()
        i = 0
        while i < len(words) and words[i].startswith("-") and words[i] != "--":
            w = words[i]
            if w.startswith("--preserve-env"):
                return True
            if not w.startswith("--") and "E" in w[1:]:
                return True
            i += 2 if w in _SUDO_VALUE_OPTS else 1
    return False


@pytest.mark.parametrize("line", [
    "sudo -E bash run_variant.sh x",
    "\tsudo -nE bash x",
    "exec sudo -u root -E bash x",
    "sudo --preserve-env=PATH make",
    "x && sudo --preserve-env bash",
])
def test_keeps_caller_env_detector_catches(line: str) -> None:
    assert _keeps_caller_env(line)


@pytest.mark.parametrize("line", [
    "sudo env LCSAS_BLIND_TMPDIR=/x bash run_variant.sh v",
    "exec sudo bash \"$0\" setup",
    "sudo -n pkill -u lcsas-blind",
    "sudo -u lcsas-blind -H bash -lc \"x -E\"",
    "sudo mount -o ro /dev/sr0 /mnt",
    "visudo -E x",
])
def test_keeps_caller_env_detector_passes(line: str) -> None:
    assert not _keeps_caller_env(line)


def _scripts_and_makefiles() -> list[Path]:
    out = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, check=True,
                         capture_output=True, text=True).stdout.split()
    paths = []
    for rel in out:
        p = REPO_ROOT / rel
        if not p.is_file():
            continue
        if (p.name == "Makefile" or p.suffix in (".sh", ".mk", ".bash")
                or rel.startswith(".github/workflows/")):
            paths.append(p)
        elif rel.startswith(("scripts/", "tests/e2e/cdemu_blind_restore/")) \
                and p.suffix == "":
            # restore-shell, cdr-robotctl: shell scripts without .sh
            head = p.read_bytes()[:64]
            if head.startswith(b"#!") and b"sh" in head.split(b"\n", 1)[0]:
                paths.append(p)
    return paths


def test_scripts_found() -> None:
    names = {p.relative_to(REPO_ROOT).as_posix() for p in _scripts_and_makefiles()}
    for must in ("Makefile", "scripts/cdemu_drive.sh",
                 "tests/e2e/cdemu_blind_restore/run_variant.sh",
                 "tests/e2e/cdemu_blind_restore/restore-shell"):
        assert must in names


def test_no_script_or_make_target_uses_sudo_e() -> None:
    hits = []
    for p in _scripts_and_makefiles():
        for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if _keeps_caller_env(line):
                hits.append(f"{p.relative_to(REPO_ROOT)}:{n}: {line.strip()}")
    assert not hits, (
        "sudo-rs ignores `sudo -E` (#1055); pass the variables with "
        "`sudo env VAR=value` instead:\n" + "\n".join(hits))


def test_make_variant_targets_forward_the_run_variables() -> None:
    """The variant targets pass a run's variables through `sudo env`, and
    the list names every variable run_variant.sh / run.sh read from the
    operator."""
    text = (REPO_ROOT / "Makefile").read_text()
    calls = re.findall(r"^\t+(\S+) bash tests/e2e/cdemu_blind_restore/run_variant\.sh",
                       text, re.MULTILINE)
    assert calls, "no run_variant.sh call found in the Makefile"
    assert set(calls) == {"$(BLIND_SUDO)"}, calls
    assert re.search(r"^BLIND_SUDO = sudo env \$\(foreach ", text, re.MULTILINE)
    m = re.search(r"^BLIND_ENV_VARS := ((?:.*\\\n)*.*)$", text, re.MULTILINE)
    assert m is not None
    names = set(m.group(1).replace("\\\n", " ").split())
    assert names == {
        "LCSAS_BLIND_TMPDIR", "LCSAS_BLIND_KEEP_RUN", "LCSAS_BLIND_KEEP_DAYS",
        "LCSAS_VARIANT_XFAIL", "BLIND_MODEL", "MAX_TURNS", "CDEMU_USER",
    }
