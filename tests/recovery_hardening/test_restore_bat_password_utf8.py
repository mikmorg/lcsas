r"""restore.bat writes the password file in UTF-8 (#1062).

cmd writes redirected text in the active code page (OEM 850 or 437 on a
Western Windows), and tier 1 hashes the bytes of the file's first line.
A password with a letter outside ASCII ("Jürgen") was written as
4A 81 72 ... where the backup used UTF-8 (4A C3 BC 72 ...), so it was
never accepted.  `chcp 65001` on the line of the write (rc15 to rc17) did
not change it: a cmd that is running keeps the code page it had when it
began the line.  Found on Windows 11 in the rc17 drill.  Now a cmd started
after the switch does the write.

What these tests can prove, and what they cannot:

* The shape (no wine needed): the write runs in a child cmd, between
  ``chcp 65001`` and the ``chcp`` that sets the old page back, on one
  line, with the password in the environment and never on its command line.
* ``:cp_parse`` under wine: the old code page is read from chcp's line
  in any language, and nothing is switched for 0 or 65001.
* NOT the bytes: wine has no code page switch (its chcp says "Active
  code page: 0" and refuses ``chcp 65001``) and writes CP1252.
  windows-e2e's env-password leg restores with such a password on real
  cmd; a TYPED one goes through the same write, and the manual Windows
  drill types it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.recovery_hardening.test_restore_bat_wine_smoke import (
    RESTORE_BAT,
    TIMEOUT,
    _init_prefix,
    _map_drive,
    _require_working_wineboot,  # noqa: F401  (autouse: skip a stuck wine)
    _stop_test_wineserver,  # noqa: F401  (autouse: remove each prefix)
    pytestmark,  # noqa: F401  (the wine/skip marks apply here too)
)

#: The write in UTF-8: switch, a child cmd that writes, switch back.
_CHILD_WRITE = (
    '(chcp 65001 >nul & cmd /d /v:on /c "(echo ^!PW_VALUE^!)>"^!PWFILE^!""'
    ' <nul 2>nul & chcp !CP_OLD! >nul)')


def _lines() -> list[str]:
    return RESTORE_BAT.read_text().splitlines()


def test_the_password_is_written_by_a_child_cmd_in_utf8() -> None:
    """One UTF-8 write, by a cmd started after ``chcp 65001``; the other
    two writes are the as-is branch.  ``chcp`` and a write by this cmd on
    one line is the shape that failed on real Windows (#1062)."""
    lines = _lines()
    assert [ln for ln in lines if "chcp 65001" in ln
            and not ln.startswith("REM")] == [_CHILD_WRITE]
    text = "\n".join(lines)
    body = text[text.index("\n:write_pw\n"):text.index("\n:wp_written\n")]
    code = [ln for ln in body.splitlines() if ln and not ln.startswith("REM")]
    at = code.index(_CHILD_WRITE)
    # The as-is branch: no code page to set back, the words echo would act
    # on (ASCII), and a child that wrote nothing.
    assert code[at - 2:at] == ["if not defined CP_OLD goto :wp_as_is",
                               "if not defined PW_PLAIN_ECHO goto :wp_as_is"]
    assert code[at + 1:at + 3] == ['if exist "%PWFILE%" goto :wp_written',
                                   ":wp_as_is"]
    assert '> "%PWFILE%" echo !PW_VALUE!' in body
    assert '> "%PWFILE%" <nul set /p "=!PW_VALUE!"' in body
    assert sum('> "%PWFILE%"' in ln for ln in code) == 2, code


def _sub(text: str, label: str) -> str:
    start = text.index(f"\n:{label}\n") + 1
    return text[start:text.index("\n\n", start) + 2]


def test_the_old_code_page_is_read_in_any_language(tmp_path: Path) -> None:
    """:cp_parse takes the digits after the colon of chcp's line; 0
    (wine) and 65001 (already UTF-8) switch nothing, nor does a line
    with no number.  CP_NOW, the page "Resume LCSAS restore.bat" sets, is
    the same number, and 65001 too."""
    text = RESTORE_BAT.read_text()
    cases = {
        "Active code page: 850": "850",
        "Aktive Codepage: 850.": "850",
        "Pagina de codigos activa: 1252": "1252",
        "Active code page: 437": "437",
        "Active code page: 0": "",
        "Active code page: 65001": "",
        "no number here": "",
        "Active code page: abc": "",
    }
    body = ["@echo off", "setlocal enabledelayedexpansion"]
    for line in cases:
        body += [f'set "CP_LINE={line}"', "call :cp_parse",
                 f"echo [{line}]=[!CP_OLD!] now=[!CP_NOW!]"]
    body.append("goto :eof")
    script = "\r\n".join(body) + "\r\n" + (
        _sub(text, "cp_parse") + _sub(text, "sp_digits")).replace("\n", "\r\n")
    drive = tmp_path / "drive_e"
    drive.mkdir()
    (drive / "cp.bat").write_bytes(script.encode("ascii"))
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    _map_drive(prefix, "e", drive)
    res = subprocess.run(["wine", "cmd", "/c", "E:\\cp.bat"], env=env,
                         capture_output=True, text=True, errors="replace",
                         timeout=TIMEOUT)
    out = res.stdout + res.stderr
    for line, want in cases.items():
        now = "65001" if "65001" in line else want
        assert f"[{line}]=[{want}] now=[{now}]" in out, out
