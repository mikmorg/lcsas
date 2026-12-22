"""#1287: stage, consolidate --execute and meta build refuse the #1186 clash.

The clash: a ``[repos.X]`` table joined by its mirror path to one catalog
repository, while X is the catalog name of another repository that is
retired or has no table of its own.  New discs and the estate card name a
backup set by its table name, so they would name two backup sets X.
``lcsas config check`` reported it; stage went on, and the pages then
listed one set for two (the split of one shown for both).  Owner decision
(a): the commands that write every repository's metadata onto discs
refuse it, as ``config check`` reports it (``TableJoin.name_clashes``,
one detection for all of them).
"""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.config.settings import load_config
from lcsas.config.table_join import Reads, RefusedTablesError, TableJoin
from lcsas.db.connection import get_connection
from tests.unit.password_state_archive import (
    SPLIT_2_OF_3,
    Archive,
    Repo,
    archive,
)

PICS = "0b7e3d2a-6c41-4f8e-9a15-2d9c7b4e1f60"


def _issue(tmp_path: Path) -> Archive:
    """The issue's example: [repos.photos] is joined by its mirror path to
    'pics' (split 2-of-3); active 'photos' has no table and no split."""
    return archive(tmp_path, [
        Repo("pics", SPLIT_2_OF_3, record=(2, 3, 4242), key="photos",
             repo_id=PICS),
        Repo("photos", table=None),
    ])


def _retired(tmp_path: Path) -> Archive:
    """#1186's way in: 'photos' retired, its table name kept for a new
    repository registered as 'photos2'."""
    return archive(tmp_path, [
        Repo("photos", table=None, retired=True),
        Repo("photos2", key="photos", repo_id="id-photos2"),
    ])


CASES = {"issue": _issue, "retired": _retired}


def _sentence(a: Archive) -> str:
    """The sentence ``config check`` prints for [repos.photos]."""
    conn = get_connection(a.db)
    try:
        join = TableJoin.of(conn, load_config(a.cfg), reads=Reads.PATHS)
    finally:
        conn.close()
    [(table, sentence)] = join.name_clashes()
    assert table == "photos"
    assert "new discs and the estate card would name two backup sets " \
        "'photos'." in sentence
    return sentence


def _nothing_written(a: Archive) -> bool:
    staged = list((a.root / "staging").iterdir())
    sessions = a.sql("SELECT COUNT(*) FROM burn_sessions")[0][0]
    return staged == [] and sessions == 0


@pytest.mark.parametrize("case", sorted(CASES))
def test_config_check_and_stage_say_the_same_sentence(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    a = CASES[case](tmp_path)
    sentence = _sentence(a)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.run("config", "check") == 1
    assert sentence in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert a.stage() == 1
    assert sentence in caplog.text
    assert "whose name is the name of another catalog repository" \
        in caplog.text
    assert "Nothing was staged." in caplog.text
    assert "Rename each table as its line above says." in caplog.text
    assert _nothing_written(a)


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("command", ["stage", "consolidate"])
def test_the_first_stage_check_refuses_it(
    tmp_path: Path, case: str, command: str,
) -> None:
    """``check_active_mirrors`` runs first in ``lcsas stage``, in
    ``BurnOrchestrator.stage()`` and in ``consolidate --execute``."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    a = CASES[case](tmp_path)
    sentence = _sentence(a)
    conn = get_connection(a.db)
    try:
        orch = BurnOrchestrator(load_config(a.cfg), conn, MagicMock(),
                                MagicMock())
        with pytest.raises(RefusedTablesError) as exc:
            orch.check_active_mirrors(command)
        with pytest.raises(RefusedTablesError):
            orch.stage(dry_run=True)
    finally:
        conn.close()
    assert sentence in str(exc.value)
    assert str(exc.value).endswith("Nothing was staged.")
    assert _nothing_written(a)


def test_the_pack_sync_refuses_it(tmp_path: Path) -> None:
    from lcsas.packs.stage_sync import sync_unscanned_packs

    a = _issue(tmp_path)
    sentence = _sentence(a)
    before = a.sql("SELECT COUNT(*) FROM packs")
    conn = get_connection(a.db)
    try:
        with pytest.raises(RefusedTablesError) as exc:
            sync_unscanned_packs(conn, None, config=load_config(a.cfg))
    finally:
        conn.close()
    assert sentence in str(exc.value)
    assert a.sql("SELECT COUNT(*) FROM packs") == before


def test_meta_build_refuses_it_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder

    a = _issue(tmp_path / "archive")
    sentence = _sentence(a)
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
    out = tmp_path / "meta"
    meta = MetaVolumeBuilder(out, catalog_db_path=a.db,
                             config=load_config(a.cfg),
                             allow_no_dvdisaster_source=True)
    if not (meta.project_root / "recovery" / "scripts"
            / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")
    with pytest.raises(MetaBuildError, match="Nothing was built.") as exc:
        meta.build()
    assert sentence in str(exc.value)
    assert "Rename each table as its line above says." in str(exc.value)
    assert not out.exists()


def test_renamed_as_it_says_stage_goes_on(tmp_path: Path) -> None:
    """The table renamed to its repository's catalog name: no clash, and
    the first stage check passes."""
    from lcsas.burn.orchestrator import BurnOrchestrator

    a = _issue(tmp_path)
    a.cfg.write_text(a.cfg.read_text().replace("[repos.photos]",
                                               "[repos.pics]"))
    conn = get_connection(a.db)
    try:
        config = load_config(a.cfg)
        assert TableJoin.of(conn, config,
                            reads=Reads.PATHS).name_clashes() == []
        BurnOrchestrator(config, conn, MagicMock(),
                         MagicMock()).check_active_mirrors()
    finally:
        conn.close()
