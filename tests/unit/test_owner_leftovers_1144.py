"""#1144: owner CLI leftovers of #1009.

- ``burn`` refuses to burn a burned volume again from a session staged
  before a password split (``--reburn``, or a disc for another
  location), as it refuses the session's never-burned volumes.
- ``status --json`` carries the "staged before a password split"
  warning as ``staged_before_split``.
- ``password card`` refuses an ``EDIT ME`` (or example) password hint.
- Help text carries no ``(#NNN)`` issue references.
- The orchestrator's owner messages say "Repository", not "repo".
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from lcsas.burn.next_step import RefusalKind, plan_burn
from lcsas.cli.main import main
from tests.unit.split_rows import write_split_row
from tests.unit.test_burn_keeps_status import _burn, _setup
from tests.unit.test_cli_key import _config_file
from tests.unit.tiny_media import tiny_pack_size

AFTER = "2999-01-01T00:00:00.000+00:00"
BEFORE = "2000-01-01T00:00:00.000+00:00"


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _split(env: dict, *, when: str) -> None:
    conn = env["conn"]
    (repo_id,) = conn.execute("SELECT repo_id FROM repositories").fetchone()
    write_split_row(conn, repo_id, 2, 3, 12345, split_at=when)
    conn.commit()


@pytest.fixture
def burned(tmp_path, monkeypatch):
    """One volume burned and verified at Home; its ISO is kept."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    _burn(env)
    assert env["conn"].execute(
        "SELECT status FROM volumes").fetchone()[0] == "VERIFIED"
    yield env
    env["conn"].close()


@pytest.fixture
def fake_burn(monkeypatch):
    """``burn_session`` replaced: the calls the CLI would have made."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    calls: list[dict] = []

    def _fake(self, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(BurnOrchestrator, "burn_session", _fake)
    return calls


def _burn_cli(env: dict, *extra: str) -> list[str]:
    return ["--config", env["cfg"], "burn", "--session", env["session_id"],
            "--device", env["db"], "--no-prompt", *extra]


# -- 1. burn of a burned volume after a split --------------------------------

def _split_refusals(conn, sid: str, location: str, *, reburn: bool):
    """The plan's split refusals of a burn of *sid* at *location*."""
    return [r for r in plan_burn(conn, sid, location, reburn=reburn).refusals
            if r.split is not None]


def test_found_for_another_location_and_for_reburn_only(burned):
    conn, sid, label = burned["conn"], burned["session_id"], burned["label"]
    assert _split_refusals(conn, sid, "Bank", reburn=False) == []
    _split(burned, when=AFTER)
    # Home has its verified disc: a plain burn skips it, --reburn burns it.
    assert _split_refusals(conn, sid, "Home", reburn=False) == []
    [home] = _split_refusals(conn, sid, "Home", reburn=True)
    [bank] = _split_refusals(conn, sid, "Bank", reburn=False)
    assert home.kind is bank.kind is RefusalKind.SPLIT_BURNED
    # The disc at Home is replaced: deprecated first.  None at Bank.
    assert f"'lcsas disc deprecate {label} Home'" in home.fix
    assert "disc deprecate" not in bank.fix
    assert bank.split is not None
    assert bank.split.labels == (label,)
    assert bank.split.repositories == ("Family",)
    assert bank.split.split_on.day_text == "2999-01-01"


def test_a_split_before_the_stage_or_a_cleaned_iso_is_not(burned):
    conn, sid = burned["conn"], burned["session_id"]
    _split(burned, when=BEFORE)
    assert _split_refusals(conn, sid, "Bank", reburn=True) == []
    conn.execute("DELETE FROM key_escrow")
    _split(burned, when=AFTER)
    for (iso,) in conn.execute("SELECT iso_path FROM session_volumes"):
        Path(iso).unlink()
    # No ISO to burn: the burn stops on that itself.
    assert _split_refusals(conn, sid, "Bank", reburn=True) == []


def test_burn_refuses_reburn_after_a_split(burned, fake_burn, caplog):
    sid, label = burned["session_id"], burned["label"]
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_cli(burned, "--location", "Home", "--reburn")) == 1
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert fake_burn == []
    (error,) = errors
    text = error.getMessage()
    assert (f"Burn session {sid} ({label}) was staged before the password "
            f"of 'Family' was split (2999-01-01)") in text, text
    assert "would not know which share cards rebuild the password" in text
    assert "That volume was burned before" in text
    assert f"'lcsas disc deprecate {label} Home'" in text
    assert "'lcsas stage --for-location Home'" in text
    assert f"'lcsas stage --clean --session {sid}'" in text
    assert "session abort" not in text
    assert text.endswith("Nothing was burned.")


def test_burn_refuses_a_disc_for_another_location(burned, fake_burn, caplog):
    sid = burned["session_id"]
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_cli(burned, "--location", "Bank")) == 1
        text = _messages(caplog)
    assert fake_burn == []
    assert f"Burn session {sid} (" in text
    assert "'lcsas stage --for-location Bank'" in text
    assert "disc deprecate" not in text


def test_an_unverified_disc_there_is_deprecated_first(burned, fake_burn,
                                                     caplog):
    """A disc in service but not verified (a receipt imported, say) is
    not skipped by a plain burn, and holds the packs at that location:
    'stage --for-location' stages them only once it is deprecated."""
    label = burned["label"]
    burned["conn"].execute("UPDATE volume_copies SET last_verified_at = NULL")
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_cli(burned, "--location", "Home")) == 1
    assert fake_burn == []
    assert (f"record its disc at Home as deprecated ('lcsas disc deprecate "
            f"{label} Home'), then stage the packs again") in caplog.text


def test_burn_goes_ahead_when_nothing_stale_is_burned(burned, fake_burn,
                                                      caplog):
    """A plain burn at Home burns nothing (skipped, #814); a split older
    than the session burns."""
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        assert main(_burn_cli(burned, "--location", "Home")) == 0, caplog.text
    assert len(fake_burn) == 1
    burned["conn"].execute("DELETE FROM key_escrow")
    _split(burned, when=BEFORE)
    assert main(_burn_cli(burned, "--location", "Bank")) == 0
    assert main(_burn_cli(burned, "--location", "Home", "--reburn")) == 0
    assert len(fake_burn) == 3


def test_dry_run_warns_for_the_reburn(burned, caplog):
    _split(burned, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_cli(burned, "--location", "Home", "--dry-run")) == 0
        plain = _messages(caplog)
        caplog.clear()
        assert main(_burn_cli(burned, "--location", "Home", "--dry-run",
                              "--reburn")) == 0
        reburn = _messages(caplog)
    assert "was staged before the password" not in plain
    assert "was staged before the password of 'Family'" in reburn
    assert "A burn refuses this session." in reburn


@pytest.fixture
def partial(tmp_path, monkeypatch):
    """Two volumes of one session: the first burned at Home, the second
    never burned (its burn failed verification and recorded no disc)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3,
                 pack_size=tiny_pack_size(2))
    first, second = (m.volume_label for m in env["manifests"])
    env["bad"].add(second)
    _burn(env)
    env["labels"] = (first, second)
    yield env
    env["conn"].close()


def test_a_partial_session_names_both_remedies(partial, fake_burn, caplog):
    first, second = partial["labels"]
    sid = partial["session_id"]
    status = dict(partial["conn"].execute("SELECT label, status FROM volumes"))
    assert status[first] == "VERIFIED"
    assert status[second] in ("STAGING", "BURNING")
    _split(partial, when=AFTER)
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(_burn_cli(partial, "--location", "Home", "--reburn")) == 1
        errors = [r.getMessage() for r in caplog.records
                  if r.levelno == logging.ERROR]
    assert fake_burn == []
    never, again = errors
    # #1318: the first volume's disc is in service at Home, so the abort
    # of the fix carries the flag 'session abort' asks for.
    assert f"({second})" in never and (
        f"'lcsas session abort {sid} --allow-incomplete-location'" in never)
    assert f"({first})" in again and "burned before" in again


# -- 2. status --json ----------------------------------------------------------

@pytest.fixture
def waiting(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    yield env
    env["conn"].close()


def test_status_json_lists_a_session_staged_before_a_split(waiting, capsys,
                                                         caplog):
    cfg, sid = waiting["cfg"], waiting["session_id"]
    assert main(["--config", cfg, "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["staged_before_split"] == []
    _split(waiting, when=AFTER)
    assert main(["--config", cfg, "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    (label,) = doc["waiting"]
    assert doc["staged_before_split"] == [{
        "session_id": sid, "labels": [label],
        "repositories": ["Family"], "split_on": "2999-01-01",
    }]
    # The text output warns of the same session.
    with caplog.at_level(logging.INFO):
        assert main(["--config", cfg, "status"]) == 0
    assert f"Burn session {sid} ({label}) was staged before" in caplog.text


# -- 3. password card ------------------------------------------------------------

def _card_config(tmp_path: Path, hint: str | None) -> Path:
    cfg = _config_file(tmp_path)
    if hint is not None:
        cfg.write_text(cfg.read_text()
                       + f'[survivability]\npassword_hints = "{hint}"\n')
    return cfg


def test_password_card_refuses_a_placeholder_hint(tmp_path, capsys):
    """The wiring: tests/unit/test_owner_text.py has every placeholder."""
    cfg = _card_config(
        tmp_path,
        "EDIT ME: who holds the password, for example: Ask my sister Ann")
    out_file = tmp_path / "card.txt"
    assert main(["--config", str(cfg), "password", "card"]) == 1
    got = capsys.readouterr()
    assert "LCSAS PASSWORD CARD" not in got.out
    assert "password_hints still holds a placeholder" in got.err
    assert "No card was printed." in got.err
    assert main(["--config", str(cfg), "password", "card",
                 "--output", str(out_file)]) == 1
    assert not out_file.exists()


def test_password_card_prints_a_real_hint_or_a_blank(tmp_path, capsys):
    cfg = _card_config(tmp_path, "Ask my sister Ann")
    assert main(["--config", str(cfg), "password", "card"]) == 0
    assert "Ask my sister Ann" in capsys.readouterr().out
    blank = tmp_path / "blank"
    blank.mkdir()
    cfg = _card_config(blank, None)
    assert main(["--config", str(cfg), "password", "card"]) == 0
    assert "(fill in where copies are kept)" in capsys.readouterr().out


# -- 4. help text ----------------------------------------------------------------

def test_help_names_no_issue_numbers():
    from tests.unit.test_cli_help_golden import help_dump

    assert re.findall(r"\(?#\d{2,}\)?", help_dump()) == []


# -- 5. "Repository", not "repo" ---------------------------------------------------

def test_orchestrator_owner_messages_say_repository():
    import lcsas.burn.orchestrator as orchestrator

    source = Path(orchestrator.__file__).read_text(encoding="utf-8")
    assert re.findall(r"""["']repo '""", source) == []
