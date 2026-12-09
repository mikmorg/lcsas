r"""restore.bat writes the password file in UTF-8 (#1062).

cmd writes redirected text in the active code page (OEM 850 or 437 on a
Western Windows), and tier 1 hashes the bytes of the file's first line.
A password with a letter outside ASCII ("Jürgen") was written as
4A 81 72 ... where the backup used UTF-8 (4A C3 BC 72 ...), so it was
never accepted.  restore.bat now switches to code page 65001 for the
write (and for the typed answer) and sets the old one back on the same
line.

What these tests can prove, and what they cannot:

* The shape (no wine needed): every write of %PWFILE% by echo or
  ``set /p``, and the typed answer, runs between ``chcp 65001`` and the
  ``chcp`` that sets the old page back, on one line.
* ``:cp_parse`` under wine: the old code page is read from chcp's line
  in any language, and nothing is switched for 0 or 65001.
* NOT the bytes: wine has no code page switch (its chcp says "Active
  code page: 0" and refuses ``chcp 65001``) and writes CP1252, so the
  bytes written on real Windows can only be checked there.  That check
  is on the list for the next real-Windows drill.
"""

from __future__ import annotations

import re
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

#: A switch to UTF-8 and back, on one line.
_SWITCHED = re.compile(r"^if defined CP_OLD \(chcp 65001 >nul & (?P<body>.+)"
                       r"& chcp !CP_OLD! >nul\)$")


def _lines() -> list[str]:
    return RESTORE_BAT.read_text().splitlines()


def test_every_password_write_runs_in_utf8() -> None:
    """Each line that writes %PWFILE% with echo or set /p, and the typed
    answer, is either inside the one-line switch or the as-is branch that
    runs only when no code page could be read (wine)."""
    lines = _lines()
    writes = [i for i, ln in enumerate(lines)
              if '> "%PWFILE%"' in ln and ("echo" in ln or "set /p" in ln)]
    typed = [i for i, ln in enumerate(lines) if 'set /p "PW_TYPED=' in ln]
    assert len(writes) >= 2 and len(typed) == 2, (writes, typed)
    switched = [i for i in writes + typed
                if re.match(r"^if (not )?defined PW_PLAIN_ECHO \(chcp 65001 >nul & ",
                            lines[i].strip())
                or _SWITCHED.match(lines[i].strip())]
    assert len(switched) == 3, [lines[i] for i in writes + typed]
    for i in switched:
        assert lines[i].rstrip().endswith("& chcp !CP_OLD! >nul)"), lines[i]
    # The rest run only without a code page to set back.
    text = "\n".join(lines)
    plain = text[text.index(":wp_as_is"):text.index(":wp_written")]
    assert '> "%PWFILE%" echo !PW_VALUE!' in plain, plain
    assert "if not defined CP_OLD goto :wp_as_is" in text
    assert 'if not defined CP_OLD set /p "PW_TYPED=Password: "' in text


def _sub(text: str, label: str) -> str:
    start = text.index(f"\n:{label}\n") + 1
    return text[start:text.index("\n\n", start) + 2]


def test_the_old_code_page_is_read_in_any_language(tmp_path: Path) -> None:
    """:cp_parse takes the digits after the colon of chcp's line; 0
    (wine) and 65001 (already UTF-8) switch nothing, nor does a line
    with no number."""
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
                 f"echo [{line}]=[!CP_OLD!]"]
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
        assert f"[{line}]=[{want}]" in out, out
