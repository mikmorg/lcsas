"""#1157: the split drift guard's scope.

Every disc states a split for every active repository: the marker from
the record, the heir's pages from the config.  Up to rc15 ``stage()``
ran the drift guard only on the repositories with packs in the stage,
so a quiet repository whose config split and recorded split disagreed
reached the discs with a marker and pages that contradict each other.
Owner decision 2026-12-12: stage REFUSES whenever any active
repository's config split and recorded split disagree, packs or not.
A retired repository never refuses.

The setup is ``test_repo_marker``'s mixed archive (photos split 2-of-3
and recorded, documents plain), plus a third set, ``videos``, the
repository B of the issue, which has no new packs.

The owner's-commands section runs ``lcsas stage`` (with ``--dry-run``,
with ``--repo``, with ``--allow-split-drift``) on an archive on disk,
and asserts the whole refusal, byte for byte: the drift texts are the
ones ``stage`` refused with for a set with packs, unchanged.  ``stage
--repo photos`` is the issue's "they stage A only": videos is checked
even when the stage leaves its new packs out.
"""
from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from lcsas.burn import planning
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
    SPLIT_AT,
    Repo,
    archive,
    said,
)
from tests.unit.test_password_state_characterization import (
    MISMATCH,
    PROCEEDING,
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


def test_a_config_split_with_no_record_refuses_a_stage_without_its_packs(
    tmp_path: Path,
) -> None:
    """Scenario A: ``[repos.videos]`` says split 2-of-3, the catalog has no
    record (a catalog rebuilt from discs older than the split).  Up to
    rc15 the stage went ahead: videos' marker said no split,
    PASSWORD_INFO.txt said it is split into share cards."""
    config, conn = _archive(tmp_path, config_split=True, recorded=False)
    msg = _drift_refusal(config, conn)
    assert msg is not None, "stage went ahead"
    assert msg.startswith(DRIFT_PREFIX + "lcsas.toml says split=true 2-of-3")


def test_a_recorded_split_with_no_config_split_refuses_a_stage_without_its_packs(
    tmp_path: Path,
) -> None:
    """Scenario B: ``password split --repo videos`` ran, the owner has not
    yet set ``split = true``.  Up to rc15 the stage went ahead: videos'
    marker said 2-of-3, the pages said it is not split."""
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
    """With new packs for videos, both scenarios refuse (as before #1157)."""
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
        name="videos", rk=2, rn=3, at=SPLIT_AT,
        where="[repos.videos] or [defaults]")),
    # Both say split, with other K/N.
    "mismatch": (SPLIT_2_OF_3, (3, 5, 777), MISMATCH.format(
        name="videos", k=2, n=3, rk=3, rn=5, at=SPLIT_AT,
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
    """With new packs for videos, and no ``--repo`` (as before #1157)."""
    rc, drift, volumes = _cli_refusal(tmp_path, caplog, scenario, *flags,
                                      videos_packs=1)
    assert rc == 1
    assert drift == [("ERROR", _SCENARIOS[scenario][2]), ("ERROR", REFUSING)]
    assert volumes == 0


@pytest.mark.parametrize("videos_packs", [0, 1],
                         ids=["no new pack", "new packs left out"])
@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_a_retired_set_with_drift_never_refuses(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, scenario: str,
    videos_packs: int,
) -> None:
    """#1157 covers the ACTIVE repositories only: videos, retired with
    its table kept, drifts in *scenario* and the stage goes ahead, with
    no word of drift and no NOTE.  A stage never burns a retired set
    again (#1020): with new packs of it on no disc a bare stage refuses
    for that reason, so that case stages ``--repo documents photos``, as
    that refusal tells the owner to."""
    table, record, _says = _SCENARIOS[scenario]
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents"),
        Repo("videos", table, record=record, packs=videos_packs,
             retired=True),
    ])
    argv = ["--repo", "documents", "photos"] if videos_packs else []
    with said(caplog) as logged:
        rc = a.stage(*argv)
    assert rc == 0
    # Not a bare "drift": tmp_path's name has it, and so do the paths
    # in other warnings.
    assert [(level, text) for level, text in logged
            if text.startswith(("password split drift", "Refusing to stage"))
            or "split drift" in text] == []
    assert int(a.sql("SELECT COUNT(*) FROM volumes")[0][0]) == 1
    assert a.sql("SELECT COUNT(*) FROM volume_events "
                 "WHERE event_type = 'NOTE'") == [(0,)]


@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_allow_split_drift_notes_a_quiet_sets_drift_on_every_volume(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """``--allow-split-drift`` with drift in videos, which has no new
    pack: the stage goes ahead, and each volume of the session carries
    the override NOTE and gets the warning, with the drift text
    ``stage`` refuses with.  The planner is made to put one pack on each
    volume, so photos' pack and documents' pack make two volumes."""
    real = planning.plan_volumes

    def one_pack_a_volume(*args: Any, **kwargs: Any) -> planning.VolumePlan:
        plan = real(*args, **kwargs)
        return dataclasses.replace(plan, volumes=[
            ([pack], pack.size_bytes)
            for packs, _bytes in plan.volumes for pack in packs])

    monkeypatch.setattr(planning, "plan_volumes", one_pack_a_volume)
    table, record, says = _SCENARIOS[scenario]
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents"),
        Repo("videos", table, record=record, packs=0),
    ])
    with said(caplog) as logged:
        rc = a.stage("--allow-split-drift")
    assert rc == 0
    volumes = [row[0] for row in
               a.sql("SELECT volume_id FROM volumes ORDER BY volume_id")]
    assert len(volumes) == 2, "the fixture must stage two volumes"
    assert [(level, text) for level, text in logged
            if text.startswith(("password split drift",
                                "Refusing to stage"))] == [
        ("WARNING", says + PROCEEDING)] * len(volumes)
    assert a.sql(
        "SELECT volume_id, detail FROM volume_events "
        "WHERE event_type = 'NOTE' ORDER BY volume_id"
    ) == [(volume, f"split drift override: {says}") for volume in volumes]
