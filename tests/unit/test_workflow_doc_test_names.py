"""docs/workflows and its index keep up with the code (#1226 cli-ux-15;
docs sweep, doc-3).

- A page that says "covered by test_x" must name a test that exists: some
  named tests that were renamed or never written.
- Every command has a row in docs/WORKFLOWS.md: the index once left out
  ``catalog backup`` and the ``disc`` commands.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from lcsas.cli.parser import build_parser

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / "docs" / "workflows"
INDEX = REPO_ROOT / "docs" / "WORKFLOWS.md"
TEST_TREES = (REPO_ROOT / "tests", REPO_ROOT / "recovery" / "tests")

_NAME = re.compile(r"\b(test_\w+|Test[A-Z]\w+)(\*?)")


def _test_names() -> set[str]:
    """Every test function, test class and test file."""
    names: set[str] = set()
    for tree in TEST_TREES:
        for path in tree.rglob("test_*"):
            names.add(path.stem)
            if path.suffix == ".py":
                names.update(re.findall(
                    r"^\s*(?:async )?(?:def|class) ([Tt]est\w+)",
                    path.read_text(encoding="utf-8"), re.MULTILINE))
    return names


def test_every_test_the_workflow_pages_name_exists() -> None:
    have = _test_names()
    assert len(have) > 1000, "the scan of the tests is broken"
    seen = 0
    bad = []
    for page in sorted(WORKFLOWS.glob("*.md")):
        for n, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1):
            for name, star in _NAME.findall(line):
                seen += 1
                found = (any(h.startswith(name) for h in have) if star
                         else name in have)
                if not found:
                    bad.append(f"{page.name}:{n}: {name}{star}")
    assert seen > 100, "the scan of the pages is broken"
    assert not bad, "no such test:\n" + "\n".join(bad)


def _leaf_commands() -> list[str]:
    leaves: list[str] = []

    def walk(parser: argparse.ArgumentParser, words: list[str]) -> None:
        subs = [a for a in parser._actions
                if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            leaves.append(" ".join(words))
        for action in subs:
            for name, child in action.choices.items():
                walk(child, [*words, name])

    walk(build_parser(), [])
    return leaves


def _indexed_commands() -> set[str]:
    """The commands in the index's rows; ``repo add/list`` is two."""
    named: set[str] = set()
    for line in INDEX.read_text(encoding="utf-8").splitlines():
        if not (line.startswith("| ") and "](workflows/" in line):
            continue
        for code in re.findall(r"`([a-z][a-z /-]*)`", line):
            *group, last = code.split(" ")
            named.update(" ".join([*group, leaf]) for leaf in last.split("/"))
    return named


def test_the_index_names_every_command() -> None:
    leaves = _leaf_commands()
    assert "catalog backup" in leaves and "scan" in leaves
    missing = sorted(set(leaves) - _indexed_commands())
    assert not missing, f"docs/WORKFLOWS.md has no row that names: {missing}"
