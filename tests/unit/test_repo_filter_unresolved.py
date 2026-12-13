"""#997: what ``stage --repo <name>`` says when no catalog repository
answers to *name*.

Before the first ``scan`` on a master rebuilt from discs, the catalog has
no mirror paths, so a ``[repos.<key>]`` table whose key differs from the
catalog name is not found by path or name.  ``scan`` joins it (by key id,
#982) and records the path; until then "not registered in the catalog"
was untrue.  The warning now says to run ``lcsas scan`` first.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from lcsas.cli.common import _resolve_repo_names_to_ids
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all

KEY_A = "a" * 64
KEY_B = "b" * 64


def _catalog(*repos: tuple[str, str, str, str]) -> sqlite3.Connection:
    """Rows (repo_id, name, mirror path, key id)."""
    conn = get_memory_connection()
    create_all(conn)
    for repo_id, name, path, key_id in repos:
        register_repo(conn, repo_id, name, path, encryption_key_id=key_id)
    return conn


def _config(tmp_path: Path, key: str, *key_files: str) -> LCSASConfig:
    mirror = tmp_path / key
    (mirror / "keys").mkdir(parents=True)
    for k in key_files:
        (mirror / "keys" / k).write_text("{}")
    config = LCSASConfig(mirror_base_path=tmp_path, staging_path=tmp_path / "st",
                         db_path=tmp_path / "catalog.db")
    config.repositories[key] = RepositoryConfig(name=key, mirror_path=mirror)
    return config


def _warning(conn: sqlite3.Connection, name: str, config: LCSASConfig | None,
             caplog: pytest.LogCaptureFixture) -> str:
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        _resolve_repo_names_to_ids(conn, [name], config)
    return caplog.text


def test_a_table_the_key_id_joins_says_run_scan_first(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    conn = _catalog(("r1", "Family Photos", "", KEY_A))
    config = _config(tmp_path, "alpha", KEY_A)
    text = _warning(conn, "alpha", config, caplog)
    assert ("repository 'alpha' is the catalog repository 'Family Photos'"
            in text)
    assert "run 'lcsas scan' first" in text
    assert "not registered in the catalog" not in text


def test_a_rebuilt_catalog_with_no_key_match_says_run_scan_first(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """scan explains what to do when even the key id does not join."""
    conn = _catalog(("r1", "Family Photos", "", KEY_A))
    config = _config(tmp_path, "alpha", KEY_B)
    text = _warning(conn, "alpha", config, caplog)
    assert "is not in the catalog by that name" in text
    assert "'Family Photos' (a catalog rebuilt from discs)" in text
    assert "run 'lcsas scan' first" in text


def test_a_table_two_repositories_claim_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    conn = _catalog(("r1", "one", "", KEY_A), ("r2", "two", "", KEY_A))
    config = _config(tmp_path, "alpha", KEY_A)
    text = _warning(conn, "alpha", config, caplog)
    assert "holds the key files of more than one catalog repository" in text
    assert "Skipping 'alpha'" in text


def test_an_unknown_name_is_still_not_registered(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    conn = _catalog(("r1", "photos", str(tmp_path / "photos"), KEY_A))
    config = _config(tmp_path, "alpha", KEY_B)
    assert "repository 'alpha' not registered in the catalog, skipping." in (
        _warning(conn, "alpha", config, caplog))
    # No config table at all: the same.
    assert "repository 'zeta' not registered in the catalog, skipping." in (
        _warning(conn, "zeta", None, caplog))


def test_a_registered_name_resolves(tmp_path: Path) -> None:
    conn = _catalog(("r1", "photos", str(tmp_path / "photos"), KEY_A))
    assert _resolve_repo_names_to_ids(conn, ["photos"], None) == ["r1"]


def test_a_stale_mount_of_another_table_is_never_listed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#427: the warning joins every table at KEY_FILES (to find a
    clash), but probes each keys/ with a time bound first: a keys/ that
    does not answer (a stale mount) is never listed, so it cannot hang
    ``stage --repo alpha``."""
    from lcsas.utils import fs

    conn = _catalog(("r1", "Family Photos", "", KEY_A))
    config = _config(tmp_path, "alpha", KEY_A)
    stale = tmp_path / "stale"
    config.repositories["stale"] = RepositoryConfig(name="stale",
                                                    mirror_path=stale)
    real_list = fs.read_repo_key_ids
    listed: list[Path] = []

    def spy(path: Path) -> list[str]:
        listed.append(path)
        return real_list(path)

    def probe(path: Path, timeout: float) -> bool | None:
        return None if path == stale / "keys" else path.is_dir()

    monkeypatch.setattr(fs, "read_repo_key_ids", spy)
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    text = _warning(conn, "alpha", config, caplog)
    assert "repository 'alpha' is the catalog repository 'Family Photos'" in text
    assert listed == [tmp_path / "alpha"]


def test_a_table_whose_own_mirror_does_not_answer_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its keys/ timed out: not "not registered", and not a scan to run
    while the mirror is not there to read."""
    from lcsas.utils import fs

    conn = _catalog(("r1", "Family Photos", "", KEY_A))
    config = _config(tmp_path, "alpha", KEY_A)
    keys = tmp_path / "alpha" / "keys"
    monkeypatch.setattr(fs, "is_dir_bounded",
                        lambda path, _t: None if path == keys else path.is_dir())
    text = _warning(conn, "alpha", config, caplog)
    assert (
        f"repository 'alpha': the mirror {tmp_path / 'alpha'} of "
        "[repos.alpha] did not answer, so its key files could not tell "
        "which catalog repository it is. Mount it, or wait for it, and run "
        "the command again. Skipping 'alpha'.") in text
