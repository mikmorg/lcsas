"""#1302: consolidating a volume that has discs at two locations, each
the location of a collection, as docs/guides/occasional-tasks.md says.

The volume is consolidated and burned for the first location, deprecated
with --allow-fewer-locations, and its packs are staged for the second one
by that collection's own stage.  At the end no location is behind, the old
volume is out of service, and the newest discs of each location name only
snapshots and packs that the location's own discs hold.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.staging.data_disc_contents import PACK_LIST
from lcsas.staging.metadata import read_pack_list
from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]

SET = "alpha"
HOME, OFFSITE = "Home_Shelf", "Offsite"
COLLECTIONS = (
    f'[collections.home]\nlocation = "{HOME}"\nmedia_type = "TEST_TINY"\n'
    f'repos = ["{SET}"]\n'
    f'[collections.offsite]\nlocation = "{OFFSITE}"\n'
    f'media_type = "TEST_SMALL"\nmin_fill_pct = 50\nrepos = ["{SET}"]\n')


def _burned(ins: ScratchInstall, *locations: str) -> list[str]:
    """The labels of the newest burn session, its discs recorded at
    *locations* as read back after the burn."""
    [row] = ins.query("SELECT session_id FROM burn_sessions "
                      "ORDER BY julianday(created_at) DESC, rowid DESC LIMIT 1")
    for location in locations:
        ins.mark_burned(row["session_id"], location)
    with ins.orchestrator() as orch:
        orch._conn.execute(
            "UPDATE volume_copies SET last_verified_at = burn_date "
            "WHERE last_verified_at IS NULL")
        orch._conn.commit()
    return [r["label"] for r in ins.query(
        "SELECT v.label FROM session_volumes sv JOIN volumes v "
        "USING (volume_id) WHERE sv.session_id = ? ORDER BY v.label",
        row["session_id"])]


def _at(ins: ScratchInstall, location: str) -> dict[str, set[str]]:
    """label -> packs, of the volumes with a disc in service there."""
    found: dict[str, set[str]] = {}
    for r in ins.query(
            "SELECT v.label, p.sha256 FROM volume_copies vc "
            "JOIN volumes v USING (volume_id) "
            "JOIN volume_packs vp USING (volume_id) "
            "JOIN packs p USING (pack_id) "
            "WHERE vc.status = 'ACTIVE' AND vc.location = ?", location):
        found.setdefault(r["label"], set()).add(r["sha256"])
    return found


def test_the_recipe_for_a_volume_of_two_locations(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ins = ScratchInstall(tmp_path, repos=(SET,), locations=(HOME, OFFSITE),
                         extra_config=COLLECTIONS)
    ins.add_repos()
    # A volume burned for both locations, as before the collections.
    ins.backup(SET, "one.bin", 60_000)
    assert ins.lcsas("scan") == 0
    assert ins.lcsas("stage", "--collection", "home") == 0
    [old] = _burned(ins, HOME, OFFSITE)
    # A newer backup, at Home only: Offsite waits for a fuller disc.
    ins.backup(SET, "two.bin", 60_000)
    assert ins.lcsas("scan") == 0
    assert ins.lcsas("stage", "--collection", "home") == 0
    [newer] = _burned(ins, HOME)
    snapshots = ins.mirror_snapshots(SET)
    assert len(snapshots) == 2

    # --all leaves the volume of both locations out and names it.
    capsys.readouterr()
    assert ins.lcsas("consolidate", "--all", "--collection", "home") == 0
    got = capsys.readouterr()
    assert f"Source volumes: {newer}\n" in got.out
    assert f"{old} ({OFFSITE})" in got.err

    # For Offsite: the newer backup's packs are on Home's discs only, so
    # the new disc does not name that backup.
    assert ins.lcsas("consolidate", old, "--collection", "offsite",
                     "--execute", "--yes") == 0
    assert "--allow-fewer-locations', then for Home_Shelf 'lcsas stage " \
           "--collection home'" in capsys.readouterr().out
    [merged] = _burned(ins, OFFSITE)
    assert len(ins.disc_snapshots(merged, SET)) == 1

    # Home's own run is refused, with the way on.
    assert ins.lcsas("consolidate", old, "--collection", "home",
                     "--execute", "--yes") == 1
    assert "--allow-fewer-locations" in capsys.readouterr().err

    assert ins.lcsas("consolidate", "--deprecate", old,
                     "--allow-fewer-locations", "--yes") == 0
    assert ins.lcsas("stage", "--collection", "home") == 0
    [back] = _burned(ins, HOME)
    assert ins.lcsas("stage", "--collection", "offsite", "--partial") == 0
    [last] = _burned(ins, OFFSITE)

    [status] = ins.query("SELECT status FROM volumes WHERE label = ?", old)
    assert status["status"] == "DEPRECATED"
    every = {r["sha256"] for r in ins.query("SELECT sha256 FROM packs")}
    for location, newest in ((HOME, back), (OFFSITE, last)):
        discs = _at(ins, location)
        assert old not in discs
        assert set().union(*discs.values()) == every, location
        assert ins.disc_snapshots(newest, SET) == snapshots, location
    # The merged disc listed only packs, and discs, of its own location.
    for label, location in ((merged, OFFSITE), (back, HOME), (last, OFFSITE)):
        listed = read_pack_list(
            ins.disc_trees()[label] / "metadata" / ins.repo_id(SET)
            / PACK_LIST)
        assert listed.packs
        named = {lab for _size, on in listed.packs.values() for lab in on}
        assert named <= set(_at(ins, location)) | {old}, label
    capsys.readouterr()
    assert ins.lcsas("status") == 0
    got = capsys.readouterr()
    assert "is behind" not in got.out + got.err
