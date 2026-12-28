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
