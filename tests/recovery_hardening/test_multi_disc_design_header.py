"""Static guard: MULTI_DISC_DESIGN.txt says what a restore does now.

The page was a design from before the disc swaps were built.  It began
with a banner that called it "intended future UX, not current behavior"
(#110), and then mixed old sketches, dropped plans (a disc_index.txt that
is on no disc) and notes on what each release changed.  The design is now
a dated record in docs/development/recovery/history/, and this page
describes the current behaviour only.
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCS = REPO_ROOT / "recovery" / "docs"
_TEXT = (_DOCS / "MULTI_DISC_DESIGN.txt").read_text(encoding="utf-8")
_FLAT = " ".join(_TEXT.split())


def test_page_describes_the_programs_as_they_are():
    assert "DESIGN DOCUMENT" not in _TEXT
    assert "It describes what the restore scripts and programs do now" in _FLAT
    for plan in ("disc_index.txt", ".lcsas_volume_info", "EFFORT ESTIMATE",
                 "NOT BUILT", "INTENDED DESIGN"):
        assert plan not in _TEXT, plan


def test_page_has_no_release_or_issue_notes():
    found = re.findall(r"\brc\d+\b|#\d{2,}|\bPhase \d+", _TEXT)
    assert not found, found


def test_page_sends_the_reader_to_the_guides():
    for guide in ("RESTORE.txt", "RESTORE_WINDOWS.txt", "ENV_VARS.txt"):
        assert guide in _TEXT, guide


def test_page_names_the_pack_cache_and_the_tools_folder_rule():
    assert "LCSAS_PACK_CACHE_DIR" in _TEXT
    assert ('After exit 4 it stays only when a data disc was not there '
            '("pack not found" in RESTORE_FAILURES.txt).') in _FLAT


def test_every_name_in_the_code_comments_is_there():
    """main.c and disc_locator.c send a programmer here; main.c names the
    heading."""
    source = REPO_ROOT / "recovery" / "src" / "lcsas-restore"
    main_c = (source / "main.c").read_text(encoding="utf-8")
    heading = re.search(r'MULTI_DISC_DESIGN\.txt §"([^"]+)"', main_c)
    assert heading, "main.c no longer names a heading of this page"
    assert f"\n{heading.group(1)}\n" in _TEXT
    # The default mount parents, as main.c has them.
    table = main_c.split("DEFAULT_MOUNT_PARENTS[] = {", 1)[1].split("};", 1)[0]
    parents = [path + ("$USER" if user == "1" else "")
               for path, user in re.findall(r'\{ "([^"]+)", ([01]) \}', table)]
    assert len(parents) == 6
    section = _FLAT.split(heading.group(1), 1)[1]
    listed = section.split("The default is ", 1)[1].split(". ", 1)[0]
    assert re.findall(r"/[\w/$]+", listed) == parents
