"""#1009 (rc15): friction on the owner's common commands.

- ``status`` and ``burn --dry-run`` warn when a waiting burn session was
  staged before a password was split: its discs say nothing of the share
  cards.  ``burn`` refuses such a session.
- ``restore plan`` says where each volume's discs are kept.
- ``restore exec`` takes the password file from lcsas.toml.
- ``location move`` takes ``--from`` from the volume's one disc.
- ``repo add`` names the password card (or the share cards) to make.
- ``EDIT ME`` in ``archive_owner``, ``archive_description`` or
  ``technical_contact`` is refused like a placeholder hint.
- The stage's progress line reads KB, not "0.0 MB hashed".

``tests/integration/test_owner_friction_rc15_flow.py`` drives the same
behaviour with real rustic and xorriso.
"""

from __future__ import annotations

import argparse
import logging
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from lcsas.burn.next_step import split_after_stage, waiting_sessions
from lcsas.cli.main import main
from lcsas.config.settings import LCSASConfig, survivability_placeholder_problem
from lcsas.db.connection import get_connection
from lcsas.db.key_escrow import record_split
from lcsas.db.schema import create_all
from tests.unit.test_burn_keeps_status import _setup
from tests.unit.test_consolidate_execute import (  # noqa: F401 (fixture)
    _consolidate,
    archive,
)


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


@pytest.fixture
def one(tmp_path, monkeypatch):
    """One staged volume waiting to be burned (a real catalog file)."""
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    yield env
    env["conn"].close()


def _split(env: dict, *, when: str, by_name: bool = False) -> None:
    conn = env["conn"]
    repo_id, name = conn.execute(
        "SELECT repo_id, name FROM repositories").fetchone()
    record_split(conn, name if by_name else repo_id, 2, 3, 12345,
                 split_at=when)


def _created(env: dict) -> str:
    return str(env["conn"].execute(
        "SELECT created_at FROM burn_sessions WHERE session_id = ?",
        (env["session_id"],)).fetchone()[0])


# -- a split after the stage -------------------------------------------------

def test_a_split_after_the_stage_is_found(one):
    _split(one, when="2999-01-01T00:00:00.000+00:00")
    (found,) = split_after_stage(one["conn"], waiting_sessions(one["conn"]))
    assert found.session.session_id == one["session_id"]
    assert found.names == ["Family"]
    assert found.split_on == "2999-01-01"


def test_a_split_before_the_stage_is_not(one):
    _split(one, when="2000-01-01T00:00:00.000+00:00")
    assert split_after_stage(one["conn"], waiting_sessions(one["conn"])) == []


def test_the_times_compare_as_times_not_text(one):
    """``created_at`` may be ``CURRENT_TIMESTAMP`` text (a space, no
    zone): as text, any 'T' form sorts after it on the same day."""
    created = _created(one)
    one["conn"].execute(
        "UPDATE burn_sessions SET created_at = ? WHERE session_id = ?",
        (created[:10] + " 23:59:59", one["session_id"]))
    _split(one, when=created[:10] + "T01:00:00.000+00:00")
    assert split_after_stage(one["conn"], waiting_sessions(one["conn"])) == []


def test_a_record_keyed_by_name_counts(one):
    _split(one, when="2999-01-01T00:00:00.000+00:00", by_name=True)
    assert len(split_after_stage(one["conn"],
                                 waiting_sessions(one["conn"]))) == 1


def test_status_and_dry_run_warn_and_name_the_remedy(one, caplog):
    sid = one["session_id"]
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", one["cfg"], "status"]) == 0
        quiet = _messages(caplog)
        _split(one, when="2999-01-01T00:00:00.000+00:00")
        caplog.clear()
        assert main(["--config", one["cfg"], "status"]) == 0
        status = _messages(caplog)
        caplog.clear()
        assert main(["--config", one["cfg"], "burn", "--dry-run",
                     "--session", sid]) == 0
        dry = _messages(caplog)
    assert "was staged before the password" not in quiet
    for text in (status, dry):
        assert (f"Burn session {sid} (" in text
                and "was staged before the password of 'Family' was split "
                    "(2999-01-01)" in text), text
        assert "would not know which share cards rebuild the password" in text
        assert f"'lcsas session abort {sid}'" in text
        assert "'lcsas stage --for-location Home'" in text
    assert "[DRY RUN] Nothing was burned" in dry
    assert "A burn refuses this session." in dry


def test_burn_refuses_a_session_staged_before_the_split(one, caplog,
                                                        monkeypatch):
    """Lead decision 2026-12-10: no override.  Nothing is burned and no
    media batch is recorded; a session staged after the split burns."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    calls: list[dict] = []

    def _fake_burn_session(self, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(BurnOrchestrator, "burn_session", _fake_burn_session)
    sid = one["session_id"]
    burn = ["--config", one["cfg"], "burn", "--session", sid,
            "--location", "Home", "--device", one["db"], "--no-prompt"]

    _split(one, when="2999-01-01T00:00:00.000+00:00")
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(burn) == 1
        refused = [r for r in caplog.records if r.levelno == logging.ERROR]
        # Picked, not named: refused the same way.
        caplog.clear()
        assert main(burn[:3] + ["--device", one["db"], "--no-prompt"]) == 1
        picked = _messages(caplog)
    assert calls == []
    (error,) = refused
    text = error.getMessage()
    assert (f"Burn session {sid} (" in text
            and "was staged before the password of 'Family' was split "
                "(2999-01-01)" in text), text
    assert f"'lcsas session abort {sid}'" in text
    assert "'lcsas stage --for-location Home'" in text
    assert text.endswith("Nothing was burned.")
    assert "was staged before the password of 'Family'" in picked
    assert one["conn"].execute(
        "SELECT COUNT(*) FROM volume_copies").fetchone()[0] == 0

    # The split is older than the session: the burn goes ahead.
    one["conn"].execute("DELETE FROM key_escrow")
    _split(one, when="2000-01-01T00:00:00.000+00:00")
    one["conn"].commit()
    assert main(burn) == 0, caplog.text
    assert len(calls) == 1


# -- restore plan: where the discs are ---------------------------------------

def _catalog(tmp_path: Path):
    from lcsas.db.locations import create_location
    from lcsas.db.volume_copies import add_volume_copy, deprecate_copy
    from lcsas.db.volumes import create_volume

    conn = get_connection(tmp_path / "catalog.db")
    create_all(conn)
    for loc in ("Home_Shelf", "Offsite_Safe"):
        create_location(conn, loc, "")
    two = create_volume(conn, "VOL_TWO", "u2", "TEST_TINY", 1, "Home_Shelf",
                        "VERIFIED")
    add_volume_copy(conn, two.volume_id, "Offsite_Safe")
    add_volume_copy(conn, two.volume_id, "Home_Shelf")
    old = create_volume(conn, "VOL_OLD", "u3", "TEST_TINY", 1, "Home_Shelf",
                        "VERIFIED")
    add_volume_copy(conn, old.volume_id, "Home_Shelf")
    deprecate_copy(conn, old.volume_id, "Home_Shelf")
    create_volume(conn, "VOL_NONE", "u4", "TEST_TINY", 1, "Home_Shelf",
                  "STAGING")
    return conn


def test_disc_locations(tmp_path):
    from lcsas.cli.commands.restore import _disc_locations

    conn = _catalog(tmp_path)
    assert _disc_locations(conn, ["VOL_TWO", "VOL_OLD", "VOL_NONE",
                                  "NO_SUCH"]) == {
        "VOL_TWO": "at Home_Shelf, Offsite_Safe",
        "VOL_OLD": "deprecated disc at Home_Shelf",
    }
    conn.close()


def test_the_pick_list_names_the_locations(caplog):
    from lcsas.cli.commands.restore import _log_pick_list

    pack = SimpleNamespace(size_bytes=6600)
    planned = SimpleNamespace(
        pick_list=SimpleNamespace(
            volumes={"VOL_TWO": [SimpleNamespace(pack=pack, alternates=[])]},
            total_packs=1, total_bytes=6600,
            deprecated_disc_labels={"VOL_OLD": ["aa" * 32]},
            unconfirmed_volume_labels={}, missing_packs=[],
        ),
        plan=SimpleNamespace(snapshot_id="s1", required_pack_hashes=["x"]),
        mirror_path=Path("/nonexistent"),
    )
    args = argparse.Namespace(snapshot_id="s1", repo="alpha")
    with caplog.at_level(logging.INFO):
        assert _log_pick_list(
            args, planned, {"VOL_OLD": "DEPRECATED"},  # type: ignore[arg-type]
            {"VOL_TWO": "at Home_Shelf, Offsite_Safe",
             "VOL_OLD": "deprecated disc at Home_Shelf"},
        ) == 0
    text = _messages(caplog)
    assert "(6.6 KB)  at Home_Shelf, Offsite_Safe" in text
    assert "Total: 1 packs across 1 volumes (6.6 KB)" in text
    assert ("VOL_OLD  [DEPRECATED]  (1 pack(s))  deprecated disc at "
            "Home_Shelf") in text


# -- restore exec: the password file from the config ---------------------------

def _exec_args(**kw: object) -> argparse.Namespace:
    base = dict(repo="family", snapshot_id="latest", password_file=None,
                restore_folder=Path("/tmp/out"), cache_dir=None,
                volume_dir=None, iso_dir=None, skip_verify=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _run_exec(args: argparse.Namespace, config: MagicMock) -> MagicMock:
    import lcsas.cli.commands.restore as cmd

    with patch.object(cmd, "_load_config_opt", return_value=config), \
            patch.object(cmd, "_validate_config_or_exit", return_value=True), \
            patch.object(cmd, "_open_catalog"), \
            patch.object(cmd, "prepare_restore") as prepare, \
            patch.object(cmd, "run_restore", return_value=0):
        rc = cmd.cmd_restore_exec(args)
    prepare.rc = rc
    return prepare


def test_restore_exec_takes_the_password_file_from_the_config(caplog):
    key = Path("/keys/family.key")
    config = MagicMock(repositories={"family": MagicMock(password_file=key)})
    with caplog.at_level(logging.INFO):
        prepare = _run_exec(_exec_args(), config)
    assert prepare.rc == 0
    assert prepare.call_args.kwargs["password_file"] == key
    assert ("Password file: /keys/family.key (password_file in "
            "[repos.family])") in _messages(caplog)


def test_restore_exec_flag_wins(caplog):
    config = MagicMock(repositories={
        "family": MagicMock(password_file=Path("/keys/family.key"))})
    prepare = _run_exec(_exec_args(password_file=Path("/other.key")), config)
    assert prepare.call_args.kwargs["password_file"] == Path("/other.key")


@pytest.mark.parametrize(("repos", "said"), [
    ({}, "repository 'family' not found in config."),
    ({"family": MagicMock(password_file=None)},
     "[repos.family] in lcsas.toml has no password_file. Name the password "
     "file with --password-file."),
])
def test_restore_exec_with_no_password_file_stops(caplog, repos, said):
    with caplog.at_level(logging.INFO):
        prepare = _run_exec(_exec_args(), MagicMock(repositories=repos))
    assert prepare.rc == 1
    prepare.assert_not_called()
    assert said in _messages(caplog)


def test_restore_exec_parses_without_password_file():
    from lcsas.cli.main import build_parser

    args = build_parser().parse_args(
        ["restore", "exec", "latest", "/tmp/out", "--repo", "family"])
    assert args.password_file is None


# -- location move: --from from the one disc ----------------------------------

def _location_config(tmp_path: Path) -> Path:
    (tmp_path / "staging").mkdir(exist_ok=True)
    (tmp_path / "mirror").mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path / 'mirror'}"
        staging = "{tmp_path / 'staging'}"
        catalog = "{tmp_path / 'catalog.db'}"
        [defaults]
        media_type = "TEST_TINY"
        metadata_reserve_mb = 0
    """))
    return cfg


def _discs(tmp_path: Path) -> list[tuple[str, str]]:
    conn = get_connection(tmp_path / "catalog.db")
    try:
        return [(str(r[0]), str(r[1])) for r in conn.execute(
            "SELECT v.label, c.location FROM volume_copies c JOIN volumes v "
            "ON v.volume_id = c.volume_id WHERE c.status = 'ACTIVE' "
            "ORDER BY v.label, c.location")]
    finally:
        conn.close()


def test_location_move_takes_from_the_one_disc(tmp_path, caplog):
    from lcsas.db.locations import create_location
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volumes import create_volume

    cfg = _location_config(tmp_path)
    conn = _catalog(tmp_path)  # VOL_TWO: two discs; VOL_NONE: none
    create_location(conn, "Bank_Box", "")
    one = create_volume(conn, "VOL_ONE", "u1", "TEST_TINY", 1, "Home_Shelf",
                        "VERIFIED")
    add_volume_copy(conn, one.volume_id, "Home_Shelf")
    conn.close()
    with caplog.at_level(logging.INFO):
        caplog.clear()
        assert main(["--config", str(cfg), "location", "move", "VOL_ONE",
                     "--to", "Bank_Box"]) == 0
        assert "Moved VOL_ONE: Home_Shelf → Bank_Box" in _messages(caplog)
        before = _discs(tmp_path)
        caplog.clear()
        assert main(["--config", str(cfg), "location", "move", "VOL_TWO",
                     "--to", "Bank_Box"]) == 1
        assert ("VOL_TWO has discs in service at Home_Shelf, Offsite_Safe. "
                "Name the one that moved with --from. Nothing was changed."
                ) in _messages(caplog)
        caplog.clear()
        assert main(["--config", str(cfg), "location", "move", "VOL_NONE",
                     "--to", "Bank_Box"]) == 1
        assert ("VOL_NONE has no disc in service, so there is no disc to "
                "move. Nothing was changed.") in _messages(caplog)
    assert ("VOL_ONE", "Bank_Box") in before
    assert _discs(tmp_path) == before


# -- repo add: the card to make ----------------------------------------------

def _repo_config(tmp_path: Path, db: Path, table: str) -> Path:
    (tmp_path / "staging").mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path}"
        staging = "{tmp_path / 'staging'}"
        catalog = "{db}"
        [defaults]
        media_type = "TEST_TINY"
    """) + table)
    return cfg


@pytest.mark.parametrize(("split", "line"), [
    ("", "Next: make its password card (lcsas --config {cfg} password card "
         "--repo songs --output password-card-songs.txt) and write the "
         "password on it by hand."),
    ("split = true\nsplit_threshold = 2\nsplit_shares = 3\n",
     "Next: split its password into share cards (lcsas --config {cfg} "
     "password split --repo songs): lcsas.toml says it is split."),
])
def test_repo_add_names_the_card(tmp_path, capsys, split, line):
    db = tmp_path / "catalog.db"
    assert main(["init", "--catalog", str(db)]) == 0
    mirror = tmp_path / "music"
    mirror.mkdir()
    (mirror / "config").write_text("{}")
    key = tmp_path / "music.key"
    key.write_text("pw\n")
    # The table's key differs from the catalog name: --repo takes the key.
    cfg = _repo_config(tmp_path, db, f'[repos.songs]\nmirror_path = '
                                     f'"{mirror}"\npassword_file = "{key}"\n'
                                     + split)
    capsys.readouterr()
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    lines = capsys.readouterr().out.rstrip("\n").splitlines()
    assert lines[-2] == line.format(cfg=cfg)
    # The estate card stays the last line (#1032 Q7).
    assert lines[-1].startswith("Next: print the estate card again")


@pytest.mark.parametrize("table", ["", "[repos.music]\nmirror_path = '{m}'\n"])
def test_repo_add_with_no_table_or_no_password_file_names_no_card(
    tmp_path, capsys, table,
):
    """Both card commands refuse without a password_file: the warning
    about the table says what to add first."""
    db = tmp_path / "catalog.db"
    assert main(["init", "--catalog", str(db)]) == 0
    mirror = tmp_path / "music"
    mirror.mkdir()
    (mirror / "config").write_text("{}")
    cfg = _repo_config(tmp_path, db, table.format(m=mirror))
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    assert "password card" not in capsys.readouterr().out


# -- EDIT ME left in the survivability text ----------------------------------

def _survive(**kw: str) -> LCSASConfig:
    return LCSASConfig(mirror_base_path=Path("/m"), staging_path=Path("/s"),
                       db_path=Path("/d"), **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(("kw", "said"), [
    ({"archive_owner": "EDIT ME: your full name"},
     "[survivability] archive_owner still says EDIT ME. It is printed"),
    ({"technical_contact": "a name — edit me"},
     "[survivability] technical_contact still says EDIT ME."),
    ({"archive_owner": "EDIT ME", "archive_description": "Edit Me",
      "technical_contact": "EDIT ME"},
     "[survivability] archive_owner, archive_description and "
     "technical_contact still say EDIT ME. They are printed"),
])
def test_a_placeholder_is_a_problem(kw, said):
    problem = survivability_placeholder_problem(_survive(**kw))
    assert problem is not None and problem.startswith(said), problem
    assert "remove the key to leave it off" in problem


@pytest.mark.parametrize("kw", [
    {}, {"archive_owner": "Ann Example", "technical_contact": "Bob, 555"},
    {"archive_owner": "", "technical_contact": ""},
])
def test_real_or_missing_text_is_not(kw):
    assert survivability_placeholder_problem(_survive(**kw)) is None


def _placeholder_config(tmp_path: Path) -> Path:
    for sub in ("mirror", "staging"):
        (tmp_path / sub).mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path / 'mirror'}"
        staging = "{tmp_path / 'staging'}"
        catalog = "{tmp_path / 'catalog.db'}"
        [defaults]
        media_type = "TEST_TINY"
        location = "Home_Shelf"
        metadata_reserve_mb = 0
        [survivability]
        archive_owner = "Ann Example"
        technical_contact = "EDIT ME: a name and how to reach them"
        password_hints = "Ask my sister"
    """))
    return cfg


@pytest.mark.parametrize("argv", [
    ["config", "check"],
    ["estate", "card"],
    ["stage", "--allow-no-password-hint"],
    ["meta", "build", "--output", "{tmp}/META"],
])
def test_commands_that_print_it_refuse(tmp_path, caplog, argv):
    argv = [a.format(tmp=tmp_path) for a in argv]
    cfg = _placeholder_config(tmp_path)
    assert main(["init", "--catalog", str(tmp_path / "catalog.db")]) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", str(cfg), *argv]) == 1
    assert ("[survivability] technical_contact still says EDIT ME"
            in _messages(caplog))
    assert not (tmp_path / "META").exists()


@pytest.mark.parametrize("hint", [
    "EDIT ME: who holds the password",
    "Sealed envelope with the family attorney (see my will)",
])
def test_meta_build_refuses_a_placeholder_hint(tmp_path, caplog, hint):
    """#1154: the meta disc's START_HERE.txt prints the hint, so meta
    build refuses a placeholder hint as password card does: no flag."""
    cfg = _placeholder_config(tmp_path)
    cfg.write_text(cfg.read_text()
                   .replace("EDIT ME: a name and how to reach them", "Bob")
                   .replace("Ask my sister", hint))
    assert main(["init", "--catalog", str(tmp_path / "catalog.db")]) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert main(["--config", str(cfg), "meta", "build", "--output",
                     str(tmp_path / "META")]) == 1
    text = _messages(caplog)
    assert "password_hints still holds a placeholder" in text
    assert "It is printed on the meta disc" in text
    assert text.rstrip().endswith("Nothing was built.")
    assert not (tmp_path / "META").exists()


def test_consolidate_execute_refuses(archive, caplog):  # noqa: F811
    cfg, db = archive
    text = Path(cfg).read_text()
    Path(cfg).write_text(text.replace(
        "[survivability]\n", "[survivability]\narchive_owner = 'EDIT ME'\n"))
    with caplog.at_level(logging.INFO):
        rc, prompt = _consolidate(cfg)
    assert rc == 1
    prompt.assert_not_called()
    assert "[survivability] archive_owner still says EDIT ME" in _messages(caplog)
    conn = get_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 2
    finally:
        conn.close()


# -- the stage's progress line -----------------------------------------------

@pytest.mark.parametrize(("n", "text"), [
    (13_283, "13.3 KB"), (999, "999 bytes"), (4_500_000, "4.5 MB"),
    (25_000_000_000, "25.0 GB"),
])
def test_stage_progress_size(n, text):
    from lcsas.staging.builder import _size_text

    assert _size_text(n) == text
