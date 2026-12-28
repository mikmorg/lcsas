"""#1098 item 5: staging production media needs dvdisaster, and the docs say so.

``select_ecc_runner``'s docstring (and the stage-and-burn guide) said the
burn pipeline was "dvdisaster-free", falling back to ``lcsas-ecc``.  It
is not: every command that builds a ``BurnOrchestrator`` passes a
``SubprocessDVDisasterRunner`` and the stage's tool pre-flight refuses a
missing dvdisaster (``test_stage_tool_versions.py``).  The behaviour is
right (the RS03 ECC on every disc comes from dvdisaster); the text was
fixed.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_COMMANDS = ("stage", "burn", "consolidate")


def _called_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.func.id for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


@pytest.mark.parametrize("command", _COMMANDS)
def test_every_staging_command_uses_dvdisaster(command):
    names = _called_names(_ROOT / "src/lcsas/cli/commands" / f"{command}.py")
    assert "BurnOrchestrator" in names
    assert "SubprocessDVDisasterRunner" in names
    assert "select_ecc_runner" not in names


def test_clean_and_abort_need_no_disc_tools():
    """#1228: ``session abort`` and ``stage --clean`` made a whole
    ``BurnOrchestrator`` with an xorriso and a dvdisaster runner, to
    delete catalog rows and files."""
    session = _called_names(_ROOT / "src/lcsas/cli/commands/session.py")
    assert "SessionCleaner" in session
    assert not session & {"BurnOrchestrator", "SubprocessXorrisoRunner",
                          "SubprocessDVDisasterRunner"}
    tree = ast.parse(
        (_ROOT / "src/lcsas/burn/clean.py").read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)}
    assert "lcsas.db.lifecycle" in imported
    assert not imported & {"lcsas.burn.orchestrator", "lcsas.iso.xorriso",
                           "lcsas.ecc.dvdisaster"}


@pytest.mark.parametrize("doc", [
    "src/lcsas/ecc/dvdisaster.py",
    "docs/workflows/stage-and-burn.md",
])
def test_no_doc_calls_the_burn_pipeline_dvdisaster_free(doc):
    text = " ".join((_ROOT / doc).read_text(encoding="utf-8").split())
    claims = re.findall(
        r"(?:pipeline (?:is|can run) dvdisaster-free"
        r"|dvdisaster-free fallback)", text)
    assert claims == []
