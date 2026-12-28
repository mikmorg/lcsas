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

from lcsas.burn.clean import SessionCleaner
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
from tests.unit.test_burn_orchestrator import (
    multi_vol_env,  # noqa: F401  (fixture)
)
from tests.unit.test_consolidate_execute import archive  # noqa: F401  (fixture)
from tests.unit.test_restic_fallback import _encrypt_with_master
from tests.unit.test_session_pipeline import (
    _make_config,
    _pack_content,
    _seed_packs,
    _wire_drive_identity,
    _zeros_device_reader,
)
from tests.unit.tier3_repo_builder import PASSWORD, build_repo
from tests.unit.tiny_media import tiny_pack_size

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


@pytest.mark.parametrize("label", ["lower_case", "DASH-ED", "DOT.TED"])
def test_a_label_outside_the_stated_pattern_is_refused(label: str) -> None:
    with pytest.raises(StagingError, match="A-Z0-9_"):
        render_pack_list({A: (1, [label])}, complete=True)


@pytest.mark.parametrize("sha", ["AA" * 32, "aa" * 31, "aa" * 32 + "a",
                                 "zz" * 32])
def test_a_pack_id_outside_the_stated_pattern_is_refused(sha: str) -> None:
    with pytest.raises(StagingError, match="pack id"):
        render_pack_list({sha: (1, ["L_0001"])}, complete=True)


@pytest.mark.parametrize("size", [-1, 1.5, "10", True])
def test_a_size_that_is_not_a_whole_number_is_refused(size: object) -> None:
    with pytest.raises(StagingError, match="whole number"):
        render_pack_list({A: (size, ["L_0001"])},  # type: ignore[dict-item]
                         complete=True)


def test_the_file_is_required_in_every_set() -> None:
    assert PACK_LIST == "LCSAS_PACKS.txt"
    assert PACK_LIST in SET_FILES
    paths = required_data_disc_paths(["s1", "s2"])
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
                                         pack_size=tiny_pack_size(1))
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
                                volume_count=1)
    many = measure_disc_metadata(conn, mirrors, pack_count=10_000,
                                 volume_count=1)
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
    # The fixture sizes its packs from the disc metadata (#1284), so
    # the size is the catalog's, not a constant.
    [(own, size)] = conn.execute(
        "SELECT p.sha256, p.size_bytes FROM volume_packs"
        " JOIN packs p USING (pack_id)").fetchall()
    assert got == {own: (size, [kept.label])}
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
    [(own, size)] = conn.execute(
        "SELECT p.sha256, p.size_bytes FROM volume_packs"
        " JOIN packs p USING (pack_id)").fetchall()
    assert _parse(text) == {own: (size, [first])}
    assert _disc_snapshots(tree) == {OLD, FIRST}
    assert (session_dir / f"{first}.iso").read_bytes() == b"remastered"


# ── The invariant, on a real stage ──────────────────────────────────


def _walked_env(tmp_path: Path):
    """A stage over two backup sets.  family is a real repository (the
    tier-3 builder: one pack per blob, one snapshot) with its
    password_file, so the stage walks it.  personal is a fake mirror
    with no password_file, so it is not walked: ``_make_config`` sets
    --allow-unverified-repo-format, which lets the stage go on without.

    In the catalog: family's first pack is on a VERIFIED volume, beside
    a pruned family pack its index no longer lists; family's second
    pack is filed under personal (packs.sha256 is unique, so a pack two
    sets share is filed under the first) and sits in personal's mirror
    too.  The rest are unarchived."""
    import shutil
    from dataclasses import replace

    from lcsas.db.connection import get_connection

    config = _make_config(tmp_path, num_repos=2, media=MediaType.TEST_TINY)
    mirror = config.mirror_base_path
    shutil.rmtree(mirror / "family")
    layout: dict[str, list[str]] = {}
    family = build_repo(mirror, {"a.txt": b"alpha " * 200,
                                 "b.txt": b"bravo " * 200,
                                 "c.txt": b"charlie " * 200},
                        name="family", pack_per_blob=True, layout=layout)
    pw = tmp_path / "family.pw"
    pw.write_bytes(PASSWORD + b"\n")
    config = replace(config, repositories={
        **config.repositories,
        "family": replace(config.repositories["family"], password_file=pw),
    })
    disk = get_connection(config.db_path)
    create_all(disk)
    disk.close()

    conn = get_memory_connection()
    create_all(conn)
    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))
    [durable] = layout["a.txt"]
    [shared] = layout["b.txt"]
    files = {p.name: p for p in (family / "data").rglob("*") if p.is_file()}
    for sha, path in sorted(files.items()):
        size = path.stat().st_size
        if sha == shared:
            register_pack(conn, sha, size, "personal")
            to = mirror / "personal" / "data" / sha[:2]
            to.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, to / sha)
        else:
            register_pack(conn, sha, size, "family")
    pruned = register_pack(conn, "ee" * 32, 10, "family")
    conn.execute("UPDATE packs SET is_pruned = 1 WHERE pack_id = ?",
                 (pruned.pack_id,))
    on_disc = [conn.execute("SELECT pack_id FROM packs WHERE sha256 = ?",
                            (durable,)).fetchone()[0], pruned.pack_id]
    vol = create_volume(conn, label="TEST_OLD_0001", uuid="uuid-old-0001",
                        media_type="TEST_TINY", capacity_bytes=2_097_152,
                        status="VERIFIED")
    bulk_link_packs(conn, vol.volume_id, on_disc)
    conn.commit()

    xorriso = MagicMock()

    def _fake_create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 1024)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _fake_create_iso
    _wire_drive_identity(xorriso)
    orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                            device_reader=_zeros_device_reader,
                            prompt=NullOperatorPrompt())
    return orch, family, pw, set(files), durable, shared


def test_a_walked_set_lists_every_pack_its_snapshots_need(
        tmp_path: Path) -> None:
    """complete=yes holds: each snapshot the disc carries for the set
    needs only listed packs, among them the one the catalog files under
    the other set (N1); the pruned pack is left out; the durable pack
    is named by its volume.  The set not walked says complete=no and
    lists its own packs."""
    orch, family, pw, packs, durable, shared = _walked_env(tmp_path)
    [m] = orch.stage().manifests
    meta = m.staging_path / "metadata"

    text = (meta / "family" / PACK_LIST).read_text(encoding="ascii")
    assert text.startswith("# lcsas-pack-list 1 complete=yes\n")
    listed = _parse(text)
    needs = snapshot_coverage(family, pw, set()).missing
    staged = {p.name for p in (meta / "family" / "snapshots").iterdir()}
    assert staged and staged <= set(needs)
    for sid in staged:
        assert needs[sid] <= set(listed), sid
    assert set(listed) == packs
    assert "ee" * 32 not in listed
    assert listed[durable][1] == ["TEST_OLD_0001"]
    assert listed[shared][1] == [m.volume_label]
    for sha in packs - {durable}:
        assert listed[sha][1] == [m.volume_label], sha

    other = (meta / "personal" / PACK_LIST).read_text(encoding="ascii")
    assert other.startswith("# lcsas-pack-list 1 complete=no\n")
    assert set(_parse(other)) == {shared}


def test_a_pack_on_a_consolidating_volume_and_its_successor(
        archive, caplog) -> None:  # noqa: F811
    """Consolidation stages the sources' packs again: on the new disc
    each names its source (CONSOLIDATING, a disc that exists) and the
    new volume."""
    from lcsas.db.connection import get_connection
    from tests.unit.test_consolidate_execute import _consolidate

    cfg, db = archive
    rc, _prompt = _consolidate(cfg, "--location", "Vault")
    assert rc == 0, caplog.text
    conn = get_connection(db)
    try:
        on = {str(r[0]): str(r[1]) for r in conn.execute(
            "SELECT p.sha256, v.label FROM packs p "
            "JOIN volume_packs vp USING (pack_id) "
            "JOIN volumes v USING (volume_id) "
            "WHERE v.label IN ('OLD_0', 'OLD_1')")}
        [new] = [str(r[0]) for r in conn.execute(
            "SELECT label FROM volumes "
            "WHERE label NOT IN ('OLD_0', 'OLD_1')")]
    finally:
        conn.close()
    [path] = Path(db).parent.joinpath("staging").rglob(
        f"{new}/metadata/test/{PACK_LIST}")
    listed = _parse(path.read_text(encoding="ascii"))
    assert listed == {sha: (listed[sha][0], sorted([old, new]))
                      for sha, old in on.items()}


def test_lists_alone_make_a_kept_volume_master_again(tmp_path: Path) -> None:
    """No set was walked (no snapshot filter), but the stage stops at
    the second volume: the first is mastered again, its lists naming
    no volume never staged."""
    orch, conn, _config, _packs = _orch(tmp_path, num_packs=3,
                                        pack_size=tiny_pack_size(1))
    calls: list[str] = []

    def master(source_dir, output_iso, volume_label, **kwargs):
        calls.append(volume_label)
        if len(calls) == 2:
            raise RuntimeError("xorriso failed")
        Path(output_iso).write_bytes(b"\x00" * 1024)
        return Path(output_iso)

    orch._xorriso.create_iso.side_effect = master
    with pytest.raises(RuntimeError, match="xorriso failed"):
        orch.stage()
    assert calls == [calls[0], calls[1], calls[0]]
    [kept] = list_volumes(conn)
    session_dir = next(p for p in orch._config.staging_path.iterdir()
                       if p.is_dir())
    own = {str(r[0]) for r in conn.execute(
        "SELECT p.sha256 FROM volume_packs JOIN packs p USING (pack_id)")}
    for repo in ("family", "personal"):
        listed = _parse((session_dir / kept.label / "metadata" / repo
                         / PACK_LIST).read_text(encoding="ascii"))
        assert set(listed) <= own
        assert all(labels == [kept.label] for _s, labels in listed.values())


def _partly_burned(multi_vol_env):  # noqa: F811
    """A three-volume session whose first disc is burned and whose
    second fails to burn.  Returns (orch, session id, first, second)."""
    from tests.unit.test_burn_orchestrator import (
        FakeOperatorPrompt,
        _make_orch,
    )

    orch = _make_orch(multi_vol_env, FakeOperatorPrompt())
    result = orch.stage()
    first, second = (m.volume_label for m in result.manifests[:2])
    calls = {"n": 0}

    def _burn(iso_path, device="/dev/sr0"):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated burn failure on disc 2")

    multi_vol_env["xorriso"].burn_iso = MagicMock(side_effect=_burn)
    _wire_drive_identity(multi_vol_env["xorriso"])
    with pytest.raises(RuntimeError, match="disc 2"):
        orch.burn_session(result.session_id, "Home_Shelf",
                          skip_burn=False, interactive=True)
    listed = _parse((result.manifests[0].staging_path / "metadata"
                     / "family" / PACK_LIST).read_text(encoding="ascii"))
    assert any(second in labels for _s, labels in listed.values())
    return orch, result.session_id, first, second


def _lists_warnings(caplog) -> list[str]:
    import logging

    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING
            and "LCSAS_PACKS.txt" in r.getMessage()]


def test_an_abort_after_a_partial_burn_is_refused(multi_vol_env, caplog) -> None:  # noqa: F811
    """#1318: the first disc of the session is in service at the
    location, the second volume was never burned.  The first disc lists
    backups whose packs are on the second: with the second deleted, a
    restore from that location's discs ends with those files not
    restored, by every tier.  The abort (session, --volume, the plan the
    question shows, the dry runs) is refused and says so; nothing is
    deleted."""
    import logging

    from lcsas.db.volumes import get_volume_by_label

    orch, session_id, first, second = _partly_burned(multi_vol_env)
    conn = multi_vol_env["conn"]
    third = next(str(r[0]) for r in conn.execute(
        "SELECT label FROM volumes WHERE label NOT IN (?, ?)",
        (first, second)))
    both = ", ".join(sorted((second, third)))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        for call in (
            lambda: orch.abort_session(session_id),
            lambda: orch.abort_plan(session_id),
            lambda: orch.clean_session(session_id, force=True, dry_run=True),
        ):
            with pytest.raises(ValueError) as refused:
                call()
            assert str(refused.value) == (
                f"Not deleting {both}: staged for Home_Shelf in burn "
                f"session {session_id} together with {first}, which has a "
                f"disc in service there. The discs of that session list "
                f"the backups it staged and name {both} for some of their "
                f"packs. Without {both}, those backups cannot be restored "
                f"from the discs at Home_Shelf, by any restore tier, until "
                f"a new volume with those packs is burned for Home_Shelf. "
                f"If the ISOs of {both} are still there, burn them "
                f"('lcsas burn --session {session_id}', or 'lcsas "
                f"burn-iso' on the computer with the drive); if discs of "
                f"them were burned on another computer, import their "
                f"receipts ('lcsas catalog import-receipts <receipt "
                f"files>'). Only if they cannot be burned any more: run "
                f"the same command again with --allow-incomplete-location, "
                f"then at once 'lcsas stage --for-location Home_Shelf' and "
                f"burn the volume it stages: its disc completes "
                f"Home_Shelf. (That stage takes these packs only once "
                f"{both} are deleted.) Nothing was deleted."
            )
        for call in (lambda: orch.abort_volume(second),
                     lambda: orch.abort_volume(second, dry_run=True),
                     lambda: orch.abortable_volume(second)):
            with pytest.raises(ValueError) as refused:
                call()
            text = str(refused.value)
            assert text.startswith(
                f"Not deleting {second}: staged for Home_Shelf in burn "
                f"session {session_id} together with {first}, which has a "
                f"disc in service there.")
            assert f"If the ISO of {second} is still there, burn it " in text
            assert text.endswith(
                f"(That stage takes these packs only once {second} is "
                f"deleted.) Nothing was deleted.")
    # Refused before a word about deleting.
    assert _lists_warnings(caplog) == []
    for label in (first, second, third):
        assert get_volume_by_label(conn, label) is not None


def test_a_disc_out_of_service_or_elsewhere_does_not_refuse_the_abort(
        multi_vol_env) -> None:  # noqa: F811
    """Only a disc in service at the location the volumes were staged
    for holds them: a disc of the sibling kept elsewhere, or one out of
    service, does not."""
    from lcsas.burn.orchestrator import half_burned

    orch, session_id, first, second = _partly_burned(multi_vol_env)
    conn = multi_vol_env["conn"]
    ids = [int(r[0]) for r in conn.execute(
        "SELECT volume_id FROM volumes WHERE label != ?", (first,))]
    [case] = half_burned(conn, ids)
    assert (case.location, case.session_id, case.burned) == (
        "Home_Shelf", session_id, (first,))
    assert second in case.waiting
    conn.execute("UPDATE volume_copies SET status = 'DEPRECATED'")
    assert half_burned(conn, ids) == []
    conn.execute("INSERT INTO locations (name) VALUES ('Elsewhere')")
    conn.execute("UPDATE volume_copies SET status = 'ACTIVE', "
                 "location = 'Elsewhere'")
    assert half_burned(conn, ids) == []
    assert second in orch.abort_session(session_id).labels


def test_an_abort_after_a_partial_burn_warns(multi_vol_env, caplog) -> None:  # noqa: F811
    """The first disc of the session is burned, the second fails; with
    --allow-incomplete-location the abort deletes the second.  The first
    disc's lists name it, and its label never comes back (#676): the
    abort says so once, before deleting, says that every restore tier is
    affected (#1318: it named tiers 2 and 2b only), and tells the owner
    to stage for that location and burn at once."""
    import logging

    orch, session_id, first, second = _partly_burned(multi_vol_env)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        summary = orch.abort_session(session_id,
                                     allow_incomplete_location=True)
    assert second in summary.labels
    [warning] = _lists_warnings(caplog)
    assert warning.startswith(f"Burned volume(s) of the same burn session: "
                              f"{first}.")
    assert second in warning
    assert "by any restore tier" in warning
    assert "tier 3" not in warning and "tiers 2" not in warning
    assert warning.endswith(
        "Stage and burn again at once ('lcsas stage --for-location "
        "Home_Shelf', then burn it): the newest disc then names where "
        "those packs went.")


def test_the_abort_question_and_dry_runs_show_the_warning(
        multi_vol_env, caplog, monkeypatch) -> None:  # noqa: F811
    """The owner sees the warning before deciding: in the question
    'session abort' asks (from abort_plan), in 'session abort
    --dry-run' (session and --volume); and an abort after the question
    does not say it again."""
    import argparse
    import logging

    from lcsas.cli.commands import session as session_cmd

    orch, session_id, first, second = _partly_burned(multi_vol_env)
    plan = orch.abort_plan(session_id, allow_incomplete_location=True)
    assert second in plan.lists_warning and first in plan.lists_warning

    asked: list[list[str]] = []

    def _no(_question: str) -> bool:
        asked.append(_lists_warnings(caplog))
        return False

    for volume in (None, second):
        caplog.clear()
        asked.clear()
        args = argparse.Namespace(ref=session_id, volume=volume,
                                  allow_incomplete_location=True)
        monkeypatch.setattr(session_cmd, "_confirm", _no)
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            assert session_cmd._confirm_abort(
                SessionCleaner(orch._conn), args, never_burned=False) == 0
        [shown] = asked
        assert len(shown) == 1 and second in shown[0], volume

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        orch.clean_session(session_id, force=True, dry_run=True,
                           allow_incomplete_location=True)
        orch.abort_volume(second, dry_run=True,
                          allow_incomplete_location=True)
    previews = _lists_warnings(caplog)
    assert len(previews) == 2
    assert all(w.startswith("[DRY RUN] Burned volume(s)") for w in previews)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        orch.abort_session(session_id, warned=True,
                           allow_incomplete_location=True)
    assert _lists_warnings(caplog) == []


def test_reconcile_warns_when_a_ghost_has_a_burned_sibling(
        tmp_path: Path, capsys) -> None:
    """'catalog reconcile' deletes ghosts like an abort: a ghost staged
    beside a burned volume gets the same warning, before --fix."""
    from lcsas.cli.main import main
    from lcsas.db.connection import get_connection
    from lcsas.db.sessions import add_session_volume, create_session

    db = tmp_path / "test.db"
    main(["init", "--catalog", str(db)])
    conn = get_connection(str(db))
    try:
        register_repo(conn, "r1", "R1", "/mnt/r1")
        create_session(conn, "TEST_TINY", "", "sess")
        for label, status, sha in (("TEST_A_0005", "VERIFIED", A),
                                   ("TEST_A_0006", "STAGING", B)):
            vol = create_volume(conn, label=label, uuid=f"uuid-{label}",
                                media_type="TEST_TINY",
                                capacity_bytes=2_097_152, status=status)
            pack = register_pack(conn, sha, 100, "r1")
            bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
            add_session_volume(conn, "sess", vol.volume_id, "")
            conn.execute(
                "UPDATE volumes SET created_at = datetime('now', '-48 hours') "
                "WHERE volume_id = ?", (vol.volume_id,))
        conn.commit()
    finally:
        conn.close()
    capsys.readouterr()

    assert main(["--catalog", str(db), "catalog", "reconcile"]) == 1
    err = capsys.readouterr().err
    assert "Burned volume(s) of the same burn session: TEST_A_0005." in err
    assert "name TEST_A_0006" in err


def test_an_abort_with_nothing_burned_says_nothing_of_lists(
        tmp_path: Path, caplog) -> None:
    import logging

    orch, _conn, _config, _packs = _orch(tmp_path, num_packs=3,
                                         pack_size=tiny_pack_size(1))
    result = orch.stage()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        orch.abort_session(result.session_id)
    assert "LCSAS_PACKS.txt" not in caplog.text
