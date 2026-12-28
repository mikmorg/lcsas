"""The pages on the META disc say what the programs do now (#1224, #1226, #1302).

Each test names the page that said something else.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.meta.required_contents import APPROVED_TARGETS
from lcsas.staging.metadata import MACHINE_FOLDERS, HolographicInjector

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


def test_share_card_steps_name_every_machine_folder_and_mount_place() -> None:
    """#1224 (meta-heir-docs-13): the split-password section of
    PASSWORD_INFO.txt listed four of the META disc's six folders, and
    only the Linux path of the disc for all of them."""
    assert {target for target, _who in MACHINE_FOLDERS} == set(APPROVED_TARGETS)
    golden = REPO_ROOT / "tests" / "unit" / "golden" / "password_state"
    text = (golden / "uniform_PASSWORD_INFO.txt").read_text(encoding="utf-8")
    for target in APPROVED_TARGETS:
        assert f"        {target} " in text, target
    for place in ("/run/media/$USER/LCSAS_META", "/Volumes/LCSAS_META", "E:\\ "):
        assert place in text, place


def test_linux_start_steps_name_the_other_mount_folder(tmp_path: Path) -> None:
    """#1224 (meta-heir-docs-13): restore.sh looks in /run/media/$USER too,
    where some Linux computers open a disc; the steps gave only /media."""
    HolographicInjector(tmp_path).write_restore_instructions()
    steps = (tmp_path / "RESTORE_INSTRUCTIONS.txt").read_text(encoding="utf-8")
    part = steps.split("HOW TO RESTORE (with the META disc)", 1)[1]
    assert "/run/media/$USER/" in part.split("sudo mount", 1)[0]
    golden = REPO_ROOT / "tests" / "unit" / "golden" / "owner_text"
    page = (golden / "unset_meta_START_HERE.txt").read_text(encoding="utf-8")
    linux = page.split(">>> Linux <<<", 1)[1].split(">>> ", 1)[0]
    assert "/run/media/$USER/" in linux


def test_exit_64_is_not_explained_by_a_disc_for_one_machine() -> None:
    """#1224 (meta-heir-docs-13): every META disc has the programs of all
    six machines; "an aarch64 META disc" does not exist."""
    text = (RECOVERY_DOCS / "RESTORE.txt").read_text(encoding="utf-8")
    assert "aarch64 META disc" not in text


def test_windows_guide_says_how_long_and_where_the_copies_go() -> None:
    """#1302 (steady-state-scale-4): the Windows guide gave no disc count
    and no time, and named the variable that moves the copies off drive
    C: only under "ITEMS NOT RESTORED"."""
    text = (RECOVERY_DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    assert text.count("\nHOW LONG AND HOW MUCH SPACE\n") == 1
    section = text.split("\nHOW LONG AND HOW MUCH SPACE\n", 1)[1].split("\n\u2500")[0]
    assert "you put each data disc in about once" in _flat(section)
    assert "minutes" in section
    assert "        set LCSAS_PACK_CACHE_DIR=E:" in section
    assert "does not delete a folder you named yourself" in _flat(section)
    script = (REPO_ROOT / "recovery" / "scripts" / "restore.bat").read_text(
        encoding="utf-8")
    assert "if not defined LCSAS_PACK_CACHE_DIR (" in script
    need = text.split("You DO need:", 1)[1].split("QUICK START", 1)[0]
    assert "HOW LONG AND HOW MUCH SPACE" in need
