"""The Python reader's disc search, ``DiscSearch`` (#884), tested directly.

Most tier-3 tests drive the search through ``PurePythonRestorer`` or
through its interface (``read_pack_range``, with ``prompt_in`` and
``prompt_out`` in place of stdin and stderr).  The tests here need a
helper of the search itself (the pack-copy helpers, catalog discovery,
the prompt's rendering of each catalog state), so they live in this one
file and nowhere else.  Moved here from ``test_tier3_pack_cache.py`` and
``test_restic_fallback.py``.
"""

from __future__ import annotations

import collections
import errno
import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from lcsas.restore import _disc_search as ds
from lcsas.restore import restic_fallback as fb
from lcsas.restore._disc_search import (
    EXIT_READER_QUIT,
    DiscSearch,
    RestoreAbortedError,
)
from tests.contract.disc_catalog import (
    NO_RECORD,
    NONE_LISTED,
    Vol,
    named_discs,
    newer_than,
    write_catalog,
)

from .tier3_repo_builder import PASSWORD, build_repo


def _search(
    tmp_path: Path, roots: list[Path] | None = None, **kw: object,
) -> tuple[DiscSearch, list[str]]:
    """A search over *roots* (default: an empty ``repo/data``) whose
    prompt text goes to the returned list."""
    repo_data = tmp_path / "repo" / "data"
    repo_data.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    kw.setdefault("prompt_out", out.append)
    search = DiscSearch(
        roots if roots is not None else [repo_data],
        repo_data=repo_data, log=lambda _msg: None,
        **kw,  # type: ignore[arg-type]
    )
    return search, out


# ── Pack cache helpers (from test_tier3_pack_cache.py) ───────────


def test_drain_fits_keeps_a_margin() -> None:
    gib = 1 << 30
    assert ds._drain_fits(free=10 * gib, total=100 * gib, need=8 * gib)
    assert not ds._drain_fits(free=10 * gib, total=100 * gib, need=9 * gib + 1)
    # 5% of a small drive.
    assert ds._drain_fits(free=200, total=1000, need=150)
    assert not ds._drain_fits(free=200, total=1000, need=151)
    assert not ds._drain_fits(free=100, total=1000, need=101)


def test_a_damaged_pack_is_not_kept_in_the_cache(tmp_path: Path) -> None:
    fs = ds._DiscFs()
    src = tmp_path / "pack"
    src.write_bytes(b"not what the id says")
    dst = tmp_path / "cache" / "data" / "ab" / ("ab" * 32)
    assert fs.copy_checked(src, dst, "ab" * 32, lambda _n: None) == (
        "mismatch", None,
    )
    assert not dst.exists()
    assert not dst.with_name(dst.name + ".part").exists()
    good = hashlib.sha256(src.read_bytes()).hexdigest()
    dst = tmp_path / "cache" / "data" / good[:2] / good
    assert fs.copy_checked(src, dst, good, lambda _n: None) == ("ok", None)
    assert dst.read_bytes() == src.read_bytes()


def test_a_pack_that_cannot_be_copied_is_tried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One unreadable pack (EIO) and one with bytes that do not match
    its id: each is tried once, the other packs are still copied, and
    the restore completes from the disc."""
    repo = build_repo(
        tmp_path, {f"f{i}.txt": f"file {i}\n".encode() for i in range(6)},
        pack_per_blob=True,
    )
    disc = tmp_path / "disc"
    shutil.move(str(repo / "data"), str(disc / "data"))
    (repo / "data").mkdir()
    packs = sorted(p for p in (disc / "data").rglob("*") if p.is_file())
    unreadable, padded = packs[0].name, packs[1]
    # Bytes after the last blob: every blob still reads, the hash does not.
    with open(padded, "ab") as f:
        f.write(b"\0")

    tries: collections.Counter[str] = collections.Counter()
    real_copy = ds._DiscFs._copy

    def copy(
        fs: ds._DiscFs, src: Path, dst: Path, pack_id: str, tick: object,
    ) -> bool:
        tries[pack_id] += 1
        if pack_id == unreadable:
            raise OSError(errno.EIO, "Input/output error")
        return real_copy(fs, src, dst, pack_id, tick)  # type: ignore[arg-type]

    monkeypatch.setattr(ds._DiscFs, "_copy", copy)
    cache = tmp_path / "cache"
    restorer = fb.PurePythonRestorer(
        repo, password=PASSWORD, pack_search_paths=[repo / "data", disc],
        interactive=False, pack_cache_dir=cache,
    )
    restorer.restore(tmp_path / "out")
    assert restorer.failures == 0
    for i in range(6):
        assert (tmp_path / "out" / f"f{i}.txt").read_bytes() == f"file {i}\n".encode()
    assert tries[unreadable] == 1
    assert tries[padded.name] == 1
    cached = {p.name for p in (cache / "data").rglob("*") if p.is_file()}
    assert cached == {p.name for p in packs} - {unreadable, padded.name}
    err = capsys.readouterr().err
    assert err.count("does not match its id") == 1
    assert err.count("Input/output error") == 1


def test_a_cache_that_cannot_be_made_is_off(tmp_path: Path) -> None:
    """The search's side of test_tier3_pack_cache's
    test_a_cache_that_cannot_be_made_is_turned_off: no cache, one log
    line."""
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    logged: list[str] = []
    search = DiscSearch(
        [tmp_path], pack_cache=blocker / "cache",
        repo_data=tmp_path / "data", log=logged.append,
    )
    assert search._pack_cache is None
    assert len(logged) == 1
    assert logged[0].startswith("Cannot create the pack cache")


def test_sizes_are_in_megabytes_of_1000000_bytes(tmp_path: Path) -> None:
    """#1227: as tier 1 says them, rounded up."""
    assert [ds._mb_ceil(n) for n in (0, 1, 1_000_000, 1_000_001, 24 << 20)
            ] == [0, 1, 1, 2, 26]


# ── Catalog discovery (from test_restic_fallback.py) ─────────────


class TestDiscoverCatalogDedup:
    def test_duplicate_search_paths_deduped(self, tmp_path: Path) -> None:
        # The same root listed twice: the second pass's candidates are
        # already in `seen` -> the dedup `continue` fires.  No
        # catalog.db anywhere -> None.
        d = tmp_path / "mnt"
        d.mkdir()
        search, _out = _search(tmp_path, [d, d])
        assert search._discover_catalog() is None

    def test_finds_catalog_in_search_path(self, tmp_path: Path) -> None:
        d = tmp_path / "mnt"
        d.mkdir()
        (d / "catalog.db").write_bytes(b"SQLite")
        search, _out = _search(tmp_path, [d])
        assert search._discover_catalog() == d / "catalog.db"


# ── The prompt's catalog states (from test_restic_fallback.py) ───


class TestSwapPromptCatalogStates:
    def test_hit_but_no_volume_mapping_line(self, tmp_path: Path) -> None:
        # Catalog knows the pack but lists no disc for it ->
        # the dedicated prompt line.
        search, out = _search(tmp_path)
        search._lookup_volume_labels = (  # type: ignore[method-assign]
            lambda pid: ([], search._CATALOG_HIT_NO_VOLS)
        )
        search._print_swap_prompt("a" * 32)
        assert "lists no disc for it" in "".join(out)

    def test_miss_says_how_to_pick_an_older_snapshot(
        self, tmp_path: Path,
    ) -> None:
        # #657 (tier-1 parity): a pack the catalog never saw may belong
        # to a snapshot newer than every disc.
        search, out = _search(tmp_path)
        search._lookup_volume_labels = (  # type: ignore[method-assign]
            lambda pid: ([], search._CATALOG_MISS)
        )
        search._print_swap_prompt("a" * 32)
        box = "".join(out).split("\n")
        i = box.index(
            "| (catalog has no record of this pack ID)                  |"
        )
        assert box[i + 1:i + 5] == [
            "| If the NEWEST data disc has already been read, this pack |",
            "| was never burned: the snapshot is newer than the discs.  |",
            "| Type 'q', then list the snapshots (--list-snapshots)     |",
            "| and restore an older one with --snapshot <id>.           |",
        ]

    def test_a_disc_whose_copy_cannot_be_read_is_said(
        self, tmp_path: Path,
    ) -> None:
        """#1227: the pack asked for is on the disc in the drive, but its
        copy cannot be read: the box says to clean that disc.  Not for
        another pack's copy, nor one in the repository's own folder."""
        pack, disc = "ab" * 32, tmp_path / "disc"
        repo_data = tmp_path / "repo" / "data"
        lines = [
            "| A disc in the drive has it, but it could not be read.    |",
            "| Take it out, clean it, put it back and press ENTER, or   |",
            "| insert another disc that has it.                         |",
        ]
        for root, asked, said in ((disc, pack, True),
                                  (disc, "cd" * 32, False),
                                  (repo_data, pack, False)):
            out: list[str] = []
            search = DiscSearch([repo_data, disc], repo_data=repo_data,
                                log=out.append, prompt_out=out.append)
            path = str(root / pack[:2] / pack)
            search._copy_roots[path] = root
            search._unreadable.add(path)
            search._print_swap_prompt(asked)
            box = "".join(out).split("\n")
            i = box.index(
                "| A disc is required for the next file.                    |")
            assert (box[i + 1:i + 4] == lines) is said, box

    def test_hit_does_not_mention_older_snapshots(self, tmp_path: Path) -> None:
        search, out = _search(tmp_path)
        search._lookup_volume_labels = (  # type: ignore[method-assign]
            lambda pid: (["LCSAS_BD25_2026_0001"], "hit")
        )
        search._print_swap_prompt("a" * 32)
        assert "--list-snapshots" not in "".join(out)

    @pytest.mark.parametrize(
        "lookup",
        [
            None,
            ([], "hit-no-vols"),
            ([], "miss"),
            (["LCSAS_CD700_2026_0002", "L" * 56 + "0042"], "hit"),
        ],
    )
    def test_every_box_line_is_60_columns(
        self, tmp_path: Path, lookup: tuple[list[str], str] | None,
    ) -> None:
        # rc6 (#476 drill, F10): the "Pack ... is required" line was 65
        # columns in a 60-column box, the same text as tier 1's.  Every
        # line from the top border to the bottom one must be 60 wide, a
        # long label or path included (cut from the left, keeping its end).
        search, out = _search(tmp_path, [tmp_path / ("m" * 80)])
        search._lookup_volume_labels = (  # type: ignore[method-assign]
            lambda pid: lookup
        )
        search._print_swap_prompt("ab" * 32)
        err = "".join(out)
        box = err[err.index("+---"): err.rindex("+") + 1].split("\n")
        assert len(box) >= 8, err
        for line in box:
            assert len(line) == 60, f"{len(line)} columns: {line!r}"
        # #1008: no pack id on the heir's screen.
        assert "| A disc is required for the next file.                    |" in box
        assert "abababab" not in box
        if lookup is not None and lookup[0]:
            assert any(line.endswith("LLL0042 |") for line in box), box


# ── Which discs the prompt names: tier 1's rule (#896) ─────────────
#
# Every volume holding the pack that is not DESTROYED, newest volume
# (highest volume number) first, at most 8: the newest ones
# (catalog.c::lcsas_catalog_volumes_for_pack, the prompt in
# disc_locator.c; recovery/docs/TIERS.txt).  The labels are chosen so
# that newest-first is neither label order nor oldest-first: a BD25
# volume consolidated onto a later BD50 one.  The contract table runs
# the same cases on both readers (tests/contract/restore_contract.py,
# "disc prompt: ...").

_PACK = "c3" * 32
_OLD = "LCSAS_BD25_2026_0001"
_NEW = "LCSAS_BD50_2026_0002"
_NEWER_THAN = "| It is on a disc newer than:                              |"


def _prompt(
    tmp_path: Path, vols: list[Vol], *, knows_pack: bool = True,
    more_roots: list[Path] | None = None,
) -> str:
    """The prompt for a pack on no disc, with a catalog (``--catalog``)
    recording *vols*."""
    catalog = tmp_path / "catalog.db"
    write_catalog(catalog, [_PACK], vols, knows_pack=knows_pack)
    repo_data = tmp_path / "repo" / "data"
    search, out = _search(
        tmp_path, [repo_data, *(more_roots or [])], catalog_path=catalog,
        interactive=True, prompt_in=lambda: "q\n",
    )
    with pytest.raises(RestoreAbortedError):
        search.read_pack_range(_PACK, 0, 1)
    return "".join(out)


def _prompt_names(
    tmp_path: Path, vols: list[Vol], *, knows_pack: bool = True,
    more_roots: list[Path] | None = None,
) -> tuple[str, ...] | str:
    """The discs the prompt names (``named_discs``)."""
    return named_discs(_prompt(tmp_path, vols, knows_pack=knows_pack,
                               more_roots=more_roots))


def _newer_than(box: str) -> str | None:
    """The disc the "It is on a disc newer than:" hint names, if any."""
    lines = box.splitlines()
    if _NEWER_THAN not in lines:
        return None
    return lines[lines.index(_NEWER_THAN) + 1][4:-1].strip()


class TestPromptNamesTier1Discs:
    @pytest.mark.parametrize(("vols", "knows", "named"), [
        pytest.param([Vol(_OLD)], True, (_OLD,), id="one volume"),
        pytest.param([Vol(_OLD), Vol(_NEW)], True, (_NEW, _OLD),
                     id="two volumes, newest first"),
        pytest.param([Vol(_OLD), Vol(_NEW, "DESTROYED", "DESTROYED")], True,
                     (_OLD,), id="one of two DESTROYED"),
        pytest.param([Vol(_OLD, "DEPRECATED"), Vol(_NEW)], True, (_NEW, _OLD),
                     id="one of two DEPRECATED, its disc on the shelf"),
        pytest.param([Vol(_OLD, lost=True), Vol(_NEW)], True, (_NEW, _OLD),
                     id="one of two lost"),
        pytest.param([Vol(_OLD, disc=None)], True, (_OLD,),
                     id="a volume with no disc recorded"),
        pytest.param([Vol(_OLD, "DESTROYED", "DESTROYED")], True,
                     NONE_LISTED, id="its only volume DESTROYED"),
        pytest.param([Vol(_OLD), Vol(_NEW)], False, NO_RECORD,
                     id="pack unknown to the catalog"),
    ])
    def test_named(
        self, tmp_path: Path, vols: list[Vol], knows: bool,
        named: tuple[str, ...] | str,
    ) -> None:
        assert _prompt_names(tmp_path, vols, knows_pack=knows) == named

    def test_every_status_but_destroyed_newest_first(
        self, tmp_path: Path,
    ) -> None:
        labels = [_OLD] + [f"LCSAS_BD25_2026_000{n}" for n in range(2, 7)]
        vols = [
            Vol(labels[0], "DEPRECATED"),           # consolidated, kept
            Vol(labels[1], "DESTROYED", "DESTROYED"),
            Vol(labels[2], lost=True),
            Vol(labels[3], "CONSOLIDATING"),
            Vol(labels[4], "BURNED", disc=None),
            Vol(labels[5], "VERIFIED"),
        ]
        assert _prompt_names(tmp_path, vols) == (
            labels[5], labels[4], labels[3], labels[2], labels[0],
        )

    def test_at_most_eight_discs_the_newest(self, tmp_path: Path) -> None:
        # Tier 1 has room for 8 (vols[8]): the 8 newest.
        labels = [f"LCSAS_BD25_2026_{n:04d}" for n in range(1, 11)]
        assert _prompt_names(tmp_path, [Vol(lbl) for lbl in labels]) == (
            tuple(reversed(labels))[:8]
        )

    def test_destroyed_in_a_newer_catalog_copy_is_not_named(
        self, tmp_path: Path,
    ) -> None:
        # #635 unions every catalog seen.  The --catalog one (an older
        # disc's) still says VERIFIED; the one on the disc in the drive
        # (newer) says the volume was destroyed since: not named.
        disc = tmp_path / "media" / "cdrom"
        disc.mkdir(parents=True)
        write_catalog(disc / "catalog.db", [_PACK],
                      [Vol(_OLD, "DESTROYED", "DESTROYED"), Vol(_NEW)])
        assert _prompt_names(
            tmp_path, [Vol(_OLD), Vol(_NEW)], more_roots=[disc],
        ) == (_NEW,)


class TestNewerThanHint:
    """The pack is in the catalog on no disc it lists: tier 3 names the
    newest disc and says the pack is on a newer one (#635; tier 1 too
    since #957).  That disc is never a DESTROYED one (#896)."""

    def test_names_the_newest_disc(self, tmp_path: Path) -> None:
        box = _prompt(tmp_path, [Vol(_OLD, holds=False),
                                 Vol(_NEW, holds=False)])
        assert named_discs(box) == newer_than(_NEW)
        assert _newer_than(box) == _NEW

    def test_never_a_destroyed_disc(self, tmp_path: Path) -> None:
        box = _prompt(tmp_path, [
            Vol(_OLD, holds=False),
            Vol(_NEW, "DESTROYED", "DESTROYED", holds=False),
        ])
        assert named_discs(box) == newer_than(_OLD)
        assert _newer_than(box) == _OLD

    def test_never_a_disc_a_newer_catalog_copy_says_is_destroyed(
        self, tmp_path: Path,
    ) -> None:
        disc = tmp_path / "media" / "cdrom"
        disc.mkdir(parents=True)
        write_catalog(disc / "catalog.db", [_PACK], [
            Vol(_OLD, holds=False),
            Vol(_NEW, "DESTROYED", "DESTROYED", holds=False),
        ])
        box = _prompt(tmp_path, [Vol(_OLD, holds=False),
                                 Vol(_NEW, holds=False)],
                      more_roots=[disc])
        assert _newer_than(box) == _OLD

    def test_no_hint_when_every_disc_is_destroyed(
        self, tmp_path: Path,
    ) -> None:
        box = _prompt(tmp_path, [Vol(_OLD, "DESTROYED", "DESTROYED")])
        assert named_discs(box) == NONE_LISTED
        assert _newer_than(box) is None


def test_name_discs_reads_each_catalog_once(tmp_path: Path) -> None:
    """#983: the discs of many packs not found are named with each
    catalog in reach read once, not once per pack (a disc catalog on an
    optical drive); packs are grouped by the answer."""
    disc = tmp_path / "media" / "cdrom"
    disc.mkdir(parents=True)
    packs = [f"{n:064x}" for n in range(1, 301)]
    write_catalog(disc / "catalog.db", packs[:200], [Vol(_OLD)])
    reads: list[Path] = []

    class CountingFs(ds._DiscFs):
        def _read_range(self, path: Path, offset: int, length: int) -> bytes:
            if path.name == "catalog.db" and length == -1:
                reads.append(path)
            return super()._read_range(path, offset, length)

    search, _out = _search(tmp_path, [disc], fs=CountingFs())
    try:
        lines = search.name_discs(packs)
    finally:
        search.close()
    # The first pack's lookup reads it (once found as --catalog, once
    # among the catalogs in reach); no other pack's does.
    assert len(reads) <= 2, reads
    assert lines[1:3] == [
        f"  200 pack(s): It is on any disc labelled: {_OLD}",
        "  100 pack(s): It is on none of the discs the catalog lists.",
    ], lines
    assert not any("\t" in line for line in lines)
    assert search.name_discs([]) == []


# ── The prompt loop, through read_pack_range (from test_restic_fallback.py,
#    TestInteractiveFindPackPath) ──────────────────────────────────


class TestInteractiveReadPackRange:
    def test_eof_on_stdin_gives_up(self, tmp_path: Path) -> None:
        # End of input -> "" -> the whole restore stops (#658: was
        # FileNotFoundError, which failed only this file).
        d = tmp_path / "mnt"
        d.mkdir()
        search, out = _search(tmp_path, [d], interactive=True,
                              prompt_in=lambda: "")
        with pytest.raises(RestoreAbortedError) as ei:
            search.read_pack_range("deadbeef" * 8, 0, 1)
        assert ei.value.exit_code == EXIT_READER_QUIT == 75
        assert not isinstance(ei.value, OSError)
        assert "input ended" in "".join(out)

    def test_q_aborts(self, tmp_path: Path) -> None:
        # 'q' -> abort message + the whole restore stops (#658).
        d = tmp_path / "mnt"
        d.mkdir()
        search, out = _search(tmp_path, [d], interactive=True,
                              prompt_in=lambda: "q\n")
        with pytest.raises(RestoreAbortedError) as ei:
            search.read_pack_range("deadbeef" * 8, 0, 1)
        assert ei.value.exit_code == EXIT_READER_QUIT
        # #1008: one way to carry on, the script's (resume.sh): the
        # reader says only that it stopped.
        assert str(ei.value) == ("Stopped at the disc prompt.  Files "
                                 "restored so far are kept.")
        assert "aborted by user" not in "".join(out)
        assert "".join(out).endswith("> \n")

    def test_retries_exhausted_still_fails_only_the_file(
        self, tmp_path: Path,
    ) -> None:
        # ENTER every time, never found: FileNotFoundError, a per-file
        # failure, as before.  The number of prompts is bounded.
        d = tmp_path / "mnt"
        d.mkdir()
        search, out = _search(tmp_path, [d], interactive=True,
                              prompt_in=lambda: "\n")
        with pytest.raises(FileNotFoundError, match="Pack file not found"):
            search.read_pack_range("deadbeef" * 8, 0, 1)
        prompts = "".join(out).count("is required for the next file")
        assert prompts == DiscSearch._DISC_SWAP_MAX_RETRIES

    def test_found_after_retry(self, tmp_path: Path) -> None:
        # The first ENTER finds nothing ("still not found"), then the
        # pack appears and its bytes are returned.
        d = tmp_path / "mnt"
        d.mkdir()
        pack_id = "deadbeef" * 8
        presses: list[int] = []

        def enter() -> str:
            presses.append(1)
            if len(presses) == 2:  # the disc goes in before the 2nd ENTER
                (d / pack_id).write_bytes(b"0123456789")
            return "\n"

        search, out = _search(tmp_path, [d], interactive=True,
                              prompt_in=enter)
        assert search.read_pack_range(pack_id, 2, 3) == b"234"
        err = "".join(out)
        assert "still not found" in err
        assert "[lcsas-restore] found the disc; continuing." in err
        assert "deadbeef" not in err  # #1008: no pack id on the screen
        assert len(presses) == 2


# ── #1008: the disc box and the closing lines, as tier 1's ─────────


def _labelled(path: Path, label: str | None) -> Path:
    path.mkdir(parents=True)
    if label:
        (path / "volume_info.json").write_text(json.dumps({"label": label}))
    return path


class TestDiscsInTheBox1008:
    def _wrong_disc(self, tmp_path: Path, roots: list[Path]) -> str:
        answers = iter(["\n", "q\n"])
        search, out = _search(tmp_path, roots, interactive=True,
                              prompt_in=lambda: next(answers))
        with pytest.raises(RestoreAbortedError):
            search.read_pack_range("deadbeef" * 8, 0, 1)
        return "".join(out)

    def test_wrong_disc_names_the_discs_in_the_drives(self, tmp_path: Path) -> None:
        a = _labelled(tmp_path / "A", "DISC_A_0001")
        b = _labelled(tmp_path / "B", "DISC_B_0002")
        plain = _labelled(tmp_path / "plain", None)
        gone = tmp_path / "gone"
        err = self._wrong_disc(tmp_path, [a, gone, plain, b])
        assert ("(still not found -- the discs in the drives are DISC_A_0001, "
                "DISC_B_0002; check the disc labels and try again)") in err
        # A disc taken out is not listed; a plain folder still is (a
        # long path is cut from the left in the box).
        assert "/gone " not in err
        assert err.count("/plain ") == 2

    def test_wrong_disc_names_the_one_disc(self, tmp_path: Path) -> None:
        a = _labelled(tmp_path / "A", "DISC_A_0001")
        err = self._wrong_disc(tmp_path, [a])
        assert ("(still not found -- the disc in the drive is DISC_A_0001; "
                "check the disc label and try again)") in err

    def test_the_right_disc_with_an_unreadable_pack_1354(
        self, tmp_path: Path,
    ) -> None:
        # The disc the box asks for is in, but the pack is not found on
        # it: no word about the label (tier 1's words).
        a = _labelled(tmp_path / "A", "DISC_A_0001")
        cat = tmp_path / "catalog.db"
        write_catalog(cat, ["deadbeef" * 8],
                      (Vol("DISC_A_0001"), Vol("DISC_B_0002")))
        answers = iter(["\n", "q\n"])
        search, out = _search(tmp_path, [a], interactive=True,
                              catalog_path=cat,
                              prompt_in=lambda: next(answers))
        with pytest.raises(RestoreAbortedError):
            search.read_pack_range("deadbeef" * 8, 0, 1)
        said = "".join(out)
        assert ("(still not found -- disc DISC_A_0001 is in the drive, but "
                "the data of this file cannot be read from it: clean the disc "
                "and press ENTER, try another disc that has it, or type 's')\n"
                ) in said
        assert "check the disc label" not in said

    def test_no_disc_at_all(self, tmp_path: Path) -> None:
        err = self._wrong_disc(tmp_path, [tmp_path / "gone"])
        assert err.count("|   (no disc found)") == 2
        assert "(still not found -- check the disc label and try again)" in err


class TestReportSkips1008:
    """Word for word tier 1's lcsas_disc_locator_report_skips
    (recovery/tests/test_disc_locator.c)."""

    def test_named_discs(self, tmp_path: Path) -> None:
        search, _ = _search(tmp_path)
        search.skipped_labels = ["DISC_B_0002", "DISC_A_0001"]
        search.skipped_misses = 3
        assert search.report_skips(4, 7, True) == [
            "finished with errors: 4 of 7 files were restored; 3 need discs "
            "DISC_B_0002, DISC_A_0001."]
        assert search.report_skips(6, 7, False) == [
            "finished with errors: 6 of 7 files were restored; 1 was not.",
            "Skipped discs: DISC_B_0002, DISC_A_0001."]
        search.skipped_labels = ["DISC_B_0002"]
        assert search.report_skips(6, 7, True) == [
            "finished with errors: 6 of 7 files were restored; 1 needs disc "
            "DISC_B_0002."]

    def test_no_total_and_no_discs_named(self, tmp_path: Path) -> None:
        search, _ = _search(tmp_path)
        search.stop_asking = True
        search.skipped_misses = 2
        assert search.report_skips(1, None, True) == [
            "finished with errors: 1 file was restored; the others need a "
            "disc that was not in a drive.",
            "No disc was asked for after the answer 's'."]
        assert search.report_skips(0, None, False)[0] == (
            "finished with errors: 0 files were restored; some were not.")

    def test_no_answer_s(self, tmp_path: Path) -> None:
        search, _ = _search(tmp_path)
        assert search.report_skips(2, 3, True) == [
            "finished with errors: 2 of 3 files were restored; 1 needs a "
            "disc that was not in a drive."]
        # A total below the files made is no total.
        assert search.report_skips(5, 3, False) == [
            "finished with errors: 5 files were restored; some were not."]


# ── #1072: a copy whose bytes fail authentication is set aside ────


class _DamagedError(Exception):
    """What the test's decode raises for bytes that fail it."""


_PACK_1072 = "10" * 32
_GOOD_1072 = b"0123456789abcdef"


def _copy_1072(root: Path, data: bytes, label: str | None = None) -> Path:
    """*root* as a disc holding a copy of ``_PACK_1072`` (*data*)."""
    _labelled(root, label)
    pack = root / "data" / _PACK_1072[:2] / _PACK_1072
    pack.parent.mkdir(parents=True)
    pack.write_bytes(data)
    return pack


def _check_1072(data: bytes) -> bytes:
    """Accept only the bytes written, either half of the copy (a MAC
    check, for the test)."""
    if data not in (_GOOD_1072[:8], _GOOD_1072[8:]):
        raise _DamagedError(data)
    return data


_BAD_1072 = b"0123X56789abcdef"      # one byte changed, inside 0..8


def _read_1072(search: DiscSearch, offset: int = 0, length: int = 8) -> bytes:
    return search.read_blob(_PACK_1072, offset, length, _check_1072,
                            (_DamagedError,))


class TestAnotherCopy1072:
    def test_two_copies_the_first_damaged(self, tmp_path: Path) -> None:
        bad = _copy_1072(tmp_path / "A", _BAD_1072)
        good = _copy_1072(tmp_path / "B", _GOOD_1072)
        search, out = _search(tmp_path, [tmp_path / "A", tmp_path / "B"])
        assert _read_1072(search) == _GOOD_1072[:8]
        said = "".join(out)
        assert (f"[lcsas-restore] the copy at {bad} is damaged; looking for "
                "another copy.\n") in said
        assert f"[lcsas-restore] read from another copy at {good}.\n" in said

    def test_every_copy_damaged(self, tmp_path: Path) -> None:
        _copy_1072(tmp_path / "A", _BAD_1072)
        _copy_1072(tmp_path / "B", _BAD_1072)
        search, out = _search(tmp_path, [tmp_path / "A", tmp_path / "B"])
        # The first failure, not "not found": the pack is damaged.
        with pytest.raises(_DamagedError):
            _read_1072(search)
        said = "".join(out)
        assert said.count("is damaged; looking for another copy.") == 2
        assert "read from another copy" not in said

    def test_set_aside_for_one_blob_only(self, tmp_path: Path) -> None:
        # Damage spoils one blob of a pack: the same copy serves the next.
        _copy_1072(tmp_path / "A", _BAD_1072)
        search, _ = _search(tmp_path, [tmp_path / "A"])
        with pytest.raises(_DamagedError):
            _read_1072(search)
        assert _read_1072(search, 8, 8) == _GOOD_1072[8:]

    def test_read_pack_range_checks_nothing(self, tmp_path: Path) -> None:
        _copy_1072(tmp_path / "A", _BAD_1072)
        search, out = _search(tmp_path, [tmp_path / "A"])
        assert search.read_pack_range(_PACK_1072, 0, 8) == _BAD_1072[:8]
        assert out == []

    def _prompted(self, tmp_path: Path, vols: tuple[Vol, ...],
                  answer: str) -> tuple[DiscSearch, str, BaseException]:
        """Disc A (in the drive) holds a damaged copy; the catalog puts
        the pack on *vols*; *answer* at any prompt."""
        _copy_1072(tmp_path / "A", _BAD_1072, "DISC_A_0001")
        cat = tmp_path / "catalog.db"
        write_catalog(cat, [_PACK_1072], vols)
        search, out = _search(tmp_path, [tmp_path / "A"], interactive=True,
                              catalog_path=cat, prompt_in=lambda: answer)
        with pytest.raises((_DamagedError, RestoreAbortedError)) as ei:
            _read_1072(search)
        return search, "".join(out), ei.value

    def test_the_prompt_names_the_other_disc(self, tmp_path: Path) -> None:
        _, said, exc = self._prompted(
            tmp_path, (Vol("DISC_A_0001"), Vol("DISC_B_0002")), "q\n")
        assert isinstance(exc, RestoreAbortedError)
        # Not the disc in the drive, whose copy failed.
        assert named_discs(said) == ("DISC_B_0002",)

    def test_s_for_the_other_disc(self, tmp_path: Path) -> None:
        search, said, exc = self._prompted(
            tmp_path, (Vol("DISC_A_0001"), Vol("DISC_B_0002")), "s\n")
        # Damaged (not "not found"): every copy at hand failed.
        assert isinstance(exc, _DamagedError)
        assert search.skipped_labels == ["DISC_B_0002"]
        assert "skipping disc DISC_B_0002" in said
        # The next damaged read asks for no disc: B is skipped.
        with pytest.raises(_DamagedError):
            _read_1072(search)
        assert "".join(said).count("is required for the next file") == 1

    def test_no_other_disc_no_prompt(self, tmp_path: Path) -> None:
        search, said, exc = self._prompted(
            tmp_path, (Vol("DISC_A_0001"),), "q\n")
        assert isinstance(exc, _DamagedError)
        assert "is required for the next file" not in said
        assert search.skipped_misses == 0

    def test_found_after_enter(self, tmp_path: Path) -> None:
        # The other disc goes in at the prompt: read from it.
        _copy_1072(tmp_path / "A", _BAD_1072, "DISC_A_0001")
        cat = tmp_path / "catalog.db"
        write_catalog(cat, [_PACK_1072],
                      (Vol("DISC_A_0001"), Vol("DISC_B_0002")))
        mnt = tmp_path / "mnt"
        mnt.mkdir()

        def insert() -> str:
            _copy_1072(mnt / "B", _GOOD_1072, "DISC_B_0002")
            return "\n"

        search, out = _search(tmp_path, [tmp_path / "A", mnt],
                              interactive=True, catalog_path=cat,
                              prompt_in=insert)
        assert _read_1072(search) == _GOOD_1072[:8]
        said = "".join(out)
        assert named_discs(said) == ("DISC_B_0002",)
        assert "[lcsas-restore] found the disc; continuing." in said
        assert "read from another copy at" in said

    def test_after_s_at_a_box_naming_no_disc(self, tmp_path: Path) -> None:
        _copy_1072(tmp_path / "A", _BAD_1072)
        search, out = _search(tmp_path, [tmp_path / "A"], interactive=True,
                              prompt_in=lambda: "q\n")
        search.stop_asking = True
        with pytest.raises(_DamagedError):
            _read_1072(search)
        assert "is required for the next file" not in "".join(out)
        assert search.skipped_misses == 0


class TestRestorerReadsAnotherCopy1072:
    """The Python reader end to end: a blob that fails its MAC in one
    copy of its pack is read from another (tier 1: test_repo.c)."""

    def _run(self, tmp_path: Path, *, both_bad: bool) -> tuple[Path, str]:
        layout: dict[str, list[str]] = {}
        repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"bravo\n"},
                          pack_per_blob=True, layout=layout)
        (pack,) = layout["b"]
        mine = repo / "data" / pack[:2] / pack
        disc = tmp_path / "disc"
        other = disc / "data" / pack[:2] / pack
        other.parent.mkdir(parents=True)
        data = bytearray(mine.read_bytes())
        data[len(data) // 2] ^= 0xFF          # inside the one blob
        other.write_bytes(bytes(data))        # found first: damaged
        if both_bad:
            mine.write_bytes(bytes(data))
        out: list[str] = []
        with fb.quiet_log():
            r = fb.PurePythonRestorer(
                repo, password=PASSWORD, interactive=False,
                pack_search_paths=[disc, repo / "data"],
                prompt_out=out.append)
            target = tmp_path / "out"
            r.restore(target=target)
        return target, "".join(out)

    def test_read_from_the_second_copy(self, tmp_path: Path) -> None:
        target, said = self._run(tmp_path, both_bad=False)
        assert (target / "b").read_bytes() == b"bravo\n"
        assert not (target / "RESTORE_FAILURES.txt").exists()
        assert re.search(r"\[lcsas-restore\] the copy at \S+/disc/data/\S+ "
                         r"is damaged; looking for another copy\.", said)
        assert re.search(r"\[lcsas-restore\] read from another copy at "
                         r"\S+/repo/data/\S+\.", said)

    def test_every_copy_damaged(self, tmp_path: Path) -> None:
        target, said = self._run(tmp_path, both_bad=True)
        assert not (target / "b").exists()
        assert re.search(r"(?m)\bb\tpack damaged: [0-9a-f]{64}\t",
                         (target / "RESTORE_FAILURES.txt").read_text())
        assert said.count("is damaged; looking for another copy.") == 2
        assert "read from another copy" not in said


# ── #1134: a copy that cannot be opened or read ───────────────────


class _ShutFs(ds._DiscFs):
    """Reading a path in ``shut`` fails with EIO (a disc that needs
    reseating), until it is taken out of the set."""

    def __init__(self, shut: set[Path]) -> None:
        super().__init__()
        self.shut = shut

    def _read_range(self, path: Path, offset: int, length: int) -> bytes:
        if path in self.shut:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return super()._read_range(path, offset, length)


class TestUnreadableCopy1134:
    def test_the_prompt_offers_its_disc_again(self, tmp_path: Path) -> None:
        # A damaged copy on A, then one on B that cannot be read: B is
        # asked for again (reseating may help), never A (tier 1 too).
        _copy_1072(tmp_path / "A", _BAD_1072, "DISC_A_0001")
        shut = _copy_1072(tmp_path / "B", _GOOD_1072, "DISC_B_0002")
        cat = tmp_path / "catalog.db"
        write_catalog(cat, [_PACK_1072],
                      (Vol("DISC_A_0001"), Vol("DISC_B_0002")))
        search, out = _search(tmp_path, [tmp_path / "A", tmp_path / "B"],
                              interactive=True, catalog_path=cat,
                              prompt_in=lambda: "q\n", fs=_ShutFs({shut}))
        with pytest.raises(RestoreAbortedError):
            _read_1072(search)
        assert named_discs("".join(out)) == ("DISC_B_0002",)

    def test_enter_reads_it_again(self, tmp_path: Path) -> None:
        # The copy could not be read; the reader reseats the disc and
        # presses ENTER: it is read again, and serves.
        shut = _copy_1072(tmp_path / "B", _GOOD_1072, "DISC_B_0002")
        cat = tmp_path / "catalog.db"
        write_catalog(cat, [_PACK_1072], (Vol("DISC_B_0002"),))
        fs = _ShutFs({shut})
        answers = iter(["\n", "q\n"])

        def reseat() -> str:
            fs.shut.clear()
            return next(answers)

        search, out = _search(tmp_path, [tmp_path / "B"], interactive=True,
                              catalog_path=cat, prompt_in=reseat, fs=fs)
        assert _read_1072(search) == _GOOD_1072[:8]
        said = "".join(out)
        assert named_discs(said) == ("DISC_B_0002",)
        assert "[lcsas-restore] found the disc; continuing." in said

    def test_no_catalog_line_without_a_box(self, tmp_path: Path) -> None:
        # Damaged in the only disc its (auto-discovered) catalog lists:
        # no box, so the catalog is not named either.
        disc = tmp_path / "A"
        _copy_1072(disc, _BAD_1072, "DISC_A_0001")
        write_catalog(disc / "catalog.db", [_PACK_1072],
                      (Vol("DISC_A_0001"),))
        search, out = _search(tmp_path, [disc], interactive=True,
                              prompt_in=lambda: "q\n")
        with pytest.raises(_DamagedError):
            _read_1072(search)
        said = "".join(out)
        assert "is required for the next file" not in said
        assert "auto-discovered catalog" not in said
        # A box names it, once.
        with pytest.raises(RestoreAbortedError):
            search.read_pack_range("20" * 32, 0, 8)
        said = "".join(out)
        assert said.count(
            f"[lcsas-restore] auto-discovered catalog at {disc}/catalog.db"
        ) == 1


# ── #1354: copies in the pack cache ───────────────────────────────


_PACK_1354 = hashlib.sha256(_GOOD_1072).hexdigest()


def _disc_1354(root: Path, data: bytes) -> Path:
    pack = root / "data" / _PACK_1354[:2] / _PACK_1354
    pack.parent.mkdir(parents=True)
    pack.write_bytes(data)
    return pack


def _read_1354(search: DiscSearch) -> bytes:
    return search.read_blob(_PACK_1354, 0, 8, _check_1072, (_DamagedError,))


class _CountingFs(ds._DiscFs):
    """Counts the copies made, and fails them while ``broken``."""

    def __init__(self, broken: bool = False) -> None:
        super().__init__()
        self.copies = 0
        self.broken = broken

    def _copy(self, src: Path, dst: Path, pack_id: str, tick: object) -> bool:
        self.copies += 1
        if self.broken:
            raise OSError(errno.EIO, "Input/output error")
        return super()._copy(src, dst, pack_id, tick)  # type: ignore[arg-type]


class TestPackCache1354:
    def test_a_bad_copy_is_copied_again_from_its_disc(
        self, tmp_path: Path,
    ) -> None:
        # What a power cut can leave: a pack in the cache with wrong
        # bytes.  Its disc is in the drive: read there, and copied again.
        good = _disc_1354(tmp_path / "disc", _GOOD_1072)
        cached = _disc_1354(tmp_path / "cache", _BAD_1072)
        fs = _CountingFs()
        search, out = _search(tmp_path, [tmp_path / "disc"],
                              pack_cache=tmp_path / "cache", fs=fs)
        search.set_index_packs([_PACK_1354])
        assert _read_1354(search) == _GOOD_1072[:8]
        assert cached.read_bytes() == _GOOD_1072
        assert f"read from another copy at {good}." in "".join(out)
        good.unlink()       # the next blob comes from the cache
        assert _read_1354(search) == _GOOD_1072[:8]
        assert fs.copies == 1

    def test_a_bad_copy_stays_when_its_disc_is_not_there(
        self, tmp_path: Path,
    ) -> None:
        # The rest of it may be good.
        cached = _disc_1354(tmp_path / "cache", _BAD_1072)
        search, _ = _search(tmp_path, pack_cache=tmp_path / "cache")
        search.set_index_packs([_PACK_1354])
        with pytest.raises(_DamagedError):
            _read_1354(search)
        assert cached.read_bytes() == _BAD_1072

    def test_enter_copies_a_pack_that_could_not_be_copied(
        self, tmp_path: Path,
    ) -> None:
        # The disc was not copied in full; the reader cleans it and
        # presses ENTER (for another pack): it is copied now.
        _disc_1354(tmp_path / "disc", _GOOD_1072)
        fs = _CountingFs(broken=True)

        def clean() -> str:
            fs.broken = False
            return next(answers)

        answers = iter(["\n", "q\n"])
        search, _ = _search(tmp_path, [tmp_path / "disc"], interactive=True,
                            pack_cache=tmp_path / "cache", fs=fs,
                            prompt_in=clean)
        search.set_index_packs([_PACK_1354])
        for _ in range(3):
            assert _read_1354(search) == _GOOD_1072[:8]
        assert fs.copies == 1       # not once for each blob
        with pytest.raises(RestoreAbortedError):
            search.read_pack_range("20" * 32, 0, 8)
        assert fs.copies == 2
        cached = tmp_path / "cache" / "data" / _PACK_1354[:2] / _PACK_1354
        assert cached.read_bytes() == _GOOD_1072

    @pytest.mark.parametrize("err", [errno.EIO, errno.ENOSPC])
    def test_a_copy_the_disk_did_not_take_is_not_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int,
    ) -> None:
        src = _disc_1354(tmp_path / "disc", _GOOD_1072)
        dst = tmp_path / "cache" / "data" / _PACK_1354[:2] / _PACK_1354

        def fsync(_fd: int) -> None:
            assert not dst.exists()     # flushed before it gets its name
            raise OSError(err, "no")

        monkeypatch.setattr(ds.os, "fsync", fsync)
        outcome, exc = ds._DiscFs().copy_checked(
            src, dst, _PACK_1354, lambda _n: None)
        assert outcome != "ok" and exc is not None
        assert not dst.exists()
        assert list(dst.parent.iterdir()) == []

    def test_a_file_system_without_a_flush_is_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        src = _disc_1354(tmp_path / "disc", _GOOD_1072)
        dst = tmp_path / "cache" / "data" / _PACK_1354[:2] / _PACK_1354

        def fsync(_fd: int) -> None:
            raise OSError(errno.EINVAL, "no")

        monkeypatch.setattr(ds.os, "fsync", fsync)
        assert ds._DiscFs().copy_checked(
            src, dst, _PACK_1354, lambda _n: None) == ("ok", None)
        assert dst.read_bytes() == _GOOD_1072
