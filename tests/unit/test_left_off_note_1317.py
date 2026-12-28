"""#1317: a data disc says what its list of backups leaves out.

A stage for a location lists on its discs only the backups that the
discs kept at that location hold in full (#1292).  While the location
is behind, its newest disc, which can be the highest-numbered disc of
the whole archive, lists an older backup than the mirror held, and
nothing on the disc said so: the restore ended "Restore complete".

The stage now writes, for each such backup set, two more lines in the
set's marker (``LCSAS_BACKUP_SET.txt``), which restore.sh and
restore.bat read with no password::

    left_off=<N>
    left_off_newest=<YYYY-MM-DD HH:MM>

and one sentence in VOLUME_INFO.txt (``backups_left_off`` in
volume_info.json).  N counts only backups NEWER than every backup the
disc lists: a prune can leave an older one off, and "N newer backups"
must be true.  With nothing newer left off, every file is byte for byte
what it was.

Also here: the page sentences of the same issue (items 6, 8 and 9).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig
from lcsas.db.models import Volume
from lcsas.exceptions import StagingError
from lcsas.packs.snapshot_coverage import (
    NewerLeftOff,
    SnapshotCoverage,
    newer_left_off,
)
from lcsas.staging.metadata import (
    HolographicInjector,
    LeftOffNote,
    left_off_text,
    render_volume_info_txt,
)
from lcsas.staging.repo_marker import (
    MARKER_FILENAME,
    RepoMarker,
    parse_repo_marker,
    render_repo_marker,
    write_repo_marker,
)
from tests.unit.test_stage_full_copy_1292 import (
    ALL,
    BANK,
    FIRST,
    LAST,
    OLD,
    _disc_snapshots,
    _env,
)

#: The four snapshots of the #1292 harness, oldest first.
TIMES = {
    OLD: "2026-12-01T08:00:00+01:00",
    FIRST: "2026-12-05T09:30:00+01:00",
    LAST: "2026-12-19T10:15:00+01:00",
    ALL: "2026-12-20T14:02:00+01:00",
}


def _flat(text: str) -> str:
    return " ".join(text.split())


# -- newer_left_off ----------------------------------------------------------


def test_nothing_left_off_is_no_note() -> None:
    needs = {OLD: frozenset(), FIRST: frozenset({"p1"})}
    assert newer_left_off(needs, {"p1"}, TIMES) is None


def test_the_newer_backups_left_off_are_counted() -> None:
    """LAST and ALL need a pack the location's discs do not hold: both
    are newer than FIRST, the newest backup listed."""
    needs = {OLD: frozenset(), FIRST: frozenset({"p1"}),
             LAST: frozenset({"p3"}), ALL: frozenset({"p1", "p3"})}
    assert newer_left_off(needs, {"p1"}, TIMES) == NewerLeftOff(
        count=2, newest="2026-12-20 14:02")


def test_an_older_backup_left_off_is_not_counted() -> None:
    """Only OLD is left off (a prune took its pack off the mirror, say):
    the disc still lists the newest backup, so it says nothing."""
    needs = {OLD: frozenset({"gone"}), FIRST: frozenset(),
             ALL: frozenset({"p1"})}
    assert newer_left_off(needs, {"p1"}, TIMES) is None


def test_only_the_backups_newer_than_the_list_count() -> None:
    needs = {OLD: frozenset({"gone"}), FIRST: frozenset(),
             LAST: frozenset({"p3"}), ALL: frozenset({"p3"})}
    assert newer_left_off(needs, set(), TIMES) == NewerLeftOff(
        count=2, newest="2026-12-20 14:02")


def test_a_disc_that_lists_none_counts_every_backup_left_off() -> None:
    needs = {sid: frozenset({"p"}) for sid in TIMES}
    assert newer_left_off(needs, set(), TIMES) == NewerLeftOff(
        count=4, newest="2026-12-20 14:02")


def test_a_date_of_another_form_is_left_out() -> None:
    """The marker line is read by two scripts: a date they could not
    show as it is does not go in."""
    needs = {FIRST: frozenset({"p"})}
    assert newer_left_off(needs, set(), {FIRST: "yesterday"}) == NewerLeftOff(
        count=1, newest="")
    assert newer_left_off(needs, set(), {}) == NewerLeftOff(
        count=1, newest="")


# -- the marker --------------------------------------------------------------


def test_a_marker_with_nothing_left_off_is_what_it_was() -> None:
    plain = render_repo_marker(RepoMarker(repo_id="family", name="Family"))
    assert "left_off" not in plain
    assert plain == render_repo_marker(RepoMarker(
        repo_id="family", name="Family", left_off=0, left_off_newest=""))


def test_the_marker_carries_the_count_and_the_date() -> None:
    plain = render_repo_marker(RepoMarker(repo_id="family", name="Family"))
    text = render_repo_marker(RepoMarker(
        repo_id="family", name="Family", left_off=3,
        left_off_newest="2026-12-20 14:02"))
    # The lines are added at the end: the rest is what it was.
    assert text == plain + "left_off=3\nleft_off_newest=2026-12-20 14:02\n"
    fields = parse_repo_marker(text)
    assert fields["left_off"] == "3"
    assert fields["left_off_newest"] == "2026-12-20 14:02"
    assert fields["id"] == "family"


def test_the_marker_without_a_date_has_no_date_line() -> None:
    text = render_repo_marker(RepoMarker(
        repo_id="family", name="Family", left_off=1))
    assert text.endswith("left_off=1\n")
    assert "left_off_newest" not in text


def test_no_marker_key_starts_with_n() -> None:
    """restore.bat reads the marker with ``for /f "eol=n"`` (it skips
    the ``name=`` line, which can hold characters cmd would act on), so
    a key that starts with "n" would never be read there."""
    text = render_repo_marker(RepoMarker(
        repo_id="family", name="Family", left_off=2,
        left_off_newest="2026-12-20 14:02"))
    keys = [line.split("=", 1)[0] for line in text.splitlines()
            if "=" in line and not line.startswith("#")]
    assert [k for k in keys if k.startswith("n")] == ["name", "name_cmd"]
    assert "left_off" in keys and "left_off_newest" in keys


@pytest.mark.parametrize(("count", "newest"), [
    (-1, ""),
    (3, "20 December 2026"),
    (3, "2026-12-20 14:02\nid=other"),
    (0, "2026-12-20 14:02"),
])
def test_a_marker_refuses_what_the_scripts_could_not_read(
    count: int, newest: str,
) -> None:
    with pytest.raises(ValueError):
        RepoMarker(repo_id="family", name="Family", left_off=count,
                   left_off_newest=newest)


# -- VOLUME_INFO.txt and volume_info.json ------------------------------------


def _volume() -> Volume:
    return Volume(
        volume_id=1, label="FAM_BD25_2026_0005", uuid="u", media_type="BD25",
        capacity_bytes=1, used_bytes=0, location="bank box",
        status="STAGING", created_at="2026-12-21T00:00:00+00:00",
        closed_at=None, verified_at=None)


def test_the_page_sentence_is_a_fact_about_when_the_disc_was_made() -> None:
    note = LeftOffNote(repo_id="family", name="family photos", count=3,
                       newest="2026-12-20 14:02", location="bank box")
    text = left_off_text([note])
    assert _flat(text) == (
        "When this disc was made, 3 newer backups of 'family photos', the "
        "newest of 2026-12-20 14:02, were not yet on the discs kept at "
        "bank box. This disc does not list them. The discs kept at another "
        "location, or a later disc, may hold them.")
    assert max(len(line) for line in text.splitlines()) <= 66


def test_the_page_sentence_for_one_backup_and_for_no_date() -> None:
    one = LeftOffNote(repo_id="docs", name="documents", count=1,
                      newest="2026-12-19 09:00", location="bank box")
    assert _flat(left_off_text([one])) == (
        "When this disc was made, 1 newer backup of 'documents', of "
        "2026-12-19 09:00, was not yet on the discs kept at bank box. "
        "This disc does not list it. The discs kept at another location, "
        "or a later disc, may hold it.")
    undated = LeftOffNote(repo_id="docs", name="documents", count=2,
                          newest="", location="bank box")
    assert _flat(left_off_text([undated])).startswith(
        "When this disc was made, 2 newer backups of 'documents' were not "
        "yet on the discs kept at bank box.")


def test_volume_info_says_it_once_for_each_set_and_only_then() -> None:
    plain = render_volume_info_txt(_volume())
    assert "When this disc was made" not in plain
    assert plain == render_volume_info_txt(_volume(), left_off=())
    notes = [
        LeftOffNote(repo_id="photos", name="photos", count=2,
                    newest="2026-12-20 14:02", location="bank box"),
        LeftOffNote(repo_id="docs", name="documents", count=1,
                    newest="2026-12-19 09:00", location="bank box"),
    ]
    text = render_volume_info_txt(_volume(), left_off=notes)
    assert text.count("When this disc was made") == 2
    assert _flat(text).index("backup of 'documents'") \
        < _flat(text).index("backups of 'photos'")
    assert max(len(line) for line in text.splitlines()) <= 72
    # Everything else on the page is what it was.
    assert text.replace(left_off_text(notes), "") == plain


def test_volume_info_names_a_lower_numbered_disc_of_the_same_location(
) -> None:
    """Item 8 (#1317): with one location, or a disc that lists none
    while an older disc of the same location does, "another location"
    alone was no step to take."""
    flat = _flat(render_volume_info_txt(_volume()))
    assert ("start again with the highest-numbered disc kept at another "
            "location, or a lower-numbered disc kept at the same location."
            ) in flat


def test_volume_info_json_carries_the_note_only_when_there_is_one(
    tmp_path: Path,
) -> None:
    plain_root = tmp_path / "plain"
    plain_root.mkdir()
    HolographicInjector(plain_root).write_volume_info(_volume())
    plain = json.loads((plain_root / "volume_info.json").read_text())
    assert "backups_left_off" not in plain

    root = tmp_path / "behind"
    root.mkdir()
    HolographicInjector(root).write_volume_info(_volume(), left_off=[
        LeftOffNote(repo_id="family", name="family photos", count=3,
                    newest="2026-12-20 14:02", location="bank box")])
    info = json.loads((root / "volume_info.json").read_text())
    assert info["backups_left_off"] == [{
        "repo_id": "family", "name": "family photos", "count": 3,
        "newest": "2026-12-20 14:02", "location": "bank box"}]
    # The keys the readers fetch are where they were.
    assert {k: v for k, v in info.items() if k != "backups_left_off"} == plain
    assert "When this disc was made, 3 newer backups" in _flat(
        (root / "VOLUME_INFO.txt").read_text(encoding="utf-8"))


# -- the stage ---------------------------------------------------------------


def _dated_coverage(monkeypatch, order: list[str]) -> None:
    """The #1292 harness's walk, with a date of its own for each
    snapshot (its own gives them all one date)."""
    def _coverage(mirror, password_file, held):
        need = {OLD: frozenset(), FIRST: frozenset(order[:1]),
                LAST: frozenset(order[-1:]), ALL: frozenset(order)}
        cov = SnapshotCoverage()
        for sid, packs in need.items():
            cov.missing[sid] = frozenset(packs - held)
            cov.times[sid] = TIMES[sid]
        return cov

    monkeypatch.setattr("lcsas.burn.orchestrator.snapshot_coverage",
                        _coverage)


def _marker(tree: Path, repo_id: str = "family") -> str:
    return (tree / "metadata" / repo_id / MARKER_FILENAME).read_text(
        encoding="utf-8")


def test_a_stage_for_a_location_that_is_behind_writes_the_note(
    tmp_path, monkeypatch,
) -> None:
    """Every pack is on the home discs.  The bank stage holds back its
    last volume (min fill), so the bank discs list OLD and FIRST and
    leave LAST and ALL off: each bank disc says so, in the marker, in
    VOLUME_INFO.txt and in volume_info.json."""
    orch, _conn, order, _home = _env(tmp_path, monkeypatch, home_burned=3)
    _dated_coverage(monkeypatch, order)
    result = orch.stage(for_location=BANK, min_fill_pct=99.0)
    trees = [m.staging_path for m in result.manifests]
    assert len(trees) == 2
    for tree in trees:
        assert _disc_snapshots(tree) == {OLD, FIRST}
        fields = parse_repo_marker(_marker(tree))
        assert fields["left_off"] == "2"
        assert fields["left_off_newest"] == "2026-12-20 14:02"
        page = _flat((tree / "VOLUME_INFO.txt").read_text(encoding="utf-8"))
        assert ("When this disc was made, 2 newer backups of "
                f"'{fields['name']}', the newest of 2026-12-20 14:02, were "
                f"not yet on the discs kept at {BANK}.") in page
        info = json.loads((tree / "volume_info.json").read_text())
        assert info["backups_left_off"] == [{
            "repo_id": "family", "name": fields["name"], "count": 2,
            "newest": "2026-12-20 14:02", "location": BANK}]


def test_a_stage_for_a_location_that_is_up_to_date_writes_nothing(
    tmp_path, monkeypatch,
) -> None:
    """The bank stage takes every pack: its discs list every backup, so
    no marker gains a line and no page a sentence."""
    orch, _conn, order, _home = _env(tmp_path, monkeypatch, home_burned=3)
    _dated_coverage(monkeypatch, order)
    result = orch.stage(for_location=BANK)
    trees = [m.staging_path for m in result.manifests]
    assert len(trees) == 3
    for tree in trees:
        assert _disc_snapshots(tree) == {OLD, FIRST, LAST, ALL}
        assert "left_off" not in _marker(tree)
        assert "When this disc was made" not in (
            tree / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert "backups_left_off" not in json.loads(
            (tree / "volume_info.json").read_text())


def test_a_stage_with_no_location_writes_nothing(
    tmp_path, monkeypatch,
) -> None:
    """With no location the #657 filter counts every disc of the
    archive, as before #1292: these discs are not one location's list,
    and say nothing."""
    orch, _conn, order, _home = _env(tmp_path, monkeypatch, home_burned=1)
    _dated_coverage(monkeypatch, order)
    result = orch.stage(max_volumes=1)
    [manifest] = result.manifests
    assert ALL not in _disc_snapshots(manifest.staging_path)
    for tree in [manifest.staging_path]:
        assert "left_off" not in _marker(tree)
        assert "When this disc was made" not in (
            tree / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert "backups_left_off" not in json.loads(
            (tree / "volume_info.json").read_text())


# -- a volume kept from a stage that stopped part-way (review V1) ------------


def _written(root: Path) -> list[bytes]:
    return [(root / name).read_bytes() for name in (
        "volume_info.json", "VOLUME_INFO.txt",
        f"metadata/family/{MARKER_FILENAME}")]


def _tree(root: Path, notes: list[LeftOffNote]) -> Path:
    """A staging tree's three files that carry the notes, as a stage
    writes them."""
    by_id = {n.repo_id: n for n in notes}
    note = by_id.get("family")
    (root / "metadata" / "family").mkdir(parents=True)
    write_repo_marker(root / "metadata" / "family", RepoMarker(
        repo_id="family", name="family photos",
        left_off=note.count if note else 0,
        left_off_newest=note.newest if note else ""))
    HolographicInjector(root).write_volume_info(
        _volume(), repo_names={"family": "family photos"}, left_off=notes)
    return root


@pytest.mark.parametrize("before, after", [
    (0, 3), (3, 5), (3, 0), (3, 3), (0, 0)])
def test_rewriting_the_notes_gives_what_a_stage_would_have_written(
    tmp_path: Path, before: int, after: int,
) -> None:
    """The marker, VOLUME_INFO.txt and volume_info.json of a kept tree,
    brought to another count: byte for byte what a stage with that count
    writes, whatever they said before."""
    def notes(count: int) -> list[LeftOffNote]:
        if not count:
            return []
        return [LeftOffNote(repo_id="family", name="family photos",
                            count=count, newest=f"2026-12-2{count} 14:02",
                            location="bank box")]

    tree = _tree(tmp_path / "kept", notes(before))
    injector = HolographicInjector(tree)
    assert injector.left_off_notes() == notes(before)
    injector.rewrite_left_off(notes(after))
    assert _written(tree) == _written(_tree(tmp_path / "fresh", notes(after)))
    assert injector.left_off_notes() == notes(after)


def test_a_page_that_is_not_as_written_is_refused(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "kept", [])
    (tree / "VOLUME_INFO.txt").write_text("another page\n", encoding="utf-8")
    with pytest.raises(StagingError, match="not as it was written"):
        HolographicInjector(tree).rewrite_left_off([])


def _fail_the_second_mastering(orch, nth: int = 2) -> None:
    real = orch._xorriso.create_iso.side_effect
    calls = {"n": 0}

    def _create_iso(source_dir, output_iso, volume_label, **kwargs):
        calls["n"] += 1
        if calls["n"] == nth:
            raise RuntimeError("xorriso failed")
        return real(source_dir, output_iso, volume_label, **kwargs)

    orch._xorriso.create_iso.side_effect = _create_iso


def _kept_trees(orch, conn) -> list[Path]:
    """The staging trees of the volumes the session keeps (the catalog
    says which: the failed volume's tree may still be on disk)."""
    session_dir = next(p for p in orch._config.staging_path.iterdir()
                       if p.is_dir())
    return [session_dir / str(row[0]) for row in conn.execute(
        "SELECT v.label FROM session_volumes sv JOIN volumes v "
        "USING (volume_id) ORDER BY v.label")]


def test_a_kept_volume_of_a_failed_stage_says_what_its_list_leaves_out(
    tmp_path, monkeypatch,
) -> None:
    """Every pack is on the home discs, and the bank stage plans all
    three volumes: its discs would list every backup and say nothing.
    The second volume fails.  The kept first volume's list is cut to
    OLD and FIRST (#813), so it now leaves LAST and ALL out: its marker,
    VOLUME_INFO.txt and volume_info.json say so, as a stage that had
    planned only that volume would have written them."""
    orch, conn, order, _home = _env(tmp_path, monkeypatch, home_burned=3)
    _dated_coverage(monkeypatch, order)
    _fail_the_second_mastering(orch)
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage(for_location=BANK)
    [tree] = _kept_trees(orch, conn)
    assert _disc_snapshots(tree) == {OLD, FIRST}
    fields = parse_repo_marker(_marker(tree))
    assert fields["left_off"] == "2"
    assert fields["left_off_newest"] == "2026-12-20 14:02"
    page = _flat((tree / "VOLUME_INFO.txt").read_text(encoding="utf-8"))
    assert ("When this disc was made, 2 newer backups of "
            f"'{fields['name']}', the newest of 2026-12-20 14:02, were "
            f"not yet on the discs kept at {BANK}.") in page
    info = json.loads((tree / "volume_info.json").read_text())
    assert info["backups_left_off"] == [{
        "repo_id": "family", "name": fields["name"], "count": 2,
        "newest": "2026-12-20 14:02", "location": BANK}]
    # Mastered again after the three files changed (the third call).
    assert orch._xorriso.create_iso.call_count == 3


def test_a_kept_volume_of_a_failed_stage_with_no_location_says_nothing(
    tmp_path, monkeypatch,
) -> None:
    """With no location the discs are not one location's list (#1292):
    the kept volume's list is cut all the same, and nothing is added."""
    orch, conn, order, _home = _env(tmp_path, monkeypatch)
    _dated_coverage(monkeypatch, order)
    _fail_the_second_mastering(orch)
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    [tree] = _kept_trees(orch, conn)
    assert _disc_snapshots(tree) == {OLD, FIRST}
    assert "left_off" not in _marker(tree)
    assert "When this disc was made" not in (
        tree / "VOLUME_INFO.txt").read_text(encoding="utf-8")
    assert "backups_left_off" not in json.loads(
        (tree / "volume_info.json").read_text())


def test_a_kept_volume_says_its_place_in_the_session_as_it_ended(
    tmp_path, monkeypatch,
) -> None:
    """Three volumes planned, the third fails: VOLUME_INFO.txt on the
    two kept said "1 of 3" and "2 of 3" in a burn session that now has
    two volumes.  The line is made true before they are mastered again;
    the rest of the page is as it was."""
    orch, conn, order, _home = _env(tmp_path, monkeypatch)
    _dated_coverage(monkeypatch, order)
    _fail_the_second_mastering(orch, nth=3)
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    first, second = _kept_trees(orch, conn)
    for place, tree in ((1, first), (2, second)):
        page = (tree / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        assert f"  Volume:        {place} of 2 in its burn session\n" in page
        assert "of 3 in its burn session" not in page
        assert HolographicInjector(tree).session_position() == (place, 2)
    # Both were mastered again after the line changed (calls 4 and 5).
    assert orch._xorriso.create_iso.call_count == 5


# -- the pages: items 6 and 9 ------------------------------------------------


def _start_here(tmp_path: Path) -> str:
    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_start_here(LCSASConfig(
        mirror_base_path=tmp_path / "mirror", staging_path=root,
        db_path=tmp_path / "db.db"))
    return (root / "START_HERE.txt").read_text(encoding="utf-8")


def test_the_data_disc_sends_the_reader_to_the_meta_discs_page(
    tmp_path: Path,
) -> None:
    """Item 6: "it has a script called restore.sh" sent a Windows reader
    to a file that does not run there; the META disc's START_HERE.txt
    says what to run on each computer."""
    text = _start_here(tmp_path)
    flat = _flat(text)
    assert "a script called" not in flat
    assert "restore.sh" not in flat
    assert ('Look for a disc labeled "META" — it contains the recovery '
            "tools. Put it in and open START_HERE.txt on it: that page says "
            "what to run on your computer. If you find more than one META "
            "disc, use the newest one that was kept with these data "
            "discs.") in flat
    # The new lines keep the page's width (other lines of the page,
    # such as a quoted path, are not this test's).
    lines = text.splitlines()
    at = next(i for i, line in enumerate(lines)
              if 'Look for a disc labeled "META"' in line)
    assert max(len(line) for line in lines[at:at + 5]) <= 66


def test_the_data_disc_names_no_printed_receipt(tmp_path: Path) -> None:
    """Item 9: the routine prints no receipt, so the page does not send
    the reader to one."""
    flat = _flat(_start_here(tmp_path))
    assert "printed receipt" not in flat
    assert "receipt" not in flat
    # ("the catalog on any NEWER disc": the blind-restore harness looks
    # for these words on the newest data disc, BURN-08.)
    assert ("It cannot list where the discs burned with this one are kept; "
            "the catalog on any NEWER disc (one whose label has a later "
            "year or a higher number) can.") in flat


def test_disc_care_names_no_lcsas_command_and_no_usb_promise(
    tmp_path: Path,
) -> None:
    """Item 9: DISC_CARE.txt is read by a person who may not have LCSAS
    (the command needs the owner's catalog and configuration), and
    nobody can promise what drives will be sold or what USB will be."""
    root = tmp_path / "disc"
    root.mkdir()
    HolographicInjector(root).write_disc_care(None)
    text = (root / "DISC_CARE.txt").read_text(encoding="utf-8")
    assert "lcsas verify" not in text
    assert "lcsas " not in text
    assert "widely available and affordable" not in text
    assert "ensures future compatibility" not in text
    assert "Use dvdisaster to check ECC integrity" in text


# ── the guides on the META disc ──────────────────────────────────────


_DOCS = Path(__file__).resolve().parents[2] / "recovery" / "docs"


@pytest.mark.parametrize("guide", ["RESTORE.txt", "RESTORE_WINDOWS.txt"])
def test_the_guides_say_what_the_scripts_say(guide: str) -> None:
    """Both guides: the note and its steps as the scripts print them;
    after a disc that lists no backup, the other location's disc or a
    lower-numbered disc of the same location (item 8); the next step at
    the endings with nothing restored; no older backup to offer on a
    disc that lists none."""
    text = (_DOCS / guide).read_text(encoding="utf-8")
    flat = " ".join(text.split())
    for line in (
        "The discs kept at another location, or a later disc, may hold them.",
        "To restore the newest backup: quit (Q then ENTER at the next question),",
        "at the other location.  With no such disc, go on with this one.",
        "If you have a newer data disc, or the highest-numbered disc kept at",
        "O then ENTER: I have neither: restore the OLDER backup on this one.",
    ):
        assert line in text, line
    for words in (
        "highest-numbered disc kept at another location, or a lower-numbered "
        "disc kept at the same location",
        "The run again uses that disc's list, though its number is lower.",
        # Review V6: the closing lines send the reader to run the
        # restore again, and its default folder is the one just filled.
        "After a restore that has finished, the run again goes into a new, "
        "empty folder, as the frame says: in the folder just restored, a "
        "file deleted between the two backups would stay.",
        "has no older backup to offer",
        # The endings that go on with the META disc's copies say what
        # those copies may lack, as the scripts do.
        "those copies may lack the latest backups, and the META disc's "
        "copy may name a backup that is on no disc.",
        "A disc cannot say that its location got no new discs at all",
    ):
        assert words in flat, words
    assert "I have no newer disc" not in text
    assert "If you have a newer data disc, put it in now." not in text


def test_restore_txt_makes_no_promise_about_every_meta_disc() -> None:
    """Item 9: "every META disc can read every data disc" is a promise
    about discs not yet made, and "the META disc burned closest in date"
    asks for a date no META disc shows the reader."""
    flat = " ".join((_DOCS / "RESTORE.txt").read_text(encoding="utf-8").split())
    assert "every META disc can read every data disc" not in flat
    assert "burned closest in date" not in flat
    assert ("If you have more than one META disc, use the newest one that "
            "was kept with these data discs. If it fails, try another.") in flat
    # The ending of RESTORE_WINDOWS.txt's section on backup sets is the
    # pointer to the older-disc question's own section.
    windows = (_DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    section = windows[windows.index("MORE THAN ONE BACKUP SET"):]
    assert 'See RESTORE.txt, "A WRONG OR MIXED-UP DISC".' in section
