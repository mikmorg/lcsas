"""#1009: owner messages that said the opposite of the catalog's state.

``restore plan`` after a lost disc, a wrong mount path in the
interactive ``restore exec``, ``repo add`` with no config table,
``consolidate``'s target media and its next steps, the
``metadata_reserve_mb`` error, and the stage's reader lines.  Text only:
each command does what it did.
"""

from __future__ import annotations

import argparse
import json
import logging
import textwrap
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.commands.restore import _disc_checking_prompt, _log_pick_list
from lcsas.cli.main import main
from lcsas.restore.planner import PickListV2
from lcsas.rustic.types import RestorePlan


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


# -- restore plan -------------------------------------------------------------

def _planned(mirror: Path, missing: list[str],
             deprecated: dict[str, list[str]]) -> MagicMock:
    planned = MagicMock()
    planned.plan = RestorePlan(snapshot_id="snap1",
                               required_pack_hashes=list(missing))
    planned.pick_list = PickListV2(volumes={}, missing_packs=list(missing),
                                   deprecated_disc_labels=deprecated)
    planned.mirror_path = mirror
    return planned


def test_restore_plan_a_lost_disc_whose_packs_are_in_the_mirror(
    tmp_path, caplog,
):
    """The packs are still in the mirror: 'lcsas stage' puts them on a
    new disc.  Not "Restore is impossible", and no catalog validate."""
    a = "aa" * 32
    (tmp_path / "data" / "aa").mkdir(parents=True)
    (tmp_path / "data" / "aa" / a).write_bytes(b"x")
    args = argparse.Namespace(snapshot_id="snap1", repo="family")
    caplog.clear()
    rc = _log_pick_list(args, _planned(tmp_path, [a], {"VOL_LOST": [a]}),
                        {"VOL_LOST": "LOST"})
    assert rc == 1
    text = _messages(caplog)
    assert ("only on volumes with no disc in service (deprecated, lost or "
            "destroyed)") in text
    assert "VOL_LOST  [LOST]  (1 pack(s))" in text
    assert ("1 pack(s) required for this snapshot are on no disc in "
            "service, but are still in the mirror") in text
    assert "run 'lcsas stage', then burn it" in text
    assert "impossible" not in text
    assert "catalog validate" not in text
    assert "only available on DEPRECATED or DESTROYED" not in text


def test_restore_plan_a_pack_gone_from_the_mirror_too(tmp_path, caplog):
    b = "bb" * 32
    args = argparse.Namespace(snapshot_id="snap1", repo="family")
    caplog.clear()
    assert _log_pick_list(args, _planned(tmp_path, [b], {})) == 1
    text = _messages(caplog)
    assert ("1 pack(s) required for this snapshot are on no disc in service "
            "and not in the mirror. A restore from discs is impossible") in text
    assert f"missing: {b}" in text
    assert "still in the mirror" not in text


# -- restore exec: a wrong mount path -----------------------------------------

def _disc(folder: Path, label: str) -> Path:
    folder.mkdir(parents=True)
    (folder / "volume_info.json").write_text(json.dumps({"label": label}))
    return folder


def test_a_wrong_mount_path_is_asked_again(tmp_path, caplog):
    empty = tmp_path / "empty"
    empty.mkdir()
    other = _disc(tmp_path / "other", "VOL_B")
    right = _disc(tmp_path / "right", "VOL_A")
    answers = iter([str(empty), str(other), str(right)])
    asked: list[str] = []

    def fake_input(text: str = "") -> str:
        asked.append(text)
        return next(answers)

    ask = _disc_checking_prompt()
    with patch("builtins.input", side_effect=fake_input):
        caplog.clear()
        got = ask("\nMount disc 'VOL_A' and enter mount path (or 'skip' to "
                  "skip): ")
    assert got == str(right)
    assert len(asked) == 3
    text = _messages(caplog)
    assert f"{empty} holds no LCSAS disc (no volume_info.json there)" in text
    assert f"{other} holds disc VOL_B, not VOL_A" in text


def test_skip_a_missing_folder_and_other_questions_pass_through(tmp_path):
    ask = _disc_checking_prompt()
    # An extracted tree with data/ and no volume_info.json is a disc.
    (tmp_path / "x" / "data").mkdir(parents=True)
    for answer in ("skip", str(tmp_path / "nope"), str(tmp_path / "x")):
        with patch("builtins.input", return_value=answer) as asked:
            assert ask("Mount 'VOL_A' and enter path (or 'skip'): ") == answer
        assert asked.call_count == 1
    with patch("builtins.input", return_value="y") as asked:
        assert ask("Continue anyway? [y/N] ") == "y"


def test_the_mount_prompt_takes_the_path_the_messages_show(
    tmp_path, monkeypatch,
):
    """#1227: ``/media/$USER/LABEL`` and ``~``, as its own example."""
    disc = _disc(tmp_path / "ann" / "VOL_A", "VOL_A")
    monkeypatch.setenv("USER", "ann")
    monkeypatch.setenv("HOME", str(tmp_path / "ann"))
    ask = _disc_checking_prompt()
    for typed in (f"{tmp_path}/$USER/VOL_A", "~/VOL_A"):
        with patch("builtins.input", return_value=typed):
            assert ask("Mount 'VOL_A' and enter path: ") == str(disc)


def test_restore_exec_passes_the_checking_prompt():
    from lcsas.cli.commands import restore as cmd

    seen: dict[str, object] = {}

    def fake_run(planned, **kw):
        seen.update(kw)
        return 0

    args = argparse.Namespace(
        config=Path("c.toml"), db=None, repo="family", snapshot_id="s",
        password_file=Path("k"), restore_folder=Path("out"), cache_dir=None,
        volume_dir=None, iso_dir=None, skip_verify=True,
    )
    config = MagicMock()
    with patch.object(cmd, "_load_config_opt", return_value=config), \
            patch.object(cmd, "_validate_config_or_exit", return_value=True), \
            patch.object(cmd, "_open_catalog"), \
            patch.object(cmd, "prepare_restore", return_value=MagicMock()), \
            patch.object(cmd, "run_restore", side_effect=fake_run):
        assert cmd.cmd_restore_exec(args) == 0
    assert callable(seen["prompt"])


# -- repo add with no config table --------------------------------------------

def _config(tmp_path: Path, db: Path, tables: str) -> Path:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path}"
        staging = "{staging}"
        catalog = "{db}"

        [defaults]
        media_type = "TEST_TINY"
    """) + tables)
    return cfg


def _init(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "catalog.db"
    assert main(["init", "--catalog", str(db)]) == 0
    mirror = tmp_path / "music"
    mirror.mkdir()
    (mirror / "config").write_text("{}")
    return db, mirror


def test_repo_add_with_no_config_table_warns(tmp_path, caplog):
    db, mirror = _init(tmp_path)
    cfg = _config(tmp_path, db, "")
    caplog.clear()
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    text = _messages(caplog)
    assert "Registered repository 'music'" in text
    assert "lcsas.toml has no [repos.<name>] table for 'music'" in text
    assert "[repos.music]" in text and "password_file = " in text
    assert "Add a [repos.<name>] table for 'music' with its password_file" \
        in text
    assert "'lcsas scan' skips it, and 'lcsas stage' refuses to stage" in text


def test_repo_add_with_a_table_and_no_password_file_warns(tmp_path, caplog):
    db, mirror = _init(tmp_path)
    cfg = _config(tmp_path, db,
                  f'\n[repos.songs]\nmirror_path = "{mirror}"\n')
    caplog.clear()
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    text = _messages(caplog)
    assert "[repos.songs] in lcsas.toml has no password_file" in text
    assert "Set password_file in [repos.songs]" in text
    assert "has no [repos.<name>] table" not in text


def test_repo_add_with_its_table_says_nothing_more(tmp_path, caplog):
    db, mirror = _init(tmp_path)
    key = tmp_path / "music.key"
    key.write_text("pw\n")
    cfg = _config(tmp_path, db, f'\n[repos.music]\nmirror_path = "{mirror}"\n'
                                f'password_file = "{key}"\n')
    caplog.clear()
    assert main(["--config", str(cfg), "repo", "add", "music",
                 str(mirror)]) == 0
    assert "password_file" not in _messages(caplog)


# -- consolidate --------------------------------------------------------------

def test_consolidate_plans_the_configured_media_and_names_the_steps(
    tmp_path, caplog,
):
    from tests.unit.test_cli_consolidate import (
        _seed_db_with_volumes,
        _write_consolidate_config,
    )

    db = tmp_path / "test.db"
    _seed_db_with_volumes(db, num_volumes=2, packs_per_volume=2)
    cfg = _write_consolidate_config(tmp_path, db)   # media_type = BDXL100
    caplog.clear()
    assert main(["--config", cfg, "consolidate", "SRC_VOL_0",
                 "SRC_VOL_1"]) == 0
    text = _messages(caplog)
    assert "Target media:  BDXL100" in text
    assert "MDISC100" not in text
    assert ("To stage the new volumes: lcsas consolidate SRC_VOL_0 SRC_VOL_1 "
            "--execute") in text
    assert "stage and burn" not in text
    assert "Then burn them (lcsas burn)" in text


def test_consolidate_confirmation_is_not_called_irreversible(tmp_path, caplog):
    from tests.unit.test_cli_consolidate import (
        _seed_db_with_volumes,
        _write_consolidate_config,
    )

    db = tmp_path / "test.db"
    _seed_db_with_volumes(db, num_volumes=2, packs_per_volume=2)
    cfg = _write_consolidate_config(tmp_path, db)
    caplog.clear()
    with patch("builtins.input", return_value="no"):
        assert main(["--config", cfg, "consolidate", "SRC_VOL_0",
                     "SRC_VOL_1", "--execute"]) == 0
    text = _messages(caplog)
    assert "irreversible" not in text
    assert "'lcsas session abort' of their burn session undoes it" in text
    assert "Consolidation canceled." in text


# -- config and stage ---------------------------------------------------------

def test_the_reserve_error_names_metadata_reserve_mb(tmp_path):
    from dataclasses import replace

    from lcsas.config.media import MediaType
    from lcsas.config.settings import LCSASConfig, validate_config

    base = LCSASConfig(mirror_base_path=tmp_path, staging_path=tmp_path,
                       db_path=tmp_path / "c.db",
                       default_media_type=MediaType.TEST_TINY)
    for reserve in (-1_048_576, 4 * 1_048_576):
        errors = validate_config(replace(base, metadata_reserve_bytes=reserve))
        named = [e for e in errors if "metadata_reserve" in e]
        assert named and all(e.startswith("metadata_reserve_mb") for e in named)
        assert not any("metadata_reserve_bytes" in e for e in errors)


def test_the_format_check_reader_lines_need_verbose(tmp_path, capsys, caplog):
    from lcsas.burn import format_preflight
    from lcsas.restore import restic_fallback

    def fake(mirror: Path, password_file: Path,
             planned_packs: Sequence[str]) -> None:
        restic_fallback._log("Master key decrypted")
        format_preflight._logger.debug("format preflight OK for %s", mirror)

    with patch.object(format_preflight, "_check_repo_recoverable", fake):
        with caplog.at_level(logging.INFO, logger="lcsas"):
            format_preflight.check_repo_recoverable(tmp_path, tmp_path / "k")
        assert "[restic-fallback]" not in capsys.readouterr().err
        assert "format preflight OK" not in caplog.text
        with caplog.at_level(logging.DEBUG, logger="lcsas"):
            format_preflight.check_repo_recoverable(tmp_path, tmp_path / "k")
        assert "[restic-fallback] Master key decrypted" in \
            capsys.readouterr().err
        assert "format preflight OK" in caplog.text
