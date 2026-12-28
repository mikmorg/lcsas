"""restore_auto.sh serves one-password archives, and says so (#969).

The loop hands every backup set the one LCSAS_PASSWORD_FILE.  An archive
whose sets have passwords of their own ends with exit 77 for each set
the file does not open.  rc14 (#1035) said so in the header; this pins
it, and the advice the run gives for each such set: restore it with
restore.sh itself.  A password file per set is left to the lead (#969).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_AUTO = REPO_ROOT / "recovery" / "scripts" / "restore_auto.sh"

# Invented ids and passwords (the repository is public).
SETS = {"alpha": "alpha-pass-1", "bravo": "bravo-pass-2"}

# Stub restore.sh: the set opens only with its own password, read from
# the password file it is handed, as tier 1 does (77 otherwise).
STUB = """#!/bin/sh
pw="$(sed -n 1p "$LCSAS_PASSWORD_FILE")"
printf '%s %s\\n' "$LCSAS_BACKUP_SET" "$pw" >> "$RECORD"
case "$LCSAS_BACKUP_SET:$pw" in
    alpha:alpha-pass-1|bravo:bravo-pass-2) exit 0 ;;
esac
exit 77
"""


def test_help_says_one_password_for_every_set() -> None:
    res = subprocess.run(["sh", str(RESTORE_AUTO), "--help"],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert "ONE PASSWORD FOR EVERY SET" in res.stdout
    flat = " ".join(res.stdout.split())
    assert "a set with a password of its own" in flat
    # #1227: it said "non-interactive"; on a terminal restore.sh asks.
    assert "non-interactive" not in flat
    assert ("On a terminal, restore.sh asks for the password or the share cards "
            "of a set the file does not open.") in flat
    assert "put </dev/null at the end of the command" in flat


def test_sets_with_their_own_passwords_end_in_77_and_say_restore_sh(
        tmp_path: Path) -> None:
    recovery = tmp_path / "recovery"
    (recovery / "scripts").mkdir(parents=True)
    for set_id in SETS:
        (recovery / "repos" / set_id / "keys").mkdir(parents=True)
    stub = recovery / "scripts" / "restore.sh"
    stub.write_text(STUB)
    stub.chmod(0o755)
    pwfile = tmp_path / "pw"
    pwfile.write_text(SETS["alpha"] + "\n")
    record = tmp_path / "calls.txt"

    env = {**os.environ, "LCSAS_PASSWORD_FILE": str(pwfile),
           "RECORD": str(record), "LCSAS_MOUNT_DIRS": ""}
    env.pop("LCSAS_BACKUP_SET", None)
    res = subprocess.run(
        ["sh", str(RESTORE_AUTO), str(recovery), str(tmp_path / "out")],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert res.returncode == 1, res.stderr
    # Both sets were handed the one file.
    assert record.read_text().splitlines() == [
        "alpha alpha-pass-1", "bravo alpha-pass-1"]
    err = " ".join(res.stderr.split())
    assert "restore of bravo FAILED: wrong password (exit 77)" in err
    assert ("If bravo has a password of its own, restore it with "
            "restore.sh itself: this script gives every set the same "
            "password file.") in err
    assert "If alpha has" not in err
