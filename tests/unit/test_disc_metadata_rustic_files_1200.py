"""#1200: only rustic's own files go from a mirror onto a disc.

``stage`` (``HolographicInjector.inject_metadata``) and ``meta build``
(``MetaVolumeBuilder._bundle_metadata``) copied a mirror's ``keys/``,
``index/`` and ``snapshots/`` whole.  A password file kept in
``keys/`` (``password_file = "<mirror>/keys/family.txt"``: rustic
ignores it, so backups kept working) went onto every disc in
plaintext, and so did any stray file, or the target of any link.
Rustic names each of its files by a 64-character hex id and reads
nothing else there, so now only such files are copied, and each other
one is named in a warning.  ``lcsas config check`` reports a password
file inside a mirror, and stage, consolidate and meta build refuse it.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from lcsas.config.settings import (
    LCSASConfig,
    RepositoryConfig,
    password_files_in_mirrors,
    refuse_password_files_in_mirrors,
    validate_config,
)
from lcsas.exceptions import ConfigError
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.staging.metadata import (
    KEYLESS_MIRROR,
    HolographicInjector,
    check_index_kept,
    metadata_file_names,
    mirror_metadata_problem,
)
from lcsas.utils.pack_layout import is_rustic_file

KEY = "1" * 64
LINKED_KEY = "4" * 64
INDEX = "2" * 64
SNAPSHOT = "3" * 64

#: What each folder of a disc holds: rustic's files only.
RUSTIC = {"keys": {KEY, LINKED_KEY}, "index": {INDEX}, "snapshots": {SNAPSHOT}}
#: What the owner, a sync tool or an editor left in the mirror's folders.
STRAY = ("family.txt", ".DS_Store", INDEX + "~", "notes", "link.txt")


def _mirror(root: Path) -> Path:
    for sub in ("keys", "index", "snapshots", "data"):
        (root / sub).mkdir(parents=True)
    (root / "config").write_text("repo-config\n")
    (root / "keys" / KEY).write_text("key\n")
    (root / "index" / INDEX).write_text("index\n")
    (root / "snapshots" / SNAPSHOT).write_text("snapshot\n")
    # A key reached through a link named by its id: stock restic reads
    # it (rustic 0.11.2 does not); the disc gets its content.
    (root.parent / "real-key").write_text("linked key\n")
    (root / "keys" / LINKED_KEY).symlink_to(root.parent / "real-key")
    # Not rustic's:
    (root / "keys" / "family.txt").write_text("the-password\n")
    (root / "keys" / ".DS_Store").write_bytes(b"\0\0")
    (root / "index" / (INDEX + "~")).write_text("an editor's backup\n")
    (root / "snapshots" / "notes").mkdir()
    (root / "snapshots" / "notes" / SNAPSHOT).write_text("in a folder\n")
    (root.parent / "secret.txt").write_text("SECRET\n")
    (root / "keys" / "link.txt").symlink_to(root.parent / "secret.txt")
    return root


def _check(repo: Path, caplog: pytest.LogCaptureFixture) -> None:
    for sub, names in RUSTIC.items():
        assert {p.name for p in (repo / sub).iterdir()} == names, sub
    assert (repo / "config").read_text() == "repo-config\n"
    linked = repo / "keys" / LINKED_KEY
    assert not linked.is_symlink() and linked.read_text() == "linked key\n"
    held = b"".join(p.read_bytes() for p in repo.rglob("*") if p.is_file())
    assert b"the-password" not in held and b"SECRET" not in held
    for name in STRAY:
        assert f"{name} is not copied to the disc" in caplog.text, name
    assert "If it is a password file, move it out of the mirror" in caplog.text


def test_rustic_files_are_named_by_a_64_character_hex_id(tmp_path: Path) -> None:
    for name, kept in ((KEY, True), ("A" * 64, False), ("1" * 63, False),
                       ("1" * 65, False), (KEY + ".txt", False),
                       ("family.txt", False)):
        (tmp_path / name).write_text("x")
        assert is_rustic_file(tmp_path / name) is kept, name
    folder = tmp_path / "sub" / ("5" * 64)
    folder.mkdir(parents=True)
    assert not is_rustic_file(folder)
    (tmp_path / ("6" * 64)).symlink_to(tmp_path / "missing")
    assert not is_rustic_file(tmp_path / ("6" * 64))


def test_a_data_disc_carries_only_rustic_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    mirror = _mirror(tmp_path / "mirror")
    staging = tmp_path / "staging"
    staging.mkdir()
    with caplog.at_level(logging.WARNING, logger="lcsas.utils.pack_layout"):
        HolographicInjector(staging).inject_metadata({"r1": mirror})
    _check(staging / "metadata" / "r1", caplog)


def test_the_snapshot_list_copies_only_rustic_files(tmp_path: Path) -> None:
    """#657's list of snapshots on discs: a name on it that is not
    rustic's is still left out."""
    mirror = _mirror(tmp_path / "mirror")
    (mirror / "snapshots" / "stray").write_text("x")
    staging = tmp_path / "staging"
    staging.mkdir()
    HolographicInjector(staging).inject_metadata(
        {"r1": mirror}, snapshot_allow={"r1": {SNAPSHOT, "stray", "notes"}})
    snaps = staging / "metadata" / "r1" / "snapshots"
    assert {p.name for p in snaps.iterdir()} == {SNAPSHOT}


def test_a_meta_disc_carries_only_rustic_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    mirror = _mirror(tmp_path / "mirror")
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)")
    conn.execute("INSERT INTO repositories VALUES (?, ?)", ("r1", str(mirror)))
    conn.commit()
    conn.close()
    out = tmp_path / "out"
    out.mkdir()
    with caplog.at_level(logging.WARNING, logger="lcsas.utils.pack_layout"):
        MetaVolumeBuilder(out, project_root=tmp_path,
                          catalog_db_path=db)._bundle_metadata()
    _check(out / "metadata" / "r1", caplog)


def test_the_checked_index_list_copies_only_rustic_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1177's list of the index files stage checked (``index_allow``,
    which every real stage passes): a file in the mirror's index/ that
    is not rustic's stays off the disc, even when the list names it,
    and ``metadata_file_names`` never lists it."""
    mirror = _mirror(tmp_path / "mirror")
    (mirror / "index" / "pw.txt").write_text("the-password\n")
    assert metadata_file_names(mirror, "index") == frozenset({INDEX})
    staging = tmp_path / "staging"
    staging.mkdir()
    with caplog.at_level(logging.WARNING, logger="lcsas.utils.pack_layout"):
        HolographicInjector(staging).inject_metadata(
            {"r1": mirror},
            index_allow={"r1": frozenset({INDEX, "pw.txt", INDEX + "~"})})
    repo = staging / "metadata" / "r1"
    assert {p.name for p in (repo / "index").iterdir()} == {INDEX}
    assert "pw.txt is not copied to the disc" in caplog.text
    # What stage then checks compares like with like.
    check_index_kept(staging, {"r1": metadata_file_names(mirror, "index")},
                     {}, "TEST_0001")


def test_a_mirror_whose_keys_hold_no_rustic_key_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A keys/ holding only a password file would make discs nothing can
    decrypt: stage's preflight refuses it, and a META build lists its
    keys as missing (which fails the build)."""
    mirror = _mirror(tmp_path / "mirror")
    for name in (KEY, LINKED_KEY):
        (mirror / "keys" / name).unlink()
    assert mirror_metadata_problem(mirror) == KEYLESS_MIRROR
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)")
    conn.execute("INSERT INTO repositories VALUES (?, ?)", ("r1", str(mirror)))
    conn.commit()
    conn.close()
    out = tmp_path / "out"
    out.mkdir()
    builder = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
    with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
        builder._bundle_metadata()
    assert "metadata/r1/keys" in builder.missing_required_contents()
    (result,) = builder.metadata_results
    assert "keys" not in result.parts
    assert (f"the mirror of repository 'r1' ({mirror}) has no key file "
            f"rustic reads in keys/") in caplog.text


# ── lcsas config check: the password file is kept out of the mirrors ──


def _config(tmp_path: Path, password_file: Path) -> LCSASConfig:
    mirrors = tmp_path / "mirrors"
    for name in ("family", "photos"):
        (mirrors / name / "keys").mkdir(parents=True, exist_ok=True)
    (tmp_path / "staging").mkdir(exist_ok=True)
    (tmp_path / "db").mkdir(exist_ok=True)
    password_file.parent.mkdir(parents=True, exist_ok=True)
    password_file.write_text("a long random password\n")
    return LCSASConfig(
        mirror_base_path=mirrors,
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "db" / "catalog.db",
        repositories={
            "family": RepositoryConfig(
                name="family", mirror_path=mirrors / "family",
                password_file=password_file),
            "photos": RepositoryConfig(
                name="photos", mirror_path=mirrors / "photos"),
        },
    )


@pytest.mark.parametrize("where", [
    "passwords/family.txt",
    "mirrors/family.txt",           # beside the mirrors, not in one
    "staging/family.txt",           # not copied onto a disc
])
def test_a_password_file_outside_the_mirrors_is_fine(
    tmp_path: Path, where: str,
) -> None:
    cfg = _config(tmp_path, tmp_path / where)
    assert password_files_in_mirrors(cfg) == []
    refuse_password_files_in_mirrors(cfg, "stage")


@pytest.mark.parametrize("where, mirror", [
    ("mirrors/family/keys/family.txt", "family"),
    ("mirrors/family/family.txt", "family"),        # the mirror's root
    ("mirrors/photos/keys/family.txt", "photos"),
])
def test_a_password_file_inside_a_mirror_is_refused(
    tmp_path: Path, where: str, mirror: str,
) -> None:
    cfg = _config(tmp_path, tmp_path / where)
    message = (
        f"repository 'family': password_file is inside the mirror of "
        f"repository '{mirror}': {tmp_path / where}. 'lcsas stage' and "
        f"'lcsas meta build' copy from every mirror onto every disc (its "
        f"config file, and rustic's files in its keys/, index/ and "
        f"snapshots/ folders), so keep the password out of the mirrors. "
        f"Move the file out of the mirror and change password_file to its "
        f"new place."
    )
    # lcsas config check reports it ...
    assert password_files_in_mirrors(cfg) == [message]
    # ... the commands that make discs refuse it ...
    with pytest.raises(ConfigError) as refused:
        refuse_password_files_in_mirrors(cfg, "meta build")
    assert str(refused.value) == message + " 'lcsas meta build' did nothing."
    # ... and scan and restore, which make no disc, are not stopped
    # (validate_config is what _validate_config_or_exit runs).
    assert not [e for e in validate_config(cfg) if "password_file is inside" in e]
