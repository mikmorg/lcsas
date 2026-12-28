"""No page gives restic's scrypt cost as the one of an LCSAS repository.

CRYPTO.txt, FORMAT.txt and others said N=2^15 (32 MiB), while rustic, which
writes the repositories, records N=2^17 (128 MiB) in every key file
(#1226).  Somebody who writes a reader from such a page could not open a
backup.  tests/integration/test_kdf_params_documented.py checks the number
against the real rustic.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTIC_COST = re.compile(r"\b32768\b|2\^15|\b32 MiB")
RUSTIC_COST = re.compile(r"\b131072\b|2\^17|\b128 MiB")
#: Lines around one that names restic's cost that must name rustic's.
NEAR = 4


def _pages() -> list[Path]:
    found = [REPO_ROOT / "README.md",
             REPO_ROOT / "recovery" / "specs" / "restic-format.md",
             *(REPO_ROOT / "recovery" / "docs").iterdir(),
             *(REPO_ROOT / "src" / "lcsas" / "staging" / "assets").iterdir(),
             *(REPO_ROOT / "docs").rglob("*.md")]
    return [p for p in found if p.suffix in (".md", ".txt")
            and "history" not in p.parts
            and "scrypt" in p.read_text(encoding="utf-8")]


def test_restics_scrypt_cost_is_never_given_alone() -> None:
    pages = _pages()
    assert REPO_ROOT / "recovery" / "docs" / "CRYPTO.txt" in pages
    alone = []
    for page in pages:
        lines = page.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            near = "\n".join(lines[max(0, i - NEAR):i + NEAR + 1])
            if RESTIC_COST.search(line) and not RUSTIC_COST.search(near):
                alone.append(f"{page.relative_to(REPO_ROOT)}:{i + 1}: {line}")
    assert not alone, "restic's cost without rustic's:\n" + "\n".join(alone)


def test_the_cipher_diagram_takes_the_cost_from_the_key_file() -> None:
    text = (REPO_ROOT / "recovery" / "docs" / "CRYPTO.txt").read_text(
        encoding="utf-8")
    assert "scrypt(N, r, p from the key file, dklen=64)" in text
    assert "rustic 0.11" in text
