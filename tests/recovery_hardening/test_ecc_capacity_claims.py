"""Hardening test: what the docs say a disc's ECC can repair is true.

The heir and owner docs once claimed that RS03 "restores up to ~30% of
unreadable sectors", then "13-15%" of them as a "conservative floor"
(FMT-06).  Both are too much: RS03 repairs, in each group of 255 sectors,
as many lost ones as the group has parity sectors ("roots"), and a full
Blu-ray volume has 30 of 255, 11.8% (#1224).  A figure that is too high
shapes decisions made under stress (an heir puts off a new image, or a
re-burn, believing in a margin that is not there).

These tests tie the documented figure to the code that lays a disc out:
when the usable share of a medium, or the pad rule, changes, the docs must
change too.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lcsas.config.media import MediaType
from lcsas.ecc.dvdisaster import RS03_PAD_BELOW_ROOTS, rs03_roots

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_TXT = REPO_ROOT / "recovery" / "docs" / "RESTORE.txt"
READINESS_TXT = REPO_ROOT / "docs" / "development" / "recovery" / "READINESS_CHECKLIST.txt"
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"

#: What a full Blu-ray volume can lose in each group of 255 sectors, as
#: the docs state it.
STATED_ROOTS = 30
STATED_PCT = 12

_BLU_RAY = [m for m in MediaType if not m.is_test and m is not MediaType.CD700]


def _text(path: Path) -> str:
    """The file's words, whatever its line breaks."""
    return " ".join(path.read_text(encoding="utf-8").split())


def _claiming_files() -> list[Path]:
    files = sorted((REPO_ROOT / "recovery" / "docs").glob("*.txt"))
    assert RESTORE_TXT in files
    return [*files, READINESS_TXT, RESTORE_SH]


@pytest.mark.parametrize("media", _BLU_RAY, ids=lambda m: m.name)
def test_a_full_volume_has_the_stated_parity(media: MediaType) -> None:
    assert rs03_roots(media.usable_bytes) == STATED_ROOTS
    assert round(STATED_ROOTS / 255 * 100) == STATED_PCT


def test_a_part_filled_disc_has_no_less() -> None:
    """The docs say "more on a part-filled one": stage pads for it."""
    assert RS03_PAD_BELOW_ROOTS == STATED_ROOTS


@pytest.mark.parametrize("path", _claiming_files(), ids=lambda p: p.name)
def test_no_overstated_repair_figure(path: Path) -> None:
    text = _text(path)
    for wrong in (r"13 ?- ?15 ?%", r"~ ?15 ?%", r"configured redundancy",
                  r"default 15% redundancy", r"conservative floor"):
        assert not re.search(wrong, text), (
            f"{path.name} says {wrong!r}: a full disc can lose at most "
            f"{STATED_ROOTS} of every 255 sectors, about {STATED_PCT}% (#1224)")


@pytest.mark.parametrize("path", [RESTORE_TXT, READINESS_TXT],
                         ids=lambda p: p.name)
def test_no_inflated_30pct_claim(path: Path) -> None:
    """The first wrong figure must not come back (FMT-06)."""
    assert "30%" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", [RESTORE_TXT, READINESS_TXT],
                         ids=lambda p: p.name)
def test_the_figure_and_where_to_read_it(path: Path) -> None:
    text = _text(path)
    assert f"about {STATED_PCT}%" in text
    assert re.search(rf"\b{STATED_ROOTS} of (?:its|the) 255 sectors", text)
    # The number for one disc: "nroots", never the "redundancy" line,
    # which is a share of the data only (13.4% on a full disc).
    assert re.search(r'lcsas-ecc info IMAGE(?:" prints the number [^.]*| and '
                     r'read its line )"nroots"', text)


@pytest.mark.parametrize("name", [
    "recovery/docs/RESTORE.txt", "recovery/docs/RESTORE_WINDOWS.txt",
    "recovery/docs/TIERS.txt", "recovery/scripts/restore.sh",
])
def test_every_short_mention_says_the_same(name: str) -> None:
    assert (f"about {STATED_PCT}% of a full disc, more on a part-filled one"
            in _text(REPO_ROOT / name))
