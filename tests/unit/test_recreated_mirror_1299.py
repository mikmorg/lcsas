"""#1299: a mirror made again at the same path is another repository.

``rustic init`` at the path of a lost mirror was adopted as the same backup
set: ``scan`` filed the new packs under the old row, ``stage`` only warned
of a changed password.  Both now refuse.  What an owner does to a mirror
that is still the same repository (a password change, a prune, a move, a
rebuild from the discs, a first scan) is not refused.
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import bulk_mark_pruned, list_packs
from lcsas.db.password_state import Split, password_states
from lcsas.db.repos import list_repos
from lcsas.db.schema import create_all
from tests.unit.test_cli_key import _make_key_file
from tests.unit.unverified_stage import STAGE

KEY_OLD, KEY_NEW = "a1" * 32, "b2" * 32
SNAP_OLD, SNAP_NEW = "c3" * 32, "d4" * 32


def _files(mirror: Path, sub: str, *names: str) -> None:
    folder = mirror / sub
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_text("{}")


def _packs(mirror: Path, *contents: bytes) -> None:
    shutil.rmtree(mirror / "data", ignore_errors=True)
    (mirror / "data").mkdir(parents=True)
    for content in contents:
        sha = hashlib.sha256(content).hexdigest()
        (mirror / "data" / sha[:2]).mkdir(exist_ok=True)
        (mirror / "data" / sha[:2] / sha).write_bytes(content)


def _repository(mirror: Path, key: str, snapshot: str, *packs: bytes) -> None:
    mirror.mkdir(parents=True, exist_ok=True)
    (mirror / "config").write_text("{}")
    _files(mirror, "keys", key)
    _files(mirror, "index", "e5" * 32)
    _files(mirror, "snapshots", snapshot)
    _packs(mirror, *packs)


class _Archive:
    def __init__(self, root: Path) -> None:
        self.root, self.db = root, root / "catalog.db"
        self.cfg, self.mirror = root / "lcsas.toml", root / "mirror" / "photos"
        (root / "staging").mkdir()
        _repository(self.mirror, KEY_OLD, SNAP_OLD, b"one" * 9, b"two" * 9)
        self.configure(self.mirror)
        conn = get_connection(self.db)
        create_all(conn)
        create_location(conn, "Home_Shelf")
        conn.close()
        assert self.run("repo", "add", "photos", str(self.mirror)) == 0

    def configure(self, mirror: Path, name: str = "photos",
                  collections: tuple[str, ...] = ()) -> None:
        self.cfg.write_text(
            f'[paths]\nmirror_base = "{self.root / "mirror"}"\n'
            f'staging = "{self.root / "staging"}"\ncatalog = "{self.db}"\n'
            '[survivability]\npassword_hints = "In the fire safe"\n'
            '[defaults]\nmedia_type = "TEST_TINY"\nmetadata_reserve_mb = 0\n'
            f'[repos.{name}]\nmirror_path = "{mirror}"\n'
            + "".join(
                f'[collections.{c}]\nlocation = "Home_Shelf"\n'
                f'media_type = "TEST_TINY"\nrepos = ["{name}"]\n'
                for c in collections))

    def run(self, *argv: str) -> int:
        return main(["--config", str(self.cfg), *argv])

    def scan(self, *argv: str) -> int:
        return self.run("scan", "--no-snapshots", *argv)

    def snapshot_known(self, snapshot: str) -> None:
        conn = get_connection(self.db)
        conn.execute(
            "INSERT INTO snapshots (snapshot_id, repo_id) VALUES (?, ?)",
            (snapshot, list_repos(conn)[0].repo_id))
        conn.commit()
        conn.close()

    def rows(self) -> tuple[set[str], str, str]:
        """The packs, the key file and the mirror path on record."""
        conn = get_connection(self.db)
        try:
            repo = list_repos(conn)[0]
            return ({p.sha256 for p in list_packs(conn)},
                    repo.encryption_key_id, str(repo.mirror_path))
        finally:
            conn.close()


@pytest.fixture
def archive(tmp_path: Path) -> _Archive:
    a = _Archive(tmp_path)
    assert a.scan() == 0
    a.snapshot_known(SNAP_OLD)
    return a


@pytest.mark.parametrize("backed_up", [True, False],
                         ids=["with a backup", "init only"])
def test_a_mirror_made_again_is_refused(
    archive: _Archive, capsys: pytest.CaptureFixture[str], backed_up: bool,
) -> None:
    _repository(archive.mirror, KEY_NEW, SNAP_NEW,
                *([b"three" * 9] if backed_up else []))
    if not backed_up:
        _files(archive.mirror, "snapshots")
        _files(archive.mirror, "index")
    before = archive.rows()
    capsys.readouterr()
    for command in (["scan", "--no-snapshots"],
                    ["scan", "--no-snapshots", "--yes-prune"],
                    [*STAGE], [*STAGE, "--dry-run"]):
        assert archive.run(*command) == 1, command
        err = " ".join(capsys.readouterr().err.split())
        assert "is not repository 'photos' any more" in err, command
        assert "lcsas repo retire photos" in err
        assert "lcsas repo add <new name> <new folder>" in err
        assert "--yes-prune" not in err
        assert archive.rows() == before, command


def test_the_refusal_names_the_collections_that_list_it(
    archive: _Archive, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1314 item 6: it named the [repos.photos] table to replace and
    not the collections' repos lists that name it too: with the table
    renamed and a list left as it was, the config no longer loads."""
    _repository(archive.mirror, KEY_NEW, SNAP_NEW, b"three" * 9)
    capsys.readouterr()
    assert archive.run("scan", "--no-snapshots") == 1
    assert "repos list of" not in capsys.readouterr().err

    for collections, named in (
            (("bank",), "[collections.bank]"),
            (("bank", "home"), "[collections.bank] and [collections.home]"),
            (("a", "b", "c"),
             "[collections.a], [collections.b] and [collections.c]")):
        archive.configure(archive.mirror, collections=collections)
        for command in (["scan", "--no-snapshots"],
                        [*STAGE, "--collection", collections[0]]):
            assert archive.run(*command) == 1, command
            err = " ".join(capsys.readouterr().err.split())
            assert (
                "replace the [repos.photos] table with one of a new name "
                "for that folder, put the new name in place of 'photos' in "
                f"the repos list of {named}, and run 'lcsas repo add <new "
                "name> <new folder>'."
            ) in err, command


def test_the_way_out_it_names_works(archive: _Archive) -> None:
    """Move the new repository, retire the old set, add the new one."""
    _repository(archive.mirror, KEY_NEW, SNAP_NEW, b"three" * 9)
    assert archive.scan() == 1
    new = archive.mirror.with_name("photos2")
    archive.mirror.rename(new)
    assert archive.run("repo", "retire", "photos") == 0
    archive.configure(new, "photos2")
    assert archive.run("repo", "add", "photos2", str(new)) == 0
    assert archive.scan() == 0
    conn = get_connection(archive.db)
    try:
        by_name = {r.name: r for r in list_repos(conn)}
        assert len(list_packs(conn, repo_id=by_name["photos2"].repo_id)) == 1
        assert len(list_packs(conn, repo_id=by_name["photos"].repo_id)) == 2
    finally:
        conn.close()


def _password_change(a: _Archive) -> None:
    _files(a.mirror, "keys", KEY_NEW)


def _prune(a: _Archive) -> None:
    """Every pack repacked: none the catalog knows is left."""
    _packs(a.mirror, b"onetwo" * 9)


def _prune_after_a_password_change(a: _Archive) -> None:
    """Both between two scans: the kept backups' snapshots remain."""
    _password_change(a)
    _prune(a)


def _moved(a: _Archive) -> None:
    moved = a.root / "elsewhere" / "photos"
    moved.parent.mkdir()
    a.mirror.rename(moved)
    a.configure(moved)


def _moved_and_password_change(a: _Archive) -> None:
    _password_change(a)
    _moved(a)


def _second_key(a: _Archive) -> None:
    _files(a.mirror, "keys", KEY_NEW, KEY_OLD)


def _rebuilt_from_discs(a: _Archive) -> None:
    """The mirror put together from the discs, a pack short."""
    _repository(a.mirror, KEY_OLD, SNAP_OLD, b"one" * 9)


def _every_pack_pruned(a: _Archive) -> None:
    conn = get_connection(a.db)
    bulk_mark_pruned(conn, [p.pack_id for p in list_packs(conn)])
    conn.commit()
    conn.close()
    _repository(a.mirror, KEY_NEW, SNAP_NEW, b"three" * 9)


@pytest.mark.parametrize("change", [
    _password_change, _prune, _prune_after_a_password_change, _moved,
    _moved_and_password_change, _second_key, _rebuilt_from_discs,
    _every_pack_pruned,
])
def test_the_same_repository_is_not_refused(
    archive: _Archive, capsys: pytest.CaptureFixture[str],
    change: Callable[[_Archive], None],
) -> None:
    change(archive)
    capsys.readouterr()
    assert archive.scan("--yes-prune") == 0
    archive.run(*STAGE, "--dry-run")  # may have nothing to stage
    assert "any more" not in capsys.readouterr().err


def test_a_first_scan_after_a_password_change_is_not_refused(
    tmp_path: Path,
) -> None:
    """Registered, its password changed, then scanned for the first time:
    no pack is on record to compare with."""
    a = _Archive(tmp_path)
    _password_change(a)
    assert a.scan() == 0
    assert len(a.rows()[0]) == 2


# -- password split (#1302) --------------------------------------------------

PASSWORD = b"anvil copper dune ember fjord grape hazel"


def _split_config(a: _Archive) -> None:
    pw = a.root / "photos.pw"
    pw.write_bytes(PASSWORD + b"\n")
    a.cfg.write_text(a.cfg.read_text() + f'password_file = "{pw}"\n'
                     "split = true\nsplit_threshold = 2\nsplit_shares = 3\n")


def _split(a: _Archive) -> Split | None:
    conn = get_connection(a.db)
    try:
        return password_states(conn).record_for(list_repos(conn)[0].repo_id)
    finally:
        conn.close()


@pytest.mark.parametrize("no_check", [True, False])
def test_password_split_refuses_a_mirror_made_again(
    archive: _Archive, capsys: pytest.CaptureFixture[str], no_check: bool,
) -> None:
    """The split recorded the new repository's key file, and scan and
    stage then took it for the old set."""
    _split_config(archive)
    _repository(archive.mirror, KEY_NEW, SNAP_NEW, b"three" * 9)
    (archive.mirror / "keys" / KEY_NEW).unlink()
    _make_key_file(archive.mirror / "keys", PASSWORD, KEY_NEW)
    before = archive.rows()
    cards = archive.root / "cards"
    capsys.readouterr()
    assert archive.run("password", "split", "--repo", "photos", "--output",
                       str(cards),
                       *(["--allow-unchecked-password"] if no_check else [])) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "is not repository 'photos' any more" in err
    assert err.endswith("No shares were written.")
    assert not cards.exists()
    assert (archive.rows(), _split(archive)) == (before, None)
    assert archive.scan() == 1  # still refused


def test_record_existing_refuses_a_mirror_made_again(
    archive: _Archive, capsys: pytest.CaptureFixture[str],
) -> None:
    _split_config(archive)
    cards = archive.root / "cards"
    assert archive.run("password", "split", "--repo", "photos", "--output",
                       str(cards), "--allow-unchecked-password") == 0
    assert archive.run("password", "unsplit", "--repo", "photos",
                       "--yes") == 0
    _repository(archive.mirror, KEY_NEW, SNAP_NEW, b"three" * 9)
    (archive.mirror / "keys" / KEY_NEW).unlink()
    _make_key_file(archive.mirror / "keys", PASSWORD, KEY_NEW)
    before = archive.rows()
    assert _split(archive) is None
    card = sorted(cards.glob("*-card.txt"))
    for given in (card[:1], card[:2]):  # one card, and enough to check
        capsys.readouterr()
        assert archive.run(
            "password", "split", "--record-existing", "--repo", "photos",
            *(w for c in given for w in ("--share-file", str(c)))) == 1
        err = " ".join(capsys.readouterr().err.split())
        assert "is not repository 'photos' any more" in err
        assert err.endswith("Nothing was recorded.")
        assert (archive.rows(), _split(archive)) == (before, None)


def test_a_password_change_can_still_be_split(archive: _Archive) -> None:
    """A new key file and the same packs: the same repository."""
    _split_config(archive)
    _password_change(archive)
    (archive.mirror / "keys" / KEY_NEW).unlink()
    _make_key_file(archive.mirror / "keys", PASSWORD, KEY_NEW)
    assert archive.run("password", "split", "--repo", "photos", "--output",
                       str(archive.root / "cards")) == 0
    assert _split(archive) is not None
    assert archive.rows()[1] == KEY_NEW
