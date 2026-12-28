"""Repository resolution, duplicate repositories and split records.

- #685: ``repo add`` refuses a duplicate name or mirror path, and
  ``_resolve_repo_names_to_ids`` refuses an ambiguous name.
- #687: one resolver (mirror path, then name) for every ``--repo``; a
  repository renamed in the config resolves the same in ``password split`` and
  ``stage``.
- #683: ``password split`` refuses a folder that already holds share files for
  the repository.
- #681: ``password unsplit`` clears a recorded split; the drift error names it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from lcsas.cli.main import _resolve_repo_names_to_ids, main
from lcsas.config.settings import LCSASConfig, load_config
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.packs import register_pack
from lcsas.db.password_state import password_states
from lcsas.db.repos import list_repos, register_repo
from lcsas.db.schema import create_all
from tests.unit.split_rows import (
    read_split_row,
    upgrade_split_rows,
    write_split_row,
)
from tests.unit.test_cli_key import PASSWORD, _make_key_file, _write_pw_file


def _unsplit_config(tmp_path: Path) -> LCSASConfig:
    """[defaults] split=false 2-of-5, and no repository tables."""
    return LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "catalog.db",
        key_split=False, key_threshold=2, key_shares=5,
    )

# --------------------------------------------------------------------------
# #685: duplicates
# --------------------------------------------------------------------------


def _repo_add(db: Path, name: str, mirror: Path) -> int:
    mirror.mkdir(parents=True, exist_ok=True)
    if not db.exists():  # only init creates a catalog (#964)
        assert main(["--catalog", str(db), "init"]) == 0
    return main(["--catalog", str(db), "repo", "add", "--allow-no-repository", name, str(mirror)])


def test_repo_add_refuses_an_existing_name(tmp_path, capsys):
    db = tmp_path / "catalog.db"
    assert _repo_add(db, "photos", tmp_path / "m1") == 0
    capsys.readouterr()

    assert _repo_add(db, "photos", tmp_path / "m2") == 1

    err = capsys.readouterr().err
    assert "name 'photos' is already registered" in err
    assert str(tmp_path / "m1") in err  # names the existing repository
    conn = get_connection(db)
    assert len(list_repos(conn)) == 1
    conn.close()


def test_repo_add_refuses_a_name_in_another_case(tmp_path, capsys):
    """#1217: 'Photos' beside 'photos' is mistaken for it wherever a name
    is found ignoring case."""
    db = tmp_path / "catalog.db"
    assert _repo_add(db, "photos", tmp_path / "m1") == 0
    capsys.readouterr()

    assert _repo_add(db, "Photos", tmp_path / "m2") == 1

    err = capsys.readouterr().err
    assert ("name 'photos', which differs from 'Photos' only by case, is "
            "already registered") in err
    assert str(tmp_path / "m1") in err
    conn = get_connection(db)
    assert [r.name for r in list_repos(conn)] == ["photos"]
    conn.close()


def test_repo_add_refuses_an_existing_mirror_path(tmp_path, capsys):
    db = tmp_path / "catalog.db"
    assert _repo_add(db, "photos", tmp_path / "m1") == 0
    capsys.readouterr()

    assert _repo_add(db, "pictures", tmp_path / "m1") == 1

    err = capsys.readouterr().err
    assert "mirror path" in err and "'photos'" in err
    conn = get_connection(db)
    assert [r.name for r in list_repos(conn)] == ["photos"]
    conn.close()


def test_repo_add_refuses_a_copy_of_an_active_repository(tmp_path, capsys):
    """#1166 review: a mirror holding the key file the catalog records
    for an active repository is that repository (or a copy of it, not
    supported: docs/workflows/repositories.md); --allow-no-repository does not register
    it a second time either.  Its table is named; with none, the scan
    or a table named after it."""
    db = tmp_path / "catalog.db"
    original = tmp_path / "m1"
    (original / "keys").mkdir(parents=True)
    (original / "keys" / ("ce" * 32)).write_text("{}")
    assert _repo_add(db, "photos", original) == 0
    copy = tmp_path / "m2"
    (copy / "keys").mkdir(parents=True)
    (copy / "keys" / ("ce" * 32)).write_text("{}")
    capsys.readouterr()

    assert _repo_add(db, "pictures", copy) == 1

    err = capsys.readouterr().err
    assert (
        f"The mirror {copy.resolve()} holds the key file the catalog "
        f"records for repository 'photos' (id: ") in err
    assert (
        f"mirror: {original.resolve()}), so it is that repository (or a "
        "copy of it), and it is not registered again under a new id. "
        "Nothing was registered. To join a [repos.<name>] table with this "
        "mirror to it, run 'lcsas scan' (it joins the table by its key "
        "files), or name the table [repos.photos].") in err
    conn = get_connection(db)
    assert [r.name for r in list_repos(conn)] == ["photos"]
    conn.close()

    # With a table already joined to it (by its mirror path): named.
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        f'[paths]\nmirror_base = "{tmp_path}"\nstaging = "{tmp_path}"\n'
        f'catalog = "{db}"\n[defaults]\nmedia_type = "TEST_TINY"\n'
        f'[repos.pics]\nmirror_path = "{original.resolve()}"\n')
    assert main(["--config", str(cfg), "repo", "add", "--allow-no-repository", "pictures",
                 str(copy)]) == 1
    assert ("Nothing was registered. Its table in lcsas.toml is "
            "[repos.pics].") in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 dir")
def test_repo_add_refuses_a_mirror_whose_keys_cannot_be_read(
        tmp_path, capsys):
    """#1166 review: an unreadable keys/ is refused, as on master, and
    never registered with a blank key id (which would skip the copy and
    #962 checks, and stage's #956 password-change check for good)."""
    db = tmp_path / "catalog.db"
    mirror = tmp_path / "m1"
    (mirror / "keys").mkdir(parents=True)
    (mirror / "keys" / ("ce" * 32)).write_text("{}")
    (mirror / "keys").chmod(0)
    try:
        assert _repo_add(db, "photos", mirror) == 1
    finally:
        (mirror / "keys").chmod(0o755)
    captured = capsys.readouterr()
    assert (f"Cannot use {mirror.resolve() / 'keys'}: Permission denied."
            in captured.out + captured.err)
    conn = get_connection(db)
    assert list_repos(conn) == []
    conn.close()


def test_resolve_names_raises_on_an_ambiguous_name():
    conn = get_memory_connection()
    create_all(conn)
    # Two rows with one name: only possible in a catalog made before #685.
    register_repo(conn, "id-1", "photos", "/m/1")
    register_repo(conn, "id-2", "photos", "/m/2")

    with pytest.raises(ValueError, match="More than one repository"):
        _resolve_repo_names_to_ids(conn, ["photos"])
    conn.close()


# --------------------------------------------------------------------------
# #687: one resolver (the order itself: tests/unit/test_table_join.py)
# --------------------------------------------------------------------------


def _renamed_setup(tmp_path: Path) -> tuple[Path, Path, str]:
    """Catalog repository 'photos'; the config calls the same mirror 'pics'."""
    mirror = tmp_path / "mirror" / "photos"
    for sub in ("keys", "data", "index", "snapshots"):
        (mirror / sub).mkdir(parents=True, exist_ok=True)
    _make_key_file(mirror / "keys", PASSWORD, name="ab" * 32)
    # A readable mirror has a 'config' file: stage refuses an active
    # repository whose mirror has none (owner decision Q6, rc14).  The
    # dry run below never decodes it.
    (mirror / "config").write_text("{}")
    pw = _write_pw_file(tmp_path / "photos.pw")
    (tmp_path / "staging").mkdir()
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        f'[paths]\nmirror_base = "{tmp_path / "mirror"}"\n'
        f'staging = "{tmp_path / "staging"}"\ncatalog = "{db}"\n'
        '[survivability]\npassword_hints = "Test hint: sealed envelope"\n'
        '[defaults]\nmedia_type = "TEST_TINY"\nmetadata_reserve_mb = 0\n'
        f'[repos.pics]\nmirror_path = "{mirror}"\npassword_file = "{pw}"\n'
    )
    assert main(["--catalog", str(db), "init"]) == 0  # #964
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository",
                 "photos", str(mirror)]) == 0
    conn = get_connection(db)
    repo_id = list_repos(conn)[0].repo_id
    register_pack(conn, "a" * 64, 1000, repo_id)
    conn.close()
    return cfg, db, repo_id


def test_renamed_repository_resolves_the_same_in_key_split_and_stage(
    tmp_path, capsys, monkeypatch,
):
    cfg, db, repo_id = _renamed_setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    # password split --repo pics records the split under photos' repo_id.
    assert main(["--config", str(cfg), "password", "split", "--repo", "pics",
                 "-k", "2", "-n", "3", "--output", str(tmp_path / "cards")]) == 0
    conn = get_connection(db)
    record = read_split_row(conn, repo_id)
    assert record is not None and (record.k, record.n) == (2, 3)

    # stage --repo pics selects the same repository.
    assert _resolve_repo_names_to_ids(conn, ["pics"], load_config(cfg)) == [repo_id]
    conn.close()
    capsys.readouterr()
    assert main(["--config", str(cfg), "stage", "--repo", "pics", "--dry-run",
                 "--allow-split-drift"]) == 0
    got = capsys.readouterr()
    assert "not registered" not in got.err
    assert "[DRY RUN] 1 volume(s) planned" in got.out


# --------------------------------------------------------------------------
# #683: no mixing of two splits in one folder
# --------------------------------------------------------------------------


def test_second_split_into_a_folder_with_old_cards_is_refused(tmp_path, capsys):
    pw = _write_pw_file(tmp_path / "alpha.pw")
    out = tmp_path / "cards"
    base = ["password", "split", "--repo", "alpha", "--password-file", str(pw),
            "--allow-unchecked-password", "--output", str(out), "-k", "3"]
    assert main([*base, "-n", "5"]) == 1  # #1087: no config, so not recorded
    before = sorted(p.name for p in out.iterdir())
    capsys.readouterr()

    assert main([*base[:-1], "2", "-n", "3"]) == 1

    msg = capsys.readouterr().err
    assert "alpha-share-4.txt" in msg and "alpha-share-5-card.txt" in msg
    assert "No shares were written" in msg
    assert sorted(p.name for p in out.iterdir()) == before  # untouched


def test_other_repositorys_cards_do_not_block_a_split(tmp_path):
    pw = _write_pw_file(tmp_path / "alpha.pw")
    out = tmp_path / "cards"
    out.mkdir()
    (out / "beta-share-1.txt").write_text("x\n")
    assert main(["password", "split", "--repo", "alpha", "--password-file", str(pw),
                 "--allow-unchecked-password", "--output", str(out), "-k", "2", "-n", "3"]) == 1
    # (#1087: exit 1 because with no config the split is not recorded.)


# --------------------------------------------------------------------------
# #681: password unsplit
# --------------------------------------------------------------------------


def _split_recorded(tmp_path: Path) -> tuple[Path, Path, str]:
    cfg, db, repo_id = _renamed_setup(tmp_path)
    conn = get_connection(db)
    write_split_row(conn, repo_id, 2, 3, 12345)
    conn.close()
    return cfg, db, repo_id


def test_unsplit_clears_the_record_and_writes_an_audit_line(tmp_path, capsys):
    cfg, db, repo_id = _split_recorded(tmp_path)
    capsys.readouterr()

    assert main(["--config", str(cfg), "password", "unsplit", "--repo", "pics",
                 "--yes"]) == 0

    err = capsys.readouterr().err
    assert "AUDIT" in err and "password unsplit" in err and "2-of-3" in err
    assert repo_id in err
    conn = get_connection(db)
    assert password_states(conn).record_for(repo_id) is None
    # With the record gone, key_split=false is consistent: no drift.
    assert password_states(conn, _unsplit_config(tmp_path)).first_drift(
        within=[repo_id]) is None
    conn.close()


def test_unsplit_asks_first(tmp_path, monkeypatch):
    cfg, db, repo_id = _split_recorded(tmp_path)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")

    assert main(["--config", str(cfg), "password", "unsplit", "--repo", "pics"]) == 0

    conn = get_connection(db)
    assert password_states(conn).record_for(repo_id) is not None
    conn.close()


def test_unsplit_clears_a_record_made_under_the_name(tmp_path):
    """Builds before #571 recorded the split under the repository name;
    the upgrade to schema v13 puts it under the repo_id (#1220)."""
    cfg, db, repo_id = _renamed_setup(tmp_path)
    conn = get_connection(db)
    write_split_row(conn, "photos", 2, 3, 1)
    assert upgrade_split_rows(conn) == []
    conn.close()

    assert main(["--config", str(cfg), "password", "unsplit", "--repo", "photos",
                 "--yes"]) == 0

    conn = get_connection(db)
    assert password_states(conn).record_for(repo_id) is None
    conn.close()


def test_unsplit_with_no_record_is_a_no_op(tmp_path, capsys):
    cfg, _db, _ = _renamed_setup(tmp_path)
    assert main(["--config", str(cfg), "password", "unsplit", "--repo", "pics",
                 "--yes"]) == 0
    assert "Nothing to clear" in capsys.readouterr().out


def test_drift_message_names_key_unsplit(tmp_path):
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-a", "photos", "/m/photos")
    write_split_row(conn, "id-a", 2, 3, 7)

    drift = password_states(conn, _unsplit_config(tmp_path)).first_drift(
        within=["id-a"])
    msg = None if drift is None else drift.text

    assert msg is not None
    assert "password unsplit --repo photos" in msg
    assert "password combine" not in msg
    conn.close()
