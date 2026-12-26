"""#1097: the owner records each disc's media batch, and lists a batch.

``volume_copies.media_serial`` (schema v4) was never set and never read,
so "after ANY read error: re-burn ... discs from the same media batch may
be failing together" could not be acted on.  ``--media-batch NAME`` on
``burn``, ``catalog import-receipts`` and ``verify`` (``--disc`` /
``--mark-verified``) records it; ``status --media-batch NAME`` lists the
discs of one batch.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.schema import create_all
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_copies import (
    add_volume_copy,
    clean_media_batch,
    destroy_copy,
    disc_status_word,
    discs_from_media_batch,
    media_batches,
    set_media_batch,
)
from lcsas.db.volumes import create_volume
from tests.unit.test_burn_keeps_status import _setup
from tests.unit.tiny_media import tiny_pack_size

_HASH = "ab" * 32


def _batch_of(db: Path, label: str, location: str) -> str | None:
    conn = get_connection(db)
    try:
        row = conn.execute(
            "SELECT vc.media_serial FROM volume_copies vc JOIN volumes v "
            "USING (volume_id) WHERE v.label = ? AND vc.location = ?",
            (label, location),
        ).fetchone()
        return None if row is None else str(row[0])
    finally:
        conn.close()


# ---------------------------------------------------------------------
# The catalog helpers
# ---------------------------------------------------------------------


def test_clean_media_batch():
    assert clean_media_batch("  Verbatim lot 2309-17 ") == "Verbatim lot 2309-17"
    for bad in ("", "   ", "a\nb", "a\tb"):
        with pytest.raises(ValueError, match="--media-batch"):
            clean_media_batch(bad)


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    """V1 (discs at Home and Bank), V2 (disc at Home), V3 (disc at Bank)."""
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    for loc in ("Home", "Bank"):
        ensure_location(conn, loc)
    for label, locs in (("V1", ("Home", "Bank")), ("V2", ("Home",)),
                        ("V3", ("Bank",))):
        vol = create_volume(conn, label, f"u-{label}", "BD25",
                            25_000_000_000, locs[0], "VERIFIED")
        for loc in locs:
            add_volume_copy(conn, vol.volume_id, loc, commit=False)
    conn.commit()
    conn.close()
    return db


def test_set_and_list_one_batch(catalog: Path):
    conn = get_connection(catalog)
    try:
        assert set_media_batch(conn, 1, "Home", "LOT-A")
        assert set_media_batch(conn, 2, "Home", "LOT-A")
        assert set_media_batch(conn, 1, "Bank", "LOT-B")
        assert not set_media_batch(conn, 2, "Bank", "LOT-A")  # no disc there
        destroy_copy(conn, 2, "Home", lost=True)

        found = discs_from_media_batch(conn, "LOT-A")
        assert [(lbl, d.location) for lbl, d in found] == [("V1", "Home"),
                                                           ("V2", "Home")]
        assert media_batches(conn) == [("LOT-A", 2), ("LOT-B", 1)]
        words = [disc_status_word(conn, d) for _lbl, d in found]
        assert words == ["in service", "lost"]
    finally:
        conn.close()


def test_a_later_record_without_a_batch_keeps_it(catalog: Path):
    """FMA-04: a record that gives no batch never blanks one."""
    conn = get_connection(catalog)
    try:
        set_media_batch(conn, 1, "Home", "LOT-A")
        add_volume_copy(conn, 1, "Home")
        assert discs_from_media_batch(conn, "LOT-A")[0][0] == "V1"
    finally:
        conn.close()


# ---------------------------------------------------------------------
# lcsas status --media-batch
# ---------------------------------------------------------------------


def test_status_lists_the_discs_of_one_batch(catalog: Path, caplog):
    conn = get_connection(catalog)
    set_media_batch(conn, 1, "Home", "LOT-A")
    set_media_batch(conn, 3, "Bank", "LOT-A")
    set_media_batch(conn, 1, "Bank", "LOT-B")
    conn.commit()
    destroy_copy(conn, 3, "Bank")
    conn.close()

    assert main(["--catalog", str(catalog), "status", "--media-batch",
                 "LOT-A"]) == 0
    text = caplog.text
    assert "2 disc(s) from media batch LOT-A, 1 in service:" in text
    assert "V1" in text and "V3" in text
    assert "destroyed" in text
    assert "lcsas consolidate --all" in text
    assert "LOT-B" not in text


def test_status_with_an_unknown_batch_names_the_known_ones(catalog: Path, caplog):
    conn = get_connection(catalog)
    set_media_batch(conn, 1, "Home", "LOT-A")
    conn.commit()
    conn.close()
    assert main(["--catalog", str(catalog), "status", "--media-batch",
                 "LOT-Z"]) == 1
    assert "No disc is recorded from media batch 'LOT-Z'" in caplog.text
    assert "LOT-A (1 disc(s))" in caplog.text


def test_status_json_refuses_media_batch(catalog: Path, capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--catalog", str(catalog), "status", "--json",
              "--media-batch", "LOT-A"])
    assert stop.value.code == 2
    assert "--media-batch" in capsys.readouterr().err


# ---------------------------------------------------------------------
# lcsas verify --media-batch
# ---------------------------------------------------------------------


def _verify_catalog(db: Path, status: str, *, copy_at: str | None = None) -> None:
    conn = get_connection(db)
    create_all(conn)
    ensure_location(conn, "Home")
    vol = create_volume(conn, "VOL_MV", "u1", "BD25", 25_000_000_000,
                        "Home", status)
    create_session(conn, media_type="BD25", staging_dir="/staging",
                   session_id="sess1")
    add_session_volume(conn, "sess1", vol.volume_id,
                       iso_path="/staging/sess1/VOL_MV.iso",
                       iso_sha256=_HASH, iso_size_bytes=4096)
    if copy_at is not None:
        add_volume_copy(conn, vol.volume_id, copy_at)
    conn.commit()
    conn.close()


def test_mark_verified_records_the_batch_on_the_disc_it_records(tmp_path):
    db = tmp_path / "c.db"
    _verify_catalog(db, "BURNED")
    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
                 "--location", "Home", "--media-batch", "LOT-A"]) == 0
    assert _batch_of(db, "VOL_MV", "Home") == "LOT-A"


def test_mark_verified_records_the_batch_on_its_only_disc(tmp_path):
    db = tmp_path / "c.db"
    _verify_catalog(db, "BURNED", copy_at="Home")
    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
                 "--media-batch", "LOT-A"]) == 0
    assert _batch_of(db, "VOL_MV", "Home") == "LOT-A"


@pytest.mark.parametrize("outcome, batch", [("PASS", "LOT-A"), ("FAIL", "")])
def test_disc_check_records_the_batch_of_a_disc_recorded_before(
        tmp_path, outcome, batch):
    """The way to give a batch to a disc recorded before #1097: read it
    back.  A failed check records nothing."""
    db = tmp_path / "c.db"
    _verify_catalog(db, "VERIFIED", copy_at="Home")
    with (
        patch("lcsas.cli.commands.verify._check_disc_for_volume",
              return_value=outcome),
        patch("lcsas.cli.commands.verify._first_disc_refusal",
              return_value=None),
    ):
        main(["--catalog", str(db), "verify", "VOL_MV", "--disc",
              "--location", "Home", "--media-batch", "LOT-A"])
    assert _batch_of(db, "VOL_MV", "Home") == batch


@pytest.mark.parametrize("extra", [["--iso"], ["--all"], ["--all", "--disc"],
                                   ["--mark-failed"]])
def test_verify_media_batch_needs_one_disc(tmp_path, caplog, extra):
    db = tmp_path / "c.db"
    _verify_catalog(db, "VERIFIED", copy_at="Home")
    label = [] if "--all" in extra else ["VOL_MV"]
    assert main(["--catalog", str(db), "verify", *label, *extra,
                 "--media-batch", "LOT-A"]) == 1
    assert ("use it when reading one volume's disc, or with --mark-verified"
            in caplog.text)
    assert _batch_of(db, "VOL_MV", "Home") == ""


# ---------------------------------------------------------------------
# lcsas catalog import-receipts --media-batch
# ---------------------------------------------------------------------


def _receipt_env(tmp_path: Path) -> tuple[Path, Path]:
    staging = tmp_path / "staging"
    staging.mkdir()
    # A finished stage leaves its session.json (#862); without it the
    # import refuses the receipts as those of a killed stage (#1318).
    (staging / "session.json").write_text("{}\n")
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path}"
staging = "{staging}"
catalog = "{db}"

[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
""")
    c = get_connection(db)
    create_all(c)
    ensure_location(c, "Offsite")
    create_session(c, "TEST_TINY", str(staging), session_id="s1")
    for label in ("VOL_R", "VOL_S"):
        vol = create_volume(c, label, f"uuid-{label}", "TEST_TINY", 1000,
                            "Offsite", "STAGING")
        add_session_volume(c, "s1", vol.volume_id,
                           str(staging / f"{label}.iso"),
                           iso_sha256="a" * 64, iso_size_bytes=2048)
    c.commit()
    c.close()
    return cfg, db


@pytest.mark.parametrize("verify_passed", [True, None])
def test_import_receipts_records_the_batch(tmp_path, caplog, verify_passed):
    cfg, db = _receipt_env(tmp_path)
    receipts = []
    for label in ("VOL_R", "VOL_S"):
        r = tmp_path / f"{label}.json"
        r.write_text(json.dumps({
            "volume_label": label, "location": "Offsite", "session_id": "s1",
            "device": "/dev/sr0", "burn_date": "2026-04-14T14:00:00+02:00",
            "iso_sha256": "a" * 64, "iso_size_bytes": 2048,
            "verify_passed": verify_passed,
        }))
        receipts.append(str(r))
    assert main(["--config", str(cfg), "catalog", "import-receipts",
                 *receipts, "--media-batch", "LOT-A"]) == 0
    assert _batch_of(db, "VOL_R", "Offsite") == "LOT-A"
    assert _batch_of(db, "VOL_S", "Offsite") == "LOT-A"
    assert "Recorded media batch LOT-A on 2 disc(s)." in caplog.text


def test_import_receipts_refuses_an_empty_batch_name(tmp_path, caplog):
    cfg, db = _receipt_env(tmp_path)
    assert main(["--config", str(cfg), "catalog", "import-receipts",
                 str(tmp_path / "none.json"), "--media-batch", " "]) == 1
    assert "Nothing was imported" in caplog.text


# ---------------------------------------------------------------------
# lcsas burn --media-batch
# ---------------------------------------------------------------------

_BURN = "lcsas.burn.orchestrator.BurnOrchestrator.burn_session"


@pytest.fixture
def burn_env(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    assert len(env["manifests"]) == 2
    yield env
    env["conn"].close()


def _fake_burn(env, *, stop_after: int | None = None):
    """Record a disc for each volume of the session, as a burn does;
    with *stop_after*, stop (Ctrl-C) after that many discs."""
    def burn(**kwargs):
        conn = env["conn"]
        for n, m in enumerate(env["manifests"]):
            if stop_after is not None and n == stop_after:
                raise KeyboardInterrupt
            add_volume_copy(conn, m.volume_id, kwargs["location"])
        return []
    return burn


def test_burn_records_the_batch_on_every_disc_it_records(burn_env, caplog):
    env = burn_env
    with patch(_BURN, side_effect=_fake_burn(env)), \
            patch("os.path.exists", return_value=True):
        rc = main(["--config", env["cfg"], "burn", "--session", "latest",
                   "--media-batch", "LOT-A", "--create-location"])
    assert rc == 0, caplog.text
    batches = [r[0] for r in env["conn"].execute(
        "SELECT media_serial FROM volume_copies")]
    assert batches == ["LOT-A", "LOT-A"]
    assert "Recorded media batch LOT-A on 2 disc(s)" in caplog.text


def test_a_stopped_burn_still_records_the_batch_of_its_discs(burn_env, caplog):
    env = burn_env
    with patch(_BURN, side_effect=_fake_burn(env, stop_after=1)), \
            patch("os.path.exists", return_value=True):
        rc = main(["--config", env["cfg"], "burn", "--session", "latest",
                   "--media-batch", "LOT-A", "--create-location"])
    assert rc != 0
    rows = env["conn"].execute(
        "SELECT volume_id, media_serial FROM volume_copies").fetchall()
    assert [(r[0], r[1]) for r in rows] == [
        (env["manifests"][0].volume_id, "LOT-A")]


def test_burn_leaves_an_older_disc_alone(burn_env):
    """A disc this run did not burn (recorded before it started) keeps
    its own batch."""
    env = burn_env
    first, second = env["manifests"]
    ensure_location(env["conn"], "Home_Shelf")
    add_volume_copy(env["conn"], second.volume_id, "Home_Shelf",
                    burn_date="2020-01-01T00:00:00+00:00",
                    media_serial="OLD-LOT")

    def burn(**kwargs):
        add_volume_copy(env["conn"], first.volume_id, kwargs["location"])
        return []

    with patch(_BURN, side_effect=burn), \
            patch("os.path.exists", return_value=True):
        assert main(["--config", env["cfg"], "burn", "--session", "latest",
                     "--location", "Home_Shelf", "--allow-other-location",
                     "--media-batch", "LOT-A"]) == 0
    got = dict(env["conn"].execute(
        "SELECT volume_id, media_serial FROM volume_copies").fetchall())
    assert got == {first.volume_id: "LOT-A", second.volume_id: "OLD-LOT"}


def test_burn_refuses_an_empty_batch_name_before_burning(burn_env, caplog):
    env = burn_env
    with patch(_BURN) as burn:
        assert main(["--config", env["cfg"], "burn", "--session", "latest",
                     "--media-batch", ""]) == 1
    burn.assert_not_called()
    assert "Nothing was burned" in caplog.text
