"""#1216: a check or a fate is recorded on the disc it is about.

- A passed ``burn-iso --verify-only`` receipt (the yearly check of the
  two-media guide) made a new disc record and deprecated the real one.
- ``verify --all`` did not say which place's disc it wanted.
- ``verify LABEL --location L`` read a disc recorded lost, stamped
  nothing, and still made the volume VERIFIED.
- ``disc destroy`` took the good disc in service when the old, deprecated
  one was meant.
- A renamed location hid when its disc was recorded lost.
- ``burn-iso --label`` with the wrong label was refused after the burn.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import rename_location
from lcsas.db.volume_copies import (
    deprecate_copy,
    discs_of_volume_at,
    get_disc_retired_at,
)
from tests.unit.test_disc_numbers import _discs, cfg  # noqa: F401
from tests.unit.test_receipt_split_warn_1152 import (  # noqa: F401
    _import,
    _readback,
    _receipt,
    one,
)

_BURNED = "2020-02-01T00:00:00.000+00:00"
_CHECKED = "2022-02-01T00:00:00.000+00:00"


def _rows(env: dict, label: str) -> list[tuple]:
    conn = get_connection(env["db"])
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT vc.id, vc.status, substr(vc.burn_date, 1, 10), "
            "substr(vc.last_verified_at, 1, 10) FROM volume_copies vc "
            "JOIN volumes v USING (volume_id) WHERE v.label = ? "
            "ORDER BY vc.id", (label,))]
    finally:
        conn.close()


def _events(env: dict, label: str, kind: str) -> list[tuple]:
    conn = get_connection(env["db"])
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT e.disc_id, e.location FROM volume_events e "
            "JOIN volumes v USING (volume_id) WHERE v.label = ? "
            "AND e.event_type = ? ORDER BY e.event_id", (label, kind))]
    finally:
        conn.close()


def test_a_yearly_check_keeps_the_disc_s_record(one, caplog) -> None:  # noqa: F811
    [label] = one["labels"]
    assert _import(one, caplog, _receipt(one, label, burn_date=_BURNED))[0] == 0
    [(disc, *_rest)] = _rows(one, label)
    check = _readback(_receipt(one, label, name="-check"), burn_date=_CHECKED)
    assert _import(one, caplog, check)[0] == 0
    assert _rows(one, label) == [
        (disc, "ACTIVE", "2020-02-01", "2022-02-01")]
    assert _events(one, label, "VERIFY_PASS") == [(disc, "Home")] * 2
    # The burn's receipt beside the catalog is not replaced by the check's.
    kept = {p.name: json.loads(p.read_text())["burn_date"][:10]
            for p in (Path(one["db"]).parent / "receipts").glob("*.json")}
    assert sorted(kept.values()) == ["2020-02-01", "2022-02-01"]
    [checked] = [name for name in kept if "_CHECKED_" in name]
    assert kept[checked] == "2022-02-01"
    # Again: nothing changes.
    assert _import(one, caplog, check)[0] == 0
    assert len(_events(one, label, "VERIFY_PASS")) == 2
    assert len(_rows(one, label)) == 1


def test_a_check_older_than_a_failure_does_not_clear_it(one, caplog) -> None:  # noqa: F811
    from lcsas.db.volume_copies import why_disc_not_passed

    [label] = one["labels"]
    _import(one, caplog, _receipt(one, label, burn_date=_BURNED))
    conn = get_connection(one["db"])
    vid = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                       (label,)).fetchone()[0]
    conn.close()
    assert main(["--config", str(one["cfg"]), "verify", label,
                 "--mark-failed", "--location", "Home"]) == 0
    _import(one, caplog, _readback(
        _receipt(one, label, name="-check"), burn_date=_CHECKED))
    conn = get_connection(one["db"])
    try:
        [disc] = discs_of_volume_at(conn, vid, "Home", ("ACTIVE",))
        assert why_disc_not_passed(conn, disc) is not None
        newest = conn.execute(
            "SELECT event_type FROM volume_events WHERE volume_id = ? "
            "AND event_type IN ('VERIFY_PASS', 'VERIFY_FAIL') "
            "ORDER BY julianday(event_date) DESC LIMIT 1",
            (vid,)).fetchone()[0]
        assert newest == "VERIFY_FAIL"
    finally:
        conn.close()


def test_a_check_beside_two_discs_marks_neither(one, caplog) -> None:  # noqa: F811
    [label] = one["labels"]
    _import(one, caplog, _receipt(one, label, burn_date=_BURNED))
    conn = get_connection(one["db"])
    vid = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                       (label,)).fetchone()[0]
    columns = [r[1] for r in conn.execute("PRAGMA table_info(volume_copies)")
               if r[1] not in ("id", "uuid")]
    names = ", ".join(columns)
    conn.execute(f"INSERT INTO volume_copies ({names}, uuid) SELECT {names}, "
                 "'second-disc' FROM volume_copies WHERE volume_id = ?", (vid,))
    conn.commit()
    conn.close()
    before = _rows(one, label)
    assert len(before) == 2
    caplog.clear()
    check = _readback(_receipt(one, label, name="-check"), burn_date=_CHECKED)
    assert main(["--config", str(one["cfg"]), "catalog", "import-receipts",
                 "--media-batch", "LOT7", str(check)]) == 0
    assert "Recorded media batch" not in caplog.text
    assert _rows(one, label) == before
    assert "No disc was marked as checked" in caplog.text


# -- verify -------------------------------------------------------------------

def test_verify_all_names_the_place_and_the_disc_number(
        cfg, monkeypatch, capsys) -> None:  # noqa: F811
    asked: list[str] = []
    monkeypatch.setattr("builtins.input",
                        lambda q="": asked.append(q) or "s")
    main(["--config", str(cfg), "verify", "--all"])
    assert [q.split(" and press")[0] for q in asked] == [
        "Insert disc V1 kept at Home (disc number 1)",
        "Insert disc V1 kept at Home (disc number 2)",
        "Insert disc V2 kept at Home"]
    assert "Home (disc number 2)" in capsys.readouterr().out


def test_a_disc_recorded_lost_is_not_read(cfg, monkeypatch, capsys) -> None:  # noqa: F811
    main(["--config", str(cfg), "disc", "destroy", "--lost", "V2", "Home",
          "--yes"])
    monkeypatch.setattr(
        "lcsas.cli.commands.verify._check_disc_for_volume",
        lambda *_a, **_k: pytest.fail("the disc was read"))
    capsys.readouterr()
    assert main(["--config", str(cfg), "verify", "V2",
                 "--location", "Home"]) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "the disc there is recorded as lost" in out
    assert "lcsas disc reinstate V2 Home" in out


# -- fates --------------------------------------------------------------------

def test_destroy_asks_when_an_old_disc_is_there_too(cfg, capsys) -> None:  # noqa: F811
    conn = get_connection(cfg.parent / "catalog.db")
    deprecate_copy(conn, 1, "Home", disc_number=1)
    conn.commit()
    conn.close()
    before = _discs(cfg, 1, "Home")
    assert before == {1: ("DEPRECATED", False), 2: ("ACTIVE", False)}
    capsys.readouterr()
    assert main(["--config", str(cfg), "disc", "destroy", "V1", "Home",
                 "--yes"]) == 1
    assert "--disc-number" in capsys.readouterr().out
    assert _discs(cfg, 1, "Home") == before
    assert main(["--config", str(cfg), "disc", "destroy", "V1", "Home",
                 "--disc-number", "1", "--yes"]) == 0
    assert _discs(cfg, 1, "Home") == {1: ("DESTROYED", False),
                                      2: ("ACTIVE", False)}


def test_a_fate_is_found_after_the_location_is_renamed(cfg) -> None:  # noqa: F811
    conn = get_connection(cfg.parent / "catalog.db")
    try:
        deprecate_copy(conn, 2, "Home")
        when = get_disc_retired_at(conn, 2, "Home")
        assert when is not None
        rename_location(conn, "Home", "Attic")
        assert get_disc_retired_at(conn, 2, "Attic") == when
    finally:
        conn.close()


# -- burn-iso -----------------------------------------------------------------

@pytest.mark.parametrize("mode", [[], ["--verify-only"]])
def test_a_wrong_label_is_refused_before_the_disc_is_spent(
        tmp_path: Path, monkeypatch, capsys, mode) -> None:
    iso = tmp_path / "V9.iso"
    pvd = bytearray(2048)
    pvd[0:6] = b"\x01CD001"
    pvd[40:72] = b"V9".ljust(32)
    iso.write_bytes(b"\0" * (16 * 2048) + bytes(pvd))
    drive = tmp_path / "drive"
    drive.write_bytes(b"")
    monkeypatch.setattr("subprocess.run",
                        lambda *_a, **_k: pytest.fail("a program was run"))
    assert main(["burn-iso", str(iso), "--device", str(drive),
                 "--label", "V8", "--allow-no-staged-file", *mode]) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "--label says V8" in out and "holds the volume V9" in out
