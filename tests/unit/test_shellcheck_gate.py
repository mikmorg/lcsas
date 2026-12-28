"""Unit tests for scripts/shellcheck_gate.py — the restore.sh lint ratchet (#484)."""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "scripts" / "shellcheck_gate.py"

_spec = importlib.util.spec_from_file_location("shellcheck_gate", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
sys.modules["shellcheck_gate"] = gate
_spec.loader.exec_module(gate)


def test_matching_counts_pass():
    counts = Counter({("a.sh", "SC2086"): 2})
    assert gate.compare(counts, Counter(counts)) == []


def test_new_finding_fails():
    found = Counter({("a.sh", "SC2086"): 3, ("a.sh", "SC2155"): 1})
    baseline = Counter({("a.sh", "SC2086"): 2})
    problems = gate.compare(found, baseline)
    assert any(p.startswith("NEW: a.sh SC2086") for p in problems)
    assert any(p.startswith("NEW: a.sh SC2155") for p in problems)


def test_fixed_finding_demands_a_lower_baseline():
    problems = gate.compare(Counter(), Counter({("a.sh", "SC2086"): 1}))
    assert problems and problems[0].startswith("STALE BASELINE")


def test_baseline_parser_ignores_comments(tmp_path):
    f = tmp_path / "b.txt"
    f.write_text("# header\nrecovery/scripts/x.sh SC2317 4  # why\n\n")
    assert gate.load_baseline(f) == Counter({("recovery/scripts/x.sh", "SC2317"): 4})


def _packaging_shell() -> list[str]:
    """The shell files under packaging/ (#1333), by their shebang."""
    found = []
    for path in (REPO_ROOT / "packaging").rglob("*"):
        if path.is_file() and re.match(rb"#!.*\b(ba)?sh\b", path.read_bytes()[:80]):
            found.append(str(path.relative_to(REPO_ROOT)))
    assert "packaging/lcsas-burner/lcsas-burn" in found, found
    return sorted(found)


def test_make_shellcheck_lints_every_packaging_script():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    listed = makefile.split("\nPACKAGING_SHELL = \\\n", 1)[1].split("\n\n", 1)[0]
    assert sorted(listed.replace("\\", " ").split()) == _packaging_shell()
    recipe = makefile.split("\nshellcheck:\n", 1)[1].split("\n\n", 1)[0]
    assert "$(PACKAGING_SHELL)" in recipe


def test_committed_baseline_matches_the_tree(monkeypatch):
    """The same check CI runs (``make shellcheck``); skips where shellcheck
    isn't installed."""
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    # The meta disc's bash drivers under src/lcsas/meta/assets/ were
    # retired in #689: recovery/scripts/ holds every shipped shell script.
    recovery = sorted(str(p.relative_to(REPO_ROOT))
                      for p in (REPO_ROOT / "recovery" / "scripts").glob("*.sh"))
    assert recovery, "derived file list must not be empty"
    monkeypatch.chdir(REPO_ROOT)
    # The release gates run by hand only, so a lint is the one check of the
    # whole script in CI (#1223).
    found = gate.run_shellcheck(
        [*recovery, "scripts/release_gate.sh", *_packaging_shell()])
    assert gate.compare(found, gate.load_baseline(gate.BASELINE)) == []


def test_make_shellcheck_lints_the_release_gates():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = makefile.split("\nshellcheck:\n", 1)[1].split("\n\n", 1)[0]
    assert "recovery/scripts/*.sh" in recipe
    assert "scripts/release_gate.sh" in recipe


def test_shell_dialect_follows_the_shebang(tmp_path):
    """#689: a bash script is linted as bash; the POSIX recovery scripts,
    and anything without a bash shebang, as sh."""
    cases = {
        "env_bash.sh": ("#!/usr/bin/env bash\n", "bash"),
        "bin_bash.sh": ("#!/bin/bash\n", "bash"),
        "posix.sh": ("#!/bin/sh\n", "sh"),
        "no_shebang.sh": ("echo hi\n", "sh"),
        "comment_bash.sh": ("# bash, but not a shebang\n", "sh"),
    }
    for name, (first, _) in cases.items():
        (tmp_path / name).write_text(first + "true\n")
    got = {name: gate.shell_dialect(str(tmp_path / name)) for name in cases}
    assert got == {name: want for name, (_, want) in cases.items()}
