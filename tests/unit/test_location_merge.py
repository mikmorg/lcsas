"""#1009: ``lcsas location merge FROM INTO``.

``location rename`` refuses a name that exists, and until schema v11 two
locations holding discs of the same volume could not become one: a
volume had at most one disc row at a location.  Since v11 (#969) each
disc keeps its own row, so the merge keeps the discs of both places side
by side, each with its disc number.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location, merge_location
from lcsas.db.meta_discs import list_meta_discs, record_meta_disc
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy, destroy_copy
from lcsas.db.volumes import create_volume


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    """V1 has a disc at Home and one at Shed; V2 one at Shed and a lost
    one at Shed; a META disc is at Shed."""
    staging = tmp_path / "staging"
    staging.mkdir()
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{mirror}"
staging = "{staging}"
catalog = "{db}"

[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
""")
    c = get_connection(db)
    create_all(c)
    for loc in ("Home", "Shed"):
        ensure_location(c, loc)
    create_volume(c, "V1", "u1", "BD25", 25_000_000_000, "Home", "VERIFIED")
    create_volume(c, "V2", "u2", "BD25", 25_000_000_000, "Shed", "VERIFIED")
    add_volume_copy(c, 1, "Home")                     # 1
    add_volume_copy(c, 1, "Shed")                     # 2
    add_volume_copy(c, 2, "Home")                     # 3
    destroy_copy(c, 2, "Home", lost=True)
    add_volume_copy(c, 2, "Shed")                     # 4
    record_meta_disc(c, "Shed")
    c.commit()
    c.close()
    return cfg


def _rows(cfg: Path) -> list[tuple[int, int, str, str, int]]:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        return [tuple(r) for r in c.execute(
            "SELECT id, volume_id, location, status, lost "
            "FROM volume_copies ORDER BY id")]
    finally:
        c.close()


def _locations(cfg: Path) -> list[str]:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        return [str(r[0]) for r in c.execute(
            "SELECT name FROM locations ORDER BY name")]
    finally:
        c.close()


def _cli(cfg: Path, *argv: str, answer: str | None = "yes") -> int:
    def ask(_prompt: str) -> str:
        if answer is None:
            raise EOFError
        return answer

    with patch("builtins.input", ask):
        return main(["--config", str(cfg), "location", "merge", *argv])


def test_merge_keeps_every_disc_side_by_side(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _cli(cfg, "Shed", "Home") == 0
    assert "Home already holds discs of 1 of the same volume(s) (V1)" in (
        caplog.text)
    assert _rows(cfg) == [
        (1, 1, "Home", "ACTIVE", 0),
        (2, 1, "Home", "ACTIVE", 0),
        (3, 2, "Home", "DESTROYED", 1),
        (4, 2, "Home", "ACTIVE", 0),
    ]
    assert _locations(cfg) == ["Home"]
    c = get_connection(cfg.parent / "catalog.db")
    try:
        assert [m.location for m in list_meta_discs(c)] == ["Home"]
        moves = [json.loads(r[0]) for r in c.execute(
            "SELECT detail FROM volume_events "
            "WHERE event_type = 'LOCATION_MOVE' ORDER BY event_id")]
        vol_loc = c.execute(
            "SELECT location FROM volumes WHERE label = 'V2'").fetchone()[0]
    finally:
        c.close()
    assert sorted(m["disc_number"] for m in moves) == [2, 4]
    assert all(m["merged"] and m["from_location"] == "Shed" for m in moves)
    assert vol_loc == "Home"


@pytest.mark.parametrize("answer, rc", [("no", 0), (None, 1)])
def test_cancel_or_no_terminal_merges_nothing(
    cfg: Path, caplog: pytest.LogCaptureFixture, answer: str | None, rc: int,
) -> None:
    before = _rows(cfg)
    assert _cli(cfg, "Shed", "Home", answer=answer) == rc
    assert _rows(cfg) == before
    assert _locations(cfg) == ["Home", "Shed"]
    if answer is None:
        assert "--yes" in caplog.text


def test_yes_does_not_ask(cfg: Path) -> None:
    with patch("builtins.input", side_effect=AssertionError("asked")):
        assert main(["--config", str(cfg), "location", "merge", "--yes",
                     "Shed", "Home"]) == 0
    assert _locations(cfg) == ["Home"]


@pytest.mark.parametrize("src, into, words", [
    ("Shed", "Shed", "into itself"),
    ("Nowhere", "Home", "Nowhere"),
    ("Shed", "Nowhere", "Nowhere"),
])
def test_refusals(cfg: Path, caplog: pytest.LogCaptureFixture, src: str,
                  into: str, words: str) -> None:
    before = _rows(cfg)
    assert _cli(cfg, src, into) == 1
    assert words in caplog.text
    assert _rows(cfg) == before


def test_merge_location_rolls_back_on_failure(cfg: Path) -> None:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        with pytest.raises(ValueError):
            merge_location(c, "Shed", "Nowhere")
        assert c.execute("SELECT COUNT(*) FROM locations").fetchone()[0] == 2
    finally:
        c.close()
