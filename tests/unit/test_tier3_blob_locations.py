"""#1241: the Python reader tries every pack the index lists a blob in.

A repository's index can list one blob in more than one pack: after a
prune that repacked, or after a backup that wrote a blob again.  The
reader picked one location (the last index file read won) and listed the
file as failed when that pack was not on the discs, even when another
listed pack was.  Now every location is kept, in pack id order (tier 1
sorts its index the same way), and the next is tried when a pack is not
found, damaged or unreadable.  No disc is asked for while another pack
of the blob is in a drive.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb
from tests.contract.disc_catalog import Vol, named_discs, write_catalog

from .tier3_repo_builder import PASSWORD, build_repo


def _twins(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository whose every blob is in two packs; the packs of file
    b, in the order they are tried."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"beta\n"},
                      pack_per_blob=True, layout=layout, twin_packs=True)
    pack = layout["b"][0]
    first, second = sorted([pack, layout[f"twin-{pack}"][0]])
    return repo, first, second


def _pack(repo: Path, pack_id: str) -> Path:
    return repo / "data" / pack_id[:2] / pack_id


def _restore(repo: Path, target: Path, **kw: object) -> fb.PurePythonRestorer:
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD, **kw)  # type: ignore[arg-type]
    restorer.restore(target)
    return restorer


def _rows(target: Path) -> list[tuple[str, str]]:
    f = target / "RESTORE_FAILURES.txt"
    if not f.is_file():
        return []
    lines = f.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[lines.index("path\treason\tblob_id") + 1:]:
        path, reason = line.split("\t")[:2]
        out.append((path.removeprefix(f"{target}/"), reason))
    return out


def test_every_location_is_kept_in_pack_order(tmp_path: Path) -> None:
    repo, first, second = _twins(tmp_path)
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=False)
    restorer._ensure_loaded()
    index = restorer._blob_index
    assert index is not None
    # Every blob (a, b and the root tree) is in two packs, tried in
    # pack id order; the one-location dict is still filled for stage.
    assert set(restorer._blob_more) == set(index)
    for blob_id, locs in restorer._blob_more.items():
        assert [loc.pack_id for loc in locs] == sorted(
            loc.pack_id for loc in locs)
        assert index[blob_id] in locs
    b_locs = [locs for locs in restorer._blob_more.values()
              if {loc.pack_id for loc in locs} == {first, second}]
    assert len(b_locs) == 1


@pytest.mark.parametrize("gone", ["first", "second"])
def test_a_blob_is_read_from_the_pack_that_is_there(
        tmp_path: Path, gone: str, capsys: pytest.CaptureFixture[str]) -> None:
    repo, first, second = _twins(tmp_path)
    _pack(repo, first if gone == "first" else second).unlink()
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=False)
    assert restorer.failures == 0
    assert (target / "b").read_bytes() == b"beta\n"
    assert (target / "a").read_bytes() == b"alpha\n"
    assert "Pack file not found" not in capsys.readouterr().err


def test_no_pack_there_names_the_first(tmp_path: Path) -> None:
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    _pack(repo, second).unlink()
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=False)
    assert restorer.failures == 1
    assert _rows(target) == [("b", f"pack not found: {first}")]
    assert (target / "a").read_bytes() == b"alpha\n"


def test_a_damaged_pack_is_named_before_a_missing_one(tmp_path: Path) -> None:
    """When no pack serves, the worst failure is listed: a copy that was
    read and failed says more than a pack not found (tier 1 the same)."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    data = bytearray(_pack(repo, second).read_bytes())
    data[20] ^= 0xFF
    _pack(repo, second).write_bytes(bytes(data))
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=False)
    assert restorer.failures == 1
    assert _rows(target) == [("b", f"pack damaged: {second}")]


def test_a_damaged_pack_is_passed_over(tmp_path: Path) -> None:
    repo, first, _second = _twins(tmp_path)
    data = bytearray(_pack(repo, first).read_bytes())
    data[20] ^= 0xFF
    _pack(repo, first).write_bytes(bytes(data))
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=False)
    assert restorer.failures == 0
    assert (target / "b").read_bytes() == b"beta\n"


def test_no_disc_is_asked_for_while_another_pack_is_there(
        tmp_path: Path) -> None:
    """At a terminal, the pack that is in a drive is read before any
    disc is asked for: the first pack is not, and 'q' would stop."""
    repo, first, _second = _twins(tmp_path)
    _pack(repo, first).unlink()
    asked: list[str] = []
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True,
                        prompt_in=lambda: "q\n", prompt_out=asked.append)
    assert restorer.failures == 0
    assert (target / "b").read_bytes() == b"beta\n"
    assert "is required for the next file" not in "".join(asked)
    assert restorer._search.interactive is True


def test_with_no_pack_there_the_discs_are_asked_for(tmp_path: Path) -> None:
    """Then the prompt runs; 'q' stops the restore."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    _pack(repo, second).unlink()
    asked: list[str] = []
    restorer = fb.PurePythonRestorer(repo, password=PASSWORD,
                                     interactive=True,
                                     prompt_in=lambda: "q\n",
                                     prompt_out=asked.append)
    with pytest.raises(fb.RestoreAbortedError):
        restorer.restore(tmp_path / "out")
    assert "is required for the next file" in "".join(asked)
    assert restorer._search.interactive is True


def test_a_skip_at_the_prompt_lists_the_file(tmp_path: Path) -> None:
    """'s' for the first pack (no catalog names its disc: no disc is
    asked for again), then the second is not asked for either."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    _pack(repo, second).unlink()
    answers = iter(["s\n"])
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True,
                        prompt_in=lambda: next(answers),
                        prompt_out=lambda _text: None)
    assert restorer.failures == 1
    assert _rows(target) == [("b", f"pack not found: {first}")]
    assert restorer._search.stop_asking


def test_a_pack_in_no_catalog_is_not_asked_for(tmp_path: Path) -> None:
    """The first pack is in no catalog (a pack a prune removed), the
    second is on disc DISC_B_0002; neither is in a drive.  Only the
    second pack's disc is asked for, by its label.  An 's' at a box that
    names no disc would have stopped all asking for the rest of the
    restore; an 's' for DISC_B_0002 skips that disc only.  The file is
    listed with the pack asked for (tier 1 the same)."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    _pack(repo, second).unlink()
    cat = tmp_path / "catalog.db"
    write_catalog(cat, [second], (Vol("DISC_B_0002"),))
    asked: list[str] = []
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True, catalog_path=cat,
                        prompt_in=lambda: "s\n", prompt_out=asked.append)
    said = "".join(asked)
    assert said.count("is required for the next file") == 1, said
    assert named_discs(said) == ("DISC_B_0002",)
    assert not restorer._search.stop_asking
    assert restorer._search.skipped_labels == ["DISC_B_0002"]
    assert _rows(target) == [("b", f"pack not found: {second}")]


def test_a_damaged_copy_is_read_once(tmp_path: Path) -> None:
    """The first pack is damaged in a drive, the second nowhere (no
    catalog): the damaged copy is not read again when the discs are
    asked for; the second pack's disc is asked for; 's'.  Listed as
    damaged, with the first pack."""
    repo, first, second = _twins(tmp_path)
    data = bytearray(_pack(repo, first).read_bytes())
    data[20] ^= 0xFF
    _pack(repo, first).write_bytes(bytes(data))
    _pack(repo, second).unlink()
    asked: list[str] = []
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True,
                        prompt_in=lambda: "s\n", prompt_out=asked.append)
    said = "".join(asked)
    assert said.count("is damaged") == 1, said
    assert said.count("is required for the next file") == 1, said
    # No catalog names a disc for either pack: the box names no disc,
    # and 's' there means no more discs, as for a blob in one pack.
    assert restorer._search.stop_asking
    assert restorer.failures == 1
    assert _rows(target) == [("b", f"pack damaged: {first}")]


def test_another_copy_of_a_damaged_pack_is_asked_for(tmp_path: Path) -> None:
    """The second pack's copy on disc DISC_A_0001 (in a drive) is
    damaged; the catalog places that pack on DISC_A_0001 and
    DISC_B_0002 too.  The first pack is in no catalog and in no drive.
    DISC_B_0002 is asked for by its label, as for a blob in one pack
    (#1072); the first pack gets no box naming no disc, so an 's' does
    not stop all asking.  The damaged copy is said once."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    disc = tmp_path / "discA"
    (disc / "data" / second[:2]).mkdir(parents=True)
    (disc / "volume_info.json").write_text(
        json.dumps({"label": "DISC_A_0001"}))
    data = bytearray(_pack(repo, second).read_bytes())
    data[20] ^= 0xFF
    (disc / "data" / second[:2] / second).write_bytes(bytes(data))
    _pack(repo, second).unlink()
    cat = tmp_path / "catalog.db"
    write_catalog(cat, [second], (Vol("DISC_A_0001"), Vol("DISC_B_0002")))
    asked: list[str] = []
    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True, catalog_path=cat,
                        pack_search_paths=[repo, disc], prompt_in=lambda: "s\n",
                        prompt_out=asked.append)
    said = "".join(asked)
    assert said.count("is required for the next file") == 1, said
    assert named_discs(said) == ("DISC_B_0002",)
    assert said.count("is damaged") == 1, said
    assert not restorer._search.stop_asking
    assert restorer._search.skipped_labels == ["DISC_B_0002"]
    assert _rows(target) == [("b", f"pack damaged: {second}")]


def test_a_disc_put_in_at_the_prompt_is_looked_at(tmp_path: Path) -> None:
    """No catalog: only the first pack is asked for (a box naming no
    disc).  The disc put in at that prompt holds the second pack; then
    's'.  The packs not asked for are looked for once more in the
    drives: the file is restored."""
    repo, first, second = _twins(tmp_path)
    _pack(repo, first).unlink()
    held = _pack(repo, second).read_bytes()
    _pack(repo, second).unlink()

    def insert() -> str:
        _pack(repo, second).write_bytes(held)
        return "s\n"

    target = tmp_path / "out"
    restorer = _restore(repo, target, interactive=True, prompt_in=insert,
                        prompt_out=lambda _text: None)
    assert restorer.failures == 0
    assert (target / "b").read_bytes() == b"beta\n"


def test_more_than_16_packs_are_named(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A blob the index lists in more than 16 packs: the first 16 are
    tried, and a line says so (tier 1 the same)."""
    restorer = fb.PurePythonRestorer(tmp_path, password=PASSWORD,
                                     interactive=False)
    locs = [fb.BlobLocation(pack_id=f"{i:02x}" * 32, offset=0, length=40,
                            blob_type="data") for i in range(17)]
    with pytest.raises(FileNotFoundError):
        restorer._read_blob_any("b1" * 32, locs)
    err = capsys.readouterr().err
    assert err.count("the index lists a blob in more than 16 packs; "
                     "the first 16 are tried.") == 1, err


def test_one_pack_listed_twice_is_one_location(tmp_path: Path) -> None:
    """Two index files that list the same entries (a repair, a rebuild):
    one location, not tried twice."""
    restorer = fb.PurePythonRestorer(tmp_path, password=PASSWORD,
                                     interactive=False)
    restorer._blob_index = {}
    restorer._blob_more = {}
    loc = fb.BlobLocation(pack_id="aa" * 32, offset=0, length=40,
                          blob_type="data")
    restorer._merge_index([("b1" * 32, loc)])
    restorer._merge_index([("b1" * 32, loc)])
    restorer._order_locations()
    assert restorer._blob_more == {}
    assert restorer._blob_index == {"b1" * 32: loc}


def test_a_blob_twice_in_one_index_file(tmp_path: Path) -> None:
    restorer = fb.PurePythonRestorer(tmp_path, password=PASSWORD,
                                     interactive=False)
    restorer._blob_index = {}
    restorer._blob_more = {}
    hi = fb.BlobLocation(pack_id="bb" * 32, offset=0, length=40,
                         blob_type="data")
    lo = fb.BlobLocation(pack_id="aa" * 32, offset=80, length=40,
                         blob_type="data")
    lo_early = fb.BlobLocation(pack_id="aa" * 32, offset=0, length=40,
                               blob_type="data")
    other = fb.BlobLocation(pack_id="cc" * 32, offset=0, length=40,
                            blob_type="data")
    restorer._merge_index([("b1" * 32, hi), ("c1" * 32, other),
                           ("b1" * 32, lo), ("b1" * 32, lo_early)])
    restorer._order_locations()
    # By pack id, then offset; one per pack.  The dict keeps the last.
    assert restorer._blob_more == {"b1" * 32: [lo_early, hi]}
    assert restorer._blob_index == {"b1" * 32: lo_early, "c1" * 32: other}
