"""#1097: ``lcsas consolidate --all`` re-burns the archive onto fresh discs.

``--all`` takes every VERIFIED volume (no labels typed by hand); with
``--deprecate`` it takes every CONSOLIDATING volume, the sources a
consolidation staged.  These drive the real stage through the CLI, as
``test_consolidate_execute.py`` does, with its fixture.
"""

from __future__ import annotations

import hashlib
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.utils.timestamps import utc_now
from tests.unit.test_consolidate_execute import _fake_create_iso
from tests.unit.test_consolidate_execute import archive as archive  # noqa: F401 - fixture
from tests.unit.unverified_stage import ALLOW
from tests.unit.volume_status import force_status


_USAGE = namedtuple("_USAGE", "total used free")


def _run(cfg: str, *argv: str, answer: str = "yes") -> int:
    with (
        patch("builtins.input", MagicMock(return_value=answer)),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
              _fake_create_iso),
    ):
        return main(["--config", cfg, "consolidate", ALLOW, *argv])


def _statuses(db) -> dict[str, str]:
    conn = get_connection(db)
    try:
        return {r["label"]: r["status"]
                for r in conn.execute("SELECT label, status FROM volumes")}
    finally:
        conn.close()


def _add_volume(db, label: str, status: str) -> None:
    """One more volume with one pack (on no mirror) and a disc at Home."""
    conn = get_connection(db)
    try:
        vol = create_volume(
            conn, label=label, uuid=f"uuid-{label}", media_type="TEST_TINY",
            capacity_bytes=2_097_152, status="STAGING",
        )
        sha = hashlib.sha256(label.encode()).hexdigest()
        pack = register_pack(conn, sha256=sha, size_bytes=10, repo_id="test")
        bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
        add_volume_copy(conn, vol.volume_id, "Home", commit=False)
        force_status(conn, vol.volume_id, status)
        conn.commit()
    finally:
        conn.close()


def test_all_execute_stages_every_verified_volume(archive, caplog):  # noqa: F811
    cfg, db = archive
    _add_volume(db, "GONE_0", "DEPRECATED")

    rc = _run(cfg, "--all", "--media-type", "TEST_TINY", "--execute")
    assert rc == 0, caplog.text

    st = _statuses(db)
    assert st["OLD_0"] == st["OLD_1"] == "CONSOLIDATING"
    assert st["GONE_0"] == "DEPRECATED"  # only VERIFIED volumes are taken
    assert [s for lbl, s in st.items() if lbl.startswith("NEW")] == ["STAGING"]
    # The next steps say --all again, not every label (#1097).
    assert "lcsas consolidate --deprecate --all" in caplog.text


def test_all_preview_names_all_not_every_label(archive, caplog):  # noqa: F811
    cfg, db = archive
    rc = _run(cfg, "--all", "--media-type", "TEST_TINY")
    assert rc == 0, caplog.text
    assert "Source volumes: OLD_0, OLD_1" in caplog.text
    assert "lcsas consolidate --all --media-type TEST_TINY --execute" in caplog.text
    assert set(_statuses(db).values()) == {"VERIFIED"}


def test_dry_run_is_the_default_said_aloud(archive, caplog):  # noqa: F811
    """#1222: stage and burn have --dry-run, and here the owner had to
    know that the plan is what no flag gives."""
    cfg, db = archive
    said = []
    for flag in ([], ["--dry-run"], ["-n"]):
        caplog.clear()
        # A free space that does not move between the runs.
        with patch("lcsas.burn.orchestrator.shutil.disk_usage",
                   return_value=_USAGE(10**12, 10**11, 9 * 10**11)):
            assert _run(cfg, "--all", "--media-type", "TEST_TINY", *flag) == 0
        said.append([r.getMessage() for r in caplog.records])
    assert said[0] and said[0] == said[1] == said[2]
    assert set(_statuses(db).values()) == {"VERIFIED"}


@pytest.mark.parametrize("argv, words", [
    (["OLD_0", "--all"], "not both"),
    ([], "or --all"),
])
def test_all_and_labels_are_exclusive_and_one_is_needed(
        archive, caplog, argv, words):  # noqa: F811
    cfg, db = archive
    assert _run(cfg, *argv) == 2
    assert words in caplog.text
    assert set(_statuses(db).values()) == {"VERIFIED"}


def test_all_with_no_verified_volume_says_so(archive, caplog):  # noqa: F811
    cfg, db = archive
    conn = get_connection(db)
    for vid in (1, 2):
        force_status(conn, vid, "BURNED")
    conn.commit()
    conn.close()
    assert _run(cfg, "--all") == 1
    assert "No volume is VERIFIED" in caplog.text


def test_deprecate_all_takes_only_consolidating_volumes(archive, caplog):  # noqa: F811
    cfg, db = archive
    assert _run(cfg, "--all", "--media-type", "TEST_TINY", "--execute") == 0
    conn = get_connection(db)
    new = conn.execute(
        "SELECT volume_id FROM volumes WHERE label LIKE 'NEW%'").fetchone()[0]
    # Burned and verified: a disc of the new volume in service, read
    # back (#1178).
    force_status(conn, new, "VERIFIED")
    add_volume_copy(conn, new, "Home", last_verified_at=utc_now(),
                    commit=False)
    conn.commit()
    conn.close()

    caplog.clear()
    assert _run(cfg, "--deprecate", "--all", "--yes") == 0, caplog.text
    st = _statuses(db)
    assert st["OLD_0"] == st["OLD_1"] == "DEPRECATED"
    # The new VERIFIED volume is not a source: --deprecate --all leaves it.
    assert [s for lbl, s in st.items() if lbl.startswith("NEW")] == ["VERIFIED"]


def test_deprecate_all_before_the_new_discs_exist_is_refused(archive, caplog):  # noqa: F811
    cfg, db = archive
    assert _run(cfg, "--all", "--media-type", "TEST_TINY", "--execute") == 0
    caplog.clear()
    assert _run(cfg, "--deprecate", "--all") == 1
    assert "Nothing was deprecated" in caplog.text
    st = _statuses(db)
    assert st["OLD_0"] == st["OLD_1"] == "CONSOLIDATING"


def test_deprecate_all_with_none_consolidating_says_so(archive, caplog):  # noqa: F811
    cfg, _db = archive
    assert _run(cfg, "--deprecate", "--all") == 1
    assert "No volume is CONSOLIDATING" in caplog.text


def test_staging_space_refusal_names_the_consolidate_way(archive, caplog):  # noqa: F811
    """The stage's own advice ('stage --max-volumes') does not apply to
    consolidate, which stages its whole plan: say what does."""
    cfg, db = archive
    usage = _USAGE(10**12, 10**12, 1)
    with patch("lcsas.burn.orchestrator.shutil.disk_usage",
               return_value=usage):
        rc = _run(cfg, "--all", "--media-type", "TEST_TINY", "--execute")
    assert rc == 1
    assert "Insufficient disk space" in caplog.text
    assert "Consolidate a few volumes at a time" in caplog.text
    assert set(_statuses(db).values()) == {"VERIFIED"}


def test_all_with_a_retired_repository_whose_mirror_is_gone(
        archive, caplog, tmp_path):  # noqa: F811
    """A stage never burns a retired repository again, and its mirror
    may be gone (#1020): --all leaves its volumes out, says so, and
    stages the rest."""
    cfg, db = archive
    conn = get_connection(db)
    gone = tmp_path / "gone-mirror"
    register_repo(conn, "old", "Old", str(gone))
    vol = create_volume(
        conn, label="RET_0", uuid="uuid-ret", media_type="TEST_TINY",
        capacity_bytes=2_097_152, status="STAGING",
    )
    sha = hashlib.sha256(b"retired pack").hexdigest()
    pack = register_pack(conn, sha256=sha, size_bytes=12, repo_id="old")
    bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
    add_volume_copy(conn, vol.volume_id, "Home", commit=False)
    force_status(conn, vol.volume_id, "VERIFIED")
    set_repo_status(conn, "old", "retired")
    conn.commit()
    conn.close()

    rc = _run(cfg, "--all", "--media-type", "TEST_TINY", "--execute")
    assert rc == 0, caplog.text
    assert ("Left out 1 volume(s) that hold packs of a retired repository"
            in caplog.text)
    st = _statuses(db)
    assert st["RET_0"] == "VERIFIED"
    assert st["OLD_0"] == st["OLD_1"] == "CONSOLIDATING"


def test_named_volume_with_a_gone_mirror_is_refused_cleanly(
        archive, caplog, tmp_path):  # noqa: F811
    """Named by label, the same volume is refused before the question and
    nothing changes (#1215; it used to end as an 'Unexpected error')."""
    cfg, db = archive
    conn = get_connection(db)
    register_repo(conn, "old", "Old", str(tmp_path / "gone-mirror"))
    vol = create_volume(
        conn, label="RET_0", uuid="uuid-ret", media_type="TEST_TINY",
        capacity_bytes=2_097_152, status="STAGING",
    )
    sha = hashlib.sha256(b"retired pack").hexdigest()
    pack = register_pack(conn, sha256=sha, size_bytes=12, repo_id="old")
    bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
    add_volume_copy(conn, vol.volume_id, "Home", commit=False)
    force_status(conn, vol.volume_id, "VERIFIED")
    set_repo_status(conn, "old", "retired")
    conn.commit()
    conn.close()

    rc = _run(cfg, "RET_0", "--media-type", "TEST_TINY", "--execute")
    assert rc == 1
    assert "RET_0 hold(s) packs of a retired repository" in caplog.text
    assert "Nothing was staged" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert _statuses(db)["RET_0"] == "VERIFIED"
