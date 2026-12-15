"""The META disc carries only the snapshots that are on burned discs (#1176).

``MetaVolumeBuilder._bundle_metadata`` copied every snapshot file of each
mirror.  The data discs carry only the snapshots whose packs are all on
burned discs (#657), so a META disc built while the mirror held a backup
made after the last burn knew more backups than any disc.  restore.sh
and restore.bat then called the heir's newest data disc "an older disc",
and S (use the META disc's copy) picked a snapshot whose packs are on no
disc.  The builder now keeps the same rule as the data discs: a snapshot
goes on the META disc only when every pack it needs is on a durable
(burned) volume.

The snapshot walk itself (``lcsas.packs.snapshot_coverage``) is tested
with real repositories elsewhere; here it is replaced, and what the
builder hands it (the burned packs, the password file) and does with
its answer is checked: a tree of a burned pack that cannot be read
stops the build as it stops ``stage`` (#947), and a retired set with
no password file is copied whole with no warning, as ``stage`` copies
it.  The journey "META disc built after a backup
that is on no disc" runs it end to end through both restore scripts.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

import lcsas.packs.snapshot_coverage as coverage_mod
from lcsas.config.media import MediaType
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.packs.mirror_damage import MirrorDamageError
from lcsas.packs.snapshot_coverage import SnapshotCoverage

REPO_ID = "3f9c2b71-8d4e-4a06-b5e1-7c0a9d2e6f48"
BURNED_PACK = "a" * 64
STAGED_PACK = "b" * 64
# 64-character hex ids, as rustic names them: a META disc carries
# nothing else from snapshots/ and keys/ (#1200).
SNAPSHOTS = ("51" + "0" * 62, "52" + "0" * 62, "53" + "0" * 62)
KEY = "c" * 64


def _mirror(root: Path) -> Path:
    for sub in ("keys", "snapshots", "index", "data"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "config").write_text("repo-config\n")
    (root / "keys" / KEY).write_text("key\n")
    for name in SNAPSHOTS:
        (root / "snapshots" / name).write_text(f"snapshot {name}\n")
    return root


def _catalog(db: Path, mirror: Path, *, burned: bool = True,
             retired: bool = False) -> Path:
    """One backup set, a pack on a volume of status BURNED (or, with
    ``burned`` False, STAGING) and a pack on a STAGING volume."""
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, REPO_ID, "family", str(mirror))
    if retired:
        conn.execute("UPDATE repositories SET status = 'retired'")
    for n, (status, pack) in enumerate(
            (("BURNED" if burned else "STAGING", BURNED_PACK),
             ("STAGING", STAGED_PACK)), 1):
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, "
            "status) VALUES (?, ?, 'TEST_TINY', 1000, ?)",
            (f"LCSAS_TEST_TINY_2026_000{n}", f"uuid-{n}", status))
        conn.execute(
            "INSERT INTO packs (sha256, size_bytes, repo_id) VALUES (?, 10, ?)",
            (pack, REPO_ID))
        conn.execute("INSERT INTO volume_packs (volume_id, pack_id) VALUES (?, ?)",
                     (n, n))
    conn.commit()
    conn.close()
    return db


def _config(tmp_path: Path, mirror: Path, password_file: Path | None) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=mirror.parent,
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.TEST_TINY,
        default_ecc_redundancy_pct=0,
        metadata_reserve_bytes=1000,
        label_prefix="LCSAS",
        repositories={
            "family": RepositoryConfig(name="family", mirror_path=mirror,
                                       password_file=password_file),
        },
    )


class _Walk:
    """Stands in for ``snapshot_coverage``: records what it was given,
    and answers ``complete`` (or raises ``error``)."""

    def __init__(self, complete: set[str], error: Exception | None = None,
                 unreadable: set[str] | None = None) -> None:
        self.complete = complete
        self.error = error
        self.unreadable = unreadable or set()
        self.calls: list[tuple[Path, Path, set[str]]] = []

    def __call__(self, mirror: Path, password_file: Path,
                 held: set[str]) -> SnapshotCoverage:
        self.calls.append((mirror, password_file, set(held)))
        if self.error is not None:
            raise self.error
        return SnapshotCoverage(complete=set(self.complete),
                                unreadable_tree_packs=set(self.unreadable))


@pytest.fixture
def setup(tmp_path: Path):
    mirror = _mirror(tmp_path / "mirrors" / "family")
    password = tmp_path / "family.pw"
    password.write_text("the password\n")
    out = tmp_path / "meta"
    out.mkdir()
    return tmp_path, mirror, password, out


def _bundle(out: Path, db: Path | None, config: LCSASConfig | None) -> list[str]:
    builder = MetaVolumeBuilder(out, project_root=out.parent,
                                catalog_db_path=db, config=config)
    builder._bundle_metadata()
    (result,) = builder.metadata_results
    assert result.bundled and "snapshots" in result.parts, result
    snaps = out / "metadata" / REPO_ID / "snapshots"
    return sorted(p.name for p in snaps.iterdir())


def test_only_snapshots_on_burned_discs(setup, monkeypatch) -> None:
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0], SNAPSHOTS[1]})
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror)
    got = _bundle(out, db, _config(tmp_path, mirror, password))
    assert got == [SNAPSHOTS[0], SNAPSHOTS[1]]
    # The packs on a burned volume only: a staged volume is no disc yet.
    assert walk.calls == [(mirror, password, {BURNED_PACK})]
    # Everything else of the set is copied as before.
    repo = out / "metadata" / REPO_ID
    assert (repo / "config").is_file()
    assert sorted(p.name for p in (repo / "keys").iterdir()) == [KEY]


def test_nothing_burned_yet_leaves_snapshots_empty(setup, monkeypatch) -> None:
    """Built before any disc is burned: no snapshot is on a disc, so the
    folder is there and empty, as on a data disc (#657)."""
    tmp_path, mirror, password, out = setup
    walk = _Walk(set())
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror, burned=False)
    assert _bundle(out, db, _config(tmp_path, mirror, password)) == []
    assert walk.calls == [(mirror, password, set())]


@pytest.mark.parametrize("why", ["no config", "no password_file",
                                 "password_file missing", "walk fails"])
def test_every_snapshot_when_it_cannot_be_checked(
        setup, monkeypatch, caplog, why: str) -> None:
    """The META disc is never refused for this: with no way to tell which
    snapshots are on discs, every one is copied, as before #1176, and a
    warning names the set (by name, then id) and the reason."""
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0]},
                 error=ValueError("bad index") if why == "walk fails" else None)
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror)
    config: LCSASConfig | None = {
        "no config": None,
        "no password_file": _config(tmp_path, mirror, None),
        "password_file missing": _config(tmp_path, mirror, tmp_path / "gone.pw"),
        "walk fails": _config(tmp_path, mirror, password),
    }[why]
    with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
        assert _bundle(out, db, config) == sorted(SNAPSHOTS)
    assert len(walk.calls) == (1 if why == "walk fails" else 0)
    said = [r.getMessage() for r in caplog.records
            if "every snapshot of repository" in r.getMessage()]
    assert len(said) == 1, caplog.text
    assert f"'family' ({REPO_ID})" in said[0], said[0]
    assert {
        "no config": "because the build has no config",
        "no password_file": "because [repos.family] has no password_file",
        "password_file missing": "gone.pw is not a file",
        "walk fails": "ValueError: bad index",
    }[why] in said[0], said[0]


def test_a_retired_set_with_no_password_file_is_copied_quietly(
        setup, monkeypatch, caplog) -> None:
    """As ``stage`` (#994): a retired set is never staged again and may
    have lost its password_file, so its snapshots are copied whole and
    no warning comes on every build."""
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0]})
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror, retired=True)
    with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
        got = _bundle(out, db, _config(tmp_path, mirror, None))
    assert got == sorted(SNAPSHOTS)
    assert walk.calls == []
    assert not [r for r in caplog.records
                if "every snapshot" in r.getMessage()], caplog.text


def test_a_retired_set_with_its_password_file_is_filtered(
        setup, monkeypatch) -> None:
    """With its password_file, a retired set is walked as ``stage``
    walks it."""
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0]})
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror, retired=True)
    assert _bundle(out, db, _config(tmp_path, mirror, password)) == [SNAPSHOTS[0]]


def test_a_damaged_mirror_stops_the_build(setup, monkeypatch) -> None:
    """#947: a tree that cannot be read although its pack is on a burned
    disc.  Which snapshots are on discs cannot be told, so the build
    stops with stage's message, which names the pack and its disc."""
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0]}, unreadable={BURNED_PACK})
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror)
    builder = MetaVolumeBuilder(out, project_root=out.parent,
                                catalog_db_path=db,
                                config=_config(tmp_path, mirror, password))
    with pytest.raises(MirrorDamageError) as err:
        builder._bundle_metadata()
    said = str(err.value)
    assert "Mirror of 'family' is damaged" in said, said
    assert BURNED_PACK in said and "LCSAS_TEST_TINY_2026_0001" in said, said


def test_an_unreadable_tree_on_no_disc_is_not_damage(setup, monkeypatch) -> None:
    """A tree whose pack is on no burned disc yet: its snapshot is not on
    the discs, and is left off, as ``stage`` leaves it."""
    tmp_path, mirror, password, out = setup
    walk = _Walk({SNAPSHOTS[0]}, unreadable={STAGED_PACK})
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = _catalog(tmp_path / "catalog.db", mirror)
    assert _bundle(out, db, _config(tmp_path, mirror, password)) == [SNAPSHOTS[0]]


def test_a_catalog_without_volume_tables_copies_every_snapshot(
        setup, monkeypatch, caplog) -> None:
    """A hand-rolled catalog (repositories only) cannot say which packs
    are on discs: nothing is filtered, although the config gives the
    set's password_file, and the warning says why."""
    tmp_path, mirror, password, out = setup
    walk = _Walk(set())
    monkeypatch.setattr(coverage_mod, "snapshot_coverage", walk)
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE repositories "
                 "(repo_id TEXT, mirror_path TEXT, name TEXT)")
    conn.execute("INSERT INTO repositories VALUES (?, ?, 'family')",
                 (REPO_ID, str(mirror)))
    conn.commit()
    conn.close()
    with caplog.at_level(logging.WARNING, logger="lcsas.meta.builder"):
        got = _bundle(out, db, _config(tmp_path, mirror, password))
    assert got == sorted(SNAPSHOTS)
    assert walk.calls == []
    said = [r.getMessage() for r in caplog.records
            if "every snapshot of repository" in r.getMessage()]
    assert len(said) == 1, caplog.text
    assert "the catalog does not say which packs are on discs" in said[0]
