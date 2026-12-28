"""#1302: discs of one collection's volumes burned for another's location.

Once a volume had a disc, ``burn --location`` took any location without a
word.  With collections each location has volumes of its own, so the wrong
name spent a set of blanks and left the location behind.  The burn, its
dry run and ``catalog import-receipts`` warn now; none refuses, as a
volume may have discs anywhere.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.config.restage import use_collections
from lcsas.db.locations import ensure_location
from lcsas.db.volume_copies import deprecate_copy
from lcsas.db.volumes import get_volume_by_label
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_receipt_split_warn_1152 import _import, _receipt

_BURN = "lcsas.burn.orchestrator.BurnOrchestrator.burn_session"
_SAID = "has volumes of its own"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """One volume staged for Home, its disc there burned; 'home' keeps
    Home, 'bank' keeps Bank, and no collection keeps Attic."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [env["label"]] = [m.volume_label for m in env["manifests"]]
    conn = env["conn"]
    ensure_location(conn, "Attic")
    [(repo_id, mirror)] = conn.execute(
        "SELECT repo_id, mirror_path FROM repositories").fetchall()
    conn.commit()
    env["plain"] = Path(env["cfg"]).read_text() + (
        f'[repos.{repo_id}]\nmirror_path = "{mirror}"\n')
    Path(env["cfg"]).write_text(env["plain"] + "".join(
        f'[collections.{name}]\nlocation = "{place}"\n'
        f'repos = ["{repo_id}"]\n'
        for name, place in (("home", "Home"), ("bank", "Bank"))))
    _burn(env, location="Home")
    yield env
    use_collections(None)
    conn.close()


def _said(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if _SAID in r.getMessage()]


def _cli_burn(env, caplog, *extra: str) -> list[str]:
    """The warnings of ``lcsas burn``, which goes on and exits 0."""
    caplog.clear()
    with (caplog.at_level(logging.INFO),
          patch(_BURN, return_value=[]) as burn,
          patch("os.path.exists", return_value=True)):
        assert main(["--config", env["cfg"], "burn", "--session", "latest",
                     *extra]) == 0
    assert burn.called is ("--dry-run" not in extra)
    return _said(caplog)


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_burn_warns_and_goes_on(env, caplog, dry_run) -> None:
    [text] = _cli_burn(env, caplog, "--location", "Bank", *dry_run)
    assert text == (
        f"WARNING: {env['label']} was staged for Home (collection 'home'), "
        f"not for Bank. Bank has volumes of its own, with the media type "
        f"and the repositories of collection 'bank': 'lcsas stage "
        f"--collection bank' makes them. This burn is not refused; stop "
        f"here if you did not mean a disc of another collection for Bank.")


@pytest.mark.parametrize("where", [
    pytest.param(["--location", "Attic"], id="no-collection-there"),
    pytest.param(["--location", "Home", "--reburn"], id="its-own"),
])
def test_no_warning_elsewhere(env, caplog, where) -> None:
    assert _cli_burn(env, caplog, *where) == []


def test_no_warning_to_replace_a_disc_there(env, caplog) -> None:
    _burn(env, location="Bank")
    assert _cli_burn(env, caplog, "--location", "Bank", "--reburn") == []


def test_no_warning_after_the_disc_there_was_deprecated(env, caplog) -> None:
    _burn(env, location="Bank")
    vol = get_volume_by_label(env["conn"], env["label"])
    deprecate_copy(env["conn"], vol.volume_id, "Bank")
    env["conn"].commit()
    assert _cli_burn(env, caplog, "--location", "Bank") == []


def test_no_warning_without_collections(env, caplog) -> None:
    Path(env["cfg"]).write_text(env["plain"])
    assert _cli_burn(env, caplog, "--location", "Bank") == []


def test_none_when_the_volume_was_staged_where_no_collection_is(
        env, caplog) -> None:
    env["conn"].execute("UPDATE volumes SET location = 'Attic'")
    env["conn"].commit()
    assert _cli_burn(env, caplog, "--location", "Bank") == []


def test_receipt_import_says_it_too(env, caplog) -> None:
    code, _text = _import(env, caplog,
                          _receipt(env, env["label"], location="Bank"))
    assert code == 0
    [text] = _said(caplog)
    assert text.startswith(f"WARNING: {env['label']} was staged for Home")
    assert text.endswith("The disc is recorded at Bank all the same.")
    assert env["conn"].execute(
        "SELECT COUNT(*) FROM volume_copies WHERE location = 'Bank'",
    ).fetchone()[0] == 1
    # Not for a disc of a location no collection keeps.
    code, _text = _import(env, caplog,
                          _receipt(env, env["label"], location="Attic"))
    assert code == 0 and _said(caplog) == []


@pytest.mark.parametrize("deprecated", [False, True])
def test_receipt_of_a_replacement_disc_says_nothing(
        env, caplog, deprecated) -> None:
    code, _text = _import(env, caplog,
                          _receipt(env, env["label"], location="Bank"))
    assert code == 0 and len(_said(caplog)) == 1
    if deprecated:
        vol = get_volume_by_label(env["conn"], env["label"])
        deprecate_copy(env["conn"], vol.volume_id, "Bank")
        env["conn"].commit()
        time.sleep(0.01)  # burned after that was recorded
    code, _text = _import(env, caplog, _receipt(
        env, env["label"], location="Bank", name="_again"))
    assert code == 0 and _said(caplog) == []
    assert env["conn"].execute(
        "SELECT COUNT(*) FROM volume_copies WHERE location = 'Bank'",
    ).fetchone()[0] == 2


@pytest.mark.parametrize("collections", [True, False])
def test_a_good_burn_does_not_name_the_burn_it_warns_of(
        env, caplog, tmp_path, collections) -> None:
    if not collections:
        Path(env["cfg"]).write_text(env["plain"])
    receipts = _burn(env, location="Home", reburn=True)
    drive = tmp_path / "drive"
    drive.write_bytes(b"")
    caplog.clear()
    with (caplog.at_level(logging.INFO), patch(_BURN, return_value=receipts)):
        assert main(["--config", env["cfg"], "burn", "--session", "latest",
                     "--location", "Home", "--reburn", "--device",
                     str(drive), "--no-prompt"]) == 0
    text = "\n".join(r.getMessage() for r in caplog.records)
    sid = env["session_id"]
    assert f"ISOs of burn session {sid} are kept in the staging area" in text
    assert ("--location <location>" in text) is not collections
    assert ("Another collection gets volumes of its own: lcsas stage "
            "--collection bank" in text) is collections
