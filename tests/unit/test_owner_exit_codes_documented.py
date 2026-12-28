"""#969: the owner CLI's exit codes are stated in one table of the docs.

``docs/guides/occasional-tasks.md`` ("The `lcsas` exit codes") lists
them.  Every literal code a handler in ``src/lcsas/cli/`` returns, and
every ``EXIT_*`` constant there, must have a row in that table, so a new
code cannot appear without it.  ``lcsas --help`` ends with the same list
(#1221).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI = REPO_ROOT / "src" / "lcsas" / "cli"
DOC = REPO_ROOT / "docs" / "guides" / "occasional-tasks.md"
HEADING = "### The `lcsas` exit codes"


def _codes_in_cli() -> set[int]:
    codes: set[int] = set()
    for path in CLI.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) \
                    and type(node.value.value) is int:
                codes.add(node.value.value)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                    and type(node.value.value) is int and any(
                        isinstance(t, ast.Name) and t.id.startswith("EXIT_")
                        for t in node.targets):
                codes.add(node.value.value)
    return codes


def _documented() -> set[int]:
    text = DOC.read_text(encoding="utf-8")
    assert text.count(HEADING) == 1, f"{DOC.name} has no single [{HEADING}]"
    body = text.split(HEADING, 1)[1].split("\n### ", 1)[0]
    rows = re.findall(r"^\| (\d+) \| \S", body, re.MULTILINE)
    assert rows, f"no table of exit codes under [{HEADING}]"
    return {int(n) for n in rows}


def test_every_cli_exit_code_is_documented() -> None:
    found = _codes_in_cli()
    assert {0, 1, 2, 75, 130, 141} <= found, f"the scan is broken: {found}"
    missing = sorted(found - _documented())
    assert not missing, (
        f"src/lcsas/cli returns exit code(s) {missing} that the table under "
        f"[{HEADING}] in {DOC.name} does not name")


def test_the_help_lists_the_same_codes() -> None:
    from lcsas.cli.main import build_parser

    text = build_parser().format_help().split("\nexit codes:\n", 1)[1]
    listed = {int(n) for n in re.findall(r"^  (\d+) +\S", text, re.MULTILINE)}
    assert listed == _documented()


def test_troubleshooting_is_for_a_restore_only() -> None:
    """#1224 (owner-docs-11): the heir's page mixed in the owner's
    commands, commit hashes and the history of old builds."""
    heir = (REPO_ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    for heading in ("lock: held by", "exit codes", "exits 75", "is damaged:"):
        assert not re.search(rf"^## .*{re.escape(heading)}", heir, re.MULTILINE), heading
        assert re.search(rf"^### .*{re.escape(heading)}",
                         DOC.read_text(encoding="utf-8"), re.MULTILINE), heading
    assert not re.search(r"commit `[0-9a-f]{7}|MAX_TURNS|file an issue|\brc\d", heir)
    # RESTORE.txt sends the reader to this heading.
    assert "\n## Manual pack assembly (last-resort tier-3 fallback)\n" in heir
