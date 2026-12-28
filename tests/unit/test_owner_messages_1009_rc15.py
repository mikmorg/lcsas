"""#1009 (rc15): owner messages that still said less than, or the
opposite of, the catalog's state.

- A repository registered with ``repo add`` and no ``[repos.<name>]``
  table (or none with a password_file): ``scan``, ``config check`` and
  ``stage`` say what is missing and what to add (#994), and ``stage``
  refuses it as a refusal, not as "Unexpected error".
- ``status`` has a line for a disc recorded as lost.
- ``stage`` and ``status`` no longer say the cards were "written before
  today" or ask for new cards the owner may already have made.
- After ``catalog rebuild``, a burn session whose volumes' own discs were
  read is COMPLETE, not STAGED.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from tests.unit.older_catalog import as_older
from tests.unit.test_burn_keeps_status import _burn, _setup


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


# -- a repository registered with no table ----------------------------------

def _install(tmp_path: Path, tables: str = "", defaults: str = "") -> dict[str, Path]:
    """A catalog with repository 'music' registered by 'repo add', and a
    config holding *tables* (none by default)."""
    db = tmp_path / "catalog.db"
    staging = tmp_path / "staging"
    staging.mkdir()
    mirror = tmp_path / "mirrors" / "music"
    (mirror / "data" / "ab").mkdir(parents=True)
    # Readable enough for the stage's mirror check (Q6).
    for sub in ("index", "snapshots", "keys"):
        (mirror / sub).mkdir()
    (mirror / "keys" / ("ce" * 32)).write_text("{}")
    (mirror / "config").write_text("{}")
    (mirror / "data" / "ab" / ("ab" * 32)).write_bytes(b"x" * 100)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path / 'mirrors'}"
        staging = "{staging}"
        catalog = "{db}"

        [survivability]
        password_hints = "Sealed envelope held by the test custodian"

        [defaults]
        media_type = "TEST_TINY"
        metadata_reserve_mb = 0
    """) + defaults + tables)
    assert main(["init", "--catalog", str(db)]) == 0
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    return {"db": db, "cfg": cfg, "mirror": mirror}


def _staged(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0])
    finally:
        conn.close()


def test_scan_says_a_registered_repository_with_no_table_was_not_scanned(
    tmp_path, caplog,
):
    inst = _install(tmp_path)
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "scan", "--no-snapshots"]) == 0
    text = _messages(caplog)
    assert ("WARNING: lcsas.toml has no [repos.<name>] table for 'music', "
            "so repository 'music' was not scanned.") in text
    assert "[repos.music]" in text
    assert f'mirror_path = "{inst["mirror"].resolve()}"' in text
    assert 'password_file = "<the file holding its password>"' in text
    assert ("Then run 'lcsas scan' again: 'lcsas stage' refuses to stage "
            "until then.") in text
    assert "Next: stage" not in text


def test_scan_says_a_table_with_no_password_file_lists_no_snapshots(
    tmp_path, caplog,
):
    inst = _install(tmp_path, tables=textwrap.dedent(f"""
        [repos.songs]
        mirror_path = "{tmp_path / 'mirrors' / 'music'}"
    """))
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "scan", "--no-snapshots"]) == 0
    text = _messages(caplog)
    assert ("WARNING: [repos.songs] in lcsas.toml has no password_file, so "
            "its snapshots were not listed. Set password_file in "
            "[repos.songs].") in text


def test_scan_of_a_configured_repository_says_nothing_of_tables(
    tmp_path, caplog,
):
    key = tmp_path / "music.key"
    key.write_text("pw\n")
    inst = _install(tmp_path, tables=textwrap.dedent(f"""
        [repos.music]
        mirror_path = "{tmp_path / 'mirrors' / 'music'}"
        password_file = "{key}"
    """))
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "scan", "--no-snapshots"]) == 0
    text = _messages(caplog)
    assert "[repos.<name>] table" not in text
    assert "has no password_file" not in text


def test_config_check_is_not_valid_for_a_repository_with_no_table(
    tmp_path, caplog,
):
    inst = _install(tmp_path)
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "config", "check"]) == 1
    text = _messages(caplog)
    assert "Configuration is valid." not in text
    assert ("repository 'music' is registered in the catalog, but lcsas.toml "
            "has no [repos.<name>] table for 'music': 'lcsas stage' refuses "
            "to stage. Add a [repos.<name>] table for 'music' with its "
            "password_file") in text
    assert "[repos.music]" in text


def test_the_old_config_key_names_the_flag(tmp_path, caplog):
    """#1302: a lasting switch in lcsas.toml turned the check off for
    good, and 'config check' then called the config valid."""
    inst = _install(tmp_path)
    cfg = inst["cfg"]
    cfg.write_text(cfg.read_text().replace(
        "[defaults]\n", "[defaults]\nallow_unverified_repo_format = true\n"))
    for argv in (["config", "check"], ["stage"]):
        caplog.clear()
        assert main(["--config", str(inst["cfg"]), *argv]) == 1
        text = _messages(caplog)
        assert ("[defaults] allow_unverified_repo_format was removed: "
                "delete the line.") in text
        assert "--allow-unverified-repo-format" in text
        assert "Configuration is valid." not in text


def test_config_check_leaves_a_retired_repository_out(tmp_path, caplog):
    inst = _install(tmp_path)
    assert main(["--config", str(inst["cfg"]), "repo", "retire",
                 "music"]) == 0
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "config", "check"]) == 0
    assert "[repos.<name>] table" not in _messages(caplog)


def test_stage_names_the_table_to_add(tmp_path, caplog):
    """Not "Unexpected error ... Set password_file": what is missing (no
    table to set it in) and the table to add."""
    inst = _install(tmp_path)
    caplog.clear()
    assert main(["--config", str(inst["cfg"]), "stage"]) == 1
    text = _messages(caplog)
    assert "Unexpected error" not in text
    assert "no password_file configured" in text
    assert "lcsas.toml has no [repos.<name>] table for 'music'." in text
    assert "Add a [repos.<name>] table for 'music' with its password_file" \
        in text
    assert "[repos.music]" in text
    assert "Nothing was staged." in text
    assert _staged(inst["db"]) == 0


def test_the_format_refusal_is_a_staging_error():
    """main() prints a StagingError as the refusal it is, never as
    "Unexpected error"."""
    from lcsas.burn.format_preflight import FormatDriftError
    from lcsas.exceptions import StagingError

    assert issubclass(FormatDriftError, StagingError)


def test_the_preflight_refusal_names_the_table(tmp_path):
    """The format preflight (the API's stage, with no CLI check before
    it) words a missing password_file as stage does."""
    from lcsas.burn.format_preflight import FormatDriftError
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import Reads, TableJoin

    config = LCSASConfig(mirror_base_path=Path("/srv"),
                         staging_path=Path("/srv/st"),
                         db_path=Path("/srv/catalog.db"))
    fake = MagicMock()
    fake._config = config
    # A real join, with no catalog: no repository has a table.
    fake._join.return_value = TableJoin.of(None, config, reads=Reads.PATHS)
    repo = MagicMock()
    repo.name = "music"
    repo.mirror_path = "/srv/music"
    with patch("lcsas.db.repos.get_repo", return_value=repo), \
            pytest.raises(FormatDriftError) as exc:
        BurnOrchestrator._format_preflight(fake, ["r1"])
    text = str(exc.value)
    assert "no password_file configured" in text
    assert "lcsas.toml has no [repos.<name>] table for 'music'" in text
    assert 'mirror_path = "/srv/music"' in text
    assert text.endswith("Nothing was staged.")


# -- status: a lost disc ------------------------------------------------------

@pytest.fixture
def two_places(tmp_path, monkeypatch):
    """One volume burned at Home and at Bank."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    _burn(env)
    _burn(env, "Bank")
    [manifest] = env["manifests"]
    env["label"] = manifest.volume_label
    yield env
    env["conn"].close()


def test_status_names_a_lost_disc_and_what_its_location_lacks(
    two_places, caplog,
):
    env = two_places
    label = env["label"]
    assert main(["--catalog", env["db"], "disc", "destroy", "--lost",
                 "--yes", label, "Bank"]) == 0
    caplog.clear()
    assert main(["--catalog", env["db"], "status"]) == 0
    text = _messages(caplog)
    assert (f"WARNING: 1 disc(s) recorded as lost (whereabouts unknown): "
            f"{label} at Bank. Bank lacks 3 of their pack(s): run 'lcsas "
            f"stage --for-location Bank' and burn the new volume.") in text
    assert ("If a lost disc turns up, put it back in service with 'lcsas "
            "disc reinstate <label> <location>'.") in text



def test_status_json_lists_the_lost_disc(two_places, capsys):
    env = two_places
    label = env["label"]
    assert main(["--catalog", env["db"], "disc", "destroy", "--lost",
                 "--yes", label, "Bank"]) == 0
    capsys.readouterr()
    assert main(["--catalog", env["db"], "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    # Schema v11 adds each lost disc's disc number.
    assert [{k: e[k] for k in ("label", "location")}
            for e in doc["lost_discs"]] == [{"label": label,
                                             "location": "Bank"}]
    assert all(isinstance(e["disc_number"], int) for e in doc["lost_discs"])


def test_status_of_a_lost_volume_names_its_location(two_places, caplog):
    """The last disc lost: the volume is LOST and its location lacks
    every pack of it."""
    env = two_places
    label = env["label"]
    assert main(["--catalog", env["db"], "disc", "destroy", "--lost",
                 "--yes", label, "Bank"]) == 0
    assert main(["--catalog", env["db"], "disc", "destroy", "--lost",
                 "--yes", label, "Home"]) == 0
    caplog.clear()
    assert main(["--catalog", env["db"], "status"]) == 0
    text = _messages(caplog)
    assert (f"WARNING: 2 disc(s) recorded as lost (whereabouts unknown): "
            f"{label} at Bank, {label} at Home.") in text
    assert "run 'lcsas stage --for-location Bank'" in text
    assert "run 'lcsas stage --for-location Home'" in text


def test_status_keeps_a_plain_line_once_the_location_has_them_again(
    two_places, caplog,
):
    """Once another disc at the location holds every pack, the loss is a
    fact, not a warning."""
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.volume_packs import bulk_link_packs
    from lcsas.db.volumes import create_volume
    from lcsas.utils.labels import generate_uuid
    from lcsas.utils.timestamps import utc_now

    env = two_places
    label = env["label"]
    assert main(["--catalog", env["db"], "disc", "destroy", "--lost",
                 "--yes", label, "Bank"]) == 0
    conn = env["conn"]
    vid = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                       (label,)).fetchone()[0]
    new = create_volume(conn, label="AGAIN_FOR_BANK", uuid=generate_uuid(),
                        media_type="TEST_TINY", capacity_bytes=1,
                        status="STAGING")
    bulk_link_packs(conn, new.volume_id, [int(r[0]) for r in conn.execute(
        "SELECT pack_id FROM volume_packs WHERE volume_id = ?", (vid,))])
    burn = VolumeLifecycle(conn).burn_started(new.volume_id)
    VolumeLifecycle(conn).burn_succeeded(
        burn, location="Bank", burn_date=utc_now(), iso_sha256=None,
        iso_size_bytes=None, verified_at=utc_now())
    conn.commit()
    caplog.clear()
    assert main(["--catalog", env["db"], "status"]) == 0
    text = _messages(caplog)
    assert (f"Discs recorded as lost (whereabouts unknown): {label} at Bank. "
            f"Every pack on them is on another disc in service at the same "
            f"location.") in text
    assert "WARNING: 1 disc(s) recorded as lost" not in text


def test_status_does_not_call_a_destroyed_disc_lost(two_places, caplog):
    env = two_places
    assert main(["--catalog", env["db"], "disc", "destroy", "--yes",
                 env["label"], "Bank"]) == 0
    caplog.clear()
    assert main(["--catalog", env["db"], "status"]) == 0
    assert "recorded as lost" not in _messages(caplog)


# -- a changed password: the cards may be made already ----------------------

def test_stage_does_not_say_the_cards_were_written_before_today(caplog):
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.db.password_state import PasswordChange

    fake = MagicMock()
    change = PasswordChange("r1", "family", None, "k2")
    states = MagicMock()
    states.password_changes.return_value = [change]
    with patch("lcsas.burn.orchestrator.password_states",
               return_value=states):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            updates = BurnOrchestrator._password_change_preflight(fake)
    assert updates == {"r1": "k2"}
    text = _messages(caplog)
    assert "written before today" not in text
    assert ("password cards and hints made before the change name the old "
            "one. If you have not made new ones since the change, make them "
            "now (lcsas password card --repo family).") in text


def test_status_asks_for_a_card_only_if_none_was_made_since(tmp_path, caplog):
    from lcsas.db.connection import get_connection
    from lcsas.db.password_state import PasswordChange
    from lcsas.db.schema import create_all

    db = tmp_path / "catalog.db"
    conn = get_connection(str(db))
    create_all(conn)
    conn.close()
    change = PasswordChange("r1", "family", None, "k2")
    with patch("lcsas.cli.commands.status._password_changes",
               return_value=[change]):
        caplog.clear()
        assert main(["--catalog", str(db), "status"]) == 0
    text = _messages(caplog)
    assert ("If you have not made a new password card since the change, "
            "make one (lcsas password card --repo family).") in text
    assert "Write a new password card" not in text


# -- catalog rebuild: the newest session is COMPLETE ------------------------

def _session_catalog(tmp_path: Path) -> sqlite3.Connection:
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import create_all
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volumes import create_volume
    from lcsas.utils.labels import generate_uuid

    conn = get_connection(str(tmp_path / "rebuilt.db"))
    create_all(conn)
    for sid, statuses in (("read", ("BURNED", "VERIFIED")),
                          ("half", ("BURNED", "STAGING")),
                          ("failed", ("VERIFIED",))):
        create_session(conn, "TEST_TINY", "", sid)
        for i, status in enumerate(statuses):
            vol = create_volume(conn, label=f"{sid}_{i}",
                                uuid=generate_uuid(), media_type="TEST_TINY",
                                capacity_bytes=1, status=status)
            add_session_volume(conn, sid, vol.volume_id, "")
    as_older(conn, 12)
    conn.execute("UPDATE burn_sessions SET status = 'PARTIAL' "
                 "WHERE session_id = 'failed'")
    conn.commit()
    return conn


def test_rebuild_completes_a_session_every_volume_of_which_was_burned(
    tmp_path,
):
    """Every disc catalog is copied at stage time, so a rebuild finds the
    newest session STAGED, as stored.  #1216: what is shown comes from
    its volumes."""
    from lcsas.db.sessions import list_sessions

    conn = _session_catalog(tmp_path)
    got = {s.session_id: s.status for s in list_sessions(conn)}
    conn.close()
    assert got == {
        "read": "COMPLETE",
        # One volume's disc not read: it may never have been burned.
        "half": "PARTIAL",
        # Stored PARTIAL by an older LCSAS after a disc failed; its
        # volume was burned again since.
        "failed": "COMPLETE",
    }
