"""#1231: every data disc carries each backup set's pack list.

``metadata/<repo_id>/LCSAS_PACKS.txt`` names each pack of the set that
is on a disc, with its size and the labels of the discs that hold it.
Restore tiers 2 and 2b (rustic and restic) read a repository from one
folder; restore.sh and restore.bat assemble that folder from the discs,
and this file is all they have to go on: they read no SQLite and hold
no key.  So the file must be exact:

- its lines split alike in POSIX sh, awk and cmd's ``for /f``;
- it names only discs that exist (durable volumes) and the discs of the
  burn session the disc is staged in, by their planned labels;
- a pack the set's index no longer lists (pruned) is left out;
- a disc without it for a set it describes is never mastered.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.db.connection import get_memory_connection
from lcsas.db.packs import register_pack
from lcsas.db.queries import archived_pack_labels
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume, list_volumes
from lcsas.exceptions import StagingError
from lcsas.packs.snapshot_coverage import snapshot_coverage
from lcsas.staging.data_disc_contents import (
    PACK_LIST,
    SET_FILES,
    required_data_disc_paths,
)
from lcsas.staging.metadata import (
    PACK_LIST_BYTES_PER_PACK,
    HolographicInjector,
    PackList,
    keep_pack_list_labels,
    measure_disc_metadata,
    read_pack_list,
    render_pack_list,
)
from tests.unit.test_restic_fallback import _encrypt_with_master
from tests.unit.test_session_pipeline import (
    _make_config,
    _pack_content,
    _seed_packs,
    _wire_drive_identity,
    _zeros_device_reader,
)
from tests.unit.tier3_repo_builder import PASSWORD, build_repo

A, B, C, D = "aa" * 32, "bb" * 32, "cc" * 32, "dd" * 32


def _lines(text: str) -> list[str]:
    """The pack lines of a pack list: every line but the comments."""
    return [ln for ln in text.split("\n") if ln and not ln.startswith("#")]


def _parse(text: str) -> dict[str, tuple[int, list[str]]]:
    """A pack list as restore.bat's ``for /f "eol=# tokens=1-3
    delims=|"`` and restore.sh's ``IFS='|' read`` split it."""
    found: dict[str, tuple[int, list[str]]] = {}
    for line in _lines(text):
        sha, size, labels = line.split("|")
        found[sha] = (int(size), labels.split(" "))
    return found


# ── The format ──────────────────────────────────────────────────────


def test_the_format_is_one_line_per_pack_sorted() -> None:
    text = render_pack_list({
        B: (20, ["LCSAS_BD25_2026_0002", "LCSAS_BD25_2026_0001",
                 "LCSAS_BD25_2026_0002"]),
        A: (10, ["LCSAS_BD25_2026_0001"]),
        C: (30, []),   # on no disc: left out
    }, complete=True)
    assert text.endswith("\n") and not text.endswith("\n\n")
    assert text.split("\n")[:2] == ["# lcsas-pack-list 1 complete=yes",
                                    "# LCSAS_PACKS.txt: the packs of this "
                                    "backup set that are on data discs"]
    assert _lines(text) == [
        f"{A}|10|LCSAS_BD25_2026_0001",
        f"{B}|20|LCSAS_BD25_2026_0001 LCSAS_BD25_2026_0002",
    ]
    # Each line has exactly three "|"-separated fields, so cmd's
    # tokens=1-3 and awk -F'|' see the same fields.
    for line in _lines(text):
        assert line.count("|") == 2
    # Every comment line starts with "#" (cmd: eol=#).
    head = text.split(f"{A}|", 1)[0]
    assert all(ln.startswith("#") for ln in head.split("\n") if ln)
    assert "|" in head  # the comment documents the format
    text.encode("ascii")


def test_no_pack_on_a_disc_is_only_the_comments() -> None:
    text = render_pack_list({}, complete=True)
    assert _lines(text) == []
    assert text.endswith("\n")


@pytest.mark.parametrize("complete", [True, False])
def test_the_first_line_says_whether_the_list_is_complete(
        tmp_path: Path, complete: bool) -> None:
    text = render_pack_list({A: (10, ["L_0001"])}, complete=complete)
    first = text.split("\n", 1)[0]
    assert first == ("# lcsas-pack-list 1 complete="
                     + ("yes" if complete else "no"))
    # A comment to sh, awk and cmd alike: it starts with "#".
    assert _lines(text) == [f"{A}|10|L_0001"]
    path = tmp_path / PACK_LIST
    path.write_text(text, encoding="ascii")
    assert read_pack_list(path) == PackList(complete, {A: (10, ["L_0001"])})


@pytest.mark.parametrize("first", [
    "",                                     # no marker at all
    "# lcsas-pack-list 2 complete=yes",     # a later format
    "# lcsas-pack-list 1 complete=maybe",
    "# lcsas-pack-list 1 complete=yes ",    # not exactly the marker
])
def test_only_the_exact_marker_means_complete(
        tmp_path: Path, first: str) -> None:
    path = tmp_path / PACK_LIST
    path.write_text(f"\n{first}\n# a comment\n{A}|10|L_0001\n",
                    encoding="ascii")
    got = read_pack_list(path)
    assert got.complete is False
    assert got.packs == {A: (10, ["L_0001"])}


def test_relabelling_keeps_the_marker(tmp_path: Path) -> None:
    path = tmp_path / PACK_LIST
    path.write_text(render_pack_list(
        {A: (10, ["L_0001", "L_0002"]), B: (20, ["L_0002"])},
        complete=True), encoding="ascii")
    assert keep_pack_list_labels(path, {"L_0001"})
    assert read_pack_list(path) == PackList(True, {A: (10, ["L_0001"])})
    assert not keep_pack_list_labels(path, {"L_0001"})


@pytest.mark.parametrize("label", ["BAD|LABEL", "TWO WORDS", "", "TAB\tX",
                                   "NL\nX"])
def test_a_label_that_would_split_the_line_is_refused(label: str) -> None:
    with pytest.raises(StagingError, match="LCSAS_PACKS.txt"):
        render_pack_list({A: (1, [label])}, complete=True)


def test_the_file_is_required_in_every_set() -> None:
    assert PACK_LIST == "LCSAS_PACKS.txt"
    assert PACK_LIST in SET_FILES
    paths = required_data_disc_paths(["s1", "s2"], test_media=True)
    assert "metadata/s1/LCSAS_PACKS.txt" in paths
    assert "metadata/s2/LCSAS_PACKS.txt" in paths


def test_the_injector_writes_only_where_the_set_has_a_folder(
        tmp_path: Path) -> None:
    (tmp_path / "metadata" / "s1").mkdir(parents=True)
    injector = HolographicInjector(tmp_path)
    injector.write_pack_lists({
        "s1": {A: (10, ["L_0001"])},
        "gone": {B: (10, ["L_0001"])},
    }, complete={"s1"})
    written = (tmp_path / "metadata" / "s1" / PACK_LIST).read_bytes()
    assert b"\r" not in written
    assert written.startswith(b"# lcsas-pack-list 1 complete=yes\n")
    assert _parse(written.decode()) == {A: (10, ["L_0001"])}
    assert not (tmp_path / "metadata" / "gone").exists()


# ── Which discs it names (the catalog query) ────────────────────────


def _catalog() -> sqlite3.Connection:
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "family", "Family", "/m/family")
    register_repo(conn, "work", "Work", "/m/work")
    return conn


def _volume(conn, label: str, status: str, packs: list) -> None:
    vol = create_volume(conn, label=label, uuid=f"uuid-{label}",
                        media_type="BD25", capacity_bytes=25 * 10**9,
                        status=status)
    bulk_link_packs(conn, vol.volume_id, [p.pack_id for p in packs])


def test_only_discs_that_exist_are_named() -> None:
    conn = _catalog()
    pa = register_pack(conn, A, 100, "family")
    pb = register_pack(conn, B, 200, "family")
    pc = register_pack(conn, C, 300, "family")
    pd = register_pack(conn, D, 400, "work")
    _volume(conn, "L_0001", "VERIFIED", [pa, pd])
    _volume(conn, "L_0002", "BURNED", [pa, pb])   # A on two discs
    _volume(conn, "L_0003", "DESTROYED", [pb, pc])
    _volume(conn, "L_0004", "STAGING", [pc])      # not a disc yet
    _volume(conn, "L_0005", "DEPRECATED", [pc])   # replaced
    _volume(conn, "L_0006", "CONSOLIDATING", [pb])
    found = archived_pack_labels(conn, "family")
    assert found == {
        A: (100, ["L_0001", "L_0002"]),
        B: (200, ["L_0002", "L_0006"]),
    }
    assert archived_pack_labels(conn, "work") == {D: (400, ["L_0001"])}


# ── What stage writes ────────────────────────────────────────────────


def _orch(tmp_path: Path, *, num_packs: int, pack_size: int):
    config = _make_config(tmp_path, num_repos=2, media=MediaType.TEST_TINY)
    conn = get_memory_connection()
    create_all(conn)
    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))
    packs = _seed_packs(conn, config, num_packs=num_packs,
                        pack_size=pack_size)
    xorriso = MagicMock()

    def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 1024)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _fake_create_iso
    _wire_drive_identity(xorriso)
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            device_reader=_zeros_device_reader,
                            prompt=NullOperatorPrompt())
    return orch, conn, config, packs


def test_each_disc_of_a_session_names_the_discs_after_it(
        tmp_path: Path) -> None:
    """3 packs of 800 KB on 2 MB discs: two discs at least.  Every disc,
    the first too, lists every pack of the session with the planned
    label of the disc it goes on, for both sets (a set with no pack on
    a disc still gets its list)."""
    orch, _conn, _config, _packs = _orch(tmp_path, num_packs=3,
                                         pack_size=800_000)
    result = orch.stage()
    assert len(result.manifests) >= 2
    want: dict[str, dict[str, tuple[int, list[str]]]] = {}
    for m in result.manifests:
        for p in m.selected_packs:
            want.setdefault(p.repo_id, {})[p.sha256] = (
                p.size_bytes, [m.volume_label])
    for m in result.manifests:
        for repo_id in ("family", "personal"):
            path = m.staging_path / "metadata" / repo_id / PACK_LIST
            assert _parse(path.read_text(encoding="ascii")) == want[repo_id], (
                m.volume_label, repo_id)
    # No password_file in these sets: the stage could not walk them, so
    # their lists do not claim to be complete.
    for m in result.manifests:
        for repo_id in ("family", "personal"):
            path = m.staging_path / "metadata" / repo_id / PACK_LIST
            assert path.read_text(encoding="ascii").startswith(
                "# lcsas-pack-list 1 complete=no\n")
    # The labels named are the labels the volumes were given.
    named = {lab for lists in want.values()
             for _s, labs in lists.values() for lab in labs}
    assert named == {m.volume_label for m in result.manifests}


def test_a_later_session_names_the_burned_discs(tmp_path: Path) -> None:
    orch, conn, config, first = _orch(tmp_path, num_packs=2, pack_size=50)
    result = orch.stage()
    orch.burn_session(result.session_id, "Home_Shelf", skip_burn=True)
    [old] = [m.volume_label for m in result.manifests]
    # A new pack of the family set.
    sha, content = _pack_content(1000, 50)
    new = register_pack(conn, sha, 50, "family")
    (config.repositories["family"].mirror_path / "data" / sha).write_bytes(
        content)
    result2 = orch.stage()
    [m2] = result2.manifests
    got = _parse((m2.staging_path / "metadata" / "family" / PACK_LIST)
                 .read_text(encoding="ascii"))
    fam_old = {p.sha256: (p.size_bytes, [old]) for p in first
               if p.repo_id == "family"}
    assert got == {**fam_old, new.sha256: (50, [m2.volume_label])}


def test_a_pack_the_index_no_longer_lists_is_left_out(tmp_path: Path) -> None:
    """Packs on a burned disc that a prune took out of the set's index
    are not listed; a set whose index was not read keeps them all."""
    orch, conn, config, packs = _orch(tmp_path, num_packs=4, pack_size=50)
    fam = [p for p in packs if p.repo_id == "family"]
    per = [p for p in packs if p.repo_id == "personal"]
    _volume(conn, "TEST_OLD_0001", "VERIFIED", packs)
    kept, pruned = fam
    orch._index_packs = {"family": frozenset({kept.sha256, "ee" * 32})}
    mirrors = {r: config.repositories[r].mirror_path
               for r in ("family", "personal")}
    lists = orch._pack_lists(mirrors, [], "TEST_NEW_0002")
    assert lists["family"] == {kept.sha256: (kept.size_bytes,
                                             ["TEST_OLD_0001"])}
    assert pruned.sha256 not in lists["family"]
    assert set(lists["personal"]) == {p.sha256 for p in per}


def test_this_volumes_packs_are_named_without_a_session(
        tmp_path: Path) -> None:
    """Outside stage() (no planned session), the volume's own packs are
    still listed, by its label; a pack also on a burned disc names both."""
    orch, conn, config, packs = _orch(tmp_path, num_packs=2, pack_size=50)
    fam = [p for p in packs if p.repo_id == "family"]
    _volume(conn, "TEST_OLD_0001", "BURNED", fam)
    mirrors = {"family": config.repositories["family"].mirror_path}
    lists = orch._pack_lists(mirrors, fam, "TEST_NEW_0002")
    assert {sha: (size, sorted(labels))
            for sha, (size, labels) in lists["family"].items()} == {
        p.sha256: (p.size_bytes, ["TEST_NEW_0002", "TEST_OLD_0001"])
        for p in fam
    }


def test_a_disc_without_its_pack_lists_is_never_mastered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orch, conn, _config, _packs = _orch(tmp_path, num_packs=2, pack_size=50)
    monkeypatch.setattr(HolographicInjector, "write_pack_lists",
                        lambda self, packs, complete: None)
    with pytest.raises(StagingError) as exc:
        orch.stage()
    assert "missing metadata/family/LCSAS_PACKS.txt" in str(exc.value)
    assert "missing metadata/personal/LCSAS_PACKS.txt" in str(exc.value)
    orch._xorriso.create_iso.assert_not_called()
    assert list_volumes(conn) == []


# ── The index's packs (snapshot_coverage) ───────────────────────────


def test_the_walk_reports_every_pack_the_index_lists(tmp_path: Path) -> None:
    """Also a pack that only a second index file lists a blob in (#1177),
    which the reader's own index map does not keep."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a.txt": b"hello", "b.txt": b"discs"},
                      pack_per_blob=True, layout=layout)
    on_disk = {p.name for p in (repo / "data").rglob("*") if p.is_file()}
    blob = hashlib.sha256(b"hello").hexdigest()
    other = "e5" * 32
    doc = json.dumps({"packs": [{"id": other, "blobs": [{
        "id": blob, "type": "data", "offset": 0, "length": 60}]}]}).encode()
    (repo / "index" / ("0" * 64)).write_bytes(_encrypt_with_master(doc))
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    cov = snapshot_coverage(repo, pw, set())
    assert cov.index_packs == frozenset(on_disk | {other})


# ── The space each disc keeps for them ──────────────────────────────


def test_the_metadata_reserve_counts_the_pack_lists(tmp_path: Path) -> None:
    _orch_, conn, config, _packs = _orch(tmp_path, num_packs=2, pack_size=50)
    mirrors = {"family": config.repositories["family"].mirror_path}
    few = measure_disc_metadata(conn, mirrors, pack_count=0,
                                volume_count=1, with_source=False)
    many = measure_disc_metadata(conn, mirrors, pack_count=10_000,
                                 volume_count=1, with_source=False)
    assert (many.repositories - few.repositories
            == 10_000 * PACK_LIST_BYTES_PER_PACK)


def test_a_stage_that_stops_names_only_the_discs_it_kept(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#813: three planned volumes, the second fails to master.  The
    kept first volume is mastered again, and its pack list names only
    itself: the two planned discs were never made."""
    from tests.unit.test_stage_partial_snapshots import _env

    orch, conn, xorriso = _env(tmp_path, monkeypatch, fail_on=2)
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    [kept] = list_volumes(conn)
    session_dir = next(p for p in orch._config.staging_path.iterdir()
                       if p.is_dir())
    got = _parse((session_dir / kept.label / "metadata" / "family"
                  / PACK_LIST).read_text(encoding="ascii"))
    [own] = [r[0] for r in conn.execute(
        "SELECT p.sha256 FROM volume_packs JOIN packs p USING (pack_id)")]
    assert got == {own: (600_000, [kept.label])}
    assert xorriso.create_iso.call_count == 3


def test_a_kept_volume_that_cannot_be_mastered_again_leaves_the_lists(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three planned volumes; the third fails to master, so two are
    kept and mastered again.  The second's re-master fails and it is
    removed: the first, already mastered again, is mastered once more,
    and its pack list names neither volume never made.  The set was
    walked, so its list says complete=yes, before and after."""
    from lcsas.burn import orchestrator as orch_mod
    from tests.unit.test_stage_partial_snapshots import (
        FIRST,
        OLD,
        _disc_snapshots,
        _env,
    )

    orch, conn, xorriso = _env(tmp_path, monkeypatch)
    shas = {r[0] for r in conn.execute("SELECT sha256 FROM packs")}
    walk = orch_mod.snapshot_coverage

    def walked(mirror, password_file, held):
        cov = walk(mirror, password_file, held)
        cov.index_packs = frozenset(shas)
        return cov

    monkeypatch.setattr(orch_mod, "snapshot_coverage", walked)
    calls: list[str] = []

    def master(source_dir, output_iso, volume_label, **kwargs):
        calls.append(volume_label)
        if len(calls) == 3:
            raise RuntimeError("xorriso failed")
        if len(calls) > 3 and volume_label == calls[1]:
            raise OSError("disc full")
        Path(output_iso).write_bytes(
            b"remastered" if len(calls) > 3 else b"\x00" * 2048)
        return Path(output_iso)

    xorriso.create_iso.side_effect = master
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    first, second = calls[0], calls[1]
    # 4: the first again, 5: the second fails, 6: the first once more.
    assert calls[3:] == [first, second, first]
    [kept] = list_volumes(conn)
    assert kept.label == first
    session_dir = next(p for p in orch._config.staging_path.iterdir()
                       if p.is_dir())
    tree = session_dir / first
    text = (tree / "metadata" / "family" / PACK_LIST).read_text(
        encoding="ascii")
    assert text.startswith("# lcsas-pack-list 1 complete=yes\n")
    [own] = [r[0] for r in conn.execute(
        "SELECT p.sha256 FROM volume_packs JOIN packs p USING (pack_id)")]
    assert _parse(text) == {own: (600_000, [first])}
    assert _disc_snapshots(tree) == {OLD, FIRST}
    assert (session_dir / f"{first}.iso").read_bytes() == b"remastered"
