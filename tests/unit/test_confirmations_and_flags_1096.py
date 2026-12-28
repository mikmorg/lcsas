"""#1096: confirmations and parsing.

* ``disc destroy`` (without ``--lost``) and ``disc deprecate`` cannot be
  undone either, and taking a volume's last disc in service out of
  service makes it a lost volume: that case asks first, as ``--lost``
  does, and ``--yes`` confirms without a terminal.
* ``session abort`` deletes volumes and their ISO images: it says what
  and asks; ``--yes`` confirms without asking but must name the session
  (not ``latest``, which may be a session being burned elsewhere).
* ``lcsas -v recovery build`` kept ``verbose`` False: the sub-flag's
  default overwrote the top-level flag.
* ``lcsas --catalog X restore from-disc`` ignored X.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import build_parser, main
from lcsas.db.connection import get_connection
from tests.unit.test_cli_session import TestCmdSessionAbort, _write_session_config
from tests.unit.test_lost_volumes import _cli_catalog


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def _no_terminal(_prompt: str = "") -> str:
    raise EOFError


def _never_asked(_prompt: str = "") -> str:
    raise AssertionError("must not ask")


def _disc_status(db: Path, label: str, location: str) -> str:
    conn = get_connection(str(db))
    try:
        return str(conn.execute(
            "SELECT vc.status FROM volume_copies vc JOIN volumes v "
            "USING (volume_id) WHERE v.label = ? AND vc.location = ?",
            (label, location),
        ).fetchone()[0])
    finally:
        conn.close()


# -- disc destroy / disc deprecate --------------------------------------------

@pytest.mark.parametrize("command", ["destroy", "deprecate"])
def test_last_disc_without_terminal_is_refused(tmp_path, capsys, monkeypatch,
                                               command):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--catalog", str(db), "disc", command, "LOST_ME",
                 "Home_Shelf"]) == 1
    out = _out(capsys)
    assert "It is the last disc of LOST_ME in service" in out
    assert "becomes a lost volume" in out
    assert "If this is a mistake, 'lcsas disc reinstate LOST_ME Home_Shelf'" in out
    assert "add --yes" in out
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "ACTIVE"


@pytest.mark.parametrize("command,recorded", [
    ("destroy", "DESTROYED"), ("deprecate", "DEPRECATED"),
])
def test_last_disc_cancel_records_nothing(tmp_path, capsys, monkeypatch,
                                          command, recorded):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    monkeypatch.setattr("builtins.input", lambda _p="": "no")
    assert main(["--catalog", str(db), "disc", command, "LOST_ME",
                 "Home_Shelf"]) == 0
    assert "Canceled: nothing was recorded." in _out(capsys)
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "ACTIVE"

    monkeypatch.setattr("builtins.input", lambda _p="": "yes")
    assert main(["--catalog", str(db), "disc", command, "LOST_ME",
                 "Home_Shelf"]) == 0
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == recorded


@pytest.mark.parametrize("command", ["destroy", "deprecate"])
def test_last_disc_with_yes_does_not_ask(tmp_path, capsys, monkeypatch, command):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--catalog", str(db), "disc", command, "--yes", "LOST_ME",
                 "Home_Shelf"]) == 0
    assert "LOST_ME is now a lost volume" in _out(capsys)


def test_disc_with_another_in_service_does_not_ask(tmp_path, monkeypatch):
    db = tmp_path / "c.db"
    _cli_catalog(db, discs=("Home_Shelf", "Offsite_Safe"))
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--catalog", str(db), "disc", "destroy", "LOST_ME",
                 "Offsite_Safe"]) == 0


def test_lost_still_asks_with_its_own_words(tmp_path, capsys, monkeypatch):
    db = tmp_path / "c.db"
    _cli_catalog(db, discs=("Home_Shelf", "Offsite_Safe"))
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--catalog", str(db), "disc", "destroy", "--lost", "LOST_ME",
                 "Offsite_Safe"]) == 1
    assert ("If it turns up later, 'lcsas disc reinstate LOST_ME "
            "Offsite_Safe' puts it back in service") in _out(capsys)


# -- session abort ------------------------------------------------------------

def _session(tmp_path: Path) -> tuple[str, str, Path]:
    cfg, db = _write_session_config(tmp_path)
    _dir, iso = TestCmdSessionAbort()._seed_unburned_session(tmp_path, db)
    return cfg, db, iso


def _volumes(db: str) -> int:
    conn = get_connection(db)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0])
    finally:
        conn.close()


def test_abort_without_terminal_is_refused(tmp_path, capsys, monkeypatch):
    cfg, db, iso = _session(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--config", cfg, "session", "abort"]) == 1
    out = _out(capsys)
    assert "This aborts burn session sess-abort-001" in out
    assert "TEST_VOL (STAGING)" in out
    assert "Nothing was deleted" in out
    assert "add --yes and name the session by its ID" in out
    assert _volumes(db) == 1
    assert iso.exists()


def test_abort_cancel_deletes_nothing(tmp_path, capsys, monkeypatch):
    cfg, db, iso = _session(tmp_path)
    monkeypatch.setattr("builtins.input", lambda _p="": "no")
    assert main(["--config", cfg, "session", "abort"]) == 0
    assert "Canceled: nothing was deleted." in _out(capsys)
    assert _volumes(db) == 1
    assert iso.exists()


def test_abort_confirmed_on_a_terminal_aborts_the_session_shown(
    tmp_path, capsys, monkeypatch,
):
    cfg, db, iso = _session(tmp_path)
    monkeypatch.setattr("builtins.input", lambda _p="": "yes")
    assert main(["--config", cfg, "session", "abort"]) == 0
    assert "Aborted session sess-abort-001" in _out(capsys)
    assert _volumes(db) == 0
    assert not iso.exists()


def test_abort_yes_must_name_the_session(tmp_path, capsys, monkeypatch):
    cfg, db, iso = _session(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _never_asked)
    for argv in (["session", "abort", "--yes"],
                 ["session", "abort", "--yes", "latest"]):
        assert main(["--config", cfg, *argv]) == 1
        assert "name the session to abort by its ID" in _out(capsys)
    assert _volumes(db) == 1
    assert main(["--config", cfg, "session", "abort", "--yes",
                 "sess-abort-001"]) == 0
    assert _volumes(db) == 0


def test_abort_volume_asks_too(tmp_path, capsys, monkeypatch):
    cfg, db, _iso = _session(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--config", cfg, "session", "abort", "--volume",
                 "TEST_VOL"]) == 1
    out = _out(capsys)
    assert "This deletes volume TEST_VOL (STAGING)" in out
    assert _volumes(db) == 1


def _add_to_session(db: str, label: str, status: str) -> None:
    """Another volume of sess-abort-001, with *status*."""
    from lcsas.db.sessions import add_session_volume
    from lcsas.db.volumes import create_volume

    conn = get_connection(db)
    try:
        vol = create_volume(
            conn, label=label, uuid=f"uuid-{label}", media_type="TEST_TINY",
            capacity_bytes=2_097_152, status=status,
        )
        add_session_volume(conn, "sess-abort-001", vol.volume_id,
                           f"/nowhere/{label}.iso", iso_sha256="")
    finally:
        conn.close()


def test_abort_question_names_only_the_volumes_it_deletes(
    tmp_path, capsys, monkeypatch,
):
    """#1208 review: a partly burned session's verified volume stays, so
    the question does not list it."""
    cfg, db, iso = _session(tmp_path)
    _add_to_session(db, "DONE_VOL", "VERIFIED")
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--config", cfg, "session", "abort"]) == 1
    out = _out(capsys)
    assert "it deletes its volumes that were never burned (TEST_VOL " \
        "(STAGING))" in out
    # The volumes it deletes leave DONE_VOL out; only the #1231 pack-list
    # warning names it, as the burned disc whose list names TEST_VOL.
    deletes = out.split("it deletes its volumes that were never burned", 1)[1]
    assert "DONE_VOL" not in deletes.split(")", 2)[0] + ")"
    assert ("Burned volume(s) of the same burn session: DONE_VOL. Their "
            "discs list the backups that session staged, and their pack "
            "lists (LCSAS_PACKS.txt) name TEST_VOL, which will then never "
            "exist") in " ".join(out.split())
    assert _volumes(db) == 2
    assert iso.exists()


def _give_iso(db: str, iso: Path) -> None:
    """The ISO of the volume named as *iso* is that file, still kept."""
    iso.write_bytes(b"iso")
    conn = get_connection(db)
    try:
        conn.execute(
            "UPDATE session_volumes SET iso_path = ? WHERE volume_id = "
            "(SELECT volume_id FROM volumes WHERE label = ?)",
            (str(iso), iso.stem))
        conn.commit()
    finally:
        conn.close()


def test_abort_question_says_a_burned_volumes_iso_goes_too(
    tmp_path, capsys, monkeypatch,
):
    """#1216: the abort removes every ISO of the session, also that of a
    volume it keeps.  A volume whose ISO is gone already is not named."""
    cfg, db, iso = _session(tmp_path)
    _add_to_session(db, "DONE_VOL", "VERIFIED")
    _add_to_session(db, "GONE_VOL", "VERIFIED")
    done = iso.with_name("DONE_VOL.iso")
    _give_iso(db, done)
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert main(["--config", cfg, "session", "abort"]) == 1
    out = " ".join(_out(capsys).split())
    assert "never burned (TEST_VOL (STAGING)) and their ISO images" in out
    assert ("It keeps DONE_VOL (VERIFIED) but removes its ISO image, so "
            "another disc of it must be staged again.") in out
    assert done.exists()

    # A session all of whose volumes were burned: it only removes ISOs.
    conn = get_connection(db)
    try:
        conn.execute("DELETE FROM session_volumes WHERE volume_id = (SELECT "
                     "volume_id FROM volumes WHERE label = 'TEST_VOL')")
        conn.commit()
    finally:
        conn.close()
    _give_iso(db, iso.with_name("GONE_VOL.iso"))
    assert main(["--config", cfg, "session", "abort"]) == 1
    out = " ".join(_out(capsys).split())
    assert "no volume of it is left that was never burned" in out
    assert ("It keeps DONE_VOL (VERIFIED), GONE_VOL (VERIFIED) but removes "
            "their ISO images, so another disc of them must be staged "
            "again.") in out


def test_abort_refusal_comes_before_the_question(
    tmp_path, capsys, monkeypatch,
):
    """A session the abort would refuse is refused without asking."""
    cfg, db, iso = _session(tmp_path)
    _add_to_session(db, "BURNED_VOL", "BURNED")  # no disc recorded
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--config", cfg, "session", "abort"]) == 1
    out = _out(capsys)
    assert "Refusing to clean or abort session sess-abort-001" in out
    assert "This aborts burn session" not in out
    assert _volumes(db) == 2
    assert iso.exists()


@pytest.mark.parametrize("extra", [[], ["--yes"], ["--volume", "TEST_VOL"]])
def test_abort_dry_run_deletes_nothing_and_asks_nothing(
    tmp_path, capsys, monkeypatch, extra,
):
    """#1208 review: the preview 'stage --clean --force --dry-run' gave
    (#1085), on the command that aborts; 'latest' is fine, nothing goes."""
    cfg, db, iso = _session(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--config", cfg, "session", "abort", "--dry-run",
                 *extra]) == 0
    out = _out(capsys)
    assert "[DRY RUN] Would delete volume TEST_VOL" in out
    assert "2 pack(s) would return to the unarchived pool" in out
    assert "Nothing was deleted" in out
    assert _volumes(db) == 1
    assert iso.exists()


# -- parsing ------------------------------------------------------------------

@pytest.mark.parametrize("argv,verbose", [
    (["-v", "recovery", "build"], True),
    (["--verbose", "recovery", "test"], True),
    (["recovery", "build", "-v"], True),
    (["recovery", "test", "--verbose"], True),
    (["recovery", "build"], False),
])
def test_top_level_verbose_reaches_recovery(argv, verbose):
    args = build_parser().parse_args(argv)
    assert args.verbose is verbose


def test_top_level_catalog_reaches_from_disc(tmp_path, monkeypatch):
    import lcsas.cli.commands.restore as restore_cmd

    seen: dict[str, object] = {}

    def _fake(disc, restore_folder, password_file, **kw):
        seen.update(kw)
        return 0

    monkeypatch.setattr(restore_cmd, "restore_from_disc", _fake)
    pw = tmp_path / "pw"
    pw.write_text("x\n")
    cat = tmp_path / "other-catalog.db"
    base = ["restore", "from-disc", str(tmp_path / "disc"),
            str(tmp_path / "out"), "--password-file", str(pw)]
    assert main(["--catalog", str(cat), *base]) == 0
    assert seen["catalog"] == cat
    # The sub-command's own --catalog still works, and wins.
    own = tmp_path / "own.db"
    assert main(["--catalog", str(cat), *base, "--catalog", str(own)]) == 0
    assert seen["catalog"] == own
    assert main(base) == 0
    assert seen["catalog"] is None
