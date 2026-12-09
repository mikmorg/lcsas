"""#1097: ``lcsas location discs NAME`` lists the discs kept at one
location (``location status`` gives pack counts only)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import (
    add_volume_copy,
    deprecate_copy,
    destroy_copy,
    set_media_batch,
)
from lcsas.db.volumes import create_volume


@pytest.fixture
def db(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    c = get_connection(db)
    create_all(c)
    for loc in ("Home", "Bank", "Empty"):
        ensure_location(c, loc)
    for i, label in enumerate(("V_A", "V_B", "V_C", "V_D"), start=1):
        create_volume(c, label, f"u{i}", "BD25", 25_000_000_000, "Home",
                      "VERIFIED")
        add_volume_copy(c, i, "Home", burn_date=f"2026-10-0{i}T00:00:00+00:00",
                        last_verified_at=("2026-11-01T00:00:00+00:00"
                                          if i == 1 else None))
        add_volume_copy(c, i, "Bank")
    set_media_batch(c, 1, "Home", "LOT-A")
    c.commit()
    deprecate_copy(c, 2, "Home")
    destroy_copy(c, 3, "Home")
    destroy_copy(c, 4, "Home", lost=True)
    c.close()
    return db


def test_lists_the_discs_kept_there(db: Path, caplog):
    # No config, no lock: a read like list and status (#1096).
    with patch("lcsas.db.connection.locked_connection",
               side_effect=AssertionError("took the lock")):
        assert main(["--catalog", str(db), "location", "discs", "Home"]) == 0
    text = caplog.text
    assert "Discs kept at Home: 1 in service, 1 deprecated" in text
    lines = [ln for ln in text.splitlines() if "V_" in ln]
    assert any("V_A" in ln and "in service" in ln and "2026-10-01" in ln
               and "2026-11-01" in ln and "LOT-A" in ln for ln in lines)
    assert any("V_B" in ln and "deprecated" in ln and "never" in ln
               for ln in lines)
    assert not any("V_C" in ln or "V_D" in ln for ln in lines)
    assert "2 more disc record(s) at Home are destroyed or lost" in text


def test_a_location_with_no_disc(db: Path, caplog):
    assert main(["--catalog", str(db), "location", "discs", "Empty"]) == 0
    assert "No disc is kept at Empty." in caplog.text


def test_an_unknown_location_is_refused(db: Path, caplog):
    assert main(["--catalog", str(db), "location", "discs", "Nowhere"]) == 1
    assert "lcsas location list" in caplog.text
