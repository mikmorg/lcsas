"""#969: two discs of one volume at one location, told apart by their
disc number.

Until schema v10 a volume had at most one disc row at a location, so the
owner could not record a second disc kept there, and a new disc there
overwrote the row of the one before.  Each owner command that names a
disc by label and location now takes ``--disc-number N`` when several
discs fit, and refuses (recording nothing) without it.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import (
    DiscChoiceError,
    add_volume_copy,
    discs_of_volume_at,
    move_volume_copy,
    select_disc,
)
from lcsas.db.volumes import create_volume


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    """V1 has two discs in service at Home (disc numbers 1 and 2; disc 2
    came from Bank) and V2 one disc at Home (3)."""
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
    for loc in ("Home", "Bank", "Office"):
        ensure_location(c, loc)
    create_volume(c, "V1", "u1", "BD25", 25_000_000_000, "Home", "VERIFIED")
    create_volume(c, "V2", "u2", "BD25", 25_000_000_000, "Home", "VERIFIED")
    add_volume_copy(c, 1, "Home", burn_date="2026-10-01T00:00:00+00:00",
                    last_verified_at="2026-11-01T00:00:00+00:00")
    add_volume_copy(c, 1, "Bank", burn_date="2026-10-02T00:00:00+00:00")
    add_volume_copy(c, 2, "Home", burn_date="2026-10-03T00:00:00+00:00")
    move_volume_copy(c, 1, "Bank", "Home")
    c.commit()
    c.close()
    return cfg


def _discs(cfg: Path, vid: int, loc: str) -> dict[int, tuple[str, bool]]:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        return {d.id: (d.status, d.lost)
                for d in discs_of_volume_at(c, vid, loc)}
    finally:
        c.close()


def _cli(cfg: Path, *argv: str, answer: str = "yes") -> int:
    with patch("builtins.input", lambda _p: answer):
        return main(["--config", str(cfg), *argv])


def test_a_disc_moved_in_joins_the_one_there(cfg: Path) -> None:
    assert _discs(cfg, 1, "Home") == {1: ("ACTIVE", False),
                                      2: ("ACTIVE", False)}
    assert _discs(cfg, 1, "Bank") == {}


def test_select_disc_names_the_numbers_when_ambiguous(cfg: Path) -> None:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        with pytest.raises(DiscChoiceError, match="--disc-number") as exc:
            select_disc(c, 1, "Home", None, prefer=(("ACTIVE",),),
                        none_message="none")
        assert "1" in str(exc.value) and "2" in str(exc.value)
        assert select_disc(c, 1, "Home", 2, prefer=(("ACTIVE",),),
                           none_message="none").id == 2
        with pytest.raises(DiscChoiceError, match="Disc number 3 is not"):
            select_disc(c, 1, "Home", 3, prefer=(("ACTIVE",),),
                        none_message="none")
    finally:
        c.close()


@pytest.mark.parametrize("argv", [
    ("disc", "destroy", "--lost", "--yes", "V1", "Home"),
    ("disc", "deprecate", "--yes", "V1", "Home"),
    ("location", "move", "V1", "--from", "Home", "--to", "Office"),
])
def test_ambiguous_is_refused_and_records_nothing(
    cfg: Path, caplog: pytest.LogCaptureFixture, argv: tuple[str, ...],
) -> None:
    assert _cli(cfg, *argv) == 1
    assert "--disc-number" in caplog.text
    assert "Nothing was recorded." in caplog.text
    assert ".." not in caplog.text
    assert _discs(cfg, 1, "Home") == {1: ("ACTIVE", False),
                                      2: ("ACTIVE", False)}


def test_lost_then_found_keeps_its_number(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1009: ``disc destroy --lost`` asks, says how to undo it, and
    ``disc reinstate`` puts the same disc back."""
    assert _cli(cfg, "disc", "destroy", "--lost", "V1", "Home",
                "--disc-number", "2") == 0
    text = caplog.text
    assert "lcsas disc reinstate V1 Home --disc-number 2" in text
    assert "(disc number 2) as lost" in text
    assert _discs(cfg, 1, "Home") == {1: ("ACTIVE", False),
                                      2: ("DESTROYED", True)}
    caplog.clear()

    assert _cli(cfg, "disc", "reinstate", "V1", "Home") == 0
    assert _discs(cfg, 1, "Home") == {1: ("ACTIVE", False),
                                      2: ("ACTIVE", False)}
    c = get_connection(cfg.parent / "catalog.db")
    try:
        notes = [str(r[0]) for r in c.execute(
            "SELECT detail FROM volume_events WHERE volume_id = 1 "
            "AND event_type = 'NOTE' ORDER BY event_id")]
    finally:
        c.close()
    assert notes[-2:] == [
        "disc at Home recorded as lost (whereabouts unknown); disc number 2",
        "disc at Home put back in service (it was lost); disc number 2",
    ]


def test_lost_with_yes_says_how_to_undo(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _cli(cfg, "disc", "destroy", "--lost", "--yes", "V2",
                "Home") == 0
    assert ("If it turns up, put it back in service with: lcsas disc "
            "reinstate V2 Home") in caplog.text
    assert _discs(cfg, 2, "Home") == {3: ("DESTROYED", True)}


def test_lost_cancelled_records_nothing(cfg: Path) -> None:
    assert _cli(cfg, "disc", "destroy", "--lost", "V2", "Home",
                answer="no") == 0
    assert _discs(cfg, 2, "Home") == {3: ("ACTIVE", False)}


def test_move_one_of_two(cfg: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert _cli(cfg, "location", "move", "V1", "--from", "Home", "--to",
                "Office", "--disc-number", "1") == 0
    assert "Moved V1 (disc number 1): Home → Office" in caplog.text
    assert _discs(cfg, 1, "Home") == {2: ("ACTIVE", False)}
    assert _discs(cfg, 1, "Office") == {1: ("ACTIVE", False)}


def test_location_discs_lists_both(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    assert main(["--catalog", str(cfg.parent / "catalog.db"), "location",
                 "discs", "Home"]) == 0
    rows = [ln.split() for ln in caplog.text.splitlines() if " V1 " in ln]
    # LABEL DISC STATUS...: one line each, with its own number.
    assert sorted(r[r.index("V1") + 1] for r in rows) == ["1", "2"]
    assert "DISC" in caplog.text


def test_reburn_replaces_the_one_disc_there(cfg: Path) -> None:
    """A new disc of V2 at Home replaces the one there (deprecated), and
    never overwrites its row."""
    c = get_connection(cfg.parent / "catalog.db")
    try:
        new = add_volume_copy(c, 2, "Home",
                              burn_date="2026-12-01T00:00:00+00:00")
        c.commit()
    finally:
        c.close()
    assert _discs(cfg, 2, "Home") == {3: ("DEPRECATED", False),
                                      new.id: ("ACTIVE", False)}


def test_reburn_beside_two_in_service_replaces_neither(cfg: Path) -> None:
    c = get_connection(cfg.parent / "catalog.db")
    try:
        new = add_volume_copy(c, 1, "Home",
                              burn_date="2026-12-01T00:00:00+00:00")
        c.commit()
    finally:
        c.close()
    assert _discs(cfg, 1, "Home") == {1: ("ACTIVE", False),
                                      2: ("ACTIVE", False),
                                      new.id: ("ACTIVE", False)}


def test_a_receipt_finds_its_own_disc_among_several(cfg: Path) -> None:
    """Receipts are matched to the disc with their burn date, so a re-run
    of either of two receipts at one location is seen as already imported
    (#666, #969).  Both discs are of the volume's one ISO (schema v13): a
    receipt with another hash is of no disc of it."""
    from lcsas.burn.receipt_import import (
        receipt_already_imported,
        receipt_disc,
    )

    c = get_connection(cfg.parent / "catalog.db")
    try:
        c.execute("UPDATE volumes SET iso_sha256 = ? WHERE volume_id = 2",
                  ("a" * 64,))
        new = add_volume_copy(c, 2, "Home",
                              burn_date="2026-12-01T00:00:00+00:00",
                              iso_sha256="a" * 64)
        c.commit()
        old_disc = receipt_disc(c, 2, "Home", "2026-10-03T00:00:00+00:00",
                                "a" * 64)
        new_disc = receipt_disc(c, 2, "Home", "2026-12-01T00:00:00Z",
                                "a" * 64)
        assert old_disc is not None and old_disc.id == 3
        assert new_disc is not None and new_disc.id == new.id
        assert receipt_disc(c, 2, "Home", "2026-12-01T00:00:00Z",
                            "b" * 64) is None
        for when in ("2026-10-03T00:00:00+00:00",
                     "2026-12-01T00:00:00+00:00"):
            assert receipt_already_imported(c, 2, "Home", when, "a" * 64)
    finally:
        c.close()


def test_the_same_disc_recorded_again_is_not_doubled(cfg: Path) -> None:
    """Until v10 recording a disc was an upsert, so a re-run of the step
    that recorded it (a resumed burn, a replayed receipt) changed one
    row.  Now each disc is a row: the same disc (same burn instant, no
    other ISO hash) recorded again fills in its row and replaces
    nothing."""
    c = get_connection(cfg.parent / "catalog.db")
    try:
        when = "2026-10-03T00:00:00+00:00"
        again = add_volume_copy(c, 2, "Home", burn_date="2026-10-03T00:00Z",
                                iso_sha256="c" * 64, media_serial="LOT-B",
                                last_verified_at="2026-11-05T00:00:00Z")
        c.commit()
        assert again.id == 3
        assert (again.burn_date, again.iso_sha256, again.media_serial) == (
            when, "c" * 64, "LOT-B")
        assert again.last_verified_at == "2026-11-05T00:00:00+00:00"
        # Another ISO hash at the same instant is another disc.
        other = add_volume_copy(c, 2, "Home", burn_date=when,
                                iso_sha256="d" * 64)
        c.commit()
        assert other.id != 3
    finally:
        c.close()
    assert _discs(cfg, 2, "Home") == {3: ("DEPRECATED", False),
                                      other.id: ("ACTIVE", False)}


def test_status_names_each_lost_disc(
    cfg: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1009 ``status`` lost discs: two lost discs of one volume at one
    place are two entries."""
    import json

    from lcsas.db.volume_copies import lost_discs

    for n in ("1", "2"):
        assert _cli(cfg, "disc", "destroy", "--lost", "--yes", "V1",
                    "Home", "--disc-number", n) == 0
    c = get_connection(cfg.parent / "catalog.db")
    try:
        assert [tuple(d) for d in lost_discs(c)] == [
            ("V1", "Home", 1, 1, True), ("V1", "Home", 1, 2, True)]
    finally:
        c.close()
    capsys.readouterr()
    assert _cli(cfg, "status", "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["lost_discs"] == [
        {"label": "V1", "location": "Home", "disc_number": 1},
        {"label": "V1", "location": "Home", "disc_number": 2}]


def test_status_names_the_disc_number_of_a_lost_disc_beside_another(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The text names a lost disc's number only where another disc of
    its volume is recorded at the same place."""
    assert _cli(cfg, "disc", "destroy", "--lost", "--yes", "V1", "Home",
                "--disc-number", "2") == 0
    assert _cli(cfg, "disc", "destroy", "--lost", "--yes", "V2",
                "Home") == 0
    caplog.clear()
    assert _cli(cfg, "status") == 0
    assert ("recorded as lost (whereabouts unknown): V1 at Home (disc "
            "number 2), V2 at Home.") in caplog.text


def test_consolidation_deprecates_both_discs_at_one_place(cfg: Path) -> None:
    """#1009 consolidation_finished: every disc in service, each with its
    own fate NOTE naming its disc number."""
    from lcsas.db.lifecycle import VolumeLifecycle

    c = get_connection(cfg.parent / "catalog.db")
    try:
        VolumeLifecycle(c).consolidation_finished(1)
        c.commit()
        notes = [str(r[0]) for r in c.execute(
            "SELECT detail FROM volume_events WHERE volume_id = 1 "
            "AND event_type = 'NOTE' AND detail LIKE 'disc at %' "
            "ORDER BY event_id")]
    finally:
        c.close()
    assert _discs(cfg, 1, "Home") == {1: ("DEPRECATED", False),
                                      2: ("DEPRECATED", False)}
    why = "deprecated (its volume was deprecated by consolidation)"
    assert notes[-2:] == [
        f"disc at Home recorded as {why}; disc number 1",
        f"disc at Home recorded as {why}; disc number 2",
    ]


def test_move_without_from_takes_the_one_place(
    cfg: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1009 ``--from`` defaults to where the discs in service are; two
    discs there are still told apart by ``--disc-number``."""
    assert _cli(cfg, "location", "move", "V1", "--to", "Office") == 1
    assert "disc number 1" in caplog.text and "disc number 2" in caplog.text
    caplog.clear()
    assert _cli(cfg, "location", "move", "V1", "--to", "Office",
                "--disc-number", "2") == 0
    assert "Moved V1 (disc number 2): Home → Office" in caplog.text
    caplog.clear()
    assert _cli(cfg, "location", "move", "V2", "--to", "Office") == 0
    assert "Moved V2: Home → Office" in caplog.text
