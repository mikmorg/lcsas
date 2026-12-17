"""Characterization tests for #1157: the split drift guard's scope.

``stage()`` runs the drift guard (``_escrow_preflight`` ->
``PasswordStates.first_drift(within=...)``) only on the repositories with packs in the
stage, but every disc states a split for every active repository: the
marker from the record, the heir's pages from the config.  Owner
decision 2026-12-12: stage REFUSES whenever any active repository's
config split and recorded split disagree.

The xfail tests assert that refusal and are marked
``xfail(strict=True, raises=AssertionError)``: they fail today on their
own assert (the stage goes ahead), and turn into an XPASS failure when
the fix lands; the fixing PR removes the mark.  Any other exception is a
hard failure, never a quiet xfail.

The setup is ``test_repo_marker``'s mixed archive (photos split 2-of-3
and recorded, documents plain), plus a third set, ``videos``, the
repository B of the issue, which has no new packs.  NOTE for the fix:
``test_repo_marker.py::
test_prepare_marks_a_set_with_no_recorded_split_as_not_split`` stages
scenario A and expects it to go ahead; it must be rewritten with it.

The last section runs the owner's own commands (``lcsas stage``, with
``--dry-run`` and with ``--repo``) on an archive on disk, and asserts
the whole refusal, byte for byte.  ``stage --repo photos`` is the
issue's "they stage A only": videos is left out of the guard even when
it has new packs.
"""
from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.db.connection import get_memory_connection
from lcsas.db.password_state import (
    Split,
    SplitDate,
    SplitDriftError,
    set_split,
)
from lcsas.db.repos import register_repo
from tests.unit.password_state_archive import (
    SPLIT_2_OF_3,
    Repo,
    archive,
    said,
)
from tests.unit.test_password_state_characterization import (
    REFUSING,
    UNCONFIGURED,
    UNRECORDED,
)
from tests.unit.test_repo_marker import (
    DOCUMENTS,
    PHOTOS,
    _iso_writing_xorriso,
    _mirror_repo,
    _mixed_catalog,
    _mixed_config,
    _seed_repo_packs,
)

VIDEOS = "5d1e7a3c-2f8b-4c69-a0e4-9b3d6f2c8e17"
DRIFT_PREFIX = "password split drift for repository 'videos': "

XFAIL_1157 = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="#1157: the drift guard checks only repositories with new packs",
)


def _archive(
    tmp_path: Path, *, config_split: bool, recorded: bool,
    videos_packs: bool = False,
) -> tuple[LCSASConfig, sqlite3.Connection]:
    """The mixed archive plus ``videos``: split 2-of-3 in its table when
    *config_split*, a 2-of-3 split recorded when *recorded*.  Photos and
    documents have new packs; videos has them only with *videos_packs*."""
    mirror = tmp_path / "mirror"
    base = _mixed_config(tmp_path, mirror)
    videos = (
        RepositoryConfig(name="videos", mirror_path=mirror / "videos",
                         key_split=True, key_threshold=2, key_shares=3)
        if config_split else
        RepositoryConfig(name="videos", mirror_path=mirror / "videos")
    )
    config = dataclasses.replace(
        base, repositories={**base.repositories, "videos": videos})
    config.staging_path.mkdir(parents=True)
    config.db_path.write_bytes(b"sqlite_placeholder")
    conn = get_memory_connection()
    _mixed_catalog(conn, mirror)
    register_repo(conn, VIDEOS, "videos", str(mirror / "videos"))
    if recorded:
        set_split(conn, VIDEOS, Split(2, 3, 777, SplitDate.now()))
    _mirror_repo(mirror / "videos")
    _seed_repo_packs(conn, PHOTOS, mirror / "photos", 1)
    _seed_repo_packs(conn, DOCUMENTS, mirror / "documents", 10)
    if videos_packs:
        _seed_repo_packs(conn, VIDEOS, mirror / "videos", 20)
    return config, conn


def _drift_refusal(config: LCSASConfig, conn: sqlite3.Connection) -> str | None:
    """The drift message ``stage()`` refuses with, or None if it staged."""
    orch = BurnOrchestrator(
        config, conn, _iso_writing_xorriso(), MagicMock(),
        prompt=NullOperatorPrompt(),
    )
    try:
        orch.stage(media_type=MediaType.TEST_TINY)
    except SplitDriftError as exc:
        return str(exc)
    return None


@XFAIL_1157
def test_a_config_split_with_no_record_refuses_a_stage_without_its_packs(
    tmp_path: Path,
) -> None:
    """Scenario A: ``[repos.videos]`` says split 2-of-3, the catalog has no
    record (a catalog rebuilt from discs older than the split).  Today the
    stage goes ahead: videos' marker says no split, PASSWORD_INFO.txt says
    it is split into share cards."""
    config, conn = _archive(tmp_path, config_split=True, recorded=False)
    msg = _drift_refusal(config, conn)
    assert msg is not None, "stage went ahead"
    assert msg.startswith(DRIFT_PREFIX + "lcsas.toml says split=true 2-of-3")


@XFAIL_1157
def test_a_recorded_split_with_no_config_split_refuses_a_stage_without_its_packs(
    tmp_path: Path,
) -> None:
    """Scenario B: ``password split --repo videos`` ran, the owner has not
    yet set ``split = true``.  Today the stage goes ahead: videos' marker
    says 2-of-3, the pages say it is not split."""
    config, conn = _archive(tmp_path, config_split=False, recorded=True)
    msg = _drift_refusal(config, conn)
    assert msg is not None, "stage went ahead"
    assert msg.startswith(DRIFT_PREFIX + "lcsas.toml says split=false")


@pytest.mark.parametrize(
    ("config_split", "recorded", "says"),
    [
        (True, False, "lcsas.toml says split=true 2-of-3 but the catalog "
                      "records no split for this repository."),
        (False, True, "lcsas.toml says split=false but the catalog records "
                      "a 2-of-3 split on "),
    ],
    ids=["A-config-split-no-record", "B-record-no-config-split"],
)
def test_the_guard_refuses_when_the_drifting_set_has_packs(
    tmp_path: Path, config_split: bool, recorded: bool, says: str,
) -> None:
    """Pinned today: with new packs for videos, both scenarios refuse."""
    config, conn = _archive(tmp_path, config_split=config_split,
                            recorded=recorded, videos_packs=True)
    msg = _drift_refusal(config, conn)
    assert msg is not None
    assert msg.startswith(DRIFT_PREFIX + says)


# ---------------------------------------------------------------------------
# The owner's commands
# ---------------------------------------------------------------------------

#: scenario -> (videos' table, videos' recorded split, the refusal).
_SCENARIOS = {
    "A": (SPLIT_2_OF_3, None, UNRECORDED.format(
        name="videos", k=2, n=3, where="[repos.videos] or [defaults]")),
    "B": ("", (2, 3, 777), UNCONFIGURED.format(
        name="videos", rk=2, rn=3, at="2021-06-01T12:34:56.789+00:00",
        where="[repos.videos] or [defaults]")),
}


def _cli_refusal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, scenario: str,
    *argv: str, videos_packs: int,
) -> tuple[int, list[tuple[str, str]], int]:
    """``lcsas stage *argv*`` on photos (split, recorded), documents
    (plain) and videos in *scenario*: the exit code, what it logged about
    drift, and how many volumes the catalog then has."""
    table, record, _says = _SCENARIOS[scenario]
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents"),
        Repo("videos", table, record=record, packs=videos_packs),
    ])
    with said(caplog) as logged:
        rc = a.stage(*argv)
    drift = [(level, text) for level, text in logged
             if text.startswith(("password split drift", "Refusing to stage"))]
    return rc, drift, int(a.sql("SELECT COUNT(*) FROM volumes")[0][0])


@XFAIL_1157
@pytest.mark.parametrize("argv", [
    pytest.param(([], 0), id="stage, videos has no new pack"),
    pytest.param((["--dry-run"], 0), id="dry run, videos has no new pack"),
    pytest.param((["--repo", "photos"], 1), id="stage --repo photos"),
    pytest.param((["--repo", "photos", "--dry-run"], 1),
                 id="dry run --repo photos"),
])
@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_stage_refuses_drift_in_a_set_it_does_not_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, scenario: str,
    argv: tuple[list[str], int],
) -> None:
    flags, videos_packs = argv
    rc, drift, volumes = _cli_refusal(tmp_path, caplog, scenario, *flags,
                                      videos_packs=videos_packs)
    assert rc == 1, "stage went ahead"
    assert drift == [("ERROR", _SCENARIOS[scenario][2]), ("ERROR", REFUSING)]
    assert volumes == 0


@pytest.mark.parametrize("flags", [[], ["--dry-run"]],
                         ids=["stage", "dry run"])
@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_stage_refuses_drift_in_a_set_it_stages(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, scenario: str,
    flags: list[str],
) -> None:
    """Pinned today: with new packs for videos, and no ``--repo``."""
    rc, drift, volumes = _cli_refusal(tmp_path, caplog, scenario, *flags,
                                      videos_packs=1)
    assert rc == 1
    assert drift == [("ERROR", _SCENARIOS[scenario][2]), ("ERROR", REFUSING)]
    assert volumes == 0
