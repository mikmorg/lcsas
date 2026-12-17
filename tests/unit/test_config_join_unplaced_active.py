"""A table named after a retired set while it is another set's.

State pA (re-review of #1166): a catalog rebuilt from discs, not yet
scanned, so no row records a mirror path.  'photos' (id-old) is
retired, its password split 2-of-3; the new set 'photos-2' (id-new) is
active.  ``[repos.photos]`` points at the new set's mirror, which holds
id-new's key file.  #1160 decision 13: the table is refused, so no
``--repo`` word or password command takes it for the retired set
(#1156): no split is recorded on id-old, no key id written, and ``repo
activate photos`` is refused; ``repo activate id-old`` is refused too,
before the status changes, as the table's key files say it is id-new.
The scan joins the table by its key file, so every refusal offers it
first (a catalog row no table is joined to records a key file, and they
are unread); ``repo add`` is offered only for a repository the catalog
does not have yet, and ``repo add`` of the new set's mirror is refused (its key file is
photos-2's): it would register photos-2 a second time.

State pD: the retired 'photos' records mirror X; the table points at a
new mirror Y holding other key files.  Its refusal keeps the way out for
a new repository; it offers ``repo activate`` too, as a condition: a
moved or re-keyed mirror of the retired set looks just the same.

A moved mirror (the catalog records Pold, the table says Pnew) and a
re-keyed one (a rebuilt catalog; the mirror holds only a new key file):
the refusal offers ``repo activate <catalog ID>`` first, and it works;
the stage hint keeps the scan.

The ordinary #1156 collision (paths recorded, the new set's table placed
by its mirror path): ``repo activate <catalog ID>`` works as on master.
"""
from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.mirrors import retired_mirror_line
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import (
    Reads,
    RefusedTablesError,
    TableJoin,
    TableRefusedError,
)
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.password_state import password_states
from lcsas.db.repos import (
    get_repo,
    list_repos,
    register_repo,
    set_repo_status,
)
from lcsas.db.schema import create_all
from tests.unit.split_rows import write_split_row

from .test_cli_key import KEY0, _config_file

KOLD, KNEW = "a" * 64, "b" * 64


def _scan(mirror: Path) -> str:
    """The scan, offered first while the key files are unread and some
    catalog row records one (#1166, sixth review)."""
    return (f" If its mirror {mirror} holds the key files of a catalog "
            "repository no other table is joined to, 'lcsas scan' joins "
            "the table to it by them; run it first.")


def _new_set(mirror: Path) -> str:
    """The way out for a repository the catalog does not have yet."""
    return (" If it is a repository the catalog does not have yet, "
            "rename the table to [repos.<new name>], a name no catalog "
            "repository has, and register it with 'lcsas repo add <new "
            f"name> {mirror}'.")


def _refused(mirror: Path) -> str:
    """The sentence of [repos.photos] in state pA before the key files
    are read."""
    return (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-old), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it.{_scan(mirror)} If [repos.photos] is that "
        "retired repository, run 'lcsas repo activate id-old' to back it "
        f"up again.{_new_set(mirror)} To keep it retired, remove the "
        "[repos.photos] table. Nothing was done for [repos.photos].")


#: The stage hint for a table named after a retired repository, with
#: the scan first (a row records a key file, not yet read).
_HINT = (
    "For each table named after a retired repository, as its line above "
    "says: first, if its mirror holds the key files of a catalog "
    "repository no other table is joined to, 'lcsas scan' joins the "
    "table to it by them; if it is that retired repository, run 'lcsas "
    "repo activate <catalog ID>' to back it up again; if it is a "
    "repository the catalog does not have yet, rename the table to "
    "[repos.<new name>], a name no catalog repository has, and register "
    "it with 'lcsas repo add <new name> <mirror>'; to keep it retired, "
    "remove the table. Then run the command again.")
#: The same once its key files were read: no scan.
_HINT_READ = _HINT.replace(
    "first, if its mirror holds the key files of a catalog repository no "
    "other table is joined to, 'lcsas scan' joins the table to it by "
    "them; ", "")


def _state_pa(tmp_path: Path) -> tuple[sqlite3.Connection, LCSASConfig]:
    mirror = tmp_path / "photos-new"
    (mirror / "data").mkdir(parents=True)
    (mirror / "keys").mkdir()
    (mirror / "keys" / KNEW).write_text("x")
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-old", "photos", "", KOLD)
    write_split_row(conn, "id-old", 2, 3, 1)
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
def test_before_its_key_files_are_read_the_table_is_refused(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config = _state_pa(tmp_path)
    mirror = config.repositories["photos"].mirror_path
    join = TableJoin.of(conn, config, reads=reads)
    assert join.refused == {"photos": _refused(mirror)}
    assert join.config_names() == {}
    with pytest.raises(TableRefusedError) as exc:
        join.find("photos")
    assert str(exc.value) == _refused(mirror)
    assert join.ref("id-old") == "id-old"
    assert join.ref("id-new") == "photos-2"
    # The advice says the table and its mirror, never that it is the
    # retired set's: each way out is a condition, the scan first (it is
    # what joins the table here: photos-2's key file), and 'repo
    # activate id-old' says why not here (below).
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        f"The [repos.photos] table has its name, with the mirror {mirror}, "
        "but is not joined to it: a retired repository is joined to a "
        "table only by its mirror path, its catalog ID or its key files. "
        f"If {mirror} holds the key files of a catalog repository no other "
        "table is joined to, 'lcsas scan' joins the table to it by them; "
        f"run it first. If {mirror} is its mirror, to give a location a "
        "disc of it from there, keep that table (with its password_file), "
        "run 'lcsas repo activate id-old', run 'lcsas stage' and burn it, "
        f"then run 'lcsas repo retire id-old' and remove the table. If "
        f"{mirror} is a repository the catalog does not have yet, rename "
        "the table to [repos.<new name>], a name no catalog repository "
        f"has, and register it with 'lcsas repo add <new name> {mirror}'. "
        "To keep it retired, remove the [repos.photos] table; "
        "while it is there, 'lcsas stage' refuses.")


def test_stage_is_told_the_ways_out(tmp_path: Path) -> None:
    from lcsas.config.table_join import RefusedTablesError

    conn, config = _state_pa(tmp_path)
    with pytest.raises(RefusedTablesError) as exc:
        TableJoin.of(conn, config, reads=Reads.PATHS).refuse_any("x")
    assert exc.value.recovery_hint == _HINT


def test_the_scan_joins_it_by_its_key_file(tmp_path: Path) -> None:
    conn, config = _state_pa(tmp_path)
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused == {}
    assert join.config_names() == {"id-new": "photos"}
    assert join.evidence("photos") == "key file"
    found = join.find("photos")
    assert found is not None and found.repo_id == "id-new"
    assert join.ref("id-old") == "id-old"
    assert password_states(conn, None, join).card_recorded_kn() == {}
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
        "not guessed; nothing was done for [repos.photos]. If it is "
        "'photos-2', name the table [repos.id-new]; if it is 'photos', "
        "point its mirror_path at the mirror of 'photos'.")}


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
        write_split_row(conn, "id-old", 2, 3, 1)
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
    mirror = tmp_path / "photos-new"
    assert f"{_refused(mirror)} No shares were written." in caplog.text
    assert not out.exists()
    conn = get_connection(db)
    try:
        old = password_states(conn).record_for("id-old")
        assert old is not None and (old.k, old.n) == (2, 3)
        assert password_states(conn).record_for("id-new") is None
        assert get_repo(conn, "id-old").encryption_key_id == KOLD
    finally:
        conn.close()


def test_repo_add_of_the_new_sets_mirror_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The way out the refusal used to offer ("a different repository":
    'repo add') registered photos-2 a second time.  Its mirror holds
    photos-2's recorded key file, so 'repo add' refuses it, naming
    photos-2 and the scan; the scan joins the table to photos-2."""
    from lcsas.config.settings import load_config

    db, cfg = _cli_state(tmp_path)
    mirror = tmp_path / "photos-new"
    (mirror / "config").write_text("x")  # a rustic repository's
    assert main(["--config", str(cfg), "repo", "add", "photos-3",
                 str(mirror)]) == 1
    assert (
        f"The mirror {mirror} holds the key file the catalog records for "
        "repository 'photos-2' (id: id-new, mirror: none recorded), so it "
        "is that repository (or a copy of it), and it is not registered "
        "again under a new id. Nothing was registered. To join a "
        "[repos.<name>] table with this mirror to it, run 'lcsas scan' (it "
        "joins the table by its key files), or name the table "
        "[repos.photos-2].") in caplog.text
    conn = get_connection(db)
    try:
        assert sorted((r.name, r.status, r.encryption_key_id)
                      for r in list_repos(conn)) == [
            ("photos", "retired", KOLD), ("photos-2", "active", KNEW)]
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.KEY_FILES)
        assert join.config_names() == {"id-new": "photos"}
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
    assert caplog.text.count(_refused(tmp_path / "photos-new")) == 2
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
        assert password_states(conn).record_for("id-old") is not None
    finally:
        conn.close()


def test_a_new_set_keeps_its_way_out(tmp_path: Path) -> None:
    """State pD: another mirror recorded and other key files: 'repo add'
    under a new name, beside 'repo activate', each as a condition (the
    join cannot tell a new set from a moved, re-keyed one)."""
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

    def tail(why: str) -> str:
        return (
            f" If [repos.photos] is that retired repository ({why}), run "
            "'lcsas repo activate id-old' to back it up again."
            f"{_new_set(mirror)} To keep it retired, remove the "
            "[repos.photos] table. Nothing was done for [repos.photos].")

    for reads in (Reads.NONE, Reads.PATHS):
        paths = TableJoin.of(conn, config, reads=reads)
        assert paths.refused["photos"] == (
            f"{head}{_scan(mirror)}"
            f"{tail('its mirror moved, or its password changed')}")
        with pytest.raises(RefusedTablesError) as exc:
            paths.refuse_any("Nothing was staged.")
        assert exc.value.recovery_hint == _HINT
    # Its key files read, none is the one it records: a mirror that only
    # moved would still hold it, so both changed if it is that set.
    keys = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert keys.refused["photos"] == (
        f"{head} Its mirror {mirror} holds none of its key files "
        f"either.{tail('its mirror moved and its password changed')}")
    with pytest.raises(RefusedTablesError) as exc:
        keys.refuse_any("Nothing was staged.")
    assert exc.value.recovery_hint == _HINT_READ


def test_activate_by_the_table_name_is_refused_in_state_pd(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """State pD: the table name is refused (decision 13), with every way
    out; 'repo add' under a new name registers a new set."""
    db, cfg = _cli_state(tmp_path, new_set=False)
    mirror = tmp_path / "photos-new"
    assert main(["--config", str(cfg), "repo", "activate", "photos"]) == 1
    assert (
        "[repos.photos]: its name is the name of retired catalog repository "
        "'photos' (id-old), but a retired repository is joined to a table "
        "only by its mirror path, its catalog ID or its key files, never by "
        "its name alone, and the catalog records its mirror at "
        f"{tmp_path / 'X'}, not {mirror}.{_scan(mirror)} If [repos.photos] "
        "is that retired repository (its mirror moved, or its password "
        "changed), run 'lcsas repo activate id-old' to back it up again."
        f"{_new_set(mirror)} To keep it retired, remove the [repos.photos] "
        "table. Nothing was done for [repos.photos].") in caplog.text
    (mirror / "config").write_text("x")  # a rustic repository's
    assert main(["--config", str(cfg), "repo", "add", "photos-new",
                 str(mirror)]) == 0
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
        assert sorted((r.name, r.status) for r in list_repos(conn)) == [
            ("photos", "retired"), ("photos-new", "active")]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# A moved or re-keyed mirror of the retired set: 'repo activate' works
# ---------------------------------------------------------------------------


def _moved_state(tmp_path: Path, *, key: str) -> tuple[Path, Path, Path]:
    """Retired 'photos' (id-old) records the mirror Pold, which is gone,
    and the key file *key* ("" for none); its table says Pnew, the
    moved mirror, which holds KOLD.  Returns the catalog, the config
    and Pnew."""
    db = tmp_path / "catalog.db"
    mirror = tmp_path / "Pnew"
    (mirror / "data").mkdir(parents=True)
    (mirror / "keys").mkdir()
    (mirror / "keys" / KOLD).write_text("x")
    staging = tmp_path / "staging"
    staging.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("a long enough password for the test\n")
    assert main(["init", "--catalog", str(db)]) == 0
    conn = get_connection(db)
    try:
        register_repo(conn, "id-old", "photos", str(tmp_path / "Pold"), key)
        set_repo_status(conn, "id-old", "retired")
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
        media_type = "BD25"

        [repos.photos]
        mirror_path = "{mirror}"
        password_file = "{pw}"
    """))
    return db, cfg, mirror


def _moved_refusal(tmp_path: Path, mirror: Path, scan: str) -> str:
    return (
        "[repos.photos]: its name is the name of retired catalog repository "
        "'photos' (id-old), but a retired repository is joined to a table "
        "only by its mirror path, its catalog ID or its key files, never by "
        "its name alone, and the catalog records its mirror at "
        f"{tmp_path / 'Pold'}, not {mirror}.{scan} If [repos.photos] is "
        "that retired repository (its mirror moved, or its password "
        "changed), run 'lcsas repo activate id-old' to back it up again."
        f"{_new_set(mirror)} To keep it retired, remove the [repos.photos] "
        "table. Nothing was done for [repos.photos].")


def _activated_and_joined(db: Path, cfg: Path) -> None:
    """``repo activate id-old`` works, and the table is placed on it
    afterwards (by its name, at PATHS)."""
    from lcsas.config.settings import load_config

    assert main(["--config", str(cfg), "repo", "activate", "id-old"]) == 0
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "active"
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.PATHS)
        assert join.config_names() == {"id-old": "photos"}
        assert join.refused == {}
    finally:
        conn.close()


def test_a_moved_mirror_with_its_key_file_is_offered_every_way_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The scan and 'repo activate <ID>' are offered (and the stage
    hint keeps the scan); activating it by its catalog ID works."""
    from lcsas.config.settings import load_config

    db, cfg, mirror = _moved_state(tmp_path, key=KOLD)
    scan = _scan(mirror)
    conn = get_connection(db)
    try:
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.PATHS)
        assert join.refused == {
            "photos": _moved_refusal(tmp_path, mirror, scan)}
        with pytest.raises(RefusedTablesError) as exc:
            join.refuse_any("Nothing was staged.")
        assert exc.value.recovery_hint == _HINT
    finally:
        conn.close()
    assert main(["--config", str(cfg), "stage", "--dry-run",
                 "--allow-no-password-hint"]) == 1
    assert f"Hint: {_HINT}" in caplog.text
    _activated_and_joined(db, cfg)


def test_a_moved_mirror_with_no_recorded_key_is_offered_activate(
    tmp_path: Path,
) -> None:
    from lcsas.config.settings import load_config

    db, cfg, mirror = _moved_state(tmp_path, key="")
    conn = get_connection(db)
    try:
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.PATHS)
        assert join.refused == {
            "photos": _moved_refusal(tmp_path, mirror, "")}
    finally:
        conn.close()
    _activated_and_joined(db, cfg)


def test_a_rekeyed_mirror_in_a_rebuilt_catalog_is_offered_activate(
    tmp_path: Path,
) -> None:
    """A rebuilt catalog (no mirror path); the retired set records KOLD,
    its mirror now holds only KNEW (its password changed)."""
    from lcsas.config.settings import load_config

    db, cfg, mirror = _moved_state(tmp_path, key=KOLD)
    (mirror / "keys" / KOLD).unlink()
    (mirror / "keys" / KNEW).write_text("x")
    conn = get_connection(db)
    try:
        conn.execute("UPDATE repositories SET mirror_path = ''")
        conn.commit()
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.KEY_FILES)
        assert join.refused == {"photos": (
            "[repos.photos]: its name is the name of retired catalog "
            "repository 'photos' (id-old), but a retired repository is "
            "joined to a table only by its mirror path, its catalog ID or "
            "its key files, never by its name alone, and the catalog "
            f"records no mirror path for it. Its mirror {mirror} holds none "
            "of its key files either. If [repos.photos] is that retired "
            "repository (its password changed), run 'lcsas repo activate "
            f"id-old' to back it up again.{_new_set(mirror)} To keep it "
            "retired, remove the [repos.photos] table. Nothing was done for "
            "[repos.photos].")}
    finally:
        conn.close()
    _activated_and_joined(db, cfg)


def test_a_split_whose_password_opens_another_sets_key_file_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The password opens KEY0, which the catalog records for another
    repository: no card is written, no key id is recorded."""
    cfg = _config_file(tmp_path)
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    try:
        (alpha,) = conn.execute("SELECT repo_id FROM repositories").fetchone()
        conn.execute("UPDATE repositories SET encryption_key_id = ?",
                     ("c" * 64,))
        register_repo(conn, "id-x", "other", "", KEY0)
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
        assert password_states(conn).record_for(alpha) is None
        assert get_repo(conn, alpha).encryption_key_id == "c" * 64
    finally:
        conn.close()


def test_activate_by_the_catalog_id_reads_the_named_tables_key_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Typed as its catalog ID, the old set would be joined by its name
    to [repos.photos] once active, and the new set's packs staged under
    it: the table's mirror holds the new set's key file, so the
    activation is refused before the status changes."""
    db, cfg = _cli_state(tmp_path)
    mirror = tmp_path / "photos-new"
    assert main(["--config", str(cfg), "repo", "activate", "id-old"]) == 1
    assert (
        "Once active, catalog repository 'photos' (id-old) would be joined "
        f"by its name to [repos.photos], but that table's mirror {mirror} "
        "holds the key file of catalog repository 'photos-2' (id-new) and "
        "not the one the catalog records for it. Which repository the "
        "table is is not guessed. Name the table after the repository "
        "whose mirror it is (its catalog name or ID), then run the command "
        "again. Nothing was activated.") in caplog.text
    assert "is now active" not in caplog.text
    conn = get_connection(db)
    try:
        assert get_repo(conn, "id-old").status == "retired"
        old = password_states(conn).record_for("id-old")
        assert old is not None and (old.k, old.n) == (2, 3)
        assert get_repo(conn, "id-old").encryption_key_id == KOLD
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The ordinary #1156 collision: repo activate by the catalog ID works
# ---------------------------------------------------------------------------


def test_activate_by_the_catalog_id_in_the_ordinary_collision(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Paths recorded by ``repo add``: 'photos' (P, its mirror holds kP)
    retired; the new set 'photos-2' (N, kN) whose table reuses the name
    [repos.photos], placed on N by its mirror path.  ``repo activate
    <P>``, as the retired-set advice says, activates P (as on master):
    once active, P is not joined to that table."""
    db = tmp_path / "catalog.db"
    staging = tmp_path / "staging"
    staging.mkdir()
    mirrors = {}
    for name, key in (("photos", KOLD), ("photos-new", KNEW)):
        mirror = tmp_path / name
        (mirror / "data").mkdir(parents=True)
        (mirror / "keys").mkdir()
        (mirror / "keys" / key).write_text("x")
        mirrors[name] = mirror
    assert main(["init", "--catalog", str(db)]) == 0
    conn = get_connection(db)
    try:
        register_repo(conn, "P", "photos", str(mirrors["photos"]), KOLD)
        set_repo_status(conn, "P", "retired")
        register_repo(conn, "N", "photos-2", str(mirrors["photos-new"]),
                      KNEW)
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
        media_type = "BD25"

        [repos.photos]
        mirror_path = "{mirrors['photos-new']}"
    """))
    caplog.clear()
    assert main(["--config", str(cfg), "repo", "activate", "P"]) == 0
    assert [r.getMessage() for r in caplog.records
            if r.levelname == "INFO" or r.levelname == "ERROR"] == [
        "Repository 'photos' (P) is now active."]
    conn = get_connection(db)
    try:
        assert get_repo(conn, "P").status == "active"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# catalog rebuild: the split warning in state pA (_warn_refused_split_table)
# ---------------------------------------------------------------------------


def _rebuilt_split_state(tmp_path: Path) -> tuple[Path, Path]:
    """State pA as files, as just rebuilt: no split recorded on id-old,
    and [repos.photos] says its password is split 2-of-3."""
    db, cfg = _cli_state(tmp_path)
    conn = get_connection(db)
    try:
        conn.execute("DELETE FROM key_escrow WHERE repo_id = 'id-old'")
        conn.commit()
    finally:
        conn.close()
    cfg.write_text(cfg.read_text() + "split = true\nsplit_threshold = 2\n"
                   "split_shares = 3\n")
    return db, cfg


def test_the_rebuild_split_warning_gives_the_scan_first(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning joins the table first, the scan first (here it is
    what joins it, to photos-2); the retired set's split is recorded by
    the table's name only once the table is joined to it, and a table
    the scan joins to another set records that set's own split."""
    import argparse
    import logging

    from lcsas.cli.commands.catalog import _warn_unrecorded_splits

    db, cfg = _rebuilt_split_state(tmp_path)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _warn_unrecorded_splits(argparse.Namespace(config=str(cfg)), db)
    assert [r.getMessage() for r in caplog.records] == [
        "The rebuilt catalog records no password split for retired "
        "repository 'photos' (id-old), but lcsas.toml says the password of "
        "[repos.photos], the table with its name, is split 2-of-3: no disc "
        "read carries the record (the split was made after the newest of "
        "them). A retired repository is never joined to a table by its "
        "name alone, so the split cannot be recorded by that name. Join "
        "the table first: if its mirror holds the key files of a catalog "
        "repository no other table is joined to, 'lcsas scan' joins the "
        "table to it by them; if it is that retired repository, 'lcsas "
        "repo activate id-old' joins it to back it up again. If the table "
        "is then joined to 'photos' (id-old) and its share cards were "
        "handed out, record that split again from one of its cards, which "
        "makes no new shares: lcsas --config ... password split --repo "
        "photos --record-existing --share-file <card>. If the scan joins "
        "it to another repository instead, that repository's own split, "
        "from its own cards, is what to record if the catalog lacks it."]
    # Nothing was written.
    conn = get_connection(db)
    try:
        assert password_states(conn).record_for("id-old") is None
        assert password_states(conn).record_for("id-new") is None
    finally:
        conn.close()


def test_a_refused_table_is_not_warned_again_from_defaults(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """With [defaults] split too, photos-2 has no table placed on it
    while [repos.photos] is refused, so its split falls back to
    [defaults]: the table may well be its own (here it is), so the
    warning says nothing from [defaults], only the refused table's."""
    import argparse
    import logging

    from lcsas.cli.commands.catalog import _warn_unrecorded_splits

    db, cfg = _rebuilt_split_state(tmp_path)
    cfg.write_text(cfg.read_text().replace(
        'media_type = "TEST_TINY"\n',
        'media_type = "TEST_TINY"\nsplit = true\nsplit_threshold = 3\n'
        'split_shares = 5\n'))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _warn_unrecorded_splits(argparse.Namespace(config=str(cfg)), db)
    (message,) = [r.getMessage() for r in caplog.records]
    assert message.startswith(
        "The rebuilt catalog records no password split for retired "
        "repository 'photos' (id-old)")
    assert "3-of-5" not in message


def test_the_rebuild_split_warning_with_no_key_file_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """No catalog row records a key file: no scan is offered."""
    import argparse
    import logging

    from lcsas.cli.commands.catalog import _warn_unrecorded_splits

    db, cfg = _rebuilt_split_state(tmp_path)
    conn = get_connection(db)
    try:
        conn.execute("UPDATE repositories SET encryption_key_id = ''")
        conn.commit()
    finally:
        conn.close()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _warn_unrecorded_splits(argparse.Namespace(config=str(cfg)), db)
    (message,) = [r.getMessage() for r in caplog.records]
    assert "'lcsas scan'" not in message
    assert ("Join the table first: if it is that retired repository, "
            "'lcsas repo activate id-old' joins it") in message


def test_record_existing_by_the_catalog_id_names_the_refused_table(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """``--record-existing --repo id-old`` while only the refused table
    says the split: never "set split under [defaults]"; the table, and
    the join-first step (scan, or repo activate), by the table's name."""
    db, cfg = _rebuilt_split_state(tmp_path)
    card = tmp_path / "card.txt"
    card.write_text("not read: the refusal comes first\n")
    caplog.clear()
    assert main(["--config", str(cfg), "password", "split", "--repo",
                 "id-old", "--record-existing", "--share-file",
                 str(card)]) == 1
    assert "[defaults]" not in caplog.text
    assert (
        "[repos.photos] has the name of retired repository 'photos' "
        "(id-old), but is not joined to it: a retired repository is never "
        "joined to a table by its name alone, so the split that table says "
        "cannot be recorded for it. Join the table first: if its mirror "
        "holds the key files of a catalog repository no other table is "
        "joined to, 'lcsas scan' joins the table to it by them; if it is "
        "that retired repository, 'lcsas repo activate id-old' joins it to "
        "back it up again. Once the table is joined to 'photos' (id-old), "
        "run the command again with --repo photos. Nothing was recorded."
    ) in caplog.text
    conn = get_connection(db)
    try:
        assert password_states(conn).record_for("id-old") is None
    finally:
        conn.close()
