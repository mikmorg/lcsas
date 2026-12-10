"""#969: the owner CLI's exit codes are stated in one line of the docs.

``docs/TROUBLESHOOTING.md`` ("The owner's `lcsas` exit codes") lists
them.  Every literal code a handler in ``src/lcsas/cli/`` returns, and
every ``EXIT_*`` constant there, must be in that line, so a new code
cannot appear without it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI = REPO_ROOT / "src" / "lcsas" / "cli"
DOC = REPO_ROOT / "docs" / "TROUBLESHOOTING.md"
HEADING = "## The owner's `lcsas` exit codes"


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
    body = text.split(HEADING, 1)[1].split("\n---", 1)[0]
    line = next(ln for ln in body.splitlines() if ln.startswith("`lcsas` exits"))
    return {int(n) for n in re.findall(r"\b(\d+)\b", line)}


def test_every_cli_exit_code_is_documented() -> None:
    found = _codes_in_cli()
    assert {0, 1, 2, 75, 130, 141} <= found, f"the scan is broken: {found}"
    missing = sorted(found - _documented())
    assert not missing, (
        f"src/lcsas/cli returns exit code(s) {missing} that the line under "
        f"[{HEADING}] in docs/TROUBLESHOOTING.md does not name")
