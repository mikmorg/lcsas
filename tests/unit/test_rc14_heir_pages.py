"""rc14 (#1029 item 3, #969): the pages the heir is sent to.

- #1029 item 3: they say "META disc", as the scripts and the cards do
  (CONTEXT.md), not "meta disc".
- #969: ``ENV_VARS.txt`` marks the variables a restore never needs (test
  only, internal), and the quick reference of knobs you may set leaves
  them out; #1226: a variable only a developer sets is described in
  tests/recovery_hardening/README.md, not on the disc; ``restore_auto.sh`` says that it serves an
  archive whose backup sets share one password.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY_DOCS = REPO_ROOT / "recovery" / "docs"
DOCS = REPO_ROOT / "docs"
ENV_VARS = RECOVERY_DOCS / "ENV_VARS.txt"

#: The pages #1029 named, and the others on the META disc an heir may
#: be sent to.  docs/history, docs/adr and docs/development are records.
HEIR_PAGES = (
    *sorted(RECOVERY_DOCS.glob("*.txt")),
    *sorted(DOCS.glob("*.md")),
    *sorted(DOCS.glob("*.txt")),
    *sorted((DOCS / "guides").glob("*.md")),
    *sorted((DOCS / "workflows").glob("*.md")),
)
_LOWER = re.compile(r"(?<![\w`/\-.])[Mm]eta\s+discs?(?![\w\-`])")


@pytest.mark.parametrize("page", HEIR_PAGES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_pages_say_meta_disc_in_capitals(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    found = [" ".join(m.group(0).split()) for m in _LOWER.finditer(text)]
    assert not found, f"{page.name}: {found}"


def test_the_named_pages_are_among_them() -> None:
    names = {p.name for p in HEIR_PAGES}
    for name in ("DISC_CONFIDENTIALITY.md", "RECOVERY_GUIDE.md", "TIERS.txt",
                 "ENV_VARS.txt", "FORMAT.txt", "TROUBLESHOOTING.md"):
        assert name in names


#: #969's list, and the two test seams it found undocumented.
NOT_FOR_A_RESTORE = {
    "LCSAS_INTERACTIVE": "tests",
    "LCSAS_NO_RELOCATE": "tests",
    "LCSAS_ALLOW_NO_PACK_SEARCH": "tests",
}
#: No restore program reads these (#1226): described for developers in
#: the hardening tests' README, and nowhere on the META disc.
DEVELOPER_ONLY = ("LCSAS_BLIND_ACK_COST", "LCSAS_RECOVERY_CACHE",
                  "LCSAS_OPTIONAL_ARCHES")
DEVELOPER_PAGE = REPO_ROOT / "tests" / "recovery_hardening" / "README.md"
INTERNAL = ("LCSAS_RELOCATED", "LCSAS_RESUME", "LCSAS_ANOTHER_PASS",
            "LCSAS_META_IMAGE",
            "LCSAS_PROC_MOUNTS", "LCSAS_SHELL_TRACE")


def _entry(text: str, name: str) -> str:
    """The entry headed by *name* alone on its line, up to the next."""
    m = re.search(rf"^{name}\n((?:  .*\n|\n)+?)(?=^\S)", text, re.MULTILINE)
    assert m, f"no entry for {name}"
    return m.group(1)


def _section(text: str, heading: str) -> str:
    """From *heading* to the rule line after the one under it."""
    start = text.index(heading)
    rules = [m.start() for m in re.finditer(r"^─{40,}$", text, re.MULTILINE)
             if m.start() > start]
    return text[start:rules[1]] if len(rules) > 1 else text[start:]


def test_env_vars_marks_what_a_restore_never_needs() -> None:
    text = ENV_VARS.read_text(encoding="utf-8")
    for name, who in NOT_FOR_A_RESTORE.items():
        assert f"  Only for: {who}" in _entry(text, name), name
    internal = text[text.index("INTERNAL VARIABLES (DO NOT SET)"):]
    for name in INTERNAL:
        assert re.search(rf"^{name}\n", internal, re.MULTILINE), name
        assert "do not set manually" in " ".join(_entry(internal, name).split()), name
    # The list near the top names every one of them.
    top = _section(text, "TEST-ONLY AND INTERNAL VARIABLES")
    for name in (*NOT_FOR_A_RESTORE, *INTERNAL):
        assert name in top, name


def test_env_vars_quick_reference_of_knobs_leaves_them_out() -> None:
    text = ENV_VARS.read_text(encoding="utf-8")
    knobs = _section(text, "QUICK REFERENCE (knobs you may set)")
    rest = _section(text, "QUICK REFERENCE (test-only variables")
    for name in NOT_FOR_A_RESTORE:
        assert not re.search(rf"^{name}\s", knobs, re.MULTILINE), name
        assert re.search(rf"^{name}\s", rest, re.MULTILINE), name


def test_developer_variables_are_described_off_the_disc() -> None:
    """#1226: the heir's page spent two sections on them, and called the
    list in LCSAS_OPTIONAL_ARCHES space-separated; the test that reads it
    splits on commas."""
    heir = ENV_VARS.read_text(encoding="utf-8")
    page = DEVELOPER_PAGE.read_text(encoding="utf-8")
    rows = {m.group(1): m.group(0) for m in re.finditer(
        r"^\| `(LCSAS_\w+)` \|.*$", page, re.MULTILINE)}
    for name in DEVELOPER_ONLY:
        assert name not in heir, name
        assert name in rows, name
    assert "tests/recovery_hardening/README.md" in heir
    assert "comma-separated" in rows["LCSAS_OPTIONAL_ARCHES"]
    reader = (REPO_ROOT / "tests" / "recovery_hardening"
              / "test_meta_bundling_completeness.py").read_text(encoding="utf-8")
    assert 'os.environ.get("LCSAS_OPTIONAL_ARCHES", "").split(",")' in reader


def test_restore_auto_says_it_serves_one_password_archives() -> None:
    head = (REPO_ROOT / "recovery" / "scripts" / "restore_auto.sh").read_text(
        encoding="utf-8").split("\n\n# Where it looks")[0]
    flat = " ".join(head.replace("#", " ").split())
    assert "ONE PASSWORD FOR EVERY SET" in flat
    assert ("On a terminal, restore.sh asks for the password or the share cards of a "
            "set the file does not open. Without a terminal, a set with a password "
            "of its own stops with exit 77") in flat
