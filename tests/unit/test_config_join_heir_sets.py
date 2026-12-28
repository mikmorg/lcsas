"""The backup sets an heir is told are on the discs come from the config
join, never from the raw lcsas.toml tables (#1184, #1185, #1186).

A data disc's START_HERE.txt, PASSWORD_INFO.txt and CONFIG_SUMMARY.txt and
the estate card list the backup sets.  They list each table the config
join places on a catalog repository that is not retired
(:meth:`TableJoin.backup_sets`): a table never registered with ``repo
add`` is on no disc, and a retired repository's kept table is named only
among the retired sets.  ``config check`` says what to run for the first,
and refuses a table whose name is another catalog repository's (the state
the old "the table can keep its name" advice led to).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all
from tests.unit.password_state_archive import (
    KEY_NEW,
    KEY_NOW,
    KEY_OLD,
    Archive,
    Repo,
    archive,
    stdout_of,
)


def _config(tmp_path: Path, **tables: str) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "catalog.db",
        repositories={name: RepositoryConfig(name=name, mirror_path=Path(m))
                      for name, m in tables.items()},
    )


def test_backup_sets_are_the_tables_placed_on_active_repositories(
    tmp_path: Path,
) -> None:
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-fam", "family", "/m/family")
    register_repo(conn, "id-ph", "photos", "/m/photos")
    register_repo(conn, "id-old", "old", "/m/old")
    set_repo_status(conn, "id-ph", "retired")
    set_repo_status(conn, "id-old", "retired")
    config = _config(
        tmp_path,
        family="/m/family",
        photos="/m/photos",    # a retired repository's kept table
        newset="/m/newset",    # never registered with 'repo add'
        old="/m/elsewhere",    # named after a retired repository: refused
    )
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    assert join.config_names() == {"id-fam": "family", "id-ph": "photos"}
    assert join.unplaced_tables() == ("newset",)
    assert list(join.refused) == ["old"]
    assert join.backup_sets() == ("family",)
    heir = join.heir_config(config)
    assert list(heir.repositories) == ["family"]
    assert heir.repositories["family"] is config.repositories["family"]
    # Everything else in the config is kept.
    assert heir.db_path == config.db_path
    assert heir.mirror_base_path == config.mirror_base_path


def _with_unregistered_table(a: Archive, name: str) -> Path:
    """Add ``[repos.<name>]`` with a mirror as ``rustic init`` leaves it
    to *a*'s lcsas.toml, without ``repo add``."""
    mirror = a.root / "mirror" / name
    for sub in ("data", "index", "snapshots", "keys"):
        (mirror / sub).mkdir(parents=True)
    (mirror / "keys" / KEY_NEW).write_text("{}")
    (mirror / "config").write_text("{}")
    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.{name}]\nmirror_path = "{mirror}"\n')
    return mirror


def test_discs_and_the_card_list_only_the_joined_active_sets(
    tmp_path: Path,
) -> None:
    """#1184, #1185: 'photos' is retired with its table kept, 'newset'
    has a table and was never registered.  The staged disc and the
    estate card name 'documents' as the one backup set; 'photos' only
    among the retired sets, 'newset' nowhere."""
    a = archive(tmp_path, [Repo("documents"),
                           Repo("photos", retired=True, packs=0)])
    _with_unregistered_table(a, "newset")
    assert a.stage() == 0
    disc = a.disc()
    start = (disc / "START_HERE.txt").read_text(encoding="utf-8")
    info = (disc / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
    summary = (disc / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8")

    assert "  Backup sets on these discs: documents\n" in start
    assert [line for line in info.splitlines()
            if line.startswith("Backup set: ")] == ["Backup set: documents"]
    at = summary.splitlines().index("BACKUP SETS")
    assert summary.splitlines()[at + 2:at + 4] == ["  documents", ""]
    for page in (start, info, summary):
        assert "newset" not in page
    assert "photos" not in info and "photos" not in summary
    # The retired set: in the retired list only.
    assert "    photos: retired.  None of its backups is on a disc.\n" in start

    rc, card = stdout_of(a, "estate", "card")
    assert rc == 0
    assert "  Backup sets : documents\n" in card
    assert "newset" not in card
    assert "    photos: retired.  None of its backups is on a disc.\n" in card


def test_config_check_names_a_table_never_registered(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1184: an error, with the command to run; a retired repository's
    kept table is no error."""
    a = archive(tmp_path, [Repo("documents"),
                           Repo("photos", retired=True, packs=0)])
    mirror = _with_unregistered_table(a, "newset")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 1
    assert "Configuration is valid." not in caplog.text
    assert (
        "[repos.newset]: no catalog repository is joined to it (none has "
        f"its mirror path {mirror}, its name or its catalog ID), so 'lcsas "
        "scan' and 'lcsas stage' leave it out: no disc holds its backups "
        "or lists it. If it is a repository the catalog does not have yet, "
        f"register it with 'lcsas repo add newset {mirror}'."
    ) in caplog.text
    assert "[repos.photos]" not in caplog.text

    # Registered as it says: valid.
    assert a.run("repo", "add", "newset", str(mirror)) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 0
    assert "Configuration is valid." in caplog.text


def test_config_check_offers_the_scan_for_a_tableless_keyed_repository(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A table renamed in a catalog rebuilt from discs is joined by its key
    files only at the scan: while a catalog repository that has no table
    records a key file ('videos' here), the scan is offered first."""
    a = archive(tmp_path, [
        Repo("documents", recorded_key=KEY_NOW),
        Repo("videos", table=None, recorded_key=KEY_OLD, packs=0),
    ])
    mirror = _with_unregistered_table(a, "newset")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 1
    assert (
        f"or lists it. If its mirror {mirror} holds the key files of a "
        "catalog repository no other table is joined to, 'lcsas scan' "
        "joins the table to it by them; run it first. If it is a "
        "repository the catalog does not have yet, register it with "
        f"'lcsas repo add newset {mirror}'."
    ) in caplog.text


def test_config_check_offers_no_scan_for_a_new_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The common case: every catalog repository has its table (and
    records its key file, as 'repo add' does), and a new mirror's 'repo
    add' was forgotten.  No scan could join the table: none is offered."""
    a = archive(tmp_path, [Repo("documents", recorded_key=KEY_NOW)])
    mirror = _with_unregistered_table(a, "newset")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 1
    assert (
        "[repos.newset]: no catalog repository is joined to it (none has "
        f"its mirror path {mirror}, its name or its catalog ID), so 'lcsas "
        "scan' and 'lcsas stage' leave it out: no disc holds its backups "
        "or lists it. If it is a repository the catalog does not have yet, "
        f"register it with 'lcsas repo add newset {mirror}'.\n"
    ) in caplog.text
    assert "run it first" not in caplog.text


def test_a_retired_name_gets_no_scan_when_every_keyed_row_has_a_table(
    tmp_path: Path,
) -> None:
    """The refusal of a table named after a retired repository offers the
    scan only while it may join the table: a keyed row another table
    already holds is a clash at the key-file step, never a join."""
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "id-r", "photos", "", "")
    set_repo_status(conn, "id-r", "retired")
    register_repo(conn, "id-d", "docs", "/m/docs", "k" * 64)
    config = _config(tmp_path, photos="/m/p", docs="/m/docs")
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert join.config_names() == {"id-d": "docs"}
    assert not join.named_scan("photos")
    assert "lcsas scan" not in join.refused["photos"]
    # Once docs has no table, the scan may join [repos.photos] to it.
    join = TableJoin.of(conn, _config(tmp_path, photos="/m/p"),
                        reads=Reads.PATHS)
    assert join.named_scan("photos")
    assert "run 'lcsas scan', which joins the table to it by them" in (
        join.refused["photos"])


def test_the_card_lists_a_table_at_a_symlink_of_the_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """'repo add' records the resolved mirror path; a table named unlike
    the catalog name reaches it through a symlink.  Before the first
    scan only a join that resolves paths places it: the card joins as
    the stage does, so it lists the set the discs list."""
    from lcsas.cli.commands.estate import card_sets_config

    a = archive(tmp_path, [Repo("photos", table=None, packs=0)])
    link = tmp_path / "link-to-photos"
    link.symlink_to(a.mirror("photos"), target_is_directory=True)
    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.pics]\nmirror_path = "{link}"\n')
    from lcsas.config.settings import load_config

    config = load_config(a.cfg)
    conn = get_connection(a.db)
    try:
        assert TableJoin.of(conn, config,
                            reads=Reads.NONE).backup_sets() == ()
        assert TableJoin.of(conn, config,
                            reads=Reads.PATHS).backup_sets() == ("pics",)
        assert list(card_sets_config(conn, config, reads=Reads.PATHS)
                    .repositories) == ["pics"]
    finally:
        conn.close()
    rc, card = stdout_of(a, "estate", "card")
    assert rc == 0
    assert "  Backup sets : pics\n" in card
    # 'status' joins at Reads.NONE (#427): the card just printed is
    # current, before the first scan and after it (which records the
    # table's own mirror path).
    for step in ((), ("scan",)):
        if step:
            assert a.run(*step) == 0
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert a.run("status") == 0
        assert "estate card" not in caplog.text


def test_a_symlinked_table_is_found_before_the_first_scan(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1217: [repos.pics] reaches the mirror 'repo add photos' registers
    through a symlink.  'repo add' records the table's own path, so 'repo
    retire pics', which compares paths as text only, finds it with no
    scan; with no such table the resolved path is recorded.  A second
    'repo add' of the mirror, by either path, is refused."""
    from lcsas.db.repos import list_repos

    a = archive(tmp_path, [])
    real = tmp_path / "real"
    real.mkdir()
    (real / "config").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    def recorded() -> dict[str, str]:
        conn = get_connection(a.db)
        try:
            return {r.name: r.mirror_path for r in list_repos(conn)}
        finally:
            conn.close()

    assert a.run("repo", "add", "photos", str(link)) == 0
    assert recorded() == {"photos": str(real.resolve())}
    a.sql("DELETE FROM repositories")

    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.pics]\nmirror_path = "{link}"\n')
    assert a.run("repo", "add", "photos", str(real)) == 0
    assert recorded() == {"photos": str(link)}
    for path in (real, link):
        assert a.run("repo", "add", "again", str(path)) == 1
    caplog.clear()
    assert a.run("repo", "retire", "pics") == 0
    assert "Repository 'photos'" in caplog.text
    # Retired, with no key file to tell it by: still not added again.
    for path in (real, link):
        assert a.run("repo", "add", "again", str(path)) == 1
    assert list(recorded()) == ["photos"]


def test_config_check_warns_of_a_renamed_table_at_a_symlink(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1217: the rename warning compared paths as text, while the rest of
    'config check' resolved them, so it was silent for a symlink."""
    a = archive(tmp_path, [Repo("photos", table=None, packs=0)])
    link = tmp_path / "link-to-photos"
    link.symlink_to(a.mirror("photos"), target_is_directory=True)
    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.pics]\nmirror_path = "{link}"\n')
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        a.run("config", "check")
    assert (f"[repos.pics]: its mirror {link} is registered in the catalog "
            "as 'photos'.") in caplog.text
    assert "rename it back to [repos.photos]" in caplog.text


def test_config_check_refuses_two_backup_sets_of_one_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1186: 'photos' is retired, and its old table name was kept for a
    new repository registered as 'photos2' (what '(the table can keep its
    name)' led to).  The table is joined to photos2 by its mirror path,
    and the discs would name two backup sets 'photos'."""
    a = archive(tmp_path, [
        Repo("photos", table=None, retired=True),
        Repo("photos2", key="photos", repo_id="id-photos2"),
    ])
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 1
    assert (
        "[repos.photos] is catalog repository 'photos2' (id-photos2), "
        "joined by its mirror path, but its name is the name of retired "
        f"catalog repository 'photos' ({a.repo_id('photos')}): new discs "
        "and the estate card would name two backup sets 'photos'. Rename "
        "the table to [repos.photos2]."
    ) in caplog.text
    # The rename warning says the same: not twice.
    assert "rename it back" not in caplog.text

    # Renamed as it says (and as the refusal of a table named after a
    # retired repository now says): one backup set per name.
    a.cfg.write_text(a.cfg.read_text().replace("[repos.photos]",
                                               "[repos.photos2]"))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 0
    assert "Configuration is valid." in caplog.text
