"""The re-verification schedules have one home (Q21).

``docs/guides/occasional-tasks.md`` ("The monthly and yearly checks") has
the owner schedule (#1224), and ``docs/workflows/verify-and-audit.md``
("Re-verification schedules") the long-term one and a pointer to the
owner's.  Every disc carries the long-term schedule in DISC_CARE.txt
(``HolographicInjector.write_disc_care``), so the two texts must say the
same thing.  The READINESS checklist follows the owner schedule.

No disc is re-burned because of its age, whatever the media type: data
is re-burned onto fresh discs after a read error, never just because a
disc is old (owner decision 2026-10-31).

These tests fail if DISC_CARE.txt and the doc drift apart, if either
of them tells anyone to re-burn on a time interval or loses the
re-burn-after-a-read-error rule, if the checklist goes back to a
schedule of its own, or if a link to one of the schedule sections
stops matching a heading (the link-integrity test strips ``#anchors``,
so it would not notice).
"""

from __future__ import annotations

import re
from pathlib import Path

from lcsas.staging.metadata import HolographicInjector

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_DOC = REPO_ROOT / "docs" / "workflows" / "verify-and-audit.md"
OWNER_DOC = REPO_ROOT / "docs" / "guides" / "occasional-tasks.md"
CHECKLIST = REPO_ROOT / "docs" / "development" / "recovery" / "READINESS_CHECKLIST.txt"


def _squash(text: str) -> str:
    """Collapse whitespace runs so line wrapping and spacing do not matter."""
    return " ".join(text.split())


def _doc_long_term_bullets() -> list[str]:
    """The bullet list right under '### Long-term schedule' in the doc."""
    text = VERIFY_DOC.read_text(encoding="utf-8")
    start = text.index("\n### Long-term schedule\n")
    bullets: list[str] = []
    for line in text[start:].splitlines()[2:]:
        if line.startswith("- "):
            bullets.append(line[2:])
        elif bullets:
            break  # first non-bullet line after the list ends it
    return [_squash(b.replace("**", "")) for b in bullets]


def _disc_care_bullets(tmp_path: Path) -> list[str]:
    """The schedule bullets under PERIODIC VERIFICATION in DISC_CARE.txt."""
    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_disc_care(None)
    text = (root / "DISC_CARE.txt").read_text(encoding="utf-8")
    # The section header, not the "(see PERIODIC VERIFICATION)" mention.
    section = text[text.index("PERIODIC VERIFICATION\n---"):]
    bullets: list[str] = []
    for line in section.splitlines():
        if line.startswith("  - "):
            bullets.append(line[4:])
        elif bullets and line.startswith("    ") and line.strip():
            bullets[-1] += " " + line.strip()  # wrapped continuation
        elif bullets:
            break  # the blank line after the list ends it
    return [_squash(b) for b in bullets]


def test_disc_care_carries_the_long_term_schedule(tmp_path: Path) -> None:
    doc = _doc_long_term_bullets()
    disc = _disc_care_bullets(tmp_path)
    assert len(doc) == 3, f"expected 3 long-term schedule bullets, got {doc}"
    assert disc == doc, (
        "DISC_CARE.txt's PERIODIC VERIFICATION lines must say exactly what "
        "the 'Long-term schedule' in docs/workflows/verify-and-audit.md "
        f"says.\n  doc:  {doc}\n  disc: {disc}"
    )


# "re-burn", "reburn", "re burn".
_REBURN = re.compile(r"\bre-?\s?burn", re.IGNORECASE)
# A time interval: "5-10 years", "ten years", "five to ten years",
# "every few years", "18 months", "every 2 years", "yearly", "a decade".
_NUMBER_WORD = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|fifteen|twenty|thirty|forty|fifty|hundred|few|several)"
)
_INTERVAL = re.compile(
    r"\b\d+(?:\s*-\s*\d+)?\s+(?:years?|months?)\b"
    rf"|\b{_NUMBER_WORD}(?:(?:\s*-\s*|\s+(?:to|or)\s+){_NUMBER_WORD})?"
    r"\s+(?:years?|months?)\b"
    r"|\byearly\b|\bannually\b"
    r"|\b(?:once|every|each)\s+(?:a\s+)?year\b|\bdecades?\b",
    re.IGNORECASE,
)


def _sentences(section: str) -> list[str]:
    """A section's sentences; each bullet starts a new one."""
    parts = re.split(r"\n\s*-\s+|(?<=[.!?])\s+", section.replace("**", ""))
    return [_squash(p) for p in parts if p.strip()]


def _doc_schedules_section() -> str:
    """'## Re-verification schedules' in the doc, both schedules."""
    text = VERIFY_DOC.read_text(encoding="utf-8")
    start = text.index("\n## Re-verification schedules\n")
    return text[start:text.index("\n---\n", start)]


def _disc_care_text(tmp_path: Path) -> str:
    """All of DISC_CARE.txt, not only PERIODIC VERIFICATION.

    MEDIA LONGEVITY talks about re-burning too (it once rested
    durability on a "re-burn cadence"), so the whole file is scanned.
    """
    root = tmp_path / "whole"
    root.mkdir()
    HolographicInjector(root).write_disc_care(None)
    return (root / "DISC_CARE.txt").read_text(encoding="utf-8")


def test_no_disc_is_reburned_on_a_time_interval(tmp_path: Path) -> None:
    """Re-burn after a read error, never just by age (2026-10-31)."""
    texts = {
        "verify-and-audit.md": (
            _doc_long_term_bullets(), _doc_schedules_section(),
        ),
        "DISC_CARE.txt": (
            _disc_care_bullets(tmp_path), _disc_care_text(tmp_path),
        ),
    }
    for name, (bullets, section) in texts.items():
        on_a_timer = [
            s for s in [*bullets, *_sentences(section)]
            if _REBURN.search(s) and _INTERVAL.search(s)
        ]
        assert not on_a_timer, (
            f"{name} tells the reader to re-burn on a time interval; no "
            f"disc is re-burned because of its age: {on_a_timer}"
        )
        reburn = [b for b in bullets if _REBURN.search(b)]
        assert len(reburn) == 1 and reburn[0].startswith(
            "After ANY read error: re-burn",
        ), (
            f"{name}: the long-term schedule must keep exactly one re-burn "
            f"bullet, the 'After ANY read error' one: {bullets}"
        )
        assert not any("Even M-DISC ages" in b for b in bullets), bullets


def _owner_schedule() -> str:
    text = OWNER_DOC.read_text(encoding="utf-8")
    start = text.index("\n## The monthly and yearly checks\n")
    return text[start:text.index("\n## ", start + 1)]


def test_the_owner_schedule_is_whole_in_the_owner_guide() -> None:
    """#1224 (owner-docs-4), #1226 (cli-ux-15): it was split over two
    pages with different commands."""
    text = _owner_schedule()
    for heading in ("Every month: read some discs back",
                    "Every month: a test restore",
                    "Every year: check the cards and the META disc",
                    "Every year: the drill", "When the server has no drive"):
        assert f"\n### {heading}\n" in text, heading
    flat = _squash(text)
    assert "At once after any read error" in flat
    assert "that lists only the overdue ones" in flat
    assert "`verify_days = 1095`" in flat
    on_a_timer = [s for s in _sentences(text)
                  if _REBURN.search(s) and _INTERVAL.search(s)]
    assert not on_a_timer, on_a_timer
    # The maintainer's page keeps the heading and gives no second copy.
    pointer = _doc_schedules_section()
    pointer = pointer[pointer.index("\n### Owner schedule\n"):
                      pointer.index("\n### Long-term schedule\n")]
    assert "occasional-tasks.md#the-monthly-and-yearly-checks" in pointer
    assert "occasional-tasks.md#when-the-server-has-no-drive" in pointer
    assert "```" not in pointer


def test_checklist_follows_the_owner_schedule() -> None:
    text = CHECKLIST.read_text(encoding="utf-8")
    assert "docs/guides/occasional-tasks.md" in text
    assert "docs/workflows/verify-and-audit.md" in text
    item = text[text.index("[ ] DISC READABILITY SCAN"):]
    item = item[: item.index("[ ] OFFSITE COPY CHECK")]
    how_often = _squash(item[item.index("HOW OFTEN:"):])
    assert how_often == (
        "HOW OFTEN: monthly, a twelfth of the discs, so that every disc "
        "is read once a year. Re-burn at once after any read error."
    ), f"the disc readability scan must follow the owner schedule: {how_often!r}"
    assert "Disc readability scan           Monthly, a twelfth of the discs" in text


def _github_slug(heading: str) -> str:
    slug = heading.strip().lower()
    slug = re.sub(r"[^\w\- ]", "", slug)
    return slug.replace(" ", "-")


def test_links_to_the_schedule_sections_resolve() -> None:
    headings = re.findall(
        r"^#{1,6} (.+)$", VERIFY_DOC.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    slugs = {_github_slug(h) for h in headings}
    for name in ("re-verification-schedules", "owner-schedule",
                 "long-term-schedule"):
        assert name in slugs, f"verify-and-audit.md lost the #{name} heading"

    sources = [REPO_ROOT / "README.md", *(REPO_ROOT / "docs").rglob("*.md")]
    found = 0
    for src in sources:
        for anchor in re.findall(
            r"verify-and-audit\.md#([\w-]+)", src.read_text(encoding="utf-8"),
        ):
            found += 1
            assert anchor in slugs, (
                f"{src.relative_to(REPO_ROOT)} links to "
                f"verify-and-audit.md#{anchor}, which matches no heading"
            )
    assert found > 0, "no links to verify-and-audit.md sections were found"
