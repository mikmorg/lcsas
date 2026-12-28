"""#1302: ``lcsas consolidate --collection NAME``.

With collections the owner had to type a location, a media type and the
labels of the volumes kept there, and a volume with discs at two locations
was stuck: once consolidated for the first it is CONSOLIDATING, and the
run for the second was refused.  ``--collection`` sets the first three,
its discs follow the one-location rule (#1292), and the way out for such
a volume is said.  The whole recipe on real repositories is
tests/integration/test_consolidate_collections_1302.py.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.db.connection import get_connection
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import get_volume_by_label
from lcsas.utils.timestamps import utc_now
from tests.unit.test_consolidate_all import _run, _statuses
from tests.unit.test_consolidate_execute import archive as archive  # noqa: F401 - fixture
from tests.unit.test_stage_full_copy_1292 import (
    ALL,
    BANK,
    FIRST,
    LAST,
    OLD,
    _disc_snapshots,
    _env,
    _pack_list_labels,
)
from tests.unit.volume_status import force_status

_WAY_OUT = (
    "It also has discs at Vault, for which other volumes are staged. A "
    "volume is consolidated once, so when the new volumes are burned and "
    "their discs checked: run 'lcsas consolidate --deprecate OLD_1 "
    "--allow-fewer-locations', then for Vault 'lcsas stage --collection "
    "vault --partial', and burn what that stages. Keep the old discs at "
    "Vault until then.")


@pytest.fixture
def two(archive):  # noqa: F811
    """OLD_0 has a disc at Home, OLD_1 one at Home and one at Vault."""
    cfg, db = archive
    with Path(cfg).open("a") as f:
        f.write(
            "[collections.home]\nlocation = 'Home'\n"
            "media_types = ['TEST_TINY', 'TEST_SMALL']\nrepos = ['test']\n"
            "[collections.vault]\nlocation = 'Vault'\n"
            "media_type = 'TEST_TINY'\nmin_fill_pct = 50\n"
            "repos = ['test']\n")
    conn = get_connection(db)
    add_volume_copy(conn, get_volume_by_label(conn, "OLD_1").volume_id,
                    "Vault")
    conn.commit()
    conn.close()
    return cfg, db


def _new(db) -> list[tuple[str, str]]:
    conn = get_connection(db)
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT media_type, location FROM volumes "
            "WHERE label LIKE 'NEW%'")]
    finally:
        conn.close()


def test_all_takes_the_volumes_kept_only_there(two, caplog) -> None:
    cfg, db = two
    assert _run(cfg, "--all", "--collection", "home") == 0, caplog.text
    assert "Source volumes: OLD_0\n" in caplog.text
    assert "Target media:  TEST_SMALL" in caplog.text  # the largest listed
    assert ("Left out 1 volume(s) that also have discs at another location: "
            "OLD_1 (Vault). Consolidate each by its label") in caplog.text
    assert ("To stage the new volumes: lcsas consolidate --all --collection "
            "home --execute") in caplog.text
    assert ("run: lcsas consolidate --deprecate --all --collection home"
            ) in caplog.text

    assert _run(cfg, "--all", "--collection", "home", "--execute") == 0
    assert _statuses(db)["OLD_0"] == "CONSOLIDATING"
    assert _statuses(db)["OLD_1"] == "VERIFIED"
    assert _new(db) == [("TEST_SMALL", "Home")]
    assert "It also has discs" not in caplog.text


def test_all_does_not_speak_of_volumes_kept_elsewhere(
        two, caplog) -> None:
    cfg, db = two
    # Only OLD_1 has a disc at Vault, and one at Home too.
    assert _run(cfg, "--all", "--collection", "vault") == 1
    assert "OLD_1 (Home)" in caplog.text
    assert "OLD_0" not in caplog.text
    assert ("Every volume with a disc at Vault has one elsewhere too"
            in caplog.text)


@pytest.mark.parametrize(("argv", "said"), [
    (["--location", "Home"], "do not also pass --location."),
    (["--media-type", "TEST_TINY", "--location", "Home"],
     "do not also pass --location, --media-type."),
])
def test_flags_the_collection_sets_are_refused(
        two, capsys, caplog, argv, said) -> None:
    cfg, _db = two
    assert _run(cfg, "--all", "--collection", "home", *argv) == 1
    got = capsys.readouterr()
    assert said in caplog.text + got.out + got.err


def test_an_unknown_collection_is_refused(two, capsys, caplog) -> None:
    cfg, _db = two
    assert _run(cfg, "--all", "--collection", "attic") == 1
    got = capsys.readouterr()
    assert "Unknown collection 'attic'" in caplog.text + got.out + got.err


def test_a_named_volume_with_no_disc_there_is_refused(two, caplog) -> None:
    cfg, db = two
    assert _run(cfg, "OLD_0", "--collection", "vault", "--execute") == 1
    assert ("--collection vault consolidates the volumes kept at Vault, and "
            "OLD_0 has no disc in service there.") in caplog.text
    assert _statuses(db)["OLD_0"] == "VERIFIED"


def test_the_way_out_for_a_volume_of_two_locations(two, caplog) -> None:
    """Said after the stage, and when the second location is tried."""
    cfg, db = two
    assert _run(cfg, "OLD_1", "--collection", "home", "--execute") == 0
    assert _WAY_OUT in caplog.text
    # Not the burn of the same volumes at the other collection's location.
    assert "--location Vault" not in caplog.text
    caplog.clear()
    assert _run(cfg, "OLD_1", "--collection", "vault", "--execute") == 1
    assert "Volume OLD_1 is CONSOLIDATING" in caplog.text
    assert _WAY_OUT in caplog.text
    # The location it was consolidated for has no such step.
    assert "discs at Home" not in caplog.text


def test_deprecate_all_takes_the_sources_of_that_collection(
        two, caplog) -> None:
    cfg, db = two
    assert _run(cfg, "--all", "--collection", "home", "--execute") == 0
    conn = get_connection(db)
    [new] = [r[0] for r in conn.execute(
        "SELECT volume_id FROM volumes WHERE label LIKE 'NEW%'")]
    force_status(conn, new, "VERIFIED")
    add_volume_copy(conn, new, "Home", last_verified_at=utc_now(),
                    commit=False)
    conn.commit()
    conn.close()
    assert _run(cfg, "--deprecate", "--all", "--collection", "vault",
                "--yes") == 1
    assert "No volume is CONSOLIDATING for Vault" in caplog.text
    assert _run(cfg, "--deprecate", "--all", "--collection", "home",
                "--yes") == 0, caplog.text
    assert _statuses(db)["OLD_0"] == "DEPRECATED"
    assert _statuses(db)["OLD_1"] == "VERIFIED"


@pytest.mark.parametrize(("argv", "held"), [
    (["--collection", "home"], "Home"),
    (["--location", "Home", "--media-type", "TEST_TINY"], None),
])
def test_only_a_collections_discs_follow_the_one_location_rule(
        two, argv, held) -> None:
    cfg, _db = two
    with patch.object(BurnOrchestrator, "stage",
                      side_effect=ValueError("stop here")) as stage:
        assert _run(cfg, "OLD_0", *argv, "--execute") == 1
    assert stage.call_args.kwargs["for_location"] == "Home"
    assert stage.call_args.kwargs["held_location"] == held


@pytest.mark.parametrize(("held", "snapshots"), [
    (BANK, {OLD, FIRST}), (None, {OLD, FIRST, LAST, ALL})])
def test_the_new_discs_name_what_that_location_restores_alone(
        tmp_path, monkeypatch, held, snapshots) -> None:
    """Every pack is on the home discs; the stage puts one on a bank
    disc.  With the rule that disc names only the snapshots that pack
    completes, and only bank discs in its pack list."""
    orch, _conn, order, home_label = _env(tmp_path, monkeypatch,
                                          home_burned=3)
    result = orch.stage(for_location=BANK, pack_sha256s=[order[0]],
                        held_location=held, held_repos=["family"])
    [manifest] = result.manifests
    assert _disc_snapshots(manifest.staging_path) == snapshots
    named = {lab for on in _pack_list_labels(manifest.staging_path).values()
             for lab in on}
    assert (home_label in named) is (held is None)


def test_the_rule_holds_for_a_set_with_no_pack_on_those_volumes(
        tmp_path, monkeypatch) -> None:
    """The volumes consolidated hold 'family' only.  The collection keeps
    'personal' too, whose pack is on a home disc: the new bank disc does
    not name its snapshots as if the bank could restore them."""
    orch, conn, _order, _home = _env(tmp_path, monkeypatch,
                                     home_burned=3, sets=2)
    packs = [str(r[0]) for r in conn.execute(
        "SELECT sha256 FROM packs WHERE repo_id = 'family'")]
    result = orch.stage(for_location=BANK, pack_sha256s=packs[:1],
                        held_location=BANK,
                        held_repos=["family", "personal"])
    [manifest] = result.manifests
    assert _disc_snapshots(manifest.staging_path, "personal") == {OLD}


def test_the_collection_s_repositories_must_be_in_the_catalog(
        two, caplog) -> None:
    from lcsas.db.repos import set_repo_status

    cfg, db = two
    conn = get_connection(db)
    set_repo_status(conn, "test", "retired")
    conn.commit()
    conn.close()
    assert _run(cfg, "OLD_0", "--collection", "home") == 1
    assert "collection 'home'" in caplog.text and "retired" in caplog.text


def test_the_sets_of_the_collection_are_passed(two) -> None:
    cfg, _db = two
    with patch.object(BurnOrchestrator, "stage",
                      side_effect=ValueError("stop here")) as stage:
        assert _run(cfg, "OLD_0", "--collection", "home", "--execute") == 1
    assert stage.call_args.kwargs["held_repos"] == ["test"]
