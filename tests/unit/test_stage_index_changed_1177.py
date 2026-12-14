"""#1177: a prune during a stage must not put a rewritten index on a disc.

``stage`` works out once, before the burn session exists, which snapshots
go on the discs (#657), from the mirror's index as it is then.  Each
volume copies the mirror's ``index/`` later, when it is staged: minutes
later for one volume, hours for the last of a BD session.  A ``rustic
forget --prune`` in between rewrites the index (new files, the old ones
deleted), and the copy could map the carried snapshots' blobs to packs
on no disc.  The index file names are taken just before the snapshot
check, and each volume's copy must still hold every one of them; added
files (a backup) are allowed.  A refused volume is removed as any volume
refused before its catalog row is: with no finished volume, nothing of
the stage is left.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.db.sessions import get_session_volumes, list_sessions
from lcsas.db.volumes import list_volumes
from lcsas.exceptions import StagingError
from lcsas.staging.builder import StagingBuilder
from lcsas.staging.metadata import (
    MirrorIndexChangedError,
    check_index_kept,
    index_file_names,
)
from tests.unit.test_burn_orchestrator import (
    _make_orch,
    multi_vol_env,  # noqa: F401  (fixture)
)
from tests.unit.test_stage_failure_cleanup import (
    _assert_nothing_left,
    _single_env,
)

OLD, NEW, ADDED = "a1" * 32, "b2" * 32, "c3" * 32


def _index(mirror: Path) -> Path:
    return mirror / "index"


def _staged_index(tree: Path) -> set[str]:
    [repo_dir] = [p for p in (tree / "metadata").iterdir() if p.is_dir()]
    return {p.name for p in (repo_dir / "index").iterdir()}


def _prune(mirror: Path) -> None:
    """What 'rustic forget --prune' does to index/: the index is written
    again under a new name and the old file is deleted."""
    (_index(mirror) / NEW).write_bytes(b"rewritten index")
    (_index(mirror) / OLD).unlink()


def _backup(mirror: Path) -> None:
    """What 'rustic backup' does to index/: one more file."""
    (_index(mirror) / ADDED).write_bytes(b"new backup's index")


def _on_stage_packs(monkeypatch, call: int, action) -> None:
    """Run *action* right after the *call*-th ``stage_packs`` (one per
    volume here): between the snapshot check and that volume's copy of
    the repository metadata."""
    real = StagingBuilder.stage_packs
    calls = {"n": 0}

    def wrapped(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        calls["n"] += 1
        if calls["n"] == call:
            action()
        return result

    monkeypatch.setattr(StagingBuilder, "stage_packs", wrapped)


# -- the check itself -----------------------------------------------------------

def _tree(tmp_path: Path, repo_id: str, names: set[str]) -> Path:
    index = tmp_path / "tree" / "metadata" / repo_id / "index"
    index.mkdir(parents=True)
    for name in names:
        (index / name).write_bytes(b"x")
    return tmp_path / "tree"


class TestCheckIndexKept:
    def test_the_same_index_passes(self, tmp_path):
        tree = _tree(tmp_path, "r1", {OLD})
        check_index_kept(tree, {"r1": frozenset({OLD})}, {"r1": "Family"},
                         "TEST_0001")

    def test_added_files_pass(self, tmp_path):
        tree = _tree(tmp_path, "r1", {OLD, ADDED})
        check_index_kept(tree, {"r1": frozenset({OLD})}, {"r1": "Family"},
                         "TEST_0001")

    def test_a_file_gone_is_refused(self, tmp_path):
        tree = _tree(tmp_path, "r1", {NEW})
        with pytest.raises(MirrorIndexChangedError) as exc:
            check_index_kept(tree, {"r1": frozenset({OLD})},
                             {"r1": "Family"}, "TEST_0001")
        assert isinstance(exc.value, StagingError)
        text = str(exc.value)
        assert text.startswith("Volume TEST_0001: the mirror's index changed "
                               "during the stage (a prune ran).")
        assert "'Family' (1 file(s): " + OLD[:12] + ")" in text
        assert "The volume was not staged." in text
        assert "run 'lcsas stage' again" in exc.value.recovery_hint

    def test_a_repository_with_nothing_copied_is_skipped(self, tmp_path):
        tree = _tree(tmp_path, "r1", {OLD})
        check_index_kept(tree, {"r1": frozenset({OLD}),
                                "r2": frozenset({NEW})},
                         {}, "TEST_0001")

    def test_a_repository_copied_without_index_is_refused(self, tmp_path):
        tree = _tree(tmp_path, "r1", set())
        (tree / "metadata" / "r1" / "index").rmdir()
        with pytest.raises(MirrorIndexChangedError, match="'r1'"):
            check_index_kept(tree, {"r1": frozenset({OLD})}, {},
                             "TEST_0001")

    def test_index_file_names(self, tmp_path):
        assert index_file_names(tmp_path) == frozenset()
        (tmp_path / "index" / "sub").mkdir(parents=True)
        (tmp_path / "index" / OLD).write_bytes(b"x")
        # A sync tool's temporary file is renamed later: not a prune.
        (tmp_path / "index" / f".{NEW}.Xy12Ab").write_bytes(b"x")
        (tmp_path / "index" / "dummy.json").write_bytes(b"x")
        assert index_file_names(tmp_path) == frozenset({OLD})


# -- through stage() --------------------------------------------------------------

def _one_volume(tmp_path):
    orch, config, conn, packs, xorriso, _d = _single_env(tmp_path)
    mirror = config.repositories["family"].mirror_path
    (_index(mirror) / OLD).write_bytes(b"index")
    return orch, config, conn, packs, xorriso, mirror


class TestOneVolume:
    def test_a_quiet_mirror_stages(self, tmp_path):
        orch, _config, _conn, _packs, _x, _mirror = _one_volume(tmp_path)
        [manifest] = orch.stage().manifests
        assert _staged_index(manifest.staging_path) == {OLD}
        assert orch._checked_index is None

    def test_a_prune_while_the_packs_are_staged_is_refused(
        self, tmp_path, monkeypatch, caplog,
    ):
        orch, config, conn, packs, xorriso, mirror = _one_volume(tmp_path)
        _on_stage_packs(monkeypatch, 1, lambda: _prune(mirror))
        with pytest.raises(MirrorIndexChangedError,
                           match=r"'Family Photos' \(1 file\(s\): "
                                 + OLD[:12]):
            orch.stage()
        # As any volume refused before its catalog row: nothing is left.
        xorriso.create_iso.assert_not_called()
        _assert_nothing_left(config, conn, packs)
        assert "no volume was staged" in caplog.text
        assert orch._checked_index is None

    def test_a_prune_during_the_snapshot_check_is_refused(
        self, tmp_path, monkeypatch,
    ):
        """The names are taken before the check reads the index: one
        taken after it would already be the rewritten index."""
        orch, config, conn, packs, _x, mirror = _one_volume(tmp_path)
        real = orch._snapshot_coverage

        def pruned_mid_walk(session_packs):
            _prune(mirror)
            return real(session_packs)

        monkeypatch.setattr(orch, "_snapshot_coverage", pruned_mid_walk)
        with pytest.raises(MirrorIndexChangedError):
            orch.stage()
        _assert_nothing_left(config, conn, packs)

    def test_a_backup_while_staging_is_not_refused(
        self, tmp_path, monkeypatch,
    ):
        orch, _config, _conn, _packs, _x, mirror = _one_volume(tmp_path)
        _on_stage_packs(monkeypatch, 1, lambda: _backup(mirror))
        [manifest] = orch.stage().manifests
        assert _staged_index(manifest.staging_path) == {OLD, ADDED}


class TestLaterVolume:
    def test_the_volumes_before_the_prune_are_kept(
        self, multi_vol_env, monkeypatch, caplog,  # noqa: F811
    ):
        """A prune while volume 2 is staged: volume 1 carries the index
        the check read, so it and its session stay, and are named."""
        env = multi_vol_env
        conn, config = env["conn"], env["config"]
        mirror = config.repositories["family"].mirror_path
        (_index(mirror) / OLD).write_bytes(b"index")
        _on_stage_packs(monkeypatch, 2, lambda: _prune(mirror))
        orch = _make_orch(env, NullOperatorPrompt())
        with pytest.raises(MirrorIndexChangedError) as exc:
            orch.stage()

        [kept] = list_volumes(conn)
        assert f"Volume {kept.label}" not in str(exc.value)
        [session] = list_sessions(conn)
        assert [sv.volume_id for sv in get_session_volumes(
            conn, session.session_id)] == [kept.volume_id]
        session_dir = config.staging_path / session.session_id.replace(
            ":", "-")
        assert _staged_index(session_dir / kept.label) == {OLD}
        assert (session_dir / f"{kept.label}.iso").is_file()
        assert len(list(session_dir.glob("*.iso"))) == 1
        assert "Staging stopped after 1 of 3 volume(s)" in caplog.text
        assert f"lcsas session abort {session.session_id}" in caplog.text
