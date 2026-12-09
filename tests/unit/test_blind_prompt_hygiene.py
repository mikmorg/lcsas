"""KEY-04: the docs-driven split-key blind prompt stays docs-driven.

The whole point of ``agent_prompt_split_docs.txt`` is that it names no
LCSAS command, path, or binary — the heir must derive everything from the
on-disc instructions.  If a spoon-feed token leaks back in, the gate
silently reverts to a scripted smoke (the failure mode KEY-04 fixes), so
``make gate`` enforces the prompt's hygiene here on every run.

The scripted prompt (``agent_prompt_split.txt``) is exempt — it is the
tooling smoke and is allowed to name commands.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_E2E_DIR = REPO_ROOT / "tests" / "e2e" / "cdemu_blind_restore"
_DOCS_PROMPT = _E2E_DIR / "agent_prompt_split_docs.txt"
_SCRIPTED_PROMPT = _E2E_DIR / "agent_prompt_split.txt"
_HYGIENE_PY = _E2E_DIR / "prompt_hygiene_check.py"

_spec = importlib.util.spec_from_file_location(
    "prompt_hygiene_check", _HYGIENE_PY
)
assert _spec is not None and _spec.loader is not None
_hygiene = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_hygiene)


def test_docs_prompt_exists() -> None:
    assert _DOCS_PROMPT.is_file(), f"missing docs-driven prompt: {_DOCS_PROMPT}"


def test_docs_prompt_has_no_spoonfeed_tokens() -> None:
    hits = _hygiene.check_file(str(_DOCS_PROMPT))
    assert hits == [], f"docs-driven prompt leaks spoon-feed tokens: {hits}"


@pytest.mark.parametrize("token", _hygiene.FORBIDDEN_TOKENS)
def test_each_forbidden_token_absent(token: str) -> None:
    text = _DOCS_PROMPT.read_text(encoding="utf-8").lower()
    assert token.lower() not in text


def test_mutation_bites() -> None:
    """Adding a forbidden token must make the check fail (the test bites)."""
    clean = _DOCS_PROMPT.read_text(encoding="utf-8")
    mutated = clean + "\n  sh /mnt/restore.sh ~/restored/ latest\n"
    hits = _hygiene.check_text(mutated)
    assert "restore.sh" in hits


def test_scripted_prompt_is_exempt() -> None:
    """The scripted smoke prompt is allowed to name commands — it should
    contain spoon-feed tokens, confirming the two prompts are distinct."""
    if not _SCRIPTED_PROMPT.is_file():
        pytest.skip("scripted prompt absent")
    hits = _hygiene.check_file(str(_SCRIPTED_PROMPT))
    assert hits, "scripted prompt unexpectedly has no command tokens"


def test_docs_prompt_swaps_by_hand_for_the_named_disc() -> None:
    """#917: by hand, the agent inserts the disc the prompt names.

    The prompt used to say "insert the next unused data disc from
    ~/disc-labels.txt": a walk down the label list, not the disc the box
    asks for.  Agents batched that walk into a loop over every unused
    disc (rc9: ``DATA_DISCS=( $(grep -v '^LCSAS_META$'
    ~/disc-labels.txt) )``; 2026-11-19: ``for disc in 0003 0002 0007
    0006``), inserting discs no prompt asked for, and failed the thrash
    check.  The walk belongs to swap-loop alone.
    """
    text = " ".join(_DOCS_PROMPT.read_text(encoding="utf-8").split())
    assert "next unused data disc" not in text
    assert "insert the disc its message names" in text
    assert "only the disc that prompt names" in text


def _on_disc_doc_names() -> set[str]:
    """The text files an heir reads off a disc: recovery/docs/*.txt (on
    the META disc) and the pages the META builder writes at its top."""
    names = {p.name for p in (REPO_ROOT / "recovery" / "docs").glob("*.txt")}
    builder = (REPO_ROOT / "src" / "lcsas" / "meta" / "builder.py").read_text()
    names |= set(re.findall(r'self\._output / "([A-Z_]+\.txt)"', builder))
    return names


def test_docs_prompt_names_docs_that_exist() -> None:
    """#1048: every doc the prompt names in "Read the on-disc A / B / C
    text" is one a disc carries, so a renamed or retired page shows up
    here.  (Its "README" meant README_RESTORE, which #1041 removed; the
    only README.txt left, recovery/docs/README.txt, is the C toolchain's
    build notes, so the prompt now names RESTORE.)"""
    text = " ".join(_DOCS_PROMPT.read_text(encoding="utf-8").split())
    m = re.search(r"on-disc ((?:[A-Z_]+ / )*[A-Z_]+) text", text)
    assert m is not None, "the prompt no longer names its on-disc docs"
    named = m.group(1).split(" / ")
    have = _on_disc_doc_names()
    assert {"START_HERE.txt", "PASSWORD_INFO.txt", "RESTORE.txt"} <= have
    missing = [n for n in named if f"{n}.txt" not in have]
    assert not missing, f"the prompt names docs no disc carries: {missing}"


def test_harness_names_no_retired_meta_doc() -> None:
    """#1048: README_RESTORE.md/.txt left the META disc in #1041."""
    files = [p for p in _E2E_DIR.rglob("*") if p.is_file()]
    assert files
    hits = [p.relative_to(REPO_ROOT).as_posix() for p in files
            if b"README_RESTORE" in p.read_bytes()]
    assert not hits, f"harness files still name README_RESTORE: {hits}"
