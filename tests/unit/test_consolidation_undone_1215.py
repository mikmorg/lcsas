"""#1215, #1220: a consolidation that will not finish leaves its source
volumes as they were; a stray file in keys/ is not a key."""

from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import get_volume_by_label
from lcsas.utils.fs import read_repo_key_ids
from tests.unit.test_consolidate_execute import (  # noqa: F401 - a fixture
    _consolidate,
    _fake_create_iso,
    archive,
)
from tests.unit.unverified_stage import ALLOW


def _add_pack(db, label, content, repo_id="test", folder=None) -> None:
    sha = hashlib.sha256(content).hexdigest()
    if folder is not None:
        (folder / sha).write_bytes(content)
    conn = get_connection(db)
    pack = register_pack(
        conn, sha256=sha, size_bytes=len(content), repo_id=repo_id)
    bulk_link_packs(
        conn, get_volume_by_label(conn, label).volume_id, [pack.pack_id])
    conn.commit()
    conn.close()


def _state(db) -> tuple[dict[str, str], int]:
    conn = get_connection(db)
    try:
        return (
            {str(r[0]): str(r[1]) for r in conn.execute(
                "SELECT label, status FROM volumes")},
            int(conn.execute(
                "SELECT COUNT(*) FROM burn_sessions "
                "WHERE status != 'CLEANED'").fetchone()[0]),
        )
    finally:
        conn.close()


UNCHANGED = ({"OLD_0": "VERIFIED", "OLD_1": "VERIFIED"}, 0)


@pytest.mark.parametrize("error", [OSError("disk gone"), KeyboardInterrupt()],
                         ids=["failure", "ctrl-c"])
def test_a_consolidation_stopped_half_way_keeps_no_volume(
        archive, caplog, tmp_path, error) -> None:  # noqa: F811
    cfg, db = archive
    data = tmp_path / "mirror" / "test" / "data"
    for n, label in enumerate(("OLD_0", "OLD_1")):
        _add_pack(db, label, bytes([n + 1]) * 700_000, folder=data)
    made: list[str] = []

    def second_fails(self, source_dir, output_iso, volume_label, **kw):
        if made and made[-1] != volume_label:
            raise error
        made.append(volume_label)
        return _fake_create_iso(self, source_dir, output_iso, volume_label)

    with (
        patch("builtins.input", return_value="yes"),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
              second_fails),
    ):
        rc = main(["--config", cfg, "consolidate", "OLD_0", "OLD_1",
                   "--media-type", "TEST_TINY", "--execute", ALLOW])
    assert rc != 0
    assert made, "the first volume was staged before the stop"
    assert _state(db) == UNCHANGED
    assert not list((tmp_path / "staging").iterdir())
    assert "source volumes were not changed" in caplog.text
    # The same command runs through afterwards.
    assert _consolidate(cfg)[0] == 0


@pytest.mark.parametrize("way", ["abort", "reconcile"])
def test_deleting_the_last_new_volume_releases_the_sources(
        archive, caplog, way) -> None:  # noqa: F811
    cfg, db = archive
    assert _consolidate(cfg)[0] == 0
    (new,) = [v for v in _state(db)[0] if v.startswith("NEW")]
    argv = (["session", "abort", "--volume", new, "--yes"] if way == "abort"
            else ["catalog", "reconcile", "--fix", "--include-waiting", "--yes"])
    if way == "reconcile":
        # Old enough to be a ghost.
        conn = get_connection(db)
        conn.execute("UPDATE volumes SET created_at = "
                     "'2020-01-01T00:00:00.000+00:00' WHERE label = ?", (new,))
        conn.commit()
        conn.close()
    assert main(["--config", cfg, *argv]) == 0, caplog.text
    assert _state(db)[0] == UNCHANGED[0]
    assert "Returned 2 consolidation source volume(s)" in caplog.text


def test_an_emptied_session_releases_no_other_consolidation(
        archive) -> None:  # noqa: F811
    cfg, db = archive
    assert _consolidate(cfg)[0] == 0
    conn = get_connection(db)
    first = conn.execute("SELECT session_id FROM burn_sessions").fetchone()[0]
    conn.close()
    (new,) = [v for v in _state(db)[0] if v.startswith("NEW")]
    assert main(["--config", cfg, "session", "abort", "--volume", new,
                 "--yes"]) == 0
    assert _state(db) == UNCHANGED
    assert _consolidate(cfg)[0] == 0
    main(["--config", cfg, "session", "abort", first, "--yes"])
    states = _state(db)[0]
    assert states["OLD_0"] == states["OLD_1"] == "CONSOLIDATING"


def test_a_named_source_of_a_retired_repository_is_refused(
        archive, caplog) -> None:  # noqa: F811
    cfg, db = archive
    conn = get_connection(db)
    register_repo(conn, "gone", "Gone", "/nowhere")
    conn.commit()
    conn.close()
    _add_pack(db, "OLD_1", b"retired" * 99, repo_id="gone")
    conn = get_connection(db)
    set_repo_status(conn, "gone", "retired")
    conn.commit()
    conn.close()
    rc, prompt = _consolidate(cfg)
    assert rc == 1
    prompt.assert_not_called()
    assert "OLD_1 hold(s) packs of a retired repository" in caplog.text
    assert _state(db) == UNCHANGED
    # Pruned, they are left behind anyway: nothing to refuse.
    conn = get_connection(db)
    conn.execute("UPDATE packs SET is_pruned = 1 WHERE repo_id = 'gone'")
    conn.commit()
    conn.close()
    assert _consolidate(cfg)[0] == 0


def test_a_stray_file_in_keys_is_no_key(tmp_path) -> None:
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / ".DS_Store").write_text("x")
    (keys / ("ab" * 32)).write_text("{}")
    assert read_repo_key_ids(tmp_path) == ["ab" * 32]


def test_a_stray_file_recorded_as_the_key_is_no_password_change(
        archive, tmp_path) -> None:  # noqa: F811
    from lcsas.db.password_state import PasswordStates
    from lcsas.db.repos import set_encryption_key_id

    _cfg, db = archive
    conn = get_connection(db)
    states = object.__new__(PasswordStates)
    states._conn = conn
    mirror = {"test": tmp_path / "mirror" / "test"}
    set_encryption_key_id(conn, "test", ".DS_Store", password_changed=False)
    assert states._changed(mirror, {}) == []
    conn.close()
