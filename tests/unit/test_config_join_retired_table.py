"""A retired set whose table is still in lcsas.toml, in a rebuilt catalog.

State S (review of #1166): a catalog rebuilt from discs, not yet
scanned, so it records no mirror paths; the set ``photos`` is retired;
its ``[repos.photos]`` table is still in lcsas.toml.  #1160 decision 13:
a table named after a retired set is always refused, so the table names
nothing:

- ``--repo photos`` is refused with the table's sentence; the retired
  set is reached by its catalog ID (``repo activate``, ``repo retire``,
  ``password split``);
- the refusal offers every way out, each as a condition: ``repo
  activate <catalog ID>`` if the table is that set, ``repo add`` if it
  is another, removing the table to keep it retired (and a scan while
  its key files are unread);
- the retired-set advice says the table and its mirror, and the ways
  out, never "its mirror is gone" while that mirror is there;
- the estate card prints the recorded split, not the table's
  (decision 7);
- the scan joins the table by the key files in its mirror.
"""
from __future__ import annotations

import sqlite3
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.mirrors import retired_mirror_line, retired_table_step
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin, TableRefusedError
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.password_state import password_states
from lcsas.db.repos import get_repo, register_repo, set_repo_status
from lcsas.db.schema import create_all
from tests.unit.split_rows import write_split_row

from .test_table_join import _ways

#: What to do once [repos.photos] is the retired set, id-old.
_ACTIVATE = "run 'lcsas repo activate id-old' to back it up again"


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
# Decision 13: the table names nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reads", list(Reads))
def test_the_table_is_refused_and_names_nothing(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config, _mirror = _state_s(tmp_path)
    join = TableJoin.of(conn, config, reads=reads)
    assert list(join.refused) == ["photos"]
    with pytest.raises(TableRefusedError) as exc:
        join.find("photos")
    assert str(exc.value) == join.refused["photos"]
    assert join.table("id-old") is None
    assert join.ref("id-old") == "id-old"
    found = join.find("id-old")
    assert found is not None and found.repo_id == "id-old"


# ---------------------------------------------------------------------------
# The retired-set advice: the table, its mirror, the ways out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reads", list(Reads))
def test_the_retired_advice_says_the_table_and_its_ways_out(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config, mirror = _state_s(tmp_path)
    join = TableJoin.of(conn, config, reads=reads)
    old = get_repo(conn, "id-old")
    assert retired_table_step(join, old) == (
        "first settle [repos.photos], as 'lcsas config check' says (if that "
        "table is not this repository, also give this repository a table "
        "with that mirror_path and its password_file)")
    assert retired_mirror_line(join, old) == (
        f"The [repos.photos] table has its name, with the mirror {mirror}, "
        "but is not joined to it: a retired repository is joined to a "
        "table only by its mirror path, its catalog ID or its key files. "
        + _ways(mirror, then=(
            "to give a location a disc of it from there, keep that table "
            "(with its password_file), run 'lcsas repo activate id-old', run "
            "'lcsas stage' and burn it, then run 'lcsas repo retire id-old' "
            "and remove the table"))
        + " While that table is there, 'lcsas stage' refuses.")


def test_the_advice_while_the_recorded_mirror_is_there_too(
    tmp_path: Path,
) -> None:
    """#1217: the catalog records the set's mirror and it is there, but
    the refused table names another folder: settle that table first, as
    'config check' says, with none of its conditions nested here."""
    conn, config, mirror = _state_s(tmp_path, key="ce" * 32)
    own = tmp_path / "own"
    (own / "data").mkdir(parents=True)
    conn.execute("UPDATE repositories SET mirror_path = ?", (str(own),))
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        f"Its mirror is still at {own}. The [repos.photos] table has its "
        f"name, with the mirror {mirror}, but is not joined to it: a "
        "retired repository is joined to a table only by its mirror path, "
        "its catalog ID or its key files. To give a location a disc of it "
        f"from {own}, first settle [repos.photos], as 'lcsas config check' "
        "says (if that table is not this repository, also give this "
        "repository a table with that mirror_path and its password_file), "
        "run 'lcsas repo activate id-old', run 'lcsas "
        "stage' and burn it, then run 'lcsas repo retire id-old' and remove "
        "the table. To keep it retired, remove the [repos.photos] table; "
        "while it is there, 'lcsas stage' refuses.")


def test_settling_the_refused_table_is_enough_when_it_is_the_set(
    tmp_path: Path,
) -> None:
    """#1217: the mirror was copied to a new disk, so the refused table
    is the retired set: once activated it joins.  A second table at the
    old mirror, which the advice asked for in every case, is a clash."""
    conn, config, _mirror = _state_s(tmp_path)
    own = tmp_path / "own"
    own.mkdir()
    conn.execute("UPDATE repositories SET mirror_path = ?", (str(own),))
    set_repo_status(conn, "id-old", "active")
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert join.config_names() == {"id-old": "photos"}
    assert join.refused == {}
    both = replace(config, repositories={
        **config.repositories,
        "photos-old": RepositoryConfig(name="photos-old", mirror_path=own)})
    assert list(TableJoin.of(conn, both, reads=Reads.PATHS).refused) == [
        "photos"]


def test_the_retired_advice_once_the_mirror_is_gone(tmp_path: Path) -> None:
    conn, config, mirror = _state_s(tmp_path)
    (mirror / "data").rmdir()
    join = TableJoin.of(conn, config, reads=Reads.PATHS)
    assert retired_mirror_line(join, get_repo(conn, "id-old")) == (
        "Its mirror is gone, so no new disc of it can be made.")


# ---------------------------------------------------------------------------
# The refusal: the ways out, at every read level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reads", [Reads.NONE, Reads.PATHS])
def test_the_refusal_before_key_files_are_read(
    tmp_path: Path, reads: Reads,
) -> None:
    conn, config, mirror = _state_s(tmp_path, key="ce" * 32)
    join = TableJoin.of(conn, config, reads=reads)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-old), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. {_ways(mirror, then=_ACTIVATE, scan=True)} "
        "Nothing was done for [repos.photos].")


def test_the_refusal_once_key_files_are_read(tmp_path: Path) -> None:
    """keys/ is empty, read: no scan advice, and no "(its password
    changed)" (no key file is there at all); 'repo activate' is still
    offered, as a condition, beside 'repo add'."""
    conn, config, mirror = _state_s(tmp_path, key="ce" * 32)
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused["photos"] == (
        "[repos.photos]: its name is the name of retired catalog "
        "repository 'photos' (id-old), but a retired repository is joined "
        "to a table only by its mirror path, its catalog ID or its key "
        "files, never by its name alone, and the catalog records no "
        f"mirror path for it. Its mirror {mirror} holds none of its key "
        f"files either. {_ways(mirror, then=_ACTIVATE)} "
        "Nothing was done for [repos.photos].")


def test_a_scan_joins_it_when_its_mirror_holds_its_key_file(
    tmp_path: Path,
) -> None:
    conn, config, mirror = _state_s(tmp_path, key="ce" * 32)
    (mirror / "keys" / ("ce" * 32)).write_text("{}")
    join = TableJoin.of(conn, config, reads=Reads.KEY_FILES)
    assert join.refused == {}
    assert join.config_names() == {"id-old": "photos"}


# ---------------------------------------------------------------------------
# Decision 7: the estate card prints the recorded split
# ---------------------------------------------------------------------------


def test_the_estate_card_reads_the_recorded_split(tmp_path: Path) -> None:
    from lcsas.cli.commands.estate import card_catalog_facts

    conn, config, _mirror = _state_s(tmp_path)
    write_split_row(conn, "id-old", 2, 3, 1)
    join = TableJoin.of(conn, config, reads=Reads.NONE)
    assert "photos" in join.refused
    # The table says 2-of-4; the record (2-of-3) wins, on the table's
    # line, though the table is refused.
    assert password_states(conn, config, join).card_recorded_kn() == {
        "photos": (2, 3)}
    # The card reads the stated split (#1160 fork 1): the retired set's
    # record, never the refused table's 2-of-4.
    _discs, states, _retired = card_catalog_facts(conn, config)
    assert [(s.repo_id, s.split and (s.split.k, s.split.n))
            for s in states if s.repo_id is not None] == [("id-old", (2, 3))]


def test_the_estate_card_in_state_s_with_an_active_set(
    tmp_path: Path,
) -> None:
    """State S with the active set 'docs' beside it, as in the review:
    the retired set's 2-of-3 on its line, nothing on the docs line."""
    from lcsas.cli.commands.estate import card_catalog_facts

    conn, config, _mirror = _state_s(tmp_path)
    register_repo(conn, "id-docs", "docs", "", "d" * 64)
    write_split_row(conn, "id-old", 2, 3, 1)
    docs = tmp_path / "docs"
    docs.mkdir()
    config = LCSASConfig(
        mirror_base_path=config.mirror_base_path,
        staging_path=config.staging_path, db_path=config.db_path,
        repositories={**config.repositories, "docs": RepositoryConfig(
            name="docs", mirror_path=docs, password_file=tmp_path / "pw")},
    )
    _discs, states, _retired = card_catalog_facts(conn, config)
    assert [(s.repo_id, s.split and (s.split.k, s.split.n))
            for s in states if s.repo_id is not None] == [
        ("id-docs", None), ("id-old", (2, 3))]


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
    assert main(["--catalog", str(db), "repo", "add", "--allow-no-repository", "photos",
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


def test_retire_names_the_set_by_its_catalog_id_once_retired(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Joined by its name alone, the table is refused once the set is
    retired: the advice names the set by its catalog ID, and says that
    stage and meta build refuse while the table is there."""
    db, cfg, repo_id = _cli_state(tmp_path)
    base = ["--config", str(cfg), "--catalog", str(db)]
    refused_block = (
        "Its [repos.photos] table has its name, but no mirror path or "
        "catalog ID joins it to it, and a retired repository is never "
        "joined to a table by its name alone, so 'lcsas stage' and 'lcsas "
        "meta build' refuse while the table is there. To keep it retired, "
        "remove the table.")

    caplog.clear()
    assert main([*base, "repo", "retire", "photos"]) == 0
    assert _status(db, repo_id) == "retired"
    assert (f"Re-enable with `lcsas repo activate {repo_id}`."
            in caplog.text)
    assert refused_block in caplog.text
    assert "table can stay in your config" not in caplog.text

    # Now the name is refused; the catalog ID reaches it.
    caplog.clear()
    assert main([*base, "repo", "retire", "photos"]) == 1
    assert ("[repos.photos]: its name is the name of retired catalog "
            f"repository 'photos' ({repo_id})") in caplog.text
    assert _status(db, repo_id) == "retired"
    caplog.clear()
    assert main([*base, "repo", "retire", repo_id]) == 0
    assert (f"Re-enable with `lcsas repo activate {repo_id}`."
            in caplog.text)
    assert refused_block in caplog.text

    assert main([*base, "repo", "activate", "photos"]) == 1
    assert _status(db, repo_id) == "retired"
    # The word it gave finds it; once active, the name does too.
    assert main([*base, "repo", "activate", repo_id]) == 0
    assert _status(db, repo_id) == "active"
    assert main([*base, "repo", "retire", "photos"]) == 0
    assert _status(db, repo_id) == "retired"


# ---------------------------------------------------------------------------
# password split on the command line: --repo <catalog ID>
# ---------------------------------------------------------------------------

KP, KD = "be" * 32, "d" * 64


def _cli_split_state(tmp_path: Path) -> tuple[Path, Path, Path]:
    """State S as files, as in the review: retired 'photos' (P, its key
    file in its mirror) and active 'docs' (D), both with no mirror path;
    both tables kept; every split 2-of-3.  Returns the catalog, the
    config and the password file."""
    db = tmp_path / "catalog.db"
    staging = tmp_path / "staging"
    staging.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("a long enough password for the test\n")
    mirrors = {}
    for name, key in (("photos", KP), ("docs", KD)):
        mirror = tmp_path / name
        (mirror / "data").mkdir(parents=True)
        (mirror / "keys").mkdir()
        (mirror / "keys" / key).write_text("x")
        mirrors[name] = mirror
    assert main(["init", "--catalog", str(db)]) == 0
    conn = get_connection(db)
    try:
        register_repo(conn, "P", "photos", "", KP)
        set_repo_status(conn, "P", "retired")
        register_repo(conn, "D", "docs", "", KD)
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
        split = true
        split_threshold = 2
        split_shares = 3

        [repos.photos]
        mirror_path = "{mirrors['photos']}"
        password_file = "{pw}"

        [repos.docs]
        mirror_path = "{mirrors['docs']}"
        password_file = "{pw}"
    """))
    return db, cfg, pw


def _split_of(db: Path, repo_id: str) -> tuple[int, int] | None:
    conn = get_connection(db)
    try:
        record = password_states(conn).record_for(repo_id)
        return None if record is None else (record.k, record.n)
    finally:
        conn.close()


def _key_of(db: Path, repo_id: str) -> str:
    conn = get_connection(db)
    try:
        return get_repo(conn, repo_id).encryption_key_id
    finally:
        conn.close()


def test_record_existing_with_one_card_by_the_catalog_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The cards of the retired set were made after the newest disc, so
    the rebuilt catalog lacks the record: ``--repo photos`` is refused
    by the join; ``--repo P`` records it with one card (K/N from
    [defaults]: no table is joined to P), and no key file."""
    db, cfg, pw = _cli_split_state(tmp_path)
    cards = tmp_path / "cards"
    # Made with no config: written, not recorded.
    assert main(["password", "split", "--repo", "photos", "--password-file",
                 str(pw), "--threshold", "2", "--shares", "3", "--output",
                 str(cards)]) == 1
    card = sorted(cards.glob("photos-share-*-card.txt"))[0]

    caplog.clear()
    assert main(["--config", str(cfg), "password", "split",
                 "--record-existing", "--repo", "photos",
                 "--share-file", str(card)]) == 1
    assert ("[repos.photos]: its name is the name of retired catalog "
            "repository 'photos' (P)") in caplog.text
    assert ("Nothing was done for [repos.photos]. Nothing was recorded."
            in caplog.text)
    assert _split_of(db, "P") is None

    caplog.clear()
    assert main(["--config", str(cfg), "password", "split",
                 "--record-existing", "--repo", "P",
                 "--share-file", str(card)]) == 0
    assert ("password split --record-existing: recorded the existing "
            "2-of-3 split of repository 'P'") in caplog.text
    assert _split_of(db, "P") == (2, 3)
    assert _split_of(db, "D") is None
    assert _key_of(db, "P") == KP


def test_split_no_verify_by_the_catalog_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """``password split --allow-unchecked-password``: by the table name refused,
    nothing written; by the catalog ID (with --password-file: no table
    is joined to P) recorded on P only."""
    db, cfg, pw = _cli_split_state(tmp_path)
    out = tmp_path / "o1"
    assert main(["--config", str(cfg), "password", "split", "--repo",
                 "photos", "--allow-unchecked-password", "--output", str(out)]) == 1
    assert ("Nothing was done for [repos.photos]. No shares were written."
            in caplog.text)
    assert not out.exists()
    assert _split_of(db, "P") is None

    out = tmp_path / "o2"
    assert main(["--config", str(cfg), "password", "split", "--repo", "P",
                 "--password-file", str(pw), "--allow-unchecked-password",
                 "--output", str(out)]) == 0
    assert _split_of(db, "P") == (2, 3)
    assert _split_of(db, "D") is None
    assert _key_of(db, "P") == KP


# ---------------------------------------------------------------------------
# --record-existing --repo <catalog ID>: a catalog that cannot be read
# ---------------------------------------------------------------------------


def _record_state(tmp_path: Path) -> tuple[Path, Path]:
    """Retired 'photos' (id-old, no mirror path), its table split 2-of-3
    and refused (decision 13).  Returns the catalog and the config."""
    db = tmp_path / "catalog.db"
    assert main(["init", "--catalog", str(db)]) == 0
    conn = get_connection(db)
    try:
        register_repo(conn, "id-old", "photos", "", "a" * 64)
        set_repo_status(conn, "id-old", "retired")
        conn.commit()
    finally:
        conn.close()
    mirror = tmp_path / "m"
    (mirror / "keys").mkdir(parents=True)
    staging = tmp_path / "st"
    staging.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("a long enough password for the test\n")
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
        split = true
        split_threshold = 2
        split_shares = 3
    """))
    return db, cfg


def _record_by_id(tmp_path: Path, cfg: Path) -> int:
    return main(["--config", str(cfg), "password", "split", "--repo",
                 "id-old", "--record-existing", "--share-file",
                 str(tmp_path / "card.txt")])


def test_record_existing_with_a_missing_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Said by ``main()``, which knows the catalog is not there; none is
    made."""
    db, cfg = _record_state(tmp_path)
    db.unlink()
    caplog.clear()
    assert _record_by_id(tmp_path, cfg) == 1
    assert f"No catalog at {db}." in caplog.text
    assert "Traceback" not in caplog.text
    assert not db.exists()


def test_record_existing_with_a_damaged_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    db, cfg = _record_state(tmp_path)
    db.write_bytes(b"not a database at all" * 100)
    caplog.clear()
    assert _record_by_id(tmp_path, cfg) == 1
    assert (f"The catalog at {db} is damaged or is not a catalog"
            in caplog.text)
    assert "Traceback" not in caplog.text


def test_record_existing_when_sqlite_cannot_read_the_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catalog that opens but fails while the repository is looked up
    (a sqlite3 error in the join): one sentence, nothing recorded."""
    import sqlite3 as sqlite

    db, cfg = _record_state(tmp_path)

    def broken(self: TableJoin, ref: str) -> None:
        raise sqlite.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(TableJoin, "find", broken)
    caplog.clear()
    assert _record_by_id(tmp_path, cfg) == 1
    assert ("The catalog cannot be read to find repository 'id-old': "
            "database disk image is malformed. Nothing was recorded."
            in caplog.text)
    assert "Traceback" not in caplog.text
    monkeypatch.undo()
    assert _split_of(db, "id-old") is None


def test_record_existing_by_the_catalog_id_never_advises_defaults(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """[defaults] does not say split, the refused table does: name the
    table and join it first, the scan first (its row records a key
    file, unread), then by the table's name."""
    _db, cfg = _record_state(tmp_path)
    caplog.clear()
    assert _record_by_id(tmp_path, cfg) == 1
    assert "[defaults]" not in caplog.text
    assert ("[repos.photos] has the name of retired repository 'photos' "
            "(id-old), but is not joined to it") in caplog.text
    assert ("Join the table first: if its mirror holds the key files of a "
            "catalog repository no other table is joined to, 'lcsas scan' "
            "joins the table to it by them; if it is that retired "
            "repository, 'lcsas repo activate id-old' joins it to back it "
            "up again. Once the table is joined to 'photos' (id-old), run "
            "the command again with --repo photos. Nothing was recorded."
            in caplog.text)
