"""The pages on the META disc say what the programs do now (#1224, #1226, #1302).

Each test names the page that said something else.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_DOCS = REPO_ROOT / "recovery" / "docs"


def _flat(text: str) -> str:
    return " ".join(text.replace("`", "").split())


@pytest.mark.parametrize(("page", "times"), [
    ("recovery/docs/RESTORE.txt", 2),           # THE TOOLS FOLDER, EXIT CODES
    ("recovery/docs/RESTORE_WINDOWS.txt", 1),   # EXIT CODES of restore.bat
    ("recovery/docs/ENV_VARS.txt", 2),          # LCSAS_TOOLS_DIR, both scripts
    ("docs/workflows/restore-windows.md", 1),
])
def test_pages_say_when_the_tools_folder_stays_after_exit_4(
        page: str, times: int) -> None:
    """#1224 (x-consistency-4): both scripts delete the tools folder after
    exit 4 unless a row says "pack not found".  Two pages said that it
    stays after every exit but 0, and two said nothing of the exception."""
    flat = _flat((REPO_ROOT / page).read_text(encoding="utf-8"))
    rule = ("After exit 4 it stays only when a data disc was not there "
            '("pack not found" in RESTORE_FAILURES.txt).')
    assert flat.count(rule) == times, page
    assert "After any exit but 0 the" not in flat
    assert "On every exit but 0 and 4" not in flat


def test_restore_txt_says_what_becomes_of_a_file_with_the_lists_name() -> None:
    """#1226 (restore-python-13): the list replaces a restored file of the
    same name, and a run with nothing to list deletes one that starts as
    a list does; the page said neither."""
    flat = _flat((RECOVERY_DOCS / "RESTORE.txt").read_text(encoding="utf-8"))
    section = flat[flat.index(" ITEMS NOT RESTORED A restore can end"):]
    section = section[:section.index("Not a problem")]
    assert ("A file of your own with that name, at the top of the restore "
            "folder, is replaced by the list.") in section
    assert "a restore with nothing to list brings it back" in section
