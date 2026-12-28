"""#1167: stage applies the join's rule (b) before it writes anything.

A catalog rebuilt from discs, before any scan, holds two active sets:
``photos`` (key file KA) and ``docs`` (KD).  ``[repos.photos]`` points at
the docs mirror (a typo, or a copy-paste).  ``lcsas scan`` joins at
``Reads.KEY_FILES`` and refuses that table by rule (b): a table placed
by its name is refused when its mirror holds the key file of another row
and not its own row's.  ``lcsas stage`` joined at ``Reads.PATHS`` only, so it placed
the table by its name and registered docs' packs under photos' ID,
recorded docs' key id on photos' row and wrote docs' metadata as
photos'.

Stage's first check, its pack sync and ``meta build`` now make their
join with ``name_key_files``: rule (b) only, each ``keys/`` listed
within one time bound (#427).  No table is placed by its key files
there, and a ``keys/`` that cannot be read or does not answer leaves the
table placed by its name, as before.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from lcsas.config.settings import LCSASConfig, RepositoryConfig, load_config
from lcsas.config.table_join import Reads, RefusedTablesError, TableJoin
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.utils import fs
from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

KA = "a" * 64
KD = "d" * 64


# ---------------------------------------------------------------------------
# The join
# ---------------------------------------------------------------------------


def _keys_mirror(root: Path, name: str, *keys: str) -> Path:
    mirror = root / name
    (mirror / "keys").mkdir(parents=True)
    for key in keys:
        (mirror / "keys" / key).write_text("{}")
    return mirror


def _catalog(*rows: tuple[str, str, str, str]) -> sqlite3.Connection:
    """Rows (repo_id, name, mirror path, key id), all active."""
    conn = get_memory_connection()
    create_all(conn)
    for repo_id, name, path, key_id in rows:
        register_repo(conn, repo_id, name, path, encryption_key_id=key_id)
    return conn


def _config(root: Path, **tables: Path) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=root / "mb", staging_path=root / "st",
        db_path=root / "catalog.db",
        repositories={k: RepositoryConfig(name=k, mirror_path=v)
                      for k, v in tables.items()},
    )


def _rebuilt() -> sqlite3.Connection:
    """Rebuilt from discs: no mirror paths, each row's key id recorded."""
    return _catalog(("A", "photos", "", KA), ("D", "docs", "", KD))


def _checked(conn: sqlite3.Connection, cfg: LCSASConfig) -> TableJoin:
    return TableJoin.of(conn, cfg, reads=Reads.PATHS,
                        name_key_files=MIRROR_PROBE_TIMEOUT_S)


def _placed(join: TableJoin) -> dict[str, str]:
    return {t: rid for rid, t in join.config_names().items()}


def test_a_table_at_another_sets_mirror_is_refused_as_scan_refuses_it(
    tmp_path: Path,
) -> None:
    conn = _rebuilt()
    cfg = _config(tmp_path,
                  photos=_keys_mirror(tmp_path, "docs-copy", KD),
                  docs=_keys_mirror(tmp_path, "docs", KD))
    # Master: the name places it.
    assert _placed(TableJoin.of(conn, cfg, reads=Reads.PATHS)) == {
        "photos": "A", "docs": "D"}
    join = _checked(conn, cfg)
    scan = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert _placed(join) == {"docs": "D"}
    # The join's existing sentence, word for word.
    assert join.refused == {"photos": scan.refused["photos"]}
    assert "holds the key file of catalog repository 'docs' (D)" in (
        join.refused["photos"])
    # The answer is kept when the join is made again (repo retire/activate).
    assert join.with_status("D", "active").refused == join.refused
    with pytest.raises(RefusedTablesError, match="Nothing was staged.$"):
        join.refuse_any("Nothing was staged.")


def test_a_mirror_holding_the_key_files_of_two_other_sets_is_refused(
    tmp_path: Path,
) -> None:
    """#1217: the key files of one other set refused the table, those of
    two let it through, and stage wrote their packs as its own.  With its
    own key file among them it is placed, as before."""
    conn = _catalog(("A", "photos", "", KA), ("D", "docs", "", KD),
                    ("M", "music", "", "c" * 64))
    wrong = _keys_mirror(tmp_path, "wrong", KD, "c" * 64)
    cfg = _config(tmp_path, photos=wrong)
    for join in (_checked(conn, cfg),
                 TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)):
        assert _placed(join) == {}
        assert join.refused == {"photos": (
            "[repos.photos]: its name is the name of catalog repository "
            f"'photos' (A), but its mirror {wrong} holds the key files of "
            "catalog repositories 'docs' (D) and 'music' (M), and not its "
            "own. Which repository it is is not guessed; nothing was done "
            "for [repos.photos]. Point its mirror_path at its own "
            "repository's mirror.")}
    (wrong / "keys" / KA).write_text("{}")
    for join in (_checked(conn, cfg),
                 TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)):
        assert _placed(join) == {"photos": "A"}
        assert join.refused == {}


def test_swapped_mirrors_refuse_both_tables(tmp_path: Path) -> None:
    conn = _rebuilt()
    photos = _keys_mirror(tmp_path, "photos", KA)
    docs = _keys_mirror(tmp_path, "docs", KD)
    cfg = _config(tmp_path, photos=docs, docs=photos)
    join = _checked(conn, cfg)
    assert _placed(join) == {}
    assert join.refused == TableJoin.of(
        conn, cfg, reads=Reads.KEY_FILES).refused
    assert sorted(join.refused) == ["docs", "photos"]


def test_each_table_at_its_own_mirror_is_placed_as_before(
    tmp_path: Path,
) -> None:
    conn = _rebuilt()
    cfg = _config(tmp_path, photos=_keys_mirror(tmp_path, "photos", KA),
                  docs=_keys_mirror(tmp_path, "docs", KD))
    join = _checked(conn, cfg)
    assert _placed(join) == {"photos": "A", "docs": "D"}
    assert join.refused == {}


def test_a_table_placed_by_its_mirror_path_is_never_checked(
    tmp_path: Path,
) -> None:
    """Rule (b) is for a table placed by its name only.  A table at the
    mirror path the catalog records is that row, whatever ``keys/``
    holds, and nothing is listed for it."""
    pics = _keys_mirror(tmp_path, "pics", KD)
    empty = _keys_mirror(tmp_path, "empty")
    conn = _catalog(("A", "photos", str(pics), ""),
                    ("B", "books", str(empty), ""),
                    ("D", "docs", "", KD))
    cfg = _config(tmp_path, pics=pics, books=empty,
                  docs=_keys_mirror(tmp_path, "docs", KD))
    listed: list[Path] = []
    real = fs.read_repo_key_ids

    def spy(mirror: Path) -> list[str]:
        listed.append(Path(mirror))
        return real(mirror)

    with patch.object(fs, "read_repo_key_ids", spy):
        join = _checked(conn, cfg)
    assert _placed(join) == {"pics": "A", "books": "B", "docs": "D"}
    assert join.refused == {}
    assert listed == [tmp_path / "docs"]


def test_a_mirror_holding_no_recorded_key_file_stays_placed_by_its_name(
    tmp_path: Path,
) -> None:
    """An empty ``keys/``, or one whose key file no row records (a new
    password not yet recorded), is no other set's mirror."""
    conn = _rebuilt()
    cfg = _config(tmp_path, photos=_keys_mirror(tmp_path, "photos"),
                  docs=_keys_mirror(tmp_path, "docs", "e" * 64))
    join = _checked(conn, cfg)
    assert _placed(join) == {"photos": "A", "docs": "D"}
    assert join.refused == {}


def test_no_table_is_placed_by_its_key_files(tmp_path: Path) -> None:
    """Only rule (b): a table renamed in a rebuilt catalog stays unplaced,
    with the same sentence (a scan offered first) as without the check;
    the key-file step would place it (a changed stage outcome, #1167
    design (i))."""
    conn = _rebuilt()
    cfg = _config(tmp_path, alpha=_keys_mirror(tmp_path, "photos", KA),
                  docs=_keys_mirror(tmp_path, "docs", KD))
    plain = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    join = _checked(conn, cfg)
    assert _placed(join) == _placed(plain) == {"docs": "D"}
    assert join.unplaced_tables() == ("alpha",)
    assert join.unplaced_sentence("alpha") == plain.unplaced_sentence("alpha")
    assert "'lcsas scan' joins the table to it" in (
        join.unplaced_sentence("alpha"))
    assert _placed(TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)) == {
        "alpha": "A", "docs": "D"}


def test_a_keys_folder_that_does_not_answer_keeps_the_name(
    tmp_path: Path,
) -> None:
    """#427: a ``keys/`` that does not answer (a stale mount) is not
    listed, and its table stays placed by its name, as before the
    check."""
    conn = _rebuilt()
    wrong = _keys_mirror(tmp_path, "docs-copy", KD)
    cfg = _config(tmp_path, photos=wrong,
                  docs=_keys_mirror(tmp_path, "docs", KD))
    bounds: list[float] = []
    real = fs.is_dir_bounded

    def probe(path: Path, timeout: float = MIRROR_PROBE_TIMEOUT_S) -> bool | None:
        bounds.append(timeout)
        if path == wrong / "keys":
            return None
        return real(path, timeout)

    with patch.object(fs, "is_dir_bounded", probe):
        join = _checked(conn, cfg)
    assert _placed(join) == {"photos": "A", "docs": "D"}
    assert join.refused == {}
    assert bounds and all(0 < b <= MIRROR_PROBE_TIMEOUT_S for b in bounds)


def test_the_bound_is_one_for_the_join_not_one_per_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every ``keys/`` is silent and the first probe spends the whole
    bound (a stale mount): the other tables are never probed, only
    marked out of time, and all three stay placed by their names."""
    from types import SimpleNamespace

    from lcsas.config import table_join

    conn = _catalog(("A", "photos", "", KA), ("D", "docs", "", KD),
                    ("M", "music", "", "c" * 64))
    cfg = _config(tmp_path, docs=_keys_mirror(tmp_path, "d", KA),
                  music=_keys_mirror(tmp_path, "m", KA),
                  photos=_keys_mirror(tmp_path, "p", KD))
    clock = [100.0]
    probed: list[tuple[Path, float]] = []

    def probe(path: Path, timeout: float) -> bool | None:
        probed.append((path, timeout))
        clock[0] += timeout
        return None

    monkeypatch.setattr(table_join, "time",
                        SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    join = TableJoin.of(conn, cfg, reads=Reads.PATHS, name_key_files=2.0)
    # Tables are checked in name order: docs first.
    assert probed == [(tmp_path / "d" / "keys", 2.0)]
    assert join.unanswered == {"docs"}
    assert join.out_of_time == {"music", "photos"}
    assert _placed(join) == {"docs": "D", "music": "M", "photos": "A"}
    assert join.refused == {}


@pytest.mark.parametrize("others", [
    # [repos.documents] is docs' table under another name: scan joins it
    # by its key file, so its sentence offers no [repos.D].
    ("documents",),
    # Two such tables: scan refuses both, so it offers [repos.D].
    ("documents", "papers"),
])
def test_the_sentence_is_scans_when_another_table_is_that_set(
    tmp_path: Path, others: tuple[str, ...],
) -> None:
    """#1167 review: whether rule (b)'s sentence offers the other set's
    catalog ID as the table name is decided as scan's join decides it:
    the ``keys/`` of the tables left unplaced are listed for that only,
    and none is placed by them."""
    conn = _rebuilt()
    cfg = _config(tmp_path, photos=_keys_mirror(tmp_path, "docs-copy", KD),
                  **{t: _keys_mirror(tmp_path, t, KD) for t in others})
    join = _checked(conn, cfg)
    scan = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert join.refused["photos"] == scan.refused["photos"]
    assert ("name the table [repos.D]" in join.refused["photos"]) == (
        len(others) > 1)
    assert _placed(join) == {}
    assert join.unplaced_tables() == tuple(sorted(others))


@pytest.mark.parametrize("fault", ["silent", "unreadable"])
def test_an_unplaced_keys_folder_that_cannot_be_read_offers_no_rename(
    tmp_path: Path, fault: str,
) -> None:
    """It may hold the other set's key file: the catalog ID is not
    offered as the table name on a guess."""
    conn = _rebuilt()
    documents = _keys_mirror(tmp_path, "documents", KD)
    cfg = _config(tmp_path, photos=_keys_mirror(tmp_path, "docs-copy", KD),
                  documents=documents)
    real_probe, real_read = fs.is_dir_bounded, fs.read_repo_key_ids

    def probe(path: Path, timeout: float = MIRROR_PROBE_TIMEOUT_S) -> bool | None:
        if fault == "silent" and path == documents / "keys":
            return None
        return real_probe(path, timeout)

    def read(mirror: Path) -> list[str]:
        if fault == "unreadable" and Path(mirror) == documents:
            raise PermissionError(13, "Permission denied")
        return real_read(mirror)

    with patch.object(fs, "is_dir_bounded", probe), \
            patch.object(fs, "read_repo_key_ids", read):
        join = _checked(conn, cfg)
    assert "photos" in join.refused
    assert "name the table [repos." not in join.refused["photos"]
    assert join.unplaced_tables() == ("documents",)


def test_a_table_named_after_a_retired_set_beside_a_refused_one(
    tmp_path: Path,
) -> None:
    """#1167 review: once rule (b) refuses [repos.photos], the active set
    'photos' has no table, so the line of [repos.old] (named after a
    retired set) offers the scan first, as the key files of its mirror
    were not read; the stage's hint says so too.  Scan's own line has
    read them, so it does not."""
    from lcsas.config.table_join import SCAN_FIRST
    from lcsas.db.repos import set_repo_status

    conn = _catalog(("A", "photos", "", KA), ("D", "docs", "", KD),
                    ("R", "old", "", ""))
    set_repo_status(conn, "R", "retired")
    old = _keys_mirror(tmp_path, "old")
    cfg = _config(tmp_path, photos=_keys_mirror(tmp_path, "docs-copy", KD),
                  docs=_keys_mirror(tmp_path, "docs", KD), old=old)
    scan_clause = (f"If its mirror {old} holds the key files of a catalog "
                   "repository no other table is joined to, 'lcsas scan' "
                   "joins the table to it by them; run it first.")
    plain = TableJoin.of(conn, cfg, reads=Reads.PATHS)
    join = _checked(conn, cfg)
    scan = TableJoin.of(conn, cfg, reads=Reads.KEY_FILES)
    assert sorted(plain.refused) == ["old"]
    assert scan_clause not in plain.refused["old"]
    assert sorted(join.refused) == sorted(scan.refused) == ["old", "photos"]
    assert join.refused["photos"] == scan.refused["photos"]
    assert scan_clause in join.refused["old"]
    assert scan_clause not in scan.refused["old"]
    assert join.refused["old"].replace(f" {scan_clause}", "") == (
        scan.refused["old"])
    with pytest.raises(RefusedTablesError) as exc:
        join.refuse_any("Nothing was staged.")
    assert SCAN_FIRST in exc.value.recovery_hint


def test_a_keys_folder_that_cannot_be_read_keeps_the_name(
    tmp_path: Path,
) -> None:
    """A listing that fails is no answer either.  (In a stage, a ``keys/``
    that cannot be read is then refused by the mirror check, owner
    decision Q6, as on master.)"""
    conn = _rebuilt()
    wrong = _keys_mirror(tmp_path, "docs-copy", KD)
    cfg = _config(tmp_path, photos=wrong,
                  docs=_keys_mirror(tmp_path, "docs", KD))
    real = fs.read_repo_key_ids

    def read(mirror: Path) -> list[str]:
        if Path(mirror) == wrong:
            raise PermissionError(13, "Permission denied")
        return real(mirror)

    with patch.object(fs, "read_repo_key_ids", read):
        join = _checked(conn, cfg)
    assert _placed(join) == {"photos": "A", "docs": "D"}
    assert join.refused == {}


# ---------------------------------------------------------------------------
# lcsas stage, its dry run, its pack sync, consolidate and meta build
# ---------------------------------------------------------------------------


def _pack(data: Path, i: int) -> str:
    content = (f"{i:08x}".encode() * 64)[:64]
    sha = hashlib.sha256(content).hexdigest()
    (data / sha[:2]).mkdir(parents=True, exist_ok=True)
    (data / sha[:2] / sha).write_bytes(content)
    return sha


def _mirror(root: Path, name: str, key: str, packs: range) -> Path:
    m = root / "mirror" / name
    for sub in ("index", "snapshots", "keys", "data"):
        (m / sub).mkdir(parents=True)
    (m / "index" / ("e" * 64)).write_text("{}")
    (m / "snapshots" / ("f" * 64)).write_text("{}")
    (m / "keys" / key).write_text("{}")
    (m / "config").write_text("{}")
    for i in packs:
        _pack(m / "data", i)
    return m


def _archive(tmp_path: Path, state: str) -> tuple[Path, Path, Path]:
    """lcsas.toml, catalog and staging folder for *state*:

    - ``issue``: [repos.photos] at the docs mirror (at a symlink of it:
      lcsas.toml refuses two tables at one path), [repos.docs] at it;
    - ``good``: each table at its own mirror;
    - ``by-path``: [repos.pics] at the mirror path the catalog records
      for photos, whose key id the catalog does not record yet.

    The catalog knows one pack of the docs mirror (and, but for
    ``issue``, one of the photos mirror); the mirrors hold more.
    """
    staging = tmp_path / "staging"
    staging.mkdir()
    photos = _mirror(tmp_path, "photos", KA, range(1, 3))
    docs = _mirror(tmp_path, "docs", KD, range(10, 13))
    link = tmp_path / "mirror" / "docs-link"
    link.symlink_to(docs)
    db = tmp_path / "catalog.db"
    table, photos_at = {"issue": ("photos", link), "good": ("photos", photos),
                        "by-path": ("pics", photos)}[state]
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{staging}"
catalog = "{db}"

[survivability]
password_hints = "Test hint: sealed envelope"
[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
label_prefix = "T"
allow_unverified_repo_format = true

[repos.{table}]
mirror_path = "{photos_at}"

[repos.docs]
mirror_path = "{docs}"
""")
    conn = get_connection(db)
    create_all(conn)
    if state == "by-path":
        register_repo(conn, "A", "photos", str(photos), encryption_key_id="")
        register_repo(conn, "D", "docs", str(docs), encryption_key_id=KD)
    else:
        register_repo(conn, "A", "photos", "", encryption_key_id=KA)
        register_repo(conn, "D", "docs", "", encryption_key_id=KD)
    if state != "issue":
        register_pack(conn, sha256=_pack(photos / "data", 0), size_bytes=64,
                      repo_id="A")
    register_pack(conn, sha256=_pack(docs / "data", 9), size_bytes=64,
                  repo_id="D")
    conn.commit()
    conn.close()
    return cfg, db, staging


def _written(db: Path, staging: Path) -> tuple[dict[str, int], dict[str, str],
                                               int, list[str]]:
    """Packs per catalog ID, key id per row, burn sessions, staging."""
    conn = sqlite3.connect(db)
    try:
        packs = dict(conn.execute(
            "SELECT repo_id, COUNT(*) FROM packs GROUP BY repo_id"))
        keys = dict(conn.execute(
            "SELECT repo_id, encryption_key_id FROM repositories"))
        sessions = conn.execute(
            "SELECT COUNT(*) FROM burn_sessions").fetchone()[0]
    finally:
        conn.close()
    return packs, keys, sessions, sorted(p.name for p in staging.iterdir())


#: What the issue's state holds before anything is written.
_UNTOUCHED: tuple[dict[str, int], dict[str, str], int, list[str]] = (
    {"D": 1}, {"A": KA, "D": KD}, 0, [])


def _fake_create_iso(self, source_dir, output_iso, volume_label, **_kw):
    Path(output_iso).write_bytes(b"\x00" * 2048)
    return Path(output_iso)


def _sentence(cfg: Path, db: Path) -> str:
    """The sentence ``lcsas scan``'s join refuses [repos.photos] with."""
    conn = get_connection(db)
    try:
        join = TableJoin.of(conn, load_config(cfg), reads=Reads.KEY_FILES)
    finally:
        conn.close()
    return join.refused["photos"]


@pytest.mark.parametrize("extra", [
    [], ["--dry-run"], ["--repo", "photos"], ["--repo", "photos", "--dry-run"],
])
def test_stage_refuses_the_table_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, extra: list[str],
) -> None:
    """Master staged: docs' key id recorded on photos' row and a session
    made; with ``--repo photos``, docs' packs registered under photos'
    ID too.  A dry run refuses as the real run does."""
    cfg, db, staging = _archive(tmp_path, "issue")
    sentence = _sentence(cfg, db)
    caplog.clear()
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso), \
            caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(cfg), "stage", *extra])
    # rc 1 alone does not tell master from this: master's
    # '--repo photos --dry-run' exits 1 too (its plan leaves photos'
    # unregistered packs out, so nothing needs staging).  The sentence
    # does.
    assert rc == 1
    assert sentence in caplog.text
    assert "Nothing was staged." in caplog.text
    assert _written(db, staging) == _UNTOUCHED


@pytest.mark.parametrize("repo_ids", [None, ["A"]])
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_pack_sync_refuses_before_it_registers_a_pack(
    tmp_path: Path, repo_ids: list[str] | None, dry_run: bool,
) -> None:
    """Master registered docs' packs under photos' ID (``["A"]``)."""
    from lcsas.packs.stage_sync import sync_unscanned_packs

    cfg, db, staging = _archive(tmp_path, "issue")
    sentence = _sentence(cfg, db)
    conn = get_connection(db)
    try:
        with pytest.raises(RefusedTablesError) as exc:
            sync_unscanned_packs(conn, repo_ids, dry_run=dry_run,
                                 config=load_config(cfg))
        conn.commit()
    finally:
        conn.close()
    assert sentence in str(exc.value)
    assert str(exc.value).endswith("Nothing was staged.")
    assert _written(db, staging) == _UNTOUCHED


@pytest.mark.parametrize("command", ["stage", "consolidate"])
def test_the_first_stage_check_refuses_it(
    tmp_path: Path, command: str,
) -> None:
    """``check_active_mirrors`` runs first in ``lcsas stage``, in
    ``BurnOrchestrator.stage()`` and in ``consolidate --execute``."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    cfg, db, staging = _archive(tmp_path, "issue")
    sentence = _sentence(cfg, db)
    conn = get_connection(db)
    try:
        orch = BurnOrchestrator(load_config(cfg), conn, MagicMock(),
                                MagicMock())
        with pytest.raises(RefusedTablesError) as exc:
            orch.check_active_mirrors(command)
        with pytest.raises(RefusedTablesError):
            orch.stage(dry_run=True)
    finally:
        conn.close()
    assert sentence in str(exc.value)
    assert _written(db, staging) == _UNTOUCHED


@pytest.mark.parametrize("state", ["good", "by-path"])
def test_stage_stages_as_before(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, state: str,
) -> None:
    cfg, db, staging = _archive(tmp_path, state)
    with caplog.at_level(logging.INFO, logger="lcsas"):
        assert main(["--config", str(cfg), "stage", "--dry-run"]) == 0, (
            caplog.text)
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso), \
            caplog.at_level(logging.INFO, logger="lcsas"):
        rc = main(["--config", str(cfg), "stage"])
    assert rc == 0, caplog.text
    packs, keys, sessions, staged = _written(db, staging)
    assert packs == {"A": 3, "D": 4}
    # by-path: the catalog records no key id for photos yet.
    assert keys == {"A": "" if state == "by-path" else KA, "D": KD}
    assert sessions == 1
    assert len(staged) == 1


def test_a_silent_keys_folder_leaves_the_stage_check_as_before(
    tmp_path: Path,
) -> None:
    """The listing of [repos.photos]' ``keys/`` does not answer within the
    bound: the table stays placed by its name, as on master, and the
    first check passes (the mirror check reads that mirror next)."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    cfg, db, _staging = _archive(tmp_path, "issue")
    real = fs.is_dir_bounded

    def probe(path: Path, timeout: float = MIRROR_PROBE_TIMEOUT_S) -> bool | None:
        if path == tmp_path / "mirror" / "docs-link" / "keys":
            return None
        return real(path, timeout)

    conn = get_connection(db)
    try:
        config = load_config(cfg)
        master = TableJoin.of(conn, config, reads=Reads.PATHS)
        orch = BurnOrchestrator(config, conn, MagicMock(), MagicMock())
        with patch.object(fs, "is_dir_bounded", probe):
            join = orch._join(name_key_files=True)
            orch.check_active_mirrors()
    finally:
        conn.close()
    # As on master: [repos.photos] placed on A by its name, nothing
    # refused, and its keys/ known not to have answered.
    assert join.config_names() == master.config_names() == {
        "A": "photos", "D": "docs"}
    assert join.evidence("photos") == "name"
    assert join.refused == master.refused == {}
    assert join.unanswered == {"photos"}


def test_meta_build_refuses_the_table_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The META disc carries every repository's metadata and marker from
    the same join: master would write docs' as photos'."""
    from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder

    cfg, db, _staging = _archive(tmp_path, "issue")
    sentence = _sentence(cfg, db)
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
    out = tmp_path / "meta"
    meta = MetaVolumeBuilder(out, catalog_db_path=db, config=load_config(cfg),
                             allow_no_dvdisaster_source=True)
    if not (meta.project_root / "recovery" / "scripts"
            / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")
    with pytest.raises(MetaBuildError, match="Nothing was built.") as exc:
        meta.build()
    assert sentence in str(exc.value)
    assert not out.exists()
