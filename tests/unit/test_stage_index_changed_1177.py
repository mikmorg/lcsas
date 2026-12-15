"""#1177: a prune during a stage must not put a rewritten index on a disc.

``stage`` works out once, before the burn session exists, which snapshots
go on the discs (#657), from the mirror's index as it is then.  Each
volume copies the mirror's metadata later, when it is staged: minutes
later for one volume, hours for the last of a BD session.  A ``rustic
forget --prune`` in between rewrites the index (new files first, the old
ones deleted after), and the copy could map the carried snapshots' blobs
to packs on no disc.

So the index file names are taken just before the snapshot check, and
each volume carries exactly those files: one that is gone refuses the
volume, one added later is not copied.  An index that changes while the
check reads it refuses the stage before anything is created.  A
repository the check cannot read carries the snapshot files named before
the stage, so never a snapshot without its index.  A refused volume is
removed as any volume refused before its catalog row is: with no
finished volume, nothing of the stage is left.  A blob listed in two
packs counts as on discs only when both are (``snapshot_coverage``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from lcsas.burn import orchestrator
from lcsas.burn.operator import NullOperatorPrompt
from lcsas.db.sessions import get_session_volumes, list_sessions
from lcsas.db.volumes import list_volumes
from lcsas.exceptions import StagingError
from lcsas.packs.snapshot_coverage import snapshot_coverage
from lcsas.staging.builder import StagingBuilder
from lcsas.staging.metadata import (
    MIRROR_INDEX_CHANGED_HINT,
    MirrorIndexChangedError,
    check_index_kept,
    metadata_file_names,
)
from tests.unit.test_burn_orchestrator import (
    _make_orch,
    multi_vol_env,  # noqa: F401  (fixture)
)
from tests.unit.test_consolidate_execute import _consolidate, _statuses
from tests.unit.test_consolidate_execute import archive as archive  # noqa: F401
from tests.unit.test_restic_fallback import _encrypt_with_master
from tests.unit.test_session_pipeline import env  # noqa: F401  (fixture)
from tests.unit.test_stage_failure_cleanup import (
    _assert_nothing_left,
    _single_env,
)
from tests.unit.test_stage_partial_snapshots import _env as partial_snapshots_env
from tests.unit.tier3_repo_builder import PASSWORD, build_repo

OLD, NEW, ADDED = "a1" * 32, "b2" * 32, "c3" * 32


def _index(mirror: Path) -> Path:
    return mirror / "index"


def _staged(tree: Path, sub: str, repo_id: str | None = None) -> set[str]:
    dirs = [p for p in (tree / "metadata").iterdir() if p.is_dir()]
    [repo_dir] = [d for d in dirs if repo_id in (None, d.name)]
    return {p.name for p in (repo_dir / sub).iterdir()}


def _staged_index(tree: Path) -> set[str]:
    return _staged(tree, "index")


def _prune_half(mirror: Path) -> None:
    """The first half of 'rustic forget --prune': the index is written
    again under a new name; the old file is not deleted yet."""
    (_index(mirror) / NEW).write_bytes(b"rewritten index")


def _prune(mirror: Path) -> None:
    """What 'rustic forget --prune' does to index/: the index is written
    again under a new name and the old file is deleted."""
    _prune_half(mirror)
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
        assert exc.value.recovery_hint == MIRROR_INDEX_CHANGED_HINT
        assert MIRROR_INDEX_CHANGED_HINT == (
            "When the backup or prune has finished, run 'lcsas scan', "
            "then 'lcsas stage'.")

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

    def test_metadata_file_names(self, tmp_path):
        assert metadata_file_names(tmp_path, "index") == frozenset()
        (tmp_path / "index" / "sub").mkdir(parents=True)
        (tmp_path / "index" / OLD).write_bytes(b"x")
        # #1200: not rustic's (a password file, say): it must not reach
        # a disc, so it is not listed.
        (tmp_path / "index" / "dummy.json").write_bytes(b"x")
        # A sync tool's temporary file is renamed later: not a prune.
        (tmp_path / "index" / f".{NEW}.Xy12Ab").write_bytes(b"x")
        assert metadata_file_names(tmp_path, "index") == frozenset({OLD})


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
        taken after it would already be the rewritten index.  (This
        repository is not checked, so the volume refuses it.)"""
        orch, config, conn, packs, _x, mirror = _one_volume(tmp_path)
        real = orch._snapshot_coverage

        def pruned_mid_walk(session_packs):
            _prune(mirror)
            return real(session_packs)

        monkeypatch.setattr(orch, "_snapshot_coverage", pruned_mid_walk)
        with pytest.raises(MirrorIndexChangedError):
            orch.stage()
        _assert_nothing_left(config, conn, packs)

    def test_a_backup_while_staging_is_not_refused_nor_carried(
        self, tmp_path, monkeypatch,
    ):
        """Its snapshot is not on this disc, so neither is its index:
        the snapshot names were taken with the index names."""
        orch, _config, _conn, _packs, _x, mirror = _one_volume(tmp_path)
        before = {p.name for p in (mirror / "snapshots").iterdir()}

        def backup() -> None:
            _backup(mirror)
            (mirror / "snapshots" / ("d4" * 32)).write_bytes(b"snapshot")

        _on_stage_packs(monkeypatch, 1, backup)
        [manifest] = orch.stage().manifests
        assert _staged_index(manifest.staging_path) == {OLD}
        assert _staged(manifest.staging_path, "snapshots") == before

    def test_a_half_done_prune_puts_only_the_checked_index_on_the_disc(
        self, tmp_path, monkeypatch,
    ):
        """The new index is written, the old one not yet deleted: the
        disc carries the old one alone, never both (a reader may take
        either location of a blob listed twice)."""
        orch, _config, _conn, _packs, _x, mirror = _one_volume(tmp_path)
        _on_stage_packs(monkeypatch, 1, lambda: _prune_half(mirror))
        [manifest] = orch.stage().manifests
        assert _staged_index(manifest.staging_path) == {OLD}

    def test_an_index_that_changes_during_the_check_refuses_the_stage(
        self, tmp_path, monkeypatch,
    ):
        """A repository the check reads: a backup that adds an index
        file while it reads may hold what a snapshot it judged complete
        needs.  Refused before anything is created."""
        # #813's environment: a password_file, the format check and the
        # snapshot walk faked.
        orch, conn, xorriso = partial_snapshots_env(tmp_path, monkeypatch)
        mirror = orch._config.repositories["family"].mirror_path
        checked = orchestrator.snapshot_coverage  # the environment's fake

        def walk(mirror_path, password_file, held):
            _backup(mirror)
            return checked(mirror_path, password_file, held)

        monkeypatch.setattr("lcsas.burn.orchestrator.snapshot_coverage",
                            walk)
        with pytest.raises(MirrorIndexChangedError,
                           match="while stage chose the snapshots") as exc:
            orch.stage()
        assert "'Family'" in str(exc.value)
        assert "Nothing was staged." in str(exc.value)
        xorriso.create_iso.assert_not_called()
        assert list_volumes(conn) == []
        assert list_sessions(conn) == []
        assert list(orch._config.staging_path.iterdir()) == []


class TestTwoRepositories:
    def test_only_the_pruned_repository_is_named(
        self, env, monkeypatch,  # noqa: F811
    ):
        orch, config, conn = env["orch"], env["config"], env["conn"]
        mirrors = {n: r.mirror_path for n, r in config.repositories.items()}
        for m in mirrors.values():
            (_index(m) / OLD).write_bytes(b"index")

        def writes() -> None:
            _backup(mirrors["family"])
            _prune(mirrors["personal"])

        _on_stage_packs(monkeypatch, 1, writes)
        with pytest.raises(MirrorIndexChangedError) as exc:
            orch.stage()
        text = str(exc.value)
        assert "'Personal' (1 file(s): " + OLD[:12] + ")" in text
        assert "'Family'" not in text
        assert list_volumes(conn) == []
        assert list_sessions(conn) == []

    def test_a_backup_of_one_repository_stages_both(
        self, env, monkeypatch,  # noqa: F811
    ):
        orch, config = env["orch"], env["config"]
        mirrors = {n: r.mirror_path for n, r in config.repositories.items()}
        for m in mirrors.values():
            (_index(m) / OLD).write_bytes(b"index")
        _on_stage_packs(monkeypatch, 1, lambda: _backup(mirrors["family"]))
        [manifest] = orch.stage().manifests
        for name in mirrors:
            assert OLD in _staged(manifest.staging_path, "index", name)
            assert ADDED not in _staged(manifest.staging_path, "index", name)


class TestLaterVolume:
    def test_the_volumes_before_the_prune_are_kept(
        self, multi_vol_env, monkeypatch, caplog,  # noqa: F811
    ):
        """A prune while volume 2 is staged: volume 1 carries the index
        the check read, so it and its session stay, and are named."""
        mv = multi_vol_env
        conn, config = mv["conn"], mv["config"]
        mirror = config.repositories["family"].mirror_path
        (_index(mirror) / OLD).write_bytes(b"index")
        _on_stage_packs(monkeypatch, 2, lambda: _prune(mirror))
        orch = _make_orch(mv, NullOperatorPrompt())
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


# -- a blob listed in two packs (snapshot_coverage) --------------------------------

def _listed_twice(tmp_path: Path, dup_name: str) -> tuple[Path, Path, str, str]:
    """A repository whose file blob is also listed, by a second index
    file named *dup_name*, in pack OTHER (as after the first half of a
    prune that repacked it).  Returns (repo, password file, its own
    pack, OTHER)."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a.txt": b"hello, discs"}, layout=layout)
    [own] = layout["a.txt"]
    blob = hashlib.sha256(b"hello, discs").hexdigest()
    other = "e5" * 32
    doc = json.dumps({"packs": [{"id": other, "blobs": [{
        "id": blob, "type": "data", "offset": 0, "length": 60}]}]}).encode()
    (repo / "index" / dup_name).write_bytes(_encrypt_with_master(doc))
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    return repo, pw, own, other


@pytest.mark.parametrize("dup_name", ["0" * 64, "f" * 64],
                         ids=["read-first", "read-last"])
def test_a_snapshot_needs_every_pack_that_lists_its_blob(tmp_path, dup_name):
    """Tier 3 takes the last index file's location, tier 1 any: so the
    snapshot is complete only when both packs are held, whichever index
    file sorts last."""
    repo, pw, own, other = _listed_twice(tmp_path, dup_name)
    assert _all_packs(repo) == {own}
    cov = snapshot_coverage(repo, pw, {own})
    [(snap, missing)] = cov.missing.items()
    assert missing == {other}
    assert snap not in cov.complete
    cov = snapshot_coverage(repo, pw, {own, other})
    assert cov.missing[snap] == frozenset()


def _all_packs(repo: Path) -> set[str]:
    return {p.name for p in (repo / "data").rglob("*") if p.is_file()}


# -- consolidate ------------------------------------------------------------------

def test_consolidate_names_its_own_next_step(archive, caplog, monkeypatch):  # noqa: F811
    """'lcsas stage' would not consolidate: the refusal under consolidate
    names consolidate, and says the sources are unchanged."""
    cfg, db = archive

    def refused(self, **_kw):
        raise MirrorIndexChangedError(
            "Volume X: the mirror's index changed during the stage (a "
            "prune ran).", recovery_hint=MIRROR_INDEX_CHANGED_HINT)

    monkeypatch.setattr("lcsas.burn.orchestrator.BurnOrchestrator.stage",
                        refused)
    rc, _prompt = _consolidate(cfg)
    assert rc == 1
    assert "Staging failed: Volume X: the mirror's index changed" \
        in caplog.text
    assert ("The source volumes were not changed. When the backup or prune "
            "has finished, run 'lcsas scan', then this 'lcsas consolidate' "
            "command again.") in caplog.text
    assert "Unexpected error" not in caplog.text
    assert "then 'lcsas stage'" not in caplog.text
    st = _statuses(db)
    assert st["OLD_0"] == st["OLD_1"] == "VERIFIED"
