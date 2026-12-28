"""#1314 item 1 and #1318 item 8: a location that is behind, and a
repository no collection lists.

``status`` counted the packs on no volume anywhere.  With two collections
one location can lack packs the other holds: ``status`` then ended
"Nothing waits to be staged or burned" and ``scan`` named no next step,
while that location's discs did not restore the newest backup.  Both now
name each location that is behind, how many packs, since when, and the
stage of its collection.  The advice to burn the same volumes at the
other location is not given with collections: they may keep different
media, backup sets and a minimum fill.

A repository added later and listed in no collection's ``repos`` reaches
no disc: ``config check`` said "valid", ``status`` said to stage, and the
stage said "No packs need staging."  Both warn.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.commands.status import locations_behind
from lcsas.cli.common import _oldest_pack_text
from lcsas.cli.main import main
from lcsas.config.restage import use_collections
from lcsas.config.settings import (
    load_config,
    no_collection_warning,
    tables_in_no_collection,
)
from lcsas.db.connection import get_connection
from lcsas.db.packs import list_packs
from lcsas.db.repos import set_repo_status
from tests.unit.test_collections import _BANK, _setup, _stage
from tests.unit.test_restage_collection_1299 import _with_disc
from tests.unit.unverified_stage import with_password_files

_BOTH = """
    [collections.bank]
    location = "Bank_Box"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]

    [collections.home]
    location = "Home_Shelf"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]
    """
_PLACES = ("Bank_Box", "Home_Shelf")


@pytest.fixture(autouse=True)
def _none_after():
    yield
    use_collections(None)


def _status(cfg: Path, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """What it said on stdout and on stderr, each on one line."""
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    got = capsys.readouterr()
    return " ".join(got.out.split()), " ".join(got.err.split())


def _since(db: Path) -> str:
    conn = get_connection(db)
    try:
        return _oldest_pack_text(list_packs(conn))
    finally:
        conn.close()


def test_status_names_the_location_that_is_behind(tmp_path, capsys) -> None:
    """Every pack is on a disc at Home_Shelf and on none at Bank_Box."""
    cfg, db = _setup(tmp_path, _BOTH, locations=_PLACES)
    _with_disc(db, "Home_Shelf")
    out, err = _status(cfg, capsys)
    assert (
        f"Next: Bank_Box is behind: 3 pack(s) (192 bytes) of collection "
        f"'bank' are on no disc there, the oldest {_since(db)}. Until "
        f"they are, the discs at Bank_Box do not restore the newest "
        f"backup. Stage them with 'lcsas stage --collection bank', then "
        f"burn."
    ) in out
    assert "Home_Shelf is behind" not in out + err
    assert "Nothing waits to be staged or burned" not in out
    # Not the advice for one set of volumes burned at two places.
    assert "burn the same volumes" not in out + err
    assert "lcsas burn --session <id> --location <location>" not in out + err
    # The stage named is the one that takes them: the bank's, not either.
    assert (
        "WARNING: 3 pack(s) (192 bytes) exist on only one disc. Each "
        "collection has its own volumes, so the second disc comes from a "
        "stage of the collection whose location is behind ('lcsas stage "
        "--collection bank'), then a burn. 'lcsas status --redundancy' "
        "lists them by volume."
    ) in err


def test_new_packs_put_every_location_behind(tmp_path, capsys) -> None:
    """After a backup no disc holds the new packs: a line for each
    collection, in place of the one line that named either."""
    cfg, _db = _setup(tmp_path, _BOTH, locations=_PLACES)
    out, err = _status(cfg, capsys)
    for name, place in (("bank", "Bank_Box"), ("home", "Home_Shelf")):
        assert (f"Next: {place} is behind: 3 pack(s) (192 bytes) of "
                f"collection '{name}' are on no disc there") in out
    assert "are on no disc and on no staged volume yet" not in out + err


def test_the_line_never_sends_the_owner_to_an_empty_stage(
        tmp_path, capsys) -> None:
    """Once the collection is staged its packs wait for their disc: the
    burn is named, not another stage, which would say "No packs need
    staging" (#1318 item 4)."""
    cfg, db = _setup(tmp_path, _BOTH, locations=_PLACES)
    _with_disc(db, "Home_Shelf")
    assert _stage(cfg, "--collection", "bank") == 0
    config = load_config(cfg)
    conn = get_connection(db)
    try:
        assert locations_behind(conn, config) == []
    finally:
        conn.close()
    out, err = _status(cfg, capsys)
    assert "Bank_Box is behind" not in out + err
    assert "lcsas burn --session" in err
    # No line of status names a stage: not the single-disc warning either
    # (it named 'lcsas stage --collection <bank|home>').
    assert "lcsas stage" not in out + err
    assert (
        "WARNING: 3 pack(s) (192 bytes) exist on only one disc. Each "
        "collection has its own volumes, and no collection's stage takes "
        "them now: either a volume with them is staged for another "
        "location and waits for its disc (the burn is named above), or one "
        "location only is to hold them. 'lcsas status --redundancy' lists "
        "them by volume."
    ) in err
    assert _stage(cfg, "--collection", "bank") == 1
    assert "is not up to date" in capsys.readouterr().err


def test_a_minimum_fill_names_partial(tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BOTH.replace(
        'location = "Bank_Box"', 'location = "Bank_Box"\n    '
        'min_fill_pct = 50'), locations=_PLACES)
    _with_disc(db, "Home_Shelf")
    out, _err = _status(cfg, capsys)
    assert (
        "Stage them with 'lcsas stage --collection bank', then burn. With "
        "its minimum fill the stage may keep a part-full last volume for "
        "next time; add --partial to stage it now."
    ) in out


def test_only_the_collection_s_backup_sets_count(tmp_path, capsys) -> None:
    """The bank keeps 'fam' only: 'work' on no disc there is not behind."""
    cfg, db = _setup(tmp_path, _BANK + """
    [collections.home]
    location = "Home_Shelf"
    media_type = "TEST_TINY"
    repos = ["fam", "work"]
    """, locations=_PLACES)
    _with_disc(db, "Home_Shelf")
    out, _err = _status(cfg, capsys)
    assert ("Next: Bank_Box is behind: 2 pack(s) (128 bytes) of collection "
            "'bank' are on no disc there") in out


def test_all_current_keeps_the_closing_line(tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BANK, locations=_PLACES,
                     sizes={"fam": [64, 64], "work": []})
    _with_disc(db, "Bank_Box")
    conn = get_connection(db)
    try:
        set_repo_status(conn, "work", "retired")
        conn.commit()
    finally:
        conn.close()
    out, err = _status(cfg, capsys)
    assert "Bank_Box is behind" not in out + err
    assert "is in no collection" not in out + err  # 'work' is retired
    assert "Nothing waits to be staged or burned." in out
    # One collection, one location: the single-disc warning names no
    # stage, which would answer "No packs need staging".
    assert "no collection's stage takes them now" in err
    assert "comes from a stage of the collection" not in out + err


def test_scan_names_the_location_that_is_behind(tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BOTH, locations=_PLACES)
    password = tmp_path / "password.txt"
    password.write_text("seven random words for this test only\n")
    password.chmod(0o600)
    cfg.write_text(cfg.read_text().replace(
        "mirror_path = ", f'password_file = "{password}"\nmirror_path = '))
    _with_disc(db, "Home_Shelf")
    capsys.readouterr()
    assert main(["--config", str(cfg), "scan", "--no-snapshots"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "Next: Bank_Box is behind: 3 pack(s) (192 bytes) of collection "
        "'bank' are on no disc there"
    ) in out
    assert "Stage them with 'lcsas stage --collection bank', then burn." in out
    assert "Next: stage the" not in out


# -- #1318 item 8: a repository no collection lists ---------------------------

def test_tables_in_no_collection(tmp_path) -> None:
    cfg, _db = _setup(tmp_path, _BANK)
    assert tables_in_no_collection(load_config(cfg)) == ["work"]
    (tmp_path / "plain").mkdir()
    plain, _db = _setup(tmp_path / "plain")
    assert tables_in_no_collection(load_config(plain)) == []


def test_config_check_and_status_warn_of_a_set_in_no_collection(
        tmp_path, capsys) -> None:
    """'work' has a table and a pack, and the one collection lists 'fam'
    only: valid, and said."""
    cfg, _db = _setup(tmp_path, _BANK)
    warning = (
        "WARNING: repository 'work' is in no collection: no "
        "[collections.<name>] table lists it in repos, so 'lcsas stage "
        "--collection' never puts its backups on a disc. Add 'work' to "
        "the repos list of each collection whose location is to hold it, "
        "then stage that collection."
    )
    assert warning == f"WARNING: {no_collection_warning('work')}"
    capsys.readouterr()
    plain = cfg.read_text()
    with_password_files(cfg, tmp_path)
    assert main(["--config", str(cfg), "config", "check"]) == 0
    cfg.write_text(plain)  # no password opens these mirrors
    got = capsys.readouterr()
    err = " ".join(got.err.split())
    assert warning in err
    assert "repository 'fam' is in no collection" not in err
    assert "Configuration is valid." in got.out

    assert _stage(cfg, "--collection", "bank") == 0
    out, err = _status(cfg, capsys)
    assert warning in err
    # Not the line that named a stage which takes none of them.
    assert "are on no disc and on no staged volume yet" not in out + err
    assert "Nothing waits to be staged or burned" not in out


def test_a_retired_set_in_no_collection_is_not_warned_of(
        tmp_path, capsys) -> None:
    cfg, db = _setup(tmp_path, _BANK)
    conn = get_connection(db)
    try:
        set_repo_status(conn, "work", "retired")
        conn.commit()
    finally:
        conn.close()
    capsys.readouterr()
    with_password_files(cfg, tmp_path)
    assert main(["--config", str(cfg), "config", "check"]) == 0
    assert "is in no collection" not in capsys.readouterr().err
    assert "is in no collection" not in "".join(_status(cfg, capsys))
