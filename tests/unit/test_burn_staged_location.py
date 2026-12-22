"""#1090: ``lcsas burn`` records a volume's first disc at the location the
volume was staged for.

The documented cycle runs ``lcsas burn --session latest`` with no
``--location``.  It used to record the discs at the configured default
location whenever ``--session`` was given, so after ``stage
--for-location Offsite`` the Offsite location stayed behind and the next
``stage --for-location Offsite`` staged everything again.  Owner decision
(2026-12-08): the discs are recorded where the session was staged for; a
different explicit ``--location`` is refused unless
``--allow-other-location`` confirms it, as ``catalog import-receipts``
does (#669).  Volumes that already have a verified disc take more discs
anywhere: the cycle's ``burn --session latest --location Offsite_Safe``.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.tiny_media import tiny_pack_size
from tests.unit.volume_status import force_status

_BURN = "lcsas.burn.orchestrator.BurnOrchestrator.burn_session"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Two volumes of one burn session, staged for Bank (the config's
    default location is Home_Shelf)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    assert len(env["manifests"]) == 2
    env["conn"].execute("UPDATE volumes SET location = 'Bank'")
    env["conn"].commit()
    yield env
    env["conn"].close()


def _cli_burn(env, *extra: str) -> tuple[int, object]:
    """``lcsas burn`` with the burn itself mocked: (exit code, the mock)."""
    with (
        patch(_BURN, return_value=[]) as burn,
        patch("os.path.exists", return_value=True),
    ):
        rc = main(["--config", env["cfg"], "burn", *extra])
    return rc, burn


def _burned_at(burn) -> str:
    burn.assert_called_once()
    return str(burn.call_args.kwargs["location"])


def test_session_latest_records_the_first_discs_where_they_were_staged(env):
    rc, burn = _cli_burn(env, "--session", "latest")
    assert rc == 0
    assert _burned_at(burn) == "Bank"
    assert burn.call_args.kwargs["session_ref"] == env["session_id"]


def test_the_dry_run_names_the_staged_for_location(env, caplog):
    caplog.set_level(logging.INFO)
    assert main(["--config", env["cfg"], "burn", "--session", "latest",
                 "--dry-run"]) == 0
    assert "  Location: Bank (the discs would be recorded there)" in caplog.text


@pytest.mark.parametrize("session", [None, "latest"])
def test_another_location_is_refused(env, caplog, session):
    extra = ("--session", session) if session else ()
    rc, burn = _cli_burn(env, *extra, "--location", "Home")
    assert rc == 1
    burn.assert_not_called()
    text = caplog.text
    assert "were staged for Bank, not Home" in text
    assert f"lcsas burn --session {env['session_id']}" in text
    assert "--allow-other-location" in text
    # A dry run shows the same refusal.
    assert main(["--config", env["cfg"], "burn", *extra, "--location",
                 "Home", "--dry-run"]) == 1


def test_allow_other_location_confirms_it(env):
    rc, burn = _cli_burn(env, "--session", "latest", "--location", "Home",
                         "--allow-other-location")
    assert rc == 0
    assert _burned_at(burn) == "Home"


def test_a_burn_for_one_more_location_is_not_checked(env):
    """Every volume has its verified disc: the cycle's second burn."""
    _burn(env, location="Bank")
    rc, burn = _cli_burn(env, "--session", "latest", "--location", "Home")
    assert rc == 0
    assert _burned_at(burn) == "Home"


def test_only_volumes_without_a_disc_are_checked(env, caplog):
    """A volume whose first disc failed is back in STAGING; its sibling
    has a verified disc.  Only the first counts."""
    first, second = env["manifests"]
    force_status(env["conn"], first.volume_id, "VERIFIED")
    env["conn"].commit()
    rc, burn = _cli_burn(env, "--session", "latest", "--location", "Home")
    assert rc == 1
    assert f"{second.volume_label} was staged for Bank, not Home" in caplog.text
    assert first.volume_label not in caplog.text.split("staged for")[0]


def test_with_every_volume_burned_and_no_location_the_default_stays(env):
    for m in env["manifests"]:
        force_status(env["conn"], m.volume_id, "VERIFIED")
    env["conn"].commit()
    rc, burn = _cli_burn(env, "--session", "latest", "--create-location")
    assert rc == 0
    assert _burned_at(burn) == "Home_Shelf"


def test_volumes_staged_for_different_locations_need_a_location(env, caplog):
    first, _ = env["manifests"]
    env["conn"].execute("UPDATE volumes SET location = 'Home' "
                        "WHERE volume_id = ?", (first.volume_id,))
    env["conn"].commit()
    rc, burn = _cli_burn(env, "--session", "latest")
    assert rc == 1
    burn.assert_not_called()
    assert "were staged for different locations" in caplog.text
