"""Hardening guard: tier-3 standalone restorer is SKIP-AND-CONTINUE.

RST-03 — the pure-Python last-resort restorer (python_reader.py,
shipped on every data disc) must tolerate a single corrupt/missing blob
instead of aborting the whole restore on the first bad byte.  For a
non-technical heir this is the worst possible failure shape: one bad
blob → 0% restored, when 99.9% of the family archive is intact.

This file holds the static guard on the docs (no optical hardware, no
slow decode): TIERS.txt documents the tolerant behaviour AND the remedy
for already-burned data discs (re-run tier 3 from a NEWER meta disc).

The behaviour itself (RESTORE_FAILURES.txt, exit 4 as tier 1, #875, and
no traceback for the heir) is proved by running the reader: in-process
in tests/unit/test_python_reader_cli.py, as a subprocess of the shipped
file in tests/unit/test_standalone_subprocess.py, and against tier 1 in
the restore contract (tests/contract/restore_contract.py).
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_TIERS_TXT = REPO_ROOT / "recovery" / "docs" / "TIERS.txt"


def test_tiers_txt_documents_tolerant_tier3() -> None:
    """TIERS.txt must document the skip-and-continue behaviour and the
    remedy for already-burned (abort-on-first-error) data discs."""
    text = _TIERS_TXT.read_text(encoding="utf-8")
    assert "RESTORE_FAILURES.txt" in text, (
        "TIERS.txt does not mention RESTORE_FAILURES.txt — the tier-3 "
        "tolerant-restore behaviour is undocumented."
    )
    # The remedy: an old data disc carries an old reader, so a restore
    # starts from the newest META disc.
    flat = " ".join(text.split())
    assert "The Python reader on a data disc is as old as that disc." in flat
    assert "always starts from the newest META disc" in flat, (
        "TIERS.txt does not document the remedy for already-burned data "
        "discs (run tier 3 from the newest META disc)."
    )
