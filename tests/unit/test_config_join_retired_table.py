"""A retired set whose table is still in lcsas.toml, in a rebuilt catalog.

State S (review of #1166): a catalog rebuilt from discs, not yet
scanned, so it records no mirror paths; the set ``photos`` is retired;
its ``[repos.photos]`` table is still in lcsas.toml.  The config join
refuses that table (a retired repository is never joined by its name
alone), so ``stage`` and ``meta build`` refuse.  But the table still
*names* that retired set, and everything that only talks about it reads
it as before the join (#1160 decisions 5, 6 and 7):

- the retired-set advice is byte for byte the text from before the join
  (decision 6: the table name equals the catalog name);
- ``repo retire photos`` names it ``photos`` and keeps the still-in-config
  advice, and ``repo activate photos`` finds it again;
- the refusal says how out: remove the table, or activate the set by its
  catalog ID; never ``repo add``;
- the estate card prints the recorded split, not the table's (decision 7).
"""
from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.mirrors import retired_mirror_line, retired_table_step
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.key_escrow import record_split, recorded_splits_by_name
from lcsas.db.repos import get_repo, register_repo, set_repo_status
from lcsas.db.schema import create_all


def _state_s(tmp_path: Path, *, key: str = "") -> tuple[
        sqlite3.Connection, LCSASConfig, Path]:
    """Retired 'photos' (id-old), no mirror path recorded, its table
    kept; its mirror has data/ and an empty keys/."""
    mirror = tmp_path / "photos"
    (mirror / "data").mkdir(parents=True)
    (mirror / "keys").mkdir()
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-old", "photos", "", key)
    set_repo_status(conn, "id-old", "retired")
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path / "st",
        db_path=tmp_path / "c.db",
        repositories={"photos": RepositoryConfig(
            name="photos", mirror_path=mirror,
            password_file=tmp_path / "pw", key_split=True,
            key_threshold=2, key_shares=4)},
    )
    return conn, config, mirror


# ---------------------------------------------------------------------------
# Decision 6: the retired-set advice, as before the join
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reads", list(Reads))
def test_the_retired_advice_keeps_its_text(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config, mirror = _state_s(tmp_path)
    join = TableJoin.of(conn, config, reads=reads)
    old = get_repo(conn, "id-old")
    assert "photos" in join.refused
    assert retired_table_step(join, old) == (
        "keep its [repos.photos] table (with its password_file)")
    # The text master printed for this state, byte for byte.
    assert retired_mirror_line(join, old) == (
        f"Its mirror is still at {mirror}. To give a location a disc of "
        "it, keep its [repos.photos] table (with its password_file), run "
        "'lcsas repo activate photos', run 'lcsas stage' and burn it, then "
        "run 'lcsas repo retire photos' and remove the table.")


def test_the_retired_advice_once_the_mirror_is_gone(tmp_path: Path) -> None:
    conn, config, mirror = _state_s(tmp_path)
    (mirror / "data").rmdir()
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        "Its mirror is gone, so no new disc of it can be made.")


def test_the_table_name_finds_the_retired_set(tmp_path: Path) -> None:
    conn, config, _mirror = _state_s(tmp_path)
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    found = join.find("photos")
    assert found is not None and found.repo_id == "id-old"
    assert join.ref("id-old") == "photos"


# ---------------------------------------------------------------------------
# The refusal: the ways out, at every read level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reads", [Reads.NONE, Reads.PATHS])
def test_the_refusal_before_key_files_are_read(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config, mirror = _state_s(tmp_path, key="k" * 64)
    join = TableJoin.of(conn, config, reads=reads)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-old), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. If its mirror {mirror} holds that "
        "repository's key files, 'lcsas scan' joins the table to it by "
        "them. To keep it retired, remove the [repos.photos] table. To "
        "back it up again, run 'lcsas repo activate id-old'. Nothing was "
        "done for [repos.photos].")


def test_the_refusal_once_key_files_are_read(tmp_path: Path) -> None:
    """keys/ holds none of its key files: no scan advice, and no 'repo
    activate' beside that (#1156 review); keys/ is empty, so no 'repo
    add' either."""
    conn, config, mirror = _state_s(tmp_path, key="k" * 64)
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-old), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. Its mirror {mirror} holds none of its key "
        "files either. To keep it retired, remove the [repos.photos] "
        "table. Nothing was done for [repos.photos].")


def test_a_scan_joins_it_when_its_mirror_holds_its_key_file(
    tmp_path: Path,
) -> None:
    conn, config, mirror = _state_s(tmp_path, key="k" * 64)
    (mirror / "keys" / ("k" * 64)).write_text("{}")
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused == {}
    assert join.config_names() == {"id-old": "photos"}


# ---------------------------------------------------------------------------
# Decision 7: the estate card prints the recorded split
# ---------------------------------------------------------------------------


def test_the_estate_card_reads_the_recorded_split(tmp_path: Path) -> None:
    from lcsas.cli.commands.estate import card_catalog_facts

    conn, config, _mirror = _state_s(tmp_path)
    record_split(conn, "id-old", 2, 3, 1)
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    assert "photos" in join.refused
    # The table says 2-of-4; the record (2-of-3) wins.
    assert recorded_splits_by_name(conn, join) == {"photos": (2, 3)}
    _discs, recorded, _retired = card_catalog_facts(conn, config)
    assert recorded == {"photos": (2, 3)}


# ---------------------------------------------------------------------------
# repo retire / repo activate on the command line
# ---------------------------------------------------------------------------


def _cli_state(tmp_path: Path) -> tuple[Path, Path, str]:
    """``repo add photos``, its table in lcsas.toml, then the catalog's
    mirror path blanked, as in a catalog rebuilt from discs."""
    db = tmp_path / "catalog.db"
    mirror = tmp_path / "photos"
    (mirror / "data").mkdir(parents=True)
    staging = tmp_path / "staging"
    staging.mkdir()
    assert main(["init", "--catalog", str(db)]) == 0
    assert main(["--catalog", str(db), "repo", "add", "--force", "photos",
                 str(mirror)]) == 0
    conn = get_connection(db)
    try:
        conn.execute("UPDATE repositories SET mirror_path = ''")
        conn.commit()
        (repo_id,) = conn.execute(
            "SELECT repo_id FROM repositories").fetchone()
    finally:
        conn.close()
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(textwrap.dedent(f"""\
        [paths]
        mirror_base = "{tmp_path}"
        staging = "{staging}"
        catalog = "{db}"

        [defaults]
        media_type = "TEST_TINY"

        [repos.photos]
        mirror_path = "{mirror}"
    """))
    return db, cfg, str(repo_id)


def _status(db: Path, repo_id: str) -> str:
    conn = get_connection(db)
    try:
        return get_repo(conn, repo_id).status
    finally:
        conn.close()


def test_retire_names_the_set_by_its_table_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Before and after the retirement: ``photos``, never the UUID, and
    the table is still its table."""
    db, cfg, repo_id = _cli_state(tmp_path)
    base = ["--config", str(cfg), "--catalog", str(db)]

    caplog.clear()
    assert main([*base, "repo", "retire", "photos"]) == 0
    assert _status(db, repo_id) == "retired"
    assert "Re-enable with `lcsas repo activate photos`." in caplog.text
    assert ("Its [repos.photos] block can stay in your config while you "
            "keep the mirror") in caplog.text

    # Again, now that it is retired: the same words.
    caplog.clear()
    assert main([*base, "repo", "retire", "photos"]) == 0
    assert "Re-enable with `lcsas repo activate photos`." in caplog.text
    assert ("Its [repos.photos] block can stay in your config while you "
            "keep the mirror") in caplog.text

    # And the word it gave finds it.
    assert main([*base, "repo", "activate", "photos"]) == 0
    assert _status(db, repo_id) == "active"
