"""docs/architecture.md, "Supported Media Types", names every media type
with its capacity and the share kept free (#1224, owner-docs-9): it left
out CD700 and MDISC50."""

from __future__ import annotations

import re
from pathlib import Path

from lcsas.config.media import MediaType

DOC = Path(__file__).resolve().parents[2] / "docs" / "architecture.md"


def test_the_media_table_names_every_media_type() -> None:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("\n### Supported Media Types\n")
    section = text[start:text.index("\n---\n", start)]
    rows = {name: (int(size) * (10**9 if unit == "GB" else 10**6), int(pct))
            for name, size, unit, pct in re.findall(
                r"^\| `(\w+)` \|[^|]*\| (\d+) (GB|MB) \| (\d+)% \|", section, re.M)}
    assert set(rows) == {m.name for m in MediaType}
    for media in MediaType:
        size, pct = rows[media.name]
        assert abs(size - media.capacity_bytes) < 0.05 * media.capacity_bytes, media
        assert pct == media.ecc_overhead_pct, media


def test_the_sections_are_numbered_in_order() -> None:
    """"8.9" was followed by "9.10", with no section 9."""
    numbers = [tuple(int(n) for n in m.split("."))
               for m in re.findall(r"^## (\d+(?:\.\d+)?)\b",
                                   DOC.read_text(encoding="utf-8"), re.M)]
    assert numbers == sorted(numbers)
    assert {n[0] for n in numbers} == set(range(1, numbers[-1][0] + 1))
    assert (9,) in numbers and (9, 10) not in numbers
