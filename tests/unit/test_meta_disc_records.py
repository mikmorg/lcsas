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
    meta_disc_warnings,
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


def test_status_names_a_location_with_data_discs_and_no_meta_disc(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1318 item 11: Home keeps the data disc; the one META disc is
    recorded at Office.  An heir who goes to Home finds no restore
    tools, and status said nothing."""
    assert _cli(cfg, "meta", "record", "--location", "Office") == 0
    caplog.clear()
    assert _cli(cfg, "status") == 0
    flat = " ".join(caplog.text.split())
    assert (
        "WARNING: Home keeps data discs, but no META disc in service is "
        "recorded there. A restore from the discs at Home starts with a "
        "META disc (it holds the restore tools). Keep one there; when one "
        "is there, record it with 'lcsas meta record --location Home'."
    ) in flat
    # Office keeps no data disc: nothing is asked of it; and the disc
    # recorded just now is this release's.
    assert "Office keeps data discs" not in flat
    assert "was recorded with LCSAS" not in flat

    assert _cli(cfg, "meta", "record", "--location", "Home") == 0
    caplog.clear()
    assert _cli(cfg, "status") == 0
    assert "keeps data discs" not in caplog.text


def test_status_names_a_meta_disc_of_another_release(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1318 item 11: the META disc at Home was recorded with an older
    release; the one at Office with this one.  The catalog knows the
    release that ran 'meta record', not the one that made the disc, and
    the words say so."""
    import lcsas

    c = get_connection(cfg.parent / "catalog.db")
    try:
        old = record_meta_disc(c, "Home", burn_date="2026-03-04",
                               lcsas_version="0.9.0")
        record_meta_disc(c, "Office", burn_date="2026-05-06",
                         lcsas_version=lcsas.__version__)
        assert meta_disc_warnings(c, lcsas.__version__) == [
            "WARNING: the newest META disc at Home (burned 2026-03-04) was "
            "recorded with LCSAS 0.9.0; the release in use is "
            f"{lcsas.__version__}. A META disc holds the restore tools of "
            "the release that made it. Make a new one for Home with this "
            "release, keep the old one beside it, and record the new one "
            "with 'lcsas meta record --location Home'. If the disc there "
            f"was already made with LCSAS {lcsas.__version__}, record it "
            "again with that command and --burn-date 2026-03-04, then take "
            "the old record out of service with 'lcsas disc deprecate "
            f"LCSAS_META Home --disc-number {old.id}'."]
    finally:
        c.close()
    caplog.clear()
    assert _cli(cfg, "status") == 0
    flat = " ".join(caplog.text.split())
    assert "WARNING: the newest META disc at Home (burned 2026-03-04)" in flat
    assert "META disc at Office" not in flat

    # A new one at Home by this release: the old one beside it is fine.
    assert _cli(cfg, "meta", "record", "--location", "Home") == 0
    caplog.clear()
    assert _cli(cfg, "status") == 0
    assert "was recorded with LCSAS" not in caplog.text


def test_a_meta_disc_of_this_release_recorded_again_ends_the_warning(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The disc at Home is this release's, but was recorded while an
    older release ran: the warning's second way out, as it prints it.
    It does not warn for ever."""
    c = get_connection(cfg.parent / "catalog.db")
    try:
        old = record_meta_disc(c, "Home", burn_date="2026-03-04",
                               lcsas_version="0.9.0")
    finally:
        c.close()
    assert _cli(cfg, "meta", "record", "--location", "Home",
                "--burn-date", "2026-03-04") == 0
    assert _cli(cfg, "disc", "deprecate", "LCSAS_META", "Home",
                "--disc-number", str(old.id), "--yes") == 0
    caplog.clear()
    assert _cli(cfg, "status") == 0
    assert "was recorded with LCSAS" not in caplog.text
    assert "keeps data discs" not in caplog.text


def test_only_a_location_with_a_disc_of_a_durable_volume_is_asked(
    cfg: Path,
) -> None:
    """The locations are those the estate card names
    (locations_keeping_discs): a disc in service of a volume that is not
    durable (still STAGING, say) does not make its location one that
    "keeps data discs"."""
    from lcsas.db.repos import locations_keeping_discs
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volumes import create_volume

    c = get_connection(cfg.parent / "catalog.db")
    try:
        c.execute("INSERT OR IGNORE INTO locations (name) VALUES ('Shed')")
        vol = create_volume(c, label="NOT_YET_0001", uuid="u-shed",
                            media_type="TEST_TINY", capacity_bytes=1000,
                            location="Shed", status="STAGING")
        add_volume_copy(c, vol.volume_id, "Shed")
        c.commit()
        assert "Shed" not in locations_keeping_discs(c)
        record_meta_disc(c, "Office", lcsas_version="1.0.0")
        lines = meta_disc_warnings(c, "1.0.0")
        assert not any("Shed" in line for line in lines)
        assert [line.split(" keeps ")[0] for line in lines] == [
            f"WARNING: {loc}" for loc in locations_keeping_discs(c)
            if loc != "Office"]
    finally:
        c.close()


def test_no_meta_disc_recorded_asks_for_the_first_record_only(
    cfg: Path,
) -> None:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        assert meta_disc_warnings(c, "1.0.0") == []
        # A META disc out of service does not count as one kept there.
        record_meta_disc(c, "Home", lcsas_version="1.0.0")
        record_meta_disc(c, "Office", lcsas_version="1.0.0")
        c.execute("UPDATE meta_discs SET status = 'DEPRECATED' "
                  "WHERE location = 'Home'")
        c.commit()
        [line] = meta_disc_warnings(c, "1.0.0")
        assert line.startswith("WARNING: Home keeps data discs, but no META")
    finally:
        c.close()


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


def test_destroy_asks_which_of_a_deprecated_and_an_in_service_one(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1216: after a new META disc is made, the old, deprecated one is
    what the owner throws away; ``disc destroy`` took the new one."""
    for _ in range(2):
        assert _cli(cfg, "meta", "record", "--location", "Home") == 0
    assert _cli(cfg, "disc", "deprecate", "LCSAS_META", "Home",
                "--disc-number", "1") == 0
    before = _metas(cfg)
    assert before == [(1, "Home", "DEPRECATED", False),
                      (2, "Home", "ACTIVE", False)]
    caplog.clear()
    assert _cli(cfg, "disc", "destroy", "LCSAS_META", "Home") == 1
    assert "disc number 1" in caplog.text and "disc number 2" in caplog.text
    assert "--disc-number" in caplog.text
    assert _metas(cfg) == before
    assert _cli(cfg, "disc", "destroy", "LCSAS_META", "Home",
                "--disc-number", "1") == 0
    assert _metas(cfg) == [(1, "Home", "DESTROYED", False), before[1]]
    # Only one left that is not destroyed: no question.
    assert _cli(cfg, "disc", "destroy", "LCSAS_META", "Home") == 0
    assert _metas(cfg)[1] == (2, "Home", "DESTROYED", False)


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
