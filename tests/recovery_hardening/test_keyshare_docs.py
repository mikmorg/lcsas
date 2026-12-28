"""
test_keyshare_docs.py -- static guard: heir docs name the C combiner [KEY-05].

FAILURE MODE CAUGHT
-------------------
Phase 5 shipped a tier-1-grade static combiner (lcsas-shares) on all six
targets so split-key reconstruction needs no Python, and a blind run proved
that path works.  But every heir-facing document said only ``python3
combine_shares.py``; RESTORE_WINDOWS.txt and restore.bat had zero key-share
mentions (bare Windows has no python3 at all); and RESTORE.txt flatly claimed
"There is no password recovery path" — false for split-key archives.  An heir
holding K valid share cards on a python-less host dead-ended with no
documented way forward.

These tests pin the key-share pre-step into the four static surfaces an heir
can reach (RESTORE.txt, RESTORE_WINDOWS.txt, restore.bat, RECOVERY_GUIDE.md).
The rendered START_HERE.txt / PASSWORD_INFO.txt ordering is pinned separately by
tests/unit/test_staging_metadata.py.

Tests are intentionally static (Path.read_text assertions only) — they add
zero runtime cost and survive in environments with no optical hardware.
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]

# Read each file once at module level — tests are static string checks only.
_RECOVER = (REPO_ROOT / "recovery" / "docs" / "RESTORE.txt").read_text(
    encoding="utf-8"
)
_RECOVER_WIN = (
    REPO_ROOT / "recovery" / "docs" / "RESTORE_WINDOWS.txt"
).read_text(encoding="utf-8")
_RESTORE_BAT = (
    REPO_ROOT / "recovery" / "scripts" / "restore.bat"
).read_text(encoding="utf-8")
_GUIDE = (REPO_ROOT / "docs" / "RECOVERY_GUIDE.md").read_text(
    encoding="utf-8"
)


def test_recover_txt_has_key_shares_section():
    """RESTORE.txt must carry a key-shares section naming the static
    combiner (primary) and the python fallback."""
    idx = _RECOVER.find("SHARE CARDS (SPLIT PASSWORDS)")
    assert idx != -1, (
        "RESTORE.txt is missing the SHARE CARDS (SPLIT PASSWORDS) section. "
        "Split-key heirs have no documented reconstruct-first pre-step."
    )
    window = _RECOVER[idx:]
    assert "lcsas-shares" in window, (
        "RESTORE.txt's key-shares section does not name the static "
        "lcsas-shares combiner (the python-free tier-1 path)."
    )
    assert "combine_shares.py" in window, (
        "RESTORE.txt's key-shares section does not name the pure-Python "
        "fallback combiner."
    )


def test_recover_txt_password_recovery_carries_split_exception():
    """The 'no password recovery path' claim must carry the split-key
    exception — it is false for split-key archives."""
    idx = _RECOVER.find("PASSWORD RECOVERY")
    assert idx != -1, "RESTORE.txt is missing the PASSWORD RECOVERY section."
    window = _RECOVER[idx: idx + 400]
    assert "no password recovery path" in window, (
        "PASSWORD RECOVERY section lost its core claim sentence."
    )
    assert "split" in window.lower(), (
        "RESTORE.txt's 'no password recovery path' sentence does not carry "
        "the split-key exception. An heir holding valid share cards would "
        "read it as 'data unrecoverable' and stop."
    )


def test_recover_windows_has_key_shares_section():
    """RESTORE_WINDOWS.txt must document lcsas-shares.exe — bare
    Windows has no python3, so the .exe is the only combiner there."""
    assert "SHARE CARDS" in _RECOVER_WIN, (
        "RESTORE_WINDOWS.txt is missing a SHARE CARDS section."
    )
    assert "lcsas-shares.exe" in _RECOVER_WIN, (
        "RESTORE_WINDOWS.txt does not name lcsas-shares.exe. A split-key "
        "heir on bare Windows (no python3) has no documented combiner."
    )


def test_recover_windows_sends_the_rebuilt_password_to_a_file():
    """#1062: the guide had the reader rebuild the password on the screen
    and type it again.  The combiner prints UTF-8, which a Command Prompt
    shows as other letters, so a password with an accent was typed wrong.
    Both combiners write a file now, and restore.bat takes that file."""
    start = _RECOVER_WIN.index("IF THE MENU DOES NOT SAY THE PASSWORD IS SPLIT")
    steps = _RECOVER_WIN[start:_RECOVER_WIN.index("SHARE_FORMAT.md", start)]
    assert steps.count("> C:\\Users\\me\\password.txt") == 2, steps
    assert "restore.bat --password-file C:\\Users\\me\\password.txt" in steps
    assert "del C:\\Users\\me\\password.txt" in steps
    # A run already waiting is ended first, and the file stays until the
    # restore is done: a stopped one needs it to carry on.
    order = ['waiting at "Password:", type Q', "restore.bat --password-file",
             "Keep the file until", "del C:\\Users\\me\\password.txt",
             "set LCSAS_PASSWORD_FILE=C:\\Users\\me\\password.txt",
             'lcsas-tools\\Resume LCSAS restore.bat"']
    at = [steps.find(w) for w in order]
    assert -1 not in at and at == sorted(at), (at, steps)
    assert "not PowerShell" in steps


def test_recover_windows_says_how_to_save_the_password_in_utf8():
    """#1062: "Notepad's UTF-8, the default" is not the default on
    Windows 10 before 1903.  Both places that have the reader make a
    password file name the Encoding choice."""
    assert "the\ndefault on Windows 10 and 11" not in _RECOVER_WIN
    for heading in ("\nTHE PASSWORD\n", "\nMANUAL PYTHON RESTORE ("):
        section = _RECOVER_WIN[_RECOVER_WIN.index(heading):][:9000]
        assert "Encoding" in section and "1903" in section, heading


def test_recover_windows_uses_the_python_on_the_meta_disc():
    """#1224: the META disc carries a Python for Windows, and the guide
    named it nowhere: each of the four places sent the reader to
    python.org, on a computer that may have no internet.  Where the disc's
    Python cannot start (no UCRT) or may be blocked (it is not signed),
    the place says so and python.org stays the way."""
    disc_python = "recovery\\bin\\x86_64-pc-windows-gnu\\python\\python.exe"

    def part(start: str, end: str) -> str:
        at = _RECOVER_WIN.index(start)
        return _RECOVER_WIN[at:_RECOVER_WIN.index(end, at)]

    cards = part("If lcsas-shares.exe will not run", "Format + re-implementation")
    assert f"D:\\{disc_python} ^\n" in cards
    assert disc_python in part("(b) Use the Python reader", "\nCASE E.")
    for start, end in (("\nSMART APP CONTROL (Windows 11)", "\nTHE PASSWORD\n"),
                       ("  D. Use the Python reader", "\n  E. ")):
        section = part(start, end)
        assert disc_python in section and "python.org" in section, start
    manual = part("\nMANUAL PYTHON RESTORE (", "\nPHYSICAL DISC PROBLEMS\n")
    # The share-card text sends the reader to the step with python.org.
    step = re.search(r'"MANUAL PYTHON RESTORE" below, (STEP \d)\)', cards)
    assert step, cards
    there = manual[manual.index(f"\n{step[1]}."):]
    assert "https://www.python.org" in there[:there.index("\nSTEP ", 1)], step[1]
    copied = manual.index("D:\\recovery\\bin\\x86_64-pc-windows-gnu\\python ^\n")
    assert copied < manual.index("https://www.python.org") < manual.index("STEP 3.")
    assert "copy D:\\python_reader.py C:\\lcsas-python\n" in manual
    assert "C:\\lcsas-python\\python.exe C:\\lcsas-python\\python_reader.py ^\n" in manual
    # restore.bat's own last words do not ask for an install.
    assert "requires a Python 3 install" not in _RESTORE_BAT
    assert "echo  (the META disc has a Python for Windows to run it)" in _RESTORE_BAT


def test_recover_windows_names_every_unsigned_program():
    """#1199: Smart App Control blocks rustic-static.exe as well, so tier
    2 is no way out; the guide named only our three programs."""
    start = _RECOVER_WIN.index("\nSMART APP CONTROL (Windows 11)")
    section = _RECOVER_WIN[start:_RECOVER_WIN.index("\nTHE PASSWORD\n", start)]
    for name in ("lcsas-restore.exe", "lcsas-shares.exe", "lcsas-ecc.exe",
                 "rustic-static.exe"):
        assert name in section, name


def test_restore_bat_points_split_key_users_at_keyshare():
    """restore.bat must mention lcsas-shares.exe so a split-key user
    sitting at the Password: prompt learns about the pre-step."""
    assert "lcsas-shares.exe" in _RESTORE_BAT, (
        "restore.bat does not mention lcsas-shares.exe. Split-key users "
        "reach the Password: prompt with no pointer to the share combiner."
    )
    assert "PASSWORD_INFO.txt" in _RESTORE_BAT, (
        "restore.bat does not point users at PASSWORD_INFO.txt (which says "
        "whether the archive's password is split)."
    )


def test_recovery_guide_has_split_key_prestep():
    """The printable RECOVERY_GUIDE.md must carry the conditional
    'if PASSWORD_INFO.txt says the password is split' pre-step."""
    assert "lcsas-shares" in _GUIDE, (
        "docs/RECOVERY_GUIDE.md (the printed-binder guide) does not name "
        "the lcsas-shares combiner for split-key archives."
    )
    assert "PASSWORD_INFO.txt" in _GUIDE, (
        "docs/RECOVERY_GUIDE.md does not tell readers PASSWORD_INFO.txt is "
        "where to check whether the password was split."
    )
