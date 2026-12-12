"""A table named after a retired set while an active set may be it.

State pA (re-review of #1166): a catalog rebuilt from discs, not yet
scanned, so no row records a mirror path.  'photos' (id-old) is
retired, its password split 2-of-3; the new set 'photos-2' (id-new) is
active.  ``[repos.photos]`` points at the new set's mirror, which holds
id-new's key file.  Before the key files are read the catalog cannot
tell which repository the table is, so the table names neither: no
``--repo`` word, retired-set line, recorded split or password command
takes it for the retired set (#1156).  The scan joins it by its key file.

State pD: the retired 'photos' records mirror X; the table points at a
new mirror Y holding other key files.  Its refusal keeps the way out for
a new repository and offers no ``repo activate``.
"""
from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.mirrors import retired_mirror_line
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin, TableRefusedError
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.key_escrow import (
    get_split_for_repo,
    record_split,
    recorded_splits_by_name,
)
from lcsas.db.repos import get_repo, register_repo, set_repo_status
from lcsas.db.schema import create_all

from .test_cli_key import _config_file

KOLD, KNEW = "a" * 64, "b" * 64

UNDECIDED = (
    "[repos.photos]: its name is the name of retired catalog repository "
    "'photos' (id-old), but the catalog cannot yet tell which repository "
    "the table is: it may also be active catalog repository 'photos-2' "
    "(id-new), which no table is joined to yet. Run 'lcsas scan' first: "
    "it joins [repos.photos] by the key files in its mirror, or says what "
    "to do. Nothing was done for [repos.photos].")


def _state_pa(tmp_path: Path) -> tuple[sqlite3.Connection, LCSASConfig]:
    mirror = tmp_path / "photos-new"
    (mirror / "data").mkdir(parents=True)
    (mirror / "keys").mkdir()
    (mirror / "keys" / KNEW).write_text("x")
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-old", "photos", "", KOLD)
    record_split(conn, "id-old", 2, 3, 1)
    set_repo_status(conn, "id-old", "retired")
    register_repo(conn, "id-new", "photos-2", "", KNEW)
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path / "st",
        db_path=tmp_path / "c.db",
        repositories={"photos": RepositoryConfig(
            name="photos", mirror_path=mirror,
            password_file=tmp_path / "pw")},
    )
    return conn, config


@pytest.mark.parametrize("reads", [Reads.NONE, Reads.PATHS])
def test_before_its_key_files_are_read_the_table_names_neither(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config = _state_pa(tmp_path)
    join = TableJoin.of(conn, config, reads=reads)
    assert join.refused == {"photos": UNDECIDED}
    assert join.retired_names == {}
    with pytest.raises(TableRefusedError) as exc:
        join.find("photos")
    assert str(exc.value) == UNDECIDED
    assert join.ref("id-old") == "id-old"
    assert join.ref("id-new") == "photos-2"
    # Not the retired set's 2-of-3, and no 'repo activate photos'.
    assert recorded_splits_by_name(conn, join) == {}
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        "Its mirror is gone, so no new disc of it can be made.")


def test_stage_is_told_to_scan(tmp_path: Path) -> None:
    from lcsas.config.table_join import RefusedTablesError

    conn, config = _state_pa(tmp_path)
    with pytest.raises(RefusedTablesError) as exc:
        TableJoin.of(conn, config, reads=Reads.PATHS).refuse_any("x")
    assert exc.value.recovery_hint == (
        "Run 'lcsas scan': it joins each table the catalog cannot yet tell "
        "by the key files in its mirror, or says what to do. Then run the "
        "command again.")


def test_the_scan_joins_it_by_its_key_file(tmp_path: Path) -> None:
    conn, config = _state_pa(tmp_path)
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused == {}
    assert join.config_names() == {"id-new": "photos"}
    assert join.evidence("photos") == "key file"
    found = join.find("photos")
    assert found is not None and found.repo_id == "id-new"
    assert join.ref("id-old") == "id-old"
    assert recorded_splits_by_name(conn, join) == {}
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        "Its mirror is gone, so no new disc of it can be made.")


def test_the_old_set_activated_is_never_joined_to_the_new_mirror(
    tmp_path: Path,
) -> None:
    """Its name says id-old, its key file says id-new: refused, so the
    next scan files no pack of photos-2 under the retired set's ID."""
    conn, config = _state_pa(tmp_path)
    set_repo_status(conn, "id-old", "active")
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.config_names() == {}
    mirror = config.repositories["photos"].mirror_path
    assert join.refused == {"photos": (
        "[repos.photos]: its name is the name of catalog repository "
        f"'photos' (id-old), but its mirror {mirror} holds the key file of "
        "catalog repository 'photos-2' (id-new). Which repository it is is "
        "not guessed; nothing was done for [repos.photos].")}


# ---------------------------------------------------------------------------
# The commands that write
# ---------------------------------------------------------------------------


def _cli_state(tmp_path: Path, *, new_set: bool = True) -> tuple[Path, Path]:
    """State pA as files (state pD with *new_set* False: no photos-2,
    and the retired set records the mirror X)."""
    db = tmp_path / "catalog.db"
    mirror = tmp_path / "photos-new"
    (mirror / "data").mkdir(parents=True)
    (mirror / "keys").mkdir()
    (mirror / "keys" / KNEW).write_text("x")
    staging = tmp_path / "staging"
    staging.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("a long enough password for the test\n")
    assert main(["init", "--catalog", str(db)]) == 0
    conn = get_connection(db)
    try:
        register_repo(conn, "id-old", "photos",
                      "" if new_set else str(tmp_path / "X"), KOLD)
        record_split(conn, "id-old", 2, 3, 1)
        set_repo_status(conn, "id-old", "retired")
        if new_set:
            register_repo(conn, "id-new", "photos-2", "", KNEW)
        conn.commit()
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
        password_file = "{pw}"
    """))
    return db, cfg


def test_password_split_is_refused_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    db, cfg = _cli_state(tmp_path)
    out = tmp_path / "shares"
    assert main(["--config", str(cfg), "password", "split", "--repo",
                 "photos", "--no-verify-repo", "--threshold", "2",
                 "--shares", "3", "--output", str(out)]) == 1
    assert f"{UNDECIDED} No shares were written." in caplog.text
    assert not out.exists()
    conn = get_connection(db)
    try:
        old = get_split_for_repo(conn, "id-old")
        assert old is not None and (old.threshold, old.shares) == (2, 3)
        assert get_split_for_repo(conn, "id-new") is None
        assert get_repo(conn, "id-old").encryption_key_id == KOLD
    finally:
        conn.close()


def test_activate_and_unsplit_by_the_table_name_are_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    db, cfg = _cli_state(tmp_path)
    base = ["--config", str(cfg)]
    assert main([*base, "repo", "activate", "photos"]) == 1
    assert main([*base, "password", "unsplit", "--repo", "photos",
                 "--yes"]) == 1
    assert caplog.text.count(UNDECIDED) == 2
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
        assert get_split_for_repo(conn, "id-old") is not None
    finally:
        conn.close()


def test_a_new_set_keeps_its_way_out(tmp_path: Path) -> None:
    """State pD: another mirror recorded and other key files: 'repo add'
    under a new name, and no 'repo activate'."""
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-old", "photos", str(tmp_path / "X"), KOLD)
    set_repo_status(conn, "id-old", "retired")
    mirror = tmp_path / "Y"
    (mirror / "keys").mkdir(parents=True)
    (mirror / "keys" / KNEW).write_text("x")
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path / "st",
        db_path=tmp_path / "c.db",
        repositories={"photos": RepositoryConfig(
            name="photos", mirror_path=mirror)},
    )
    head = (
        "[repos.photos]: its name is the name of retired catalog repository "
        "'photos' (id-old), but a retired repository is joined to a table "
        "only by its mirror path, its catalog ID or its key files, never by "
        "its name alone, and the catalog records its mirror at "
        f"{tmp_path / 'X'}, not {mirror}.")
    tail = (
        " To keep it retired, remove the [repos.photos] table. If it is a "
        "new repository, register it with 'lcsas repo add <new name> "
        f"{mirror}' (the table can keep its name). Nothing was done for "
        "[repos.photos].")
    paths = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert paths.refused["photos"] == (
        f"{head} If its mirror {mirror} holds that repository's key files, "
        f"'lcsas scan' joins the table to it by them.{tail}")
    keys = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert keys.refused["photos"] == (
        f"{head} Its mirror {mirror} holds none of its key files "
        f"either.{tail}")


def test_activate_by_the_table_name_reads_its_key_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """State pD: the table names the retired set, but its mirror holds
    key files and none is that set's."""
    db, cfg = _cli_state(tmp_path, new_set=False)
    assert main(["--config", str(cfg), "repo", "activate", "photos"]) == 1
    assert (
        "[repos.photos] names retired catalog repository 'photos' (id-old) "
        f"by its name alone, and its mirror {tmp_path / 'photos-new'} holds "
        "none of its key files. Which repository it is is not guessed. "
        "Nothing was activated.") in caplog.text
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
    finally:
        conn.close()


def test_a_split_whose_password_opens_another_sets_key_file_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The password opens key0, which the catalog records for another
    repository: no card is written, no key id is recorded."""
    cfg = _config_file(tmp_path)
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    try:
        (alpha,) = conn.execute("SELECT repo_id FROM repositories").fetchone()
        conn.execute("UPDATE repositories SET encryption_key_id = ?",
                     ("c" * 64,))
        register_repo(conn, "id-x", "other", "", "key0")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "shares"
    assert main(["--config", str(cfg), "password", "split", "--repo",
                 "alpha", "--output", str(out)]) == 1
    assert (
        f"[repos.alpha] is catalog repository 'alpha' ({alpha}), but its "
        "password opens the key file of catalog repository 'other' (id-x). "
        "Which repository it is is not guessed. No shares were written."
    ) in caplog.text
    assert not out.exists()
    conn = get_connection(db)
    try:
        assert get_split_for_repo(conn, alpha) is None
        assert get_repo(conn, alpha).encryption_key_id == "c" * 64
    finally:
        conn.close()


def test_activate_by_the_catalog_id_reads_the_named_tables_key_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Typed as its catalog ID, the old set would still be joined by its
    name to [repos.photos] once active, and the new set's packs staged
    under it: the table's mirror holds the new set's key file, so the
    activation is refused."""
    db, cfg = _cli_state(tmp_path)
    assert main(["--config", str(cfg), "repo", "activate", "id-old"]) == 1
    assert "Nothing was activated." in caplog.text
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
    finally:
        conn.close()
