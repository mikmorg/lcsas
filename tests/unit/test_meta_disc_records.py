"""#1009: META discs are recorded in the catalog (schema v11).

A META disc is not a volume and holds no catalog, so the catalog did not
know where any META disc was, and ``status`` could not say.  ``lcsas meta
record --location NAME`` records one; ``status`` gives the line
``META discs: 2 (Home, Office); ...``; ``location discs`` lists them; their
fates use the data-disc verbs with the label LCSAS_META.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.meta_discs import (
    list_meta_discs,
    meta_disc_summary,
    record_meta_disc,
)
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    """One volume with a disc at Home; no META disc recorded."""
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
    for loc in ("Home", "Office"):
        ensure_location(c, loc)
    create_volume(c, "V1", "u1", "BD25", 25_000_000_000, "Home", "VERIFIED")
    add_volume_copy(c, 1, "Home")
    c.commit()
    c.close()
    return cfg


def _cli(cfg: Path, *argv: str, answer: str = "yes") -> int:
    with patch("builtins.input", lambda _p: answer):
        return main(["--config", str(cfg), *argv])


def _metas(cfg: Path) -> list[tuple[int, str, str, bool]]:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        return [(m.id, m.location, m.status, m.lost)
                for m in sorted(list_meta_discs(c), key=lambda m: m.id)]
    finally:
        c.close()


def test_status_asks_for_a_record_once_discs_exist(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _cli(cfg, "status") == 0
    assert ("META discs: none recorded. After burning one, record it with "
            "'lcsas meta record --location <where it is kept>'.") in (
        caplog.text)


def test_record_two_and_status_says_where(
    cfg: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _cli(cfg, "meta", "record", "--location", "Home",
                "--burn-date", "2026-11-01") == 0
    assert _cli(cfg, "meta", "record", "--location", "Office") == 0
    assert "Recorded a LCSAS_META disc at Office (disc number 2" in (
        caplog.text)
    caplog.clear()
    assert _cli(cfg, "status") == 0
    line = next(ln for ln in caplog.text.splitlines() if "META discs:" in ln)
    assert "META discs: 2 (Home, Office); newest burned " in line
    capsys.readouterr()
    assert _cli(cfg, "status", "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    assert [(m["disc_number"], m["location"]) for m in doc["meta_discs"]] == [
        (1, "Home"), (2, "Office")]
    assert doc["meta_discs"][0]["burn_date"].startswith("2026-11-01")


def test_record_refuses_an_unknown_location(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _cli(cfg, "meta", "record", "--location", "Nowhere") == 1
    assert "Nothing was recorded." in caplog.text
    assert ".." not in caplog.text
    assert _metas(cfg) == []


def test_location_discs_lists_meta_discs(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _cli(cfg, "meta", "record", "--location", "Home") == 0
    caplog.clear()
    assert main(["--catalog", str(cfg.parent / "catalog.db"), "location",
                 "discs", "Home"]) == 0
    assert any(ln.split()[-6:-4] == ["LCSAS_META", "1"] or
               ("LCSAS_META" in ln and "in service" in ln)
               for ln in caplog.text.splitlines()), caplog.text


def test_fates_of_a_meta_disc(cfg: Path, caplog: pytest.LogCaptureFixture,
                              ) -> None:
    for loc in ("Home", "Home", "Office"):
        assert _cli(cfg, "meta", "record", "--location", loc) == 0
    # Two at Home: which one must be named.
    caplog.clear()
    assert _cli(cfg, "disc", "deprecate", "LCSAS_META", "Home") == 1
    assert "--disc-number" in caplog.text
    assert _cli(cfg, "disc", "deprecate", "LCSAS_META", "Home",
                "--disc-number", "1") == 0
    assert _cli(cfg, "disc", "destroy", "--lost", "LCSAS_META", "Office",
                answer="no") == 0
    assert _metas(cfg)[2] == (3, "Office", "ACTIVE", False)
    caplog.clear()
    assert _cli(cfg, "disc", "destroy", "--lost", "LCSAS_META", "Office") == 0
    assert "locked key files" in caplog.text
    assert ("lcsas disc reinstate LCSAS_META Office --disc-number 3"
            in caplog.text)
    assert _metas(cfg) == [(1, "Home", "DEPRECATED", False),
                           (2, "Home", "ACTIVE", False),
                           (3, "Office", "DESTROYED", True)]
    c = get_connection(cfg.parent / "catalog.db")
    try:
        assert meta_disc_summary(c) is not None
        assert meta_disc_summary(c).startswith("1 (Home)")  # type: ignore[union-attr]
    finally:
        c.close()

    assert _cli(cfg, "disc", "reinstate", "LCSAS_META", "Office") == 0
    assert _cli(cfg, "location", "move", "LCSAS_META", "--from", "Office",
                "--to", "Home") == 0
    assert _metas(cfg)[2] == (3, "Home", "ACTIVE", False)


def test_summary_counts_several_at_one_place(cfg: Path) -> None:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        assert meta_disc_summary(c) == "none recorded"
        for loc in ("Home", "Office", "Office"):
            record_meta_disc(c, loc, lcsas_version="1.0.0",
                             burn_date="2026-11-02T00:00:00+00:00")
        assert meta_disc_summary(c) == (
            "3 (Home, Office x2); newest burned 2026-11-02 by LCSAS 1.0.0")
    finally:
        c.close()


def test_a_v10_catalog_has_no_meta_disc_line(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "v10.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE schema_version (version INTEGER)")
    conn.commit()
    try:
        assert meta_disc_summary(conn) is None
        assert list_meta_discs(conn) == []
    finally:
        conn.close()
