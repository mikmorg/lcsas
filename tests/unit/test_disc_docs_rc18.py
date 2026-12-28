"""The pages on the META disc say what the programs do now (#1224, #1226, #1302).

Each test names the page that said something else.
"""

from __future__ import annotations

import re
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


@pytest.mark.parametrize("page", ["RESTORE.txt", "RESTORE_WINDOWS.txt"])
def test_exit_codes_say_that_a_list_keeps_the_tools_folder(page: str) -> None:
    """#1224 (x-consistency-4): --list-snapshots ends with exit 0 and keeps
    the tools folder, so "goes after exit 0" was not true for it."""
    flat = _flat((RECOVERY_DOCS / page).read_text(encoding="utf-8"))
    assert ("goes after a restore that ends with exit 0; --list-snapshots "
            "keeps it.") in flat
    assert "goes after exit 0" not in flat


def test_multi_disc_page_tells_the_two_newest_disc_questions_apart() -> None:
    """Docs sweep: the page gave one rule for both questions.  With no data
    disc in at the start restore.sh asks until S or Q; restore.bat goes on
    after five ENTERs; with one in at the start both go on after three."""
    flat = _flat((RECOVERY_DOCS / "MULTI_DISC_DESIGN.txt").read_text(
        encoding="utf-8"))
    none_in = flat.split("* No data disc in at the start:", 1)[1].split(" * ")[0]
    assert "S goes on with the META disc's copies" in none_in
    assert "restore.sh asks for as long as it takes" in none_in
    assert "after the fifth ENTER" in none_in
    assert ("A data disc in at the start, and none in at the third ENTER: "
            "both scripts go on") in flat
    scripts = REPO_ROOT / "recovery" / "scripts"
    bat = (scripts / "restore.bat").read_text(encoding="utf-8")
    assert "if %ND_TRIES% lss 5 goto :newest_ask" in bat
    assert "if %NI_N% geq 3 goto :newest_in_tired" in bat
    sh = (scripts / "restore.sh").read_text(encoding="utf-8")
    ask = sh.split("printf 'ENTER, S or Q: '", 1)[1].split("elif highest_disc", 1)[0]
    assert "-ge" not in ask


def test_physical_drill_gives_the_space_for_its_restores() -> None:
    """Docs sweep, doc-14: with --fill each restore of photos needs almost
    the disc's size twice; the prerequisites gave space for images only."""
    text = (RECOVERY_DOCS / "PHYSICAL_DISC_VALIDATION.txt").read_text(
        encoding="utf-8")
    need = _flat(text.split("\nPREREQUISITES", 1)[1].split("\nPROCEDURE\n", 1)[0])
    assert "Free space for the restores, in the home folder." in need
    assert "three times the disc's size on drive C:" in need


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
    and no time, and said how to move the copies off drive C: only under
    "ITEMS NOT RESTORED".  The folder to move is the tools folder: the
    Resume file knows it, and does not know LCSAS_PACK_CACHE_DIR."""
    text = (RECOVERY_DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    assert text.count("\nHOW LONG AND HOW MUCH SPACE\n") == 1
    section = text.split("\nHOW LONG AND HOW MUCH SPACE\n", 1)[1].split("\n\u2500")[0]
    assert "you put each data disc in about once" in _flat(section)
    assert "minutes" in section
    assert "        set LCSAS_TOOLS_DIR=E:" in section
    assert "LCSAS_PACK_CACHE_DIR" not in section
    script = (REPO_ROOT / "recovery" / "scripts" / "restore.bat").read_text(
        encoding="utf-8")
    assert 'set "LCSAS_PACK_CACHE_DIR=%TOOLS%\\pack-cache"' in script
    assert 'echo set "TOOLS=!LN_TOOLS!"' in script
    save = script.split("\n:save_resume\n", 1)[1].split("\n:resume_unsaved\n", 1)[0]
    assert "PACK_CACHE" not in save
    later = text.split("set LCSAS_PACK_CACHE_DIR=E:", 1)[1].split("\n\u2500")[0]
    assert '"Resume LCSAS restore.bat" does not remember that folder.' in later
    need = text.split("You DO need:", 1)[1].split("QUICK START", 1)[0]
    assert "HOW LONG AND HOW MUCH SPACE" in need


@pytest.mark.parametrize("page", [
    "TIERS.txt", "ENV_VARS.txt", "BOOT.txt", "README.txt"])
def test_the_reference_pages_say_only_what_is_true_now(page: str) -> None:
    """#1226 (restore-sh-14): a reader of a disc cannot look up an issue
    number, a release candidate or a phase, and has no use for what a
    release changed.  These pages were full of all three."""
    text = (RECOVERY_DOCS / page).read_text(encoding="utf-8")
    found = [f"{n}: {line.strip()}"
             for n, line in enumerate(text.splitlines(), 1)
             if re.search(r"#\d+|\brc\d+\b|\bPhase \d|ALREADY-BURNED"
                          r"|\bPHASE STATUS\b|HISTORICAL NOTE|^\s+Since: ", line)]
    assert not found, "\n".join(found)


def test_readme_lists_the_guides_and_the_sources() -> None:
    """The README left out two of the three programs (docs sweep, doc-9)
    and named a source file io that is called lcsas_io."""
    text = (RECOVERY_DOCS / "README.txt").read_text(encoding="utf-8")
    for guide in RECOVERY_DOCS.glob("*.txt"):
        if guide.name not in ("README.txt", "SANITIZER_SUPPRESSIONS.txt"):
            assert re.search(rf"(?m)^  {re.escape(guide.name)}\b", text), guide.name
    layout = text.split("\nSOURCE LAYOUT\n", 1)[1].split("\n  scripts/", 1)[0]
    parts = re.split(r"(?m)^  src/(\S+)/ ", layout)[1:]
    listed = dict(zip(parts[::2], parts[1::2], strict=True))
    source = REPO_ROOT / "recovery" / "src"
    assert sorted(listed) == sorted(p.name for p in source.iterdir() if p.is_dir())
    for name, rows in listed.items():
        named = {word for row in re.findall(r"(?m)^    (\S.*?) +-- ", rows)
                 for word in row.split(", ")}
        assert named == {p.stem for p in (source / name).glob("*.c")}, name
