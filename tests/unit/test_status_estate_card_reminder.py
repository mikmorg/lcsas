"""#1044: ``lcsas status`` says when the printed estate card is out of date.

``repo add``, ``password split`` and ``repo retire`` print "Next: print the
estate card again (...)" (#1032 Q7/Q11).  An owner who did not print it
then gets the same line from a later ``status``.  ``estate card`` records,
beside the catalog, the date and a hash of the card without its date and
disc count; ``status`` compares that with the card it would print now.
The disc count is left out on purpose: every burn changes it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.schema import ensure_schema
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume
from tests.unit.test_recovery_card import _write_config

REMINDER = ("Next: print the estate card again (lcsas --config {cfg} estate "
            "card --output estate-card.txt) so it matches the archive.")


def _archive(tmp_path: Path, repos: tuple[str, ...] = ("alpha",),
             burned: int = 1) -> Path:
    cfg = _write_config(tmp_path, split=False, repos=repos)
    conn = get_connection(tmp_path / "catalog.db")
    ensure_schema(conn)
    create_location(conn, "Home_Shelf")
    for i in range(1, burned + 1):
        vol = create_volume(conn, f"SMITH_BD25_2026_{i:04d}", f"u-{i}",
                            "BD25", 25_000_000_000, status="VERIFIED")
        add_volume_copy(conn, vol.volume_id, "Home_Shelf")
    conn.commit()
    conn.close()
    return cfg


def _status(cfg: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    got = capsys.readouterr()
    return (got.out + got.err).rstrip("\n").splitlines()


def _print_card(cfg: Path, tmp_path: Path) -> None:
    assert main(["--config", str(cfg), "estate", "card", "--output",
                 str(tmp_path / "estate-card.txt")]) == 0


def test_no_record_after_a_burn_reminds(tmp_path, capsys):
    cfg = _archive(tmp_path)
    lines = _status(cfg, capsys)
    assert lines[-1] == REMINDER.format(cfg=cfg)
    assert lines[-2] == ("No printed estate card is on record for this "
                         "catalog: the heir starts from it.")


def test_no_record_before_any_burn_says_nothing(tmp_path, capsys):
    cfg = _archive(tmp_path, burned=0)
    assert "estate card" not in "\n".join(_status(cfg, capsys))


def test_printed_card_stops_the_reminder_and_is_recorded(tmp_path, capsys):
    cfg = _archive(tmp_path)
    _print_card(cfg, tmp_path)
    record = json.loads((tmp_path / "catalog.db.estate-card").read_text())
    assert set(record) == {"printed", "fingerprint"}
    assert "estate card" not in "\n".join(_status(cfg, capsys))


def test_card_printed_to_stdout_counts_too(tmp_path, capsys):
    cfg = _archive(tmp_path)
    assert main(["--config", str(cfg), "estate", "card"]) == 0
    assert "estate card" not in "\n".join(_status(cfg, capsys))


def _register(tmp_path: Path, *names: str) -> None:
    """``repo add`` of each of *names*, at its config's mirror."""
    from lcsas.db.repos import register_repo

    conn = get_connection(tmp_path / "catalog.db")
    for name in names:
        register_repo(conn, f"repo-{name}", name,
                      str(tmp_path / f"mirror-{name}"))
    conn.commit()
    conn.close()


def test_a_new_backup_set_makes_the_card_out_of_date(tmp_path, capsys):
    cfg = _archive(tmp_path)
    _register(tmp_path, "alpha")
    _print_card(cfg, tmp_path)
    printed = json.loads((tmp_path / "catalog.db.estate-card").read_text())
    # A backup set added to lcsas.toml and registered: the card names
    # the sets.
    _write_config(tmp_path, split=False, repos=("alpha", "beta"))
    _register(tmp_path, "beta")
    lines = _status(cfg, capsys)
    assert lines[-2].startswith(
        f"The estate card printed on {printed['printed']} is out of date")
    assert lines[-1] == REMINDER.format(cfg=cfg)
    _print_card(cfg, tmp_path)
    assert "estate card" not in "\n".join(_status(cfg, capsys))


def test_a_table_never_registered_is_not_on_the_card(tmp_path, capsys):
    """#1184: a [repos.beta] table that was never registered with 'repo
    add' is on no disc, so the card does not name it, and adding it does
    not make the printed card out of date ('config check' names it)."""
    cfg = _archive(tmp_path)
    _register(tmp_path, "alpha")
    _print_card(cfg, tmp_path)
    _write_config(tmp_path, split=False, repos=("alpha", "beta"))
    assert "estate card" not in "\n".join(_status(cfg, capsys))
    _print_card(cfg, tmp_path)
    card = (tmp_path / "estate-card.txt").read_text(encoding="utf-8")
    assert "  Backup sets : alpha\n" in card
    assert "beta" not in card


def test_a_recorded_split_makes_the_card_out_of_date(tmp_path, capsys):
    from lcsas.db.repos import register_repo
    from tests.unit.split_rows import write_split_row

    cfg = _archive(tmp_path)
    conn = get_connection(tmp_path / "catalog.db")
    register_repo(conn, "repo-alpha", "alpha", str(tmp_path / "mirror-alpha"))
    conn.commit()
    conn.close()
    _print_card(cfg, tmp_path)
    assert "estate card" not in "\n".join(_status(cfg, capsys))

    _write_config(tmp_path, split=True)
    conn = get_connection(tmp_path / "catalog.db")
    write_split_row(conn, "repo-alpha", 2, 5, 12345)
    conn.commit()
    conn.close()
    assert "is out of date" in "\n".join(_status(cfg, capsys))


def test_another_burn_does_not_make_it_out_of_date(tmp_path, capsys):
    cfg = _archive(tmp_path)
    _print_card(cfg, tmp_path)
    conn = get_connection(tmp_path / "catalog.db")
    vol = create_volume(conn, "SMITH_BD25_2026_0009", "u-9", "BD25",
                        25_000_000_000, status="VERIFIED")
    add_volume_copy(conn, vol.volume_id, "Home_Shelf")
    conn.commit()
    conn.close()
    assert "estate card" not in "\n".join(_status(cfg, capsys))


def test_unreadable_record_counts_as_none(tmp_path, capsys):
    cfg = _archive(tmp_path)
    (tmp_path / "catalog.db.estate-card").write_text("not json")
    assert "No printed estate card is on record" in "\n".join(
        _status(cfg, capsys))
