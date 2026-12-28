"""#1299: a hint that says to stage a location's packs again names the
collection kept there, whose media type, backup sets and minimum fill
``stage --for-location`` leaves out; with no collection it is unchanged."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.burn.next_step import (
    ANY_LOCATION,
    VolumeStep,
    Why,
    _stale_steps,
    restage_hint,
)
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.cli.main import main
from lcsas.config.restage import (
    next_stage_command,
    restage_command,
    stage_command,
    use_collections,
    with_collections,
)
from lcsas.config.settings import CollectionConfig, LCSASConfig
from lcsas.db.connection import get_connection
from lcsas.db.lifecycle import stage_back_text
from lcsas.db.packs import list_packs
from lcsas.db.sessions import (
    add_session_volume,
    create_session,
    get_latest_session,
    get_session_volumes,
)
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume, list_volumes
from tests.unit.test_collections import _BANK, _setup, _stage
from tests.unit.unverified_stage import STAGE


def _config(tmp_path: Path, **kept: str) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "c.db",
        collections={
            name: CollectionConfig(name=name, location=location, repos=("fam",))
            for name, location in kept.items()})


@pytest.fixture(autouse=True)
def _none_after() -> Iterator[None]:
    yield
    use_collections(None)


def test_without_collections_the_command_is_unchanged(tmp_path: Path) -> None:
    for config in (None, _config(tmp_path)):
        use_collections(config)
        assert stage_command("Bank_Box") == (
            "lcsas stage --for-location Bank_Box")
        assert stage_command(ANY_LOCATION) == (
            "lcsas stage --for-location <location>")
        assert next_stage_command() == "lcsas stage"


def test_the_collection_of_the_location_is_named(tmp_path: Path) -> None:
    use_collections(_config(tmp_path, home="Home_Shelf", bank="Bank_Box"))
    assert stage_command("Bank_Box") == "lcsas stage --collection bank"
    assert stage_command("Attic") == "lcsas stage --for-location Attic"
    assert stage_command(ANY_LOCATION) == (
        "lcsas stage --collection <bank|home>")
    assert next_stage_command() == "lcsas stage --collection <bank|home>"


def test_two_collections_of_one_location(tmp_path: Path) -> None:
    use_collections(_config(tmp_path, big="Bank_Box", small="Bank_Box"))
    assert stage_command("Bank_Box") == "lcsas stage --collection <big|small>"


def test_the_texts_of_the_burn_plan_name_it(tmp_path: Path) -> None:
    use_collections(_config(tmp_path, bank="Bank_Box"))
    want = "'lcsas stage --collection bank'"
    assert want in restage_hint("Bank_Box")
    # lcsas.db's text, as consolidate prints it.
    back = stage_back_text(["Attic", "Bank_Box"])
    assert with_collections(back) == back.replace(
        "--for-location Bank_Box", "--collection bank")
    assert "'lcsas stage --for-location Attic'" in with_collections(back)
    gone = VolumeStep(1, "V1", "BD25", Why.ISO_GONE, "Bank_Box", False)
    assert want in gone.note
    # Discs at two places: a command for each, as they differ.
    _first, restage = _stale_steps(
        [("V1", "Attic", None), ("V1", "Bank_Box", None)], one=True)
    assert restage == (
        "stage the packs again with 'lcsas stage --for-location Attic' and "
        "'lcsas stage --collection bank', and burn the new volumes.")


def _with_disc(db: Path, location: str) -> None:
    """Every pack on one verified volume with one disc at *location*."""
    conn = get_connection(db)
    vol = create_volume(
        conn, label="T_1", uuid="u1", media_type="TEST_TINY",
        capacity_bytes=2_097_152, location=location, status="VERIFIED")
    bulk_link_packs(conn, vol.volume_id, [p.pack_id for p in list_packs(conn)])
    add_volume_copy(conn, vol.volume_id, location,
                    burn_date="2026-12-01T10:00:00.000+00:00")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("bank", [True, False])
def test_disc_destroy_and_status_name_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bank: bool,
) -> None:
    cfg, db = _setup(tmp_path, _BANK if bank else "")
    _with_disc(db, "Bank_Box")
    want = ("lcsas stage --collection bank" if bank
            else "lcsas stage --for-location Bank_Box")
    assert main(["--config", str(cfg), "disc", "destroy", "T_1", "Bank_Box",
                 "--lost", "--yes"]) == 0
    assert f"back up to date, run: {want}" in capsys.readouterr().out
    assert main(["--config", str(cfg), "status"]) == 0
    assert f"of their pack(s): run '{want}'" in capsys.readouterr().out
    # Nothing is kept for the next command of this process.
    assert stage_command("Bank_Box") == "lcsas stage --for-location Bank_Box"


@pytest.mark.parametrize(("args", "warned"), [
    (["--for-location", "Bank_Box"], "lcsas stage --collection bank"),
    ([], "lcsas stage --collection bank"),
    (["--for-location", "Attic"], None),
    (["--collection", "bank"], None),
])
def test_a_stage_that_bypasses_a_collection_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    args: list[str], warned: str | None,
) -> None:
    cfg, _db = _setup(tmp_path, _BANK, locations=("Bank_Box", "Attic"))
    assert main(["--config", str(cfg), *STAGE, "--dry-run", *args]) == 0
    text = capsys.readouterr().out
    found = re.search(r"this stage uses no collection.*run: (.*)", text)
    assert (found.group(1) if found else None) == warned


def test_a_config_without_collections_does_not_warn(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, _db = _setup(tmp_path)
    assert main(["--config", str(cfg), *STAGE, "--dry-run"]) == 0
    assert "uses no collection" not in capsys.readouterr().out


def test_a_replacement_passes_the_minimum_fill(tmp_path: Path) -> None:
    """--partial is named to replace a disc, and only by a collection with
    a minimum fill; a stage of new packs keeps waiting for that fill."""
    config = _config(tmp_path, bank="Bank_Box", home="Home_Shelf")
    config.collections["bank"] = replace(
        config.collections["bank"], min_fill_pct=50.0)
    use_collections(config)
    want = "lcsas stage --collection bank --partial"
    assert restage_command("Bank_Box") == want
    assert f"'{want}'" in restage_hint("Bank_Box")
    assert f"'{want}'" in with_collections(stage_back_text(["Bank_Box"]))
    assert restage_command("Home_Shelf") == "lcsas stage --collection home"
    assert restage_command("Attic") == "lcsas stage --for-location Attic"
    assert stage_command("Bank_Box") == "lcsas stage --collection bank"
    assert next_stage_command() == "lcsas stage --collection <bank|home>"
    use_collections(None)
    assert restage_command("Bank_Box") == (
        "lcsas stage --for-location Bank_Box")


@pytest.mark.parametrize("path_recorded", [True, False])
def test_the_stage_before_burn_latest_stages_a_small_replacement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path_recorded: bool,
) -> None:
    """A burn at the bank finds the ISO gone.  The stage it names must
    stage the packs although they are below the minimum fill: held back,
    it exits 0 and the 'burn --session latest' after it burns an older
    session."""
    cfg, db = _setup(tmp_path, _BANK + "min_fill_pct = 90\n",
                     locations=("Bank_Box", "Home_Shelf"))
    _with_disc(db, "Home_Shelf")
    conn = get_connection(db)
    [volume] = list_volumes(conn)
    create_session(conn, "TEST_TINY", str(tmp_path / "cleaned"), "S1")
    conn.execute("UPDATE burn_sessions SET created_at = "
                 "'2026-12-01T09:00:00.000+00:00'")
    add_session_volume(
        conn, "S1", volume.volume_id,
        str(tmp_path / "cleaned" / "gone.iso") if path_recorded else "",
        iso_sha256="0" * 64)
    conn.commit()
    conn.close()

    with patch.object(BurnOrchestrator, "_assert_blank_media"):
        assert main(["--config", str(cfg), "burn", "--session", "latest",
                     "--device", "/dev/null", "--location", "Bank_Box",
                     "--no-prompt"]) == 1
    said = capsys.readouterr()
    found = re.search(
        r"lcsas (stage [^&,]*?)(?:,| &&) (?:then )?"
        r"lcsas burn --session latest --location Bank_Box",
        said.out + said.err)
    assert found is not None, said
    assert _stage(cfg, *found.group(1).split()[1:]) == 0
    conn = get_connection(db)
    latest = get_latest_session(conn).session_id
    assert latest != "S1"
    assert get_session_volumes(conn, latest)
    conn.close()
