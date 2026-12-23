"""#959: a retired backup set is named on every later disc and on the
estate card, with the disc to start from.

A retired repository's metadata is not on discs staged after the
retirement (#442: only live repositories' metadata is copied, and the
mirror may be gone).  The newest disc and the estate card said nothing
about it, so an heir starting from the newest disc never learned the set
existed.  Owner decision (2026-11-23): say it, do not carry it.

Real rustic, real xorriso, every owner command through ``main()``.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path

import pytest

from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def test_retired_set_is_named_with_its_last_disc(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    inst = ScratchInstall(tmp_path / "x")
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    (last,) = inst.labels()

    # alpha's mirror is gone for good: retire it, drop it from the config.
    shutil.rmtree(inst.mirror("alpha"))
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("repo", "retire", "alpha") == 0
    sentence = re.compile(
        rf"alpha: retired after \d{{4}}-\d\d-\d\d\.  ?Its backups are on the "
        rf"discs up to {last}\.")
    assert sentence.search(" ".join(caplog.text.split())), caplog.text
    text = inst.config.read_text()
    inst.config.write_text(re.sub(r"\[repos\.alpha\]\n(?:[^\[\n].*\n)*", "", text))

    inst.backup("beta", "f2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    newest = inst.labels()[-1]
    assert newest != last
    tree = inst.disc_trees()[newest]
    for name in ("VOLUME_INFO.txt", "START_HERE.txt"):
        flat = " ".join((tree / name).read_text().split())
        assert sentence.search(flat), (name, flat)
        assert 'use that disc as the "newest data disc"' in flat, name
    info = json.loads((tree / "volume_info.json").read_text())
    assert info["retired_backup_sets"] == [
        {"name": "alpha", "last_label": last}], info

    caplog.clear()
    out = tmp_path / "estate.txt"
    assert inst.lcsas("estate", "card", "--output", str(out)) == 0
    flat = " ".join(out.read_text().split())
    assert sentence.search(flat), flat


def _set_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text().splitlines()
            if ln and not ln.startswith("#")]


def test_retired_sets_file_on_data_discs_and_the_meta_disc(tmp_path: Path) -> None:
    """#992: stage writes metadata/RETIRED_SETS.txt on every data disc,
    and the META disc build writes it on the META disc: one
    ``id|label|date|name`` line per retired set, which restore.sh and
    restore.bat read (a disc whose sets are all retired is then not
    another archive's)."""
    from lcsas.meta.builder import MetaVolumeBuilder

    inst = ScratchInstall(tmp_path / "x")
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    (first,) = inst.labels()
    # Before any retirement: the file is there, with no set in it.
    listing = inst.disc_trees()[first] / "metadata" / "RETIRED_SETS.txt"
    assert listing.is_file()
    assert listing.read_text().startswith("# RETIRED_SETS.txt")
    assert _set_lines(listing) == []
    alpha = inst.repo_id("alpha")

    shutil.rmtree(inst.mirror("alpha"))
    assert inst.lcsas("repo", "retire", "alpha") == 0
    text = inst.config.read_text()
    inst.config.write_text(re.sub(r"\[repos\.alpha\]\n(?:[^\[\n].*\n)*", "", text))
    inst.backup("beta", "f2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    newest = inst.labels()[-1]
    line = re.compile(rf"{re.escape(alpha)}\|{first}\|\d{{4}}-\d\d-\d\d\|alpha")
    lines = _set_lines(inst.disc_trees()[newest] / "metadata" / "RETIRED_SETS.txt")
    assert len(lines) == 1 and line.fullmatch(lines[0]), lines

    meta = tmp_path / "meta"
    MetaVolumeBuilder(meta, catalog_db_path=inst.db,
                      allow_no_dvdisaster_source=True).build()
    assert not (meta / "metadata" / alpha).exists()
    lines = _set_lines(meta / "metadata" / "RETIRED_SETS.txt")
    assert len(lines) == 1 and line.fullmatch(lines[0]), lines


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_retired_set_kept_at_locations_with_different_discs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1018: the set's highest-numbered volume was staged for one location
    only (``stage --for-location Offsite_B``): its one disc is kept there.
    The heir at Home_Shelf or Offsite_A holds only the first volume, so
    `repo retire`, the estate card and every later disc name each
    location's own disc, not the one Offsite_B holds."""
    inst = ScratchInstall(tmp_path / "x", locations=("Home_Shelf", "Offsite_A"))
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    first_session = inst.sessions()[-1]
    inst.mark_burned(first_session, "Home_Shelf")
    inst.mark_burned(first_session, "Offsite_A")
    (first,) = inst.labels()
    assert inst.lcsas("location", "add", "Offsite_B") == 0
    assert inst.lcsas("stage", "--for-location", "Offsite_B") == 0
    inst.mark_burned(inst.sessions()[-1], "Offsite_B")
    (second,) = (lab for lab in inst.labels() if lab != first)

    shutil.rmtree(inst.mirror("alpha"))
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("repo", "retire", "alpha") == 0
    (date,) = re.findall(r"alpha: retired after (\d{4}-\d\d-\d\d)\.",
                         caplog.text)
    sentence = _flat(
        f"alpha: retired after {date}.  Its backups are on the discs up to "
        f"{second} at Offsite_B, and up to {first} at Home_Shelf and "
        "Offsite_A.  To restore it, use the highest-numbered of those discs "
        'that you have as the "newest data disc".')
    assert sentence in _flat(caplog.text), caplog.text
    text = inst.config.read_text()
    inst.config.write_text(re.sub(r"\[repos\.alpha\]\n(?:[^\[\n].*\n)*", "", text))

    inst.backup("beta", "f2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    newest = inst.labels()[-1]
    assert newest not in (first, second)
    tree = inst.disc_trees()[newest]
    for name in ("VOLUME_INFO.txt", "START_HERE.txt"):
        assert sentence in _flat((tree / name).read_text()), name
    # The restore scripts' field keeps one label, the highest (#992).
    lines = _set_lines(tree / "metadata" / "RETIRED_SETS.txt")
    assert lines == [f"{inst.repo_id('alpha')}|{second}|{date}|alpha"], lines

    out = tmp_path / "estate.txt"
    assert inst.lcsas("estate", "card", "--output", str(out)) == 0
    assert sentence in _flat(out.read_text()), out.read_text()


# -- #1020: a stage never burns a retired repository again ------------------

_RULE = "a stage never burns a retired repository again"


def _drop_table(inst: ScratchInstall, name: str) -> None:
    text = inst.config.read_text()
    inst.config.write_text(
        re.sub(rf"\[repos\.{name}\]\n(?:[^\[\n].*\n)*", "", text))


def _retired_at_two_locations(
    root: Path, *, mirror_gone: bool = False, keep_table: bool = False,
) -> tuple[ScratchInstall, str, str]:
    """alpha and beta burned on disc 0001, kept at Home_Shelf and
    Offsite_A; then alpha retired as `repo retire` says (its table
    removed unless *keep_table*).  Returns the install, the disc and the
    config text from before the retirement."""
    inst = ScratchInstall(root, locations=("Home_Shelf", "Offsite_A"))
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    session = inst.sessions()[-1]
    inst.mark_burned(session, "Home_Shelf")
    inst.mark_burned(session, "Offsite_A")
    (first,) = inst.labels()
    original = inst.config.read_text()
    if mirror_gone:
        shutil.rmtree(inst.mirror("alpha"))
    assert inst.lcsas("repo", "retire", "alpha") == 0
    if not keep_table:
        _drop_table(inst, "alpha")
    return inst, first, original


def _mirror_line(inst: ScratchInstall, where: str, *, gone: bool,
                 table: str = "put back") -> str:
    if gone:
        return "Its mirror is gone, so no new disc of it can be made."
    return (f"Its mirror is still at {inst.mirror('alpha')}. To give {where} "
            f"a disc of it, {table} its [repos.alpha] table (with its "
            "password_file), run 'lcsas repo activate alpha', run this stage "
            "again and burn it, then run 'lcsas repo retire alpha' and remove "
            "the table.")


def _packs_by_set(inst: ScratchInstall, label: str) -> dict[str, int]:
    return {str(r[0]): int(r[1]) for r in inst.query(
        """SELECT r.name, COUNT(*) FROM volume_packs vp
           JOIN volumes v ON v.volume_id = vp.volume_id
           JOIN packs p ON p.pack_id = vp.pack_id
           JOIN repositories r ON r.repo_id = p.repo_id
           WHERE v.label = ? GROUP BY r.name""", label)}


@pytest.mark.parametrize(("mirror_gone", "keep_table"), [
    (False, False), (True, False), (False, True),
], ids=["mirror-kept", "mirror-gone", "mirror-and-table-kept"])
def test_stage_for_a_new_location_leaves_the_retired_set_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    mirror_gone: bool, keep_table: bool,
) -> None:
    """#1020: `stage --for-location` for a location added after a
    retirement ended in "Unexpected error: repo 'alpha': no password_file
    configured" (the retired set's packs were in the plan), and its dry
    run said OK.  Now both plan the live repositories only and say why."""
    inst, first, _ = _retired_at_two_locations(
        tmp_path / "x", mirror_gone=mirror_gone, keep_table=keep_table)
    assert inst.lcsas("location", "add", "Offsite_B") == 0
    not_staging = (
        "Not staging 2 pack(s) of retired repository 'alpha' for Offsite_B: "
        f"{_RULE}. Its packs stay on the discs up to {first} at Home_Shelf "
        "and Offsite_A.")
    mirror = _mirror_line(inst, "Offsite_B", gone=mirror_gone,
                          table="keep" if keep_table else "put back")

    for argv in (("--dry-run",), ()):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rc = inst.lcsas("stage", "--for-location", "Offsite_B", *argv)
        flat = _flat(caplog.text)
        assert "Unexpected error" not in flat, flat
        assert rc == 0, flat
        assert not_staging in flat, flat
        assert mirror in flat, flat
        if argv:
            assert "Volume 1: 2 packs" in flat, flat
    (second,) = (lab for lab in inst.labels() if lab != first)
    assert _packs_by_set(inst, second) == {"beta": 2}

    # The disc names where the set's discs are, and never what is absent.
    # #1029 item 6: Offsite_B's own disc does not tell its reader to
    # "use that disc", which Offsite_B lacks.
    tree = inst.disc_trees()[second]
    at = f"up to {first} at Home_Shelf and Offsite_A."
    for name in ("VOLUME_INFO.txt", "START_HERE.txt"):
        flat = _flat((tree / name).read_text())
        assert at in flat, (name, flat)
        assert "There is no disc of it" not in flat, name
        assert (f'{at} To restore it, get that disc and use it as the '
                '"newest data disc".') in flat, (name, flat)
        assert "use that disc" not in flat, name
    lines = _set_lines(tree / "metadata" / "RETIRED_SETS.txt")
    assert len(lines) == 1 and re.fullmatch(
        rf"{re.escape(inst.repo_id('alpha'))}\|{first}\|\d{{4}}-\d\d-\d\d"
        r"\|alpha", lines[0]), lines

    # Burned at Offsite_B: the card says Offsite_B has no disc of it, and
    # `location list` says so without changing its counts.
    inst.mark_burned(inst.sessions()[-1], "Offsite_B")
    out = tmp_path / "estate.txt"
    assert inst.lcsas("estate", "card", "--output", str(out)) == 0
    card = _flat(out.read_text())
    assert (f'{at} To restore it, use that disc as the "newest data disc". '
            "There is no disc of it at Offsite_B.") in card, card
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("location", "list") == 0
    flat = _flat(caplog.text)
    # #1318: the retired set's packs are counted apart: no stage burns
    # them again, so Offsite_B is not "2 packs behind" for good.
    assert "Offsite_B 1 volumes, 2 packs, 2 packs behind" not in flat, flat
    assert re.search(r"Offsite_B 1 volumes, 2 packs, (all current|holds "
                     r"every burned pack), lacks 2 of a retired set",
                     flat), flat
    assert ("Retired repository 'alpha' has no disc at Offsite_B; its discs "
            "are at Home_Shelf and Offsite_A. A stage never burns a retired "
            "repository again.") in flat, flat


def test_escape_route_gives_a_location_a_disc_of_a_retired_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1020: the route the messages print (put the table back, `repo
    activate`, stage, burn, `repo retire`) gives Offsite_B a disc of the
    set; the card then names it, and says nothing about a missing disc."""
    inst, first, original = _retired_at_two_locations(tmp_path / "x")
    assert inst.lcsas("location", "add", "Offsite_B") == 0
    assert inst.lcsas("stage", "--for-location", "Offsite_B") == 0
    inst.mark_burned(inst.sessions()[-1], "Offsite_B")
    (second,) = (lab for lab in inst.labels() if lab != first)

    inst.config.write_text(original)
    assert inst.lcsas("repo", "activate", "alpha") == 0
    caplog.clear()
    # The format check's result is a --verbose line since #1009.
    with caplog.at_level(logging.DEBUG, logger="lcsas"):
        assert inst.lcsas("--verbose", "stage", "--for-location",
                          "Offsite_B") == 0
    assert (f"format preflight OK for {inst.mirror('alpha')}: config "
            "version") in caplog.text, caplog.text
    inst.mark_burned(inst.sessions()[-1], "Offsite_B")
    third = inst.labels()[-1]
    assert _packs_by_set(inst, third) == {"alpha": 2}
    assert inst.lcsas("repo", "retire", "alpha") == 0
    _drop_table(inst, "alpha")

    out = tmp_path / "estate.txt"
    assert inst.lcsas("estate", "card", "--output", str(out)) == 0
    card = _flat(out.read_text())
    assert (f"up to {third} at Offsite_B, and up to {first} at Home_Shelf "
            "and Offsite_A.") in card, card
    assert "There is no disc of it" not in card, card
    # Disc 0002's own text named the discs at Home_Shelf and Offsite_A:
    # still true.
    flat = _flat((inst.disc_trees()[second] / "VOLUME_INFO.txt").read_text())
    assert f"up to {first} at Home_Shelf and Offsite_A." in flat, flat


def test_a_lost_disc_is_replaced_with_the_live_repositories_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1020: the disc of 0001 at Home_Shelf is lost; Offsite_A still
    has one.  The replacement carries beta only; a second stage for
    Home_Shelf then has nothing to do and says why."""
    inst, first, _ = _retired_at_two_locations(tmp_path / "x")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("disc", "destroy", "--lost", "--yes", first,
                          "Home_Shelf") == 0
    flat = _flat(caplog.text)
    assert "Home_Shelf now lacks 4 pack(s) that discs elsewhere hold." in flat
    assert ("That stage does not burn retired repository 'alpha' again: 2 "
            "of those pack(s) are its, and they stay on the discs up to "
            f"{first} at Offsite_A.") in flat, flat

    assert inst.lcsas("stage", "--for-location", "Home_Shelf") == 0
    inst.mark_burned(inst.sessions()[-1], "Home_Shelf")
    assert _packs_by_set(inst, inst.labels()[-1]) == {"beta": 2}

    # #1003: a changed password is still reported on the empty stage.
    (old,) = {p.name for p in (inst.mirror("beta") / "keys").iterdir()}
    new_file = inst.root / "tmp" / "new.key"
    new_file.write_text("scratch-password-beta-changed\n")
    inst.rustic("beta", "key", "add", "--new-password-file", str(new_file))
    inst.key("beta").write_text("scratch-password-beta-changed\n")
    inst.rustic("beta", "key", "remove", old)

    before = inst.snapshot()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--for-location", "Home_Shelf") == 1
    flat = _flat(caplog.text)
    assert ("No packs need staging for Home_Shelf: the only packs it lacks "
            "are those of retired repository 'alpha', which a stage never "
            "burns again.") in flat, flat
    assert "The password of 'beta' changed since it was registered" in flat
    assert inst.snapshot() == before


@pytest.mark.parametrize("mirror_gone", [False, True],
                         ids=["mirror-kept", "mirror-gone"])
def test_the_last_disc_of_a_retired_set_is_lost(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, mirror_gone: bool,
) -> None:
    """#1020: every disc of 0001 is lost, so alpha's packs are on no disc
    in service.  While its mirror is there a stage refuses (the owner can
    still burn them); once it is gone the stage goes on and warns."""
    inst, first, _ = _retired_at_two_locations(
        tmp_path / "x", mirror_gone=mirror_gone)
    assert inst.lcsas("disc", "destroy", "--lost", "--yes", first, "Home_Shelf") == 0
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("disc", "destroy", "--lost", "--yes", first,
                          "Offsite_A") == 0
    flat = _flat(caplog.text)
    assert ("WARNING: 2 pack(s) of retired repository 'alpha' are now on no "
            "disc in service.") in flat, flat
    # Only beta's packs are burned again by the next stage.
    assert "repository beta: 2 pack(s)" in flat, flat
    assert "repository alpha:" not in flat, flat
    if mirror_gone:
        assert "Its mirror is gone, so no new disc of it can be made." in flat
    else:
        assert (f"Its mirror is still at {inst.mirror('alpha')}. To give a "
                "location a disc of it,") in flat, flat

    if mirror_gone:
        warning = ("WARNING: 2 pack(s) of retired repository 'alpha' are on "
                   "no disc in service, and its mirror is gone, so they "
                   "cannot be burned again. Backups that need them cannot be "
                   "fully restored.")
        for argv, want in ((("--dry-run",), 0), ((), 0),
                           (("--for-location", "Home_Shelf"), 1)):
            caplog.clear()
            with caplog.at_level(logging.INFO):
                rc = inst.lcsas("stage", *argv)
            flat = _flat(caplog.text)
            assert "Unexpected error" not in flat, flat
            assert rc == want, (argv, flat)
            assert warning in flat, flat
            if argv == ():
                assert _packs_by_set(inst, inst.labels()[-1]) == {"beta": 2}
                inst.mark_burned(inst.sessions()[-1], "Home_Shelf")
        assert ("No packs need staging for Home_Shelf: the only packs it "
                "lacks are those of retired repository 'alpha', which a "
                "stage never burns again.") in flat, flat
        return

    for argv in (("--dry-run",), ("--for-location", "Home_Shelf"), ()):
        before = inst.snapshot()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rc = inst.lcsas("stage", *argv)
        flat = _flat(caplog.text)
        assert "Unexpected error" not in flat, flat
        assert rc == 1, (argv, flat)
        loc = " --for-location Home_Shelf" if "Home_Shelf" in argv else ""
        assert (
            "Repository 'alpha' is retired, and 2 of its pack(s) are on no "
            "disc in service. A stage never burns a retired repository, so "
            "they are not staged. Its mirror is still at "
            f"{inst.mirror('alpha')}. To burn them, put back its "
            "[repos.alpha] table (with its password_file), run 'lcsas repo "
            f"activate alpha', run 'lcsas stage{loc}' and burn, then run "
            "'lcsas repo retire alpha' and remove the table. To stage your "
            f"other repositories now, run: lcsas stage{loc} --repo beta"
        ) in flat, flat
        assert inst.snapshot() == before
    assert inst.lcsas("stage", "--repo", "beta") == 0
    assert _packs_by_set(inst, inst.labels()[-1]) == {"beta": 2}


@pytest.mark.parametrize("argv", [
    (), ("--for-location", "Offsite_A"), ("--dry-run",),
], ids=["plain", "for-location", "dry-run"])
def test_stage_repo_names_a_retired_repository(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, argv: tuple[str, ...],
) -> None:
    inst, _first, _ = _retired_at_two_locations(tmp_path / "x")
    before = inst.snapshot()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("stage", "--repo", "alpha", *argv) == 1
    flat = _flat(caplog.text)
    assert (f"Repository 'alpha' is retired: {_RULE}. Its mirror is still "
            f"at {inst.mirror('alpha')}.") in flat, flat
    assert "Unexpected error" not in flat, flat
    assert inst.snapshot() == before


def test_repo_retire_says_what_a_location_lacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """#1020: retiring a repository that a location lacks packs of, or
    whose packs are on no disc, says so before the owner deletes its
    mirror; a fully covered one says nothing more."""
    inst = ScratchInstall(tmp_path / "x", locations=("Home_Shelf", "Offsite_A"))
    for name in inst.repos:
        inst.backup(name, "f1.bin")
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    session = inst.sessions()[-1]
    inst.mark_burned(session, "Home_Shelf")
    inst.mark_burned(session, "Offsite_A")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("repo", "retire", "beta") == 0
    assert "Before you delete its mirror" not in caplog.text
    assert inst.lcsas("repo", "activate", "beta") == 0

    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1], "Home_Shelf")
    lacks = len(inst.query(
        """SELECT 1 FROM volume_packs vp
           JOIN volumes v ON v.volume_id = vp.volume_id
           WHERE v.label = ?""", inst.labels()[-1]))
    inst.backup("alpha", "f3.bin")
    assert inst.lcsas("scan") == 0
    unburned = len(inst.query(
        """SELECT 1 FROM packs p JOIN repositories r ON r.repo_id = p.repo_id
           WHERE r.name = 'alpha' AND NOT EXISTS (
               SELECT 1 FROM volume_packs vp WHERE vp.pack_id = p.pack_id)"""))
    assert lacks and unburned
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert inst.lcsas("repo", "retire", "alpha") == 0
    assert (
        f"Before you delete its mirror: Offsite_A lacks {lacks} of its "
        f"pack(s); {unburned} are on no disc. A stage never burns a retired "
        "repository again, so burn them now: run 'lcsas repo activate "
        "alpha', then 'lcsas stage --for-location Offsite_A' and 'lcsas "
        "stage', burn, then 'lcsas repo retire alpha' again."
    ) in _flat(caplog.text), caplog.text
