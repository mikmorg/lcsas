"""Characterization of the password state (rc16 C2: #1160, #1157, #1159).

What LCSAS says and writes about a repository's password comes from
three places today: the config's ``split`` keys, the catalog's recorded
split (``key_escrow``) and the key file recorded for the repository
(``repositories.encryption_key_id``).  C2 moves every reader and writer
of them into one module.  This file pins, byte for byte, what the owner
and the heir are told today, so the move cannot change a byte
unannounced:

* the three split drift texts ``stage`` refuses with, the warning and
  the volume NOTE that ``--allow-split-drift`` leaves, and the warning
  and ``split_drift`` JSON key of ``status`` (#1160 fork 2);
* ``PASSWORD_INFO.txt``, ``START_HERE.txt``, each backup set marker and
  the estate card of eight archives (``tests/unit/golden/password_state/``);
* the meta disc's markers for each catalog vintage;
* what ``stage`` and ``status`` say of a changed password, and that
  ``status`` reads no retired mirror and does not wait on a stale mount;
* the "staged before a password split" texts of ``status``, ``burn`` and
  ``catalog import-receipts``, for a split recorded under the catalog ID
  and one an earlier build recorded under the name (#571), and with several splits: the
  order of the names, the newest date, a retired repository's split;
* the ``catalog rebuild`` warning for a split that is on no disc, and
  which repositories get it (it follows the config's tables);
* the lines of ``password unsplit`` and ``password split
  --record-existing`` that print when a split was made, what
  ``--record-existing`` stores, and which rows a clear removes (#571).

Everything runs through ``main([...])`` on an archive on disk
(:mod:`tests.unit.password_state_archive`); the meta disc's markers go
through ``MetaVolumeBuilder``.  Nothing here imports a name the move
renames, so the move must pass this file with no edit.

Regenerate the golden pages, when a change moves them on purpose::

    PYTHONPATH=src:. python3 tests/unit/test_password_state_characterization.py
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from lcsas.burn.receipt import BurnReceipt
from lcsas.config.settings import load_config
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.utils.fs import is_dir_bounded
from lcsas.utils.timestamps import utc_now
from tests.unit.password_state_archive import (
    DOCUMENTS,
    IDS,
    KEY_NOW,
    KEY_OLD,
    NOT_SPLIT,
    PHOTOS,
    SPLIT_2_OF_3,
    SPLIT_3_OF_5,
    SPLIT_AT,
    VIDEOS,
    Archive,
    Repo,
    archive,
    looks_under,
    said,
    share_card,
    stdout_of,
)

GOLDEN = Path(__file__).resolve().parent / "golden" / "password_state"

# ---------------------------------------------------------------------------
# 1. Split drift: what ``stage`` refuses with
# ---------------------------------------------------------------------------

UNRECORDED = (
    "password split drift for repository '{name}': lcsas.toml says "
    "split=true {k}-of-{n} but the catalog records no split for this "
    "repository. Discs would print instructions to gather share cards that "
    "were never made. If the cards of a split were handed out (a catalog "
    "rebuilt from discs has no record of a split made after its newest "
    "disc), record that split again from one card, which makes no new "
    "shares: 'lcsas --config ... password split --repo {name} "
    "--record-existing --share-file <card>'. If no cards were made, run "
    "'lcsas --config ... password split --repo {name}' or set split=false "
    "under {where}."
)
MISMATCH = (
    "password split drift for repository '{name}': lcsas.toml says "
    "split=true {k}-of-{n} but the catalog records a {rk}-of-{rn} split on "
    "{at}. Discs would print wrong instructions. Re-run 'lcsas password "
    "split' or fix split_threshold/split_shares under {where}."
)
UNCONFIGURED = (
    "password split drift for repository '{name}': lcsas.toml says "
    "split=false but the catalog records a {rk}-of-{rn} split on {at}. "
    "Discs would tell the heir to find a single password that was "
    "superseded by that split. Set split=true (split_threshold={rk}, "
    "split_shares={rn}) under {where}, or, if the split was abandoned, run "
    "'lcsas --config ... password unsplit --repo {name}' to clear the "
    "recorded split."
)
REFUSING = ("Refusing to stage. Pass --allow-split-drift to override (discs "
            "may print wrong share instructions).")
PROCEEDING = " (proceeding: --allow-split-drift)"

#: A split recorded by ``password split --record-existing`` up to rc15:
#: midnight UTC of the date on the card.
MIDNIGHT = "2021-06-01T00:00:00.000+00:00"


@dataclass
class Drift:
    repos: list[Repo]
    says: str
    defaults: str = ""


DRIFTS: dict[str, Drift] = {
    # The config says split; the catalog (v9+) has no record.
    "unrecorded": Drift(
        [Repo("photos", SPLIT_2_OF_3), Repo("documents")],
        UNRECORDED.format(name="photos", k=2, n=3,
                          where="[repos.photos] or [defaults]")),
    # Both say split, with different K and N.
    "mismatch": Drift(
        [Repo("photos", SPLIT_2_OF_3, record=(3, 5, 4242)),
         Repo("documents")],
        MISMATCH.format(name="photos", k=2, n=3, rk=3, rn=5, at=SPLIT_AT,
                        where="[repos.photos] or [defaults]")),
    # The catalog records a split; the config says none.
    "unconfigured": Drift(
        [Repo("photos", record=(2, 3, 4242)), Repo("documents")],
        UNCONFIGURED.format(name="photos", rk=2, rn=3, at=SPLIT_AT,
                            where="[repos.photos] or [defaults]")),
    # A table whose name is not the catalog name (joined by its mirror
    # path): --repo takes the catalog name, the fix names the table.
    "table named otherwise": Drift(
        [Repo("photos"), Repo("documents", SPLIT_3_OF_5, key="papers")],
        UNRECORDED.format(name="documents", k=3, n=5,
                          where="[repos.papers] or [defaults]")),
    # No table at all: [defaults] is its split.
    "no table": Drift(
        [Repo("photos", None), Repo("documents", NOT_SPLIT)],
        UNRECORDED.format(name="photos", k=2, n=3,
                          where="[repos.photos] or [defaults]"),
        defaults=SPLIT_2_OF_3),
    # [defaults] says split, the table turns it off, a record stands.
    "table turns the split off": Drift(
        [Repo("photos", NOT_SPLIT, record=(2, 3, 4242)),
         Repo("documents", NOT_SPLIT)],
        UNCONFIGURED.format(name="photos", rk=2, rn=3, at=SPLIT_AT,
                            where="[repos.photos] or [defaults]"),
        defaults=SPLIT_2_OF_3),
    # #571: a record an earlier build left under the repository's name
    # is read like one under the catalog ID once the catalog is upgraded.
    "record under the name": Drift(
        [Repo("photos", SPLIT_2_OF_3, record=(3, 5, 4242), name_keyed=True),
         Repo("documents")],
        MISMATCH.format(name="photos", k=2, n=3, rk=3, rn=5, at=SPLIT_AT,
                        where="[repos.photos] or [defaults]")),
    # A split recorded from a card (midnight of the card's date) prints
    # as it is stored.
    "record from a card": Drift(
        [Repo("photos", record=(2, 3, 4242), split_at=MIDNIGHT),
         Repo("documents")],
        UNCONFIGURED.format(name="photos", rk=2, rn=3, at=MIDNIGHT,
                            where="[repos.photos] or [defaults]")),
    # Two repositories drift: the first by catalog ID is named (photos
    # 3f2b..., documents a9c4...), not the first by name.
    "two drift": Drift(
        [Repo("documents", SPLIT_2_OF_3), Repo("photos", SPLIT_2_OF_3)],
        UNRECORDED.format(name="photos", k=2, n=3,
                          where="[repos.photos] or [defaults]")),
}


def _drift_records(logged: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(level, text) for level, text in logged
            if text.startswith(("password split drift", "Refusing to stage"))]


def _volumes(a: Archive) -> int:
    return int(a.sql("SELECT COUNT(*) FROM volumes")[0][0])


@pytest.mark.parametrize("dry_run", [False, True], ids=["stage", "dry run"])
@pytest.mark.parametrize("case", list(DRIFTS))
def test_stage_refuses_split_drift_with_this_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str,
    dry_run: bool,
) -> None:
    drift = DRIFTS[case]
    a = archive(tmp_path, drift.repos, defaults=drift.defaults)
    with said(caplog) as logged:
        rc = a.stage(*(["--dry-run"] if dry_run else []))
    assert rc == 1
    assert _drift_records(logged) == [("ERROR", drift.says),
                                      ("ERROR", REFUSING)]
    assert _volumes(a) == 0
    assert list((tmp_path / "staging").iterdir()) == []


@pytest.mark.parametrize("case", list(DRIFTS))
def test_allow_split_drift_warns_and_notes_the_volume(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    drift = DRIFTS[case]
    a = archive(tmp_path, drift.repos, defaults=drift.defaults)
    with said(caplog) as logged:
        rc = a.stage("--allow-split-drift", "--dry-run")
    assert rc == 0
    assert _drift_records(logged) == [("WARNING", drift.says + PROCEEDING)]
    assert _volumes(a) == 0

    with said(caplog) as logged:
        rc = a.stage("--allow-split-drift")
    assert rc == 0
    assert _drift_records(logged) == [("WARNING", drift.says + PROCEEDING)]
    assert _volumes(a) == 1
    assert a.sql(
        "SELECT detail FROM volume_events WHERE event_type = 'NOTE'"
    ) == [(f"split drift override: {drift.says}",)]


def test_no_drift_says_nothing_of_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Config and records agree: a split under the catalog ID, one under
    the name (#571), and a set with neither."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("videos", SPLIT_3_OF_5, record=(3, 5, 7), name_keyed=True),
        Repo("documents"),
    ])
    with said(caplog) as logged:
        assert a.stage() == 0
    assert _drift_records(logged) == []
    assert a.sql("SELECT COUNT(*) FROM volume_events "
                 "WHERE event_type = 'NOTE'") == [(0,)]


def _as_typed(text: str, a: Archive, name: str, word: str) -> str:
    """*text*, a drift sentence as ``stage`` says it, with its commands
    as ``status`` and the estate card print them (``Drift.message``):
    the ``--config`` the owner typed, ``--repo`` naming the table
    (*word*) of the repository *name*."""
    typed = f"lcsas --config {shlex.quote(str(a.cfg))}"
    text = text.replace("lcsas --config ...", typed).replace(
        "'lcsas password split'", f"'{typed} password split --repo {word}'")
    return text.replace(f"--repo {name}", f"--repo {word}")


#: ``status``'s split drift (#1160 fork 2): case -> ``(repository,
#: table)`` of each line, in order.
STATUS_DRIFTS: dict[str, list[tuple[str, str]]] = {
    "unrecorded": [("photos", "photos")],
    "mismatch": [("photos", "photos")],
    "unconfigured": [("photos", "photos")],
    "table named otherwise": [("documents", "papers")],
    "no table": [("photos", "photos")],
    "table turns the split off": [("photos", "photos")],
    "record under the name": [("photos", "photos")],
    "record from a card": [("photos", "photos")],
}


@pytest.mark.parametrize("case", list(STATUS_DRIFTS))
def test_status_warns_of_split_drift(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    """#1160 fork 2: one ``WARNING: <drift text>`` line per active
    repository whose split drifts, before the next stage refuses, and
    the JSON key ``split_drift``."""
    drift = DRIFTS[case]
    a = archive(tmp_path, drift.repos, defaults=drift.defaults)
    (name, word), = STATUS_DRIFTS[case]
    says = _as_typed(drift.says, a, name, word)
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert [(lv, t) for lv, t in logged if "password split drift" in t] == [
        ("WARNING", f"WARNING: {says}")]
    assert _status_json(a, capsys)["split_drift"] == [
        {"repository": name, "text": says}]
    # status records nothing, and stages nothing.
    assert _volumes(a) == 0


def test_status_warns_of_each_drift_by_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two repositories drift: a line for each, by name (documents
    before photos), where ``stage`` names only the first by catalog ID."""
    a = archive(tmp_path, DRIFTS["two drift"].repos)
    says = [
        _as_typed(UNRECORDED.format(
            name=name, k=2, n=3, where=f"[repos.{name}] or [defaults]"),
            a, name, name)
        for name in ("documents", "photos")]
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert [t for _lv, t in logged
            if t.startswith("WARNING: password split drift")] == [
        f"WARNING: {text}" for text in says]
    assert _status_json(a, capsys)["split_drift"] == [
        {"repository": "documents", "text": says[0]},
        {"repository": "photos", "text": says[1]}]


def test_status_says_nothing_of_a_retired_or_agreeing_split(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No line, and an empty ``split_drift``, when the config and the
    records agree (under the catalog ID and under the name, #571), and
    for a retired repository, which is never checked (#1157)."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("videos", SPLIT_3_OF_5, record=(3, 5, 7), name_keyed=True),
        Repo("documents", SPLIT_2_OF_3, retired=True),
    ])
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert [t for _lv, t in logged if "password split drift" in t] == []
    assert _status_json(a, capsys)["split_drift"] == []


# ---------------------------------------------------------------------------
# 2. What the discs and the estate card state: pages, markers, card
# ---------------------------------------------------------------------------


@dataclass
class Case:
    """An archive whose one staged disc and estate card are golden."""

    repos: list[Repo]
    defaults: str = ""
    #: The config and the records disagree: staged with
    #: --allow-split-drift.  #1160 fork 1 (decision 7) changed these
    #: pages on purpose: the record wins on every page, as on the
    #: marker and (since #1212) the estate card.  The cases with no
    #: drift must never move.
    drift: bool = False


CASES: dict[str, Case] = {
    # Every set split alike, under [defaults].  Until rc17 this got the
    # archive-wide text ("This archive's password is SPLIT into 3 share
    # cards"); each set has its own cards, so #1288 (owner decision
    # (a)) moved these pages on purpose: each set is listed with its
    # own K/N.
    "uniform": Case(
        [Repo("photos", record=(2, 3, 4242)),
         Repo("documents", record=(2, 3, 311))],
        defaults=SPLIT_2_OF_3),
    # #1288: exactly one set, split: the single-password text, as it
    # always was (these pages must never move).
    "one_set": Case(
        [Repo("photos", record=(2, 3, 4242))],
        defaults=SPLIT_2_OF_3),
    # #587: one set split 2-of-3, one 3-of-5 (recorded under its name,
    # #571, and with nothing new to stage), one with an ordinary password.
    "mixed": Case([
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents"),
        Repo("videos", SPLIT_3_OF_5, record=(3, 5, 7), name_keyed=True,
             packs=0),
    ]),
    "unsplit": Case([Repo("photos"), Repo("documents")]),
    # No [repos] table at all: [defaults] and the records.  Two sets
    # split alike: each by its catalog name since #1288.
    "no_tables": Case(
        [Repo("photos", None, record=(2, 3, 4242)),
         Repo("documents", None, record=(2, 3, 311))],
        defaults=SPLIT_2_OF_3),
    # Each kind of drift at once.  photos: K/N differ; documents: a
    # record the config does not say; videos: a split the catalog does
    # not record (and no pack: the guard sees it too since #1157).
    "drift": Case([
        Repo("photos", SPLIT_2_OF_3, record=(3, 5, 4242)),
        Repo("documents", record=(2, 4, 311)),
        Repo("videos", SPLIT_2_OF_3, packs=0),
    ], drift=True),
    # No table, and one record that differs from [defaults].
    "no_tables_drift": Case(
        [Repo("photos", None, record=(3, 5, 4242)), Repo("documents", None)],
        defaults=SPLIT_2_OF_3, drift=True),
    # One table, split with no record, beside a set with no table whose
    # record differs (#626).  #1261 moved these pages on purpose: the
    # set with no table is listed, with its own record.
    "one_table_drift": Case(
        [Repo("photos", SPLIT_2_OF_3),
         Repo("documents", None, record=(3, 5, 311))],
        drift=True),
}

_CARD_DATE = "2026-01-01"


def staged_texts(root: Path, case: str) -> dict[str, str]:
    """The golden texts of *case*, from an archive made under *root*."""
    spec = CASES[case]
    a = archive(root, spec.repos, defaults=spec.defaults)
    assert a.stage(*(["--allow-split-drift"] if spec.drift else [])) == 0
    disc = a.disc()
    markers = "".join(
        f"metadata/{repo}/LCSAS_BACKUP_SET.txt\n"
        + (disc / "metadata" / repo / "LCSAS_BACKUP_SET.txt").read_bytes()
        .decode("utf-8") + "\n"
        for repo in sorted(a.repo_id(r.name) for r in spec.repos))
    rc, card = stdout_of(a, "estate", "card")
    assert rc == 0
    return {
        "PASSWORD_INFO.txt":
            (disc / "PASSWORD_INFO.txt").read_bytes().decode("utf-8"),
        "START_HERE.txt":
            (disc / "START_HERE.txt").read_bytes().decode("utf-8"),
        "markers.txt": markers,
        "estate_card.txt": card.replace(date.today().isoformat(), _CARD_DATE),
    }


@pytest.mark.parametrize("case", list(CASES))
def test_the_disc_and_the_estate_card_are_unchanged(
    tmp_path: Path, case: str,
) -> None:
    for name, text in staged_texts(tmp_path, case).items():
        golden = GOLDEN / f"{case}_{name}"
        assert text == golden.read_bytes().decode("utf-8"), golden.name


def _marker_splits(case: str) -> dict[str, tuple[str, str]]:
    """``name -> (split, split_id)`` from *case*'s golden markers."""
    out: dict[str, tuple[str, str]] = {}
    text = (GOLDEN / f"{case}_markers.txt").read_text(encoding="utf-8")
    for block in text.split("metadata/")[1:]:
        fields = dict(line.split("=", 1) for line in block.splitlines()
                      if "=" in line and not line.startswith("#"))
        out[fields["name"]] = (fields["split"], fields["split_id"])
    return out


def test_what_the_golden_pages_say() -> None:
    """The golden files hold what this file's header says they hold: a
    regenerated file that lost a split fails here, not only in a diff."""
    assert _marker_splits("uniform") == {
        "photos": ("2-of-3", "04242"), "documents": ("2-of-3", "00311")}
    assert _marker_splits("mixed") == {
        "photos": ("2-of-3", "04242"), "documents": ("none", ""),
        "videos": ("3-of-5", "00007")}
    assert _marker_splits("unsplit") == {
        "photos": ("none", ""), "documents": ("none", "")}
    assert _marker_splits("no_tables") == _marker_splits("uniform")
    # The marker follows the record, whatever the config says.
    assert _marker_splits("drift") == {
        "photos": ("3-of-5", "04242"), "documents": ("2-of-4", "00311"),
        "videos": ("none", "")}
    assert _marker_splits("no_tables_drift") == {
        "photos": ("3-of-5", "04242"), "documents": ("none", "")}
    assert _marker_splits("one_table_drift") == {
        "photos": ("none", ""), "documents": ("3-of-5", "00311")}

    def page(case: str, name: str) -> str:
        return (GOLDEN / f"{case}_{name}").read_text(encoding="utf-8")

    for name in ("PASSWORD_INFO.txt", "START_HERE.txt"):
        # #1288: one set split: the single-password text.
        assert ("This archive's password is SPLIT into 3 share cards."
                in page("one_set", name)), name
        assert "ANY 2 of them" in page("one_set", name), name
        # Two sets split alike: each listed with its own cards, never
        # one password of 3 cards.
        for case in ("uniform", "no_tables"):
            text = page(case, name)
            assert "This archive's password" not in text, (case, name)
            assert "ANY 2 of them" not in text, (case, name)
            assert "      documents : any 2 of 3 share cards\n" in text, (
                case, name)
            assert "      photos    : any 2 of 3 share cards\n" in text, (
                case, name)
        assert "share card" not in page("unsplit", name)
    assert _marker_splits("one_set") == {"photos": ("2-of-3", "04242")}
    assert "THE PASSWORD IS SPLIT INTO SHARE CARDS\n" in page(
        "one_set", "estate_card.txt")
    for case in ("uniform", "no_tables"):
        card = page(case, "estate_card.txt")
        assert "THE PASSWORD IS SPLIT INTO SHARE CARDS" not in card, case
        assert ("  documents: any 2 of 3 share cards rebuild its password\n"
                in card), case
        assert ("  photos: any 2 of 3 share cards rebuild its password\n"
                in card), case
        # Six holder lines: two groups of three cards.
        assert "6. ______________________" in card, case
    info = page("mixed", "PASSWORD_INFO.txt")
    assert "      photos : any 2 of 3 share cards\n" in info
    assert "      videos : any 3 of 5 share cards\n" in info
    assert "Every other backup set (documents) has an ordinary password." in info
    card = page("mixed", "estate_card.txt")
    assert "  photos: any 2 of 3 share cards rebuild its password\n" in card
    assert "  videos: any 3 of 5 share cards rebuild its password\n" in card
    assert "  documents: an ordinary password (not split)\n" in card

    # #1160 fork 1 (decision 7): with drift allowed, the disc pages and
    # the estate card state each set split exactly as the catalog
    # records it, as its marker does.  Until rc16 the pages followed
    # the config for whether a set is split and the record for its K
    # and N, and a set with no record borrowed another set's record in
    # a config with one table or none (#626).
    for name in ("PASSWORD_INFO.txt", "START_HERE.txt"):
        text = page("drift", name)
        assert "      documents : any 2 of 4 share cards\n" in text, name
        assert "      photos    : any 3 of 5 share cards\n" in text, name
        assert "videos : any" not in text, name
        assert ("Every other backup set (videos) has an ordinary "
                "password.") in text, name
        # No table at all: each set by its catalog name, as its marker
        # names it (photos 3-of-5, documents none), not [defaults]' 2-of-3.
        text = page("no_tables_drift", name)
        assert "      photos : any 3 of 5 share cards\n" in text, name
        assert ("Every other backup set (documents) has an ordinary "
                "password.") in text, name
        assert "ANY 2 of them" not in text, name
        # photos has no record: not split, and never borrows documents'
        # record (3-of-5).  documents has no table: #1261 lists it by
        # its catalog name with its own record, as its marker does.
        text = page("one_table_drift", name)
        assert "      documents : any 3 of 5 share cards\n" in text, name
        assert ("Every other backup set (photos) has an ordinary "
                "password.") in text, name
        assert "photos : any" not in text, name
    assert "  Backup sets on these discs: documents, photos\n" in page(
        "one_table_drift", "START_HERE.txt")
    # #1261: no table, and the split section names the sets.
    assert "No backup sets are configured." not in page(
        "no_tables_drift", "PASSWORD_INFO.txt")
    # #1288: two sets split alike are named there too.
    assert "No backup sets are configured." not in page(
        "no_tables", "PASSWORD_INFO.txt")
    assert ("The backup sets on these discs are named below,\n"
            "under SPLIT PASSWORDS.\n") in page("no_tables", "PASSWORD_INFO.txt")
    info = page("drift", "PASSWORD_INFO.txt")
    documents = info[info.index("Backup set: documents"):]
    assert documents.split("\n")[2] == (
        "  Password: SPLIT into 4 share cards (any 2 rebuild it)")
    videos = info[info.index("Backup set: videos"):]
    assert videos.split("\n")[2] == (
        "  Password: an ordinary password (not split)")
    card = page("drift", "estate_card.txt")
    assert "  documents: any 2 of 4 share cards rebuild its password\n" in card
    assert "  photos: any 3 of 5 share cards rebuild its password\n" in card
    assert "  videos: an ordinary password (not split)\n" in card
    card = page("no_tables_drift", "estate_card.txt")
    assert "  photos: any 3 of 5 share cards rebuild its password\n" in card
    assert "  documents: an ordinary password (not split)\n" in card
    assert "Any 2 of 3 share cards" not in card
    card = page("one_table_drift", "estate_card.txt")
    assert "  Backup sets : documents, photos\n" in card
    assert "  documents: any 3 of 5 share cards rebuild its password\n" in card
    assert "  photos: an ordinary password (not split)\n" in card


def test_the_estate_card_before_there_is_a_catalog(tmp_path: Path) -> None:
    """No catalog yet: the config's split, which is what the mixed
    archive's records say too."""
    spec = CASES["mixed"]
    a = archive(tmp_path, spec.repos, defaults=spec.defaults)
    a.db.unlink()
    rc, card = stdout_of(a, "estate", "card")
    assert rc == 0
    assert not a.db.exists()
    assert card.replace(date.today().isoformat(), _CARD_DATE) == (
        GOLDEN / "mixed_estate_card.txt").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. The meta disc's markers, by catalog vintage
# ---------------------------------------------------------------------------

_MARKER = ("# LCSAS backup set marker. Restore works without this file.\n"
           "format=1\nid={id}\nname={name}\nname_cmd={name}\n"
           "split={split}\nsplit_id={split_id}\n")


def _v11(conn: sqlite3.Connection, mirror: Path) -> None:
    from lcsas.db.repos import register_repo
    from lcsas.db.schema import create_all

    conn.row_factory = sqlite3.Row
    create_all(conn)
    register_repo(conn, PHOTOS, "Family Photos", str(mirror))


def _recorded(key: str) -> Callable[[sqlite3.Connection, Path], None]:
    def make(conn: sqlite3.Connection, mirror: Path) -> None:
        _v11(conn, mirror)
        conn.execute("INSERT INTO key_escrow VALUES (?, 3, 5, 42, ?)",
                     (key, SPLIT_AT))
    return make


def _v8(conn: sqlite3.Connection, mirror: Path) -> None:
    """Before schema v9: no ``key_escrow`` table."""
    conn.execute(
        "CREATE TABLE repositories (repo_id TEXT, name TEXT, mirror_path TEXT)")
    conn.execute("INSERT INTO repositories VALUES (?, ?, ?)",
                 (PHOTOS, "Family Photos", str(mirror)))


def _recorded_by_name(conn: sqlite3.Connection, mirror: Path) -> None:
    """Before schema v13, which keys the record by the catalog ID."""
    from lcsas.db.schema import SQL_CREATE_KEY_ESCROW

    _v8(conn, mirror)
    conn.execute(SQL_CREATE_KEY_ESCROW)
    conn.execute("INSERT INTO key_escrow VALUES ('Family Photos', 3, 5, 42, ?)",
                 (SPLIT_AT,))


def _hand_rolled(conn: sqlite3.Connection, mirror: Path) -> None:
    conn.execute("CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)")
    conn.execute("INSERT INTO repositories VALUES (?, ?)",
                 (PHOTOS, str(mirror)))


#: vintage -> (catalog maker, the marker with the config, without it).
#: The config's [repos.photos] says split 2-of-3.
VINTAGES: dict[str, tuple[Callable[[sqlite3.Connection, Path], None],
                          tuple[str, str, str], tuple[str, str, str]]] = {
    "v9+ with a record":
        (_recorded(PHOTOS), ("photos", "3-of-5", "00042"),
         ("Family Photos", "3-of-5", "00042")),
    "v9 to v12 with a record under the name (#571)":
        (_recorded_by_name, ("photos", "3-of-5", "00042"),
         ("Family Photos", "3-of-5", "00042")),
    "v9+ with no record":
        (_v11, ("photos", "none", ""), ("Family Photos", "none", "")),
    "v8: no key_escrow table":
        (_v8, ("photos", "2-of-3", ""), ("Family Photos", "none", "")),
    "hand-rolled: no name column, no key_escrow table":
        (_hand_rolled, ("photos", "2-of-3", ""), (PHOTOS, "none", "")),
}


@pytest.mark.parametrize("with_config", [True, False],
                         ids=["config", "no config"])
@pytest.mark.parametrize("vintage", list(VINTAGES))
def test_the_meta_disc_marker_by_catalog_vintage(
    tmp_path: Path, vintage: str, with_config: bool,
) -> None:
    make, configured, bare = VINTAGES[vintage]
    a = archive(tmp_path / "a", [Repo("photos", SPLIT_2_OF_3, packs=0)])
    db = tmp_path / "meta-catalog.db"
    conn = sqlite3.connect(db)
    make(conn, a.mirror("photos"))
    conn.commit()
    conn.close()
    out = tmp_path / "out"
    out.mkdir()
    builder = MetaVolumeBuilder(
        out, project_root=tmp_path, catalog_db_path=db,
        config=load_config(a.cfg) if with_config else None)
    builder._bundle_metadata()
    name, split, split_id = configured if with_config else bare
    marker = out / "metadata" / PHOTOS / "LCSAS_BACKUP_SET.txt"
    assert marker.read_bytes().decode("utf-8") == _MARKER.format(
        id=PHOTOS, name=name, split=split, split_id=split_id)


@pytest.mark.parametrize("vintage", ["v9+ with no record", "before v9"])
def test_the_meta_build_warns_of_split_drift(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, vintage: str,
) -> None:
    """#1160 fork 1: the meta disc's markers state the record.  A build
    whose config says split where the catalog (v9+) records none warns
    with the sentence ``stage`` refuses with, and goes on.  A catalog
    before v9 records no split: the config is the split, no warning."""
    make = _v11 if vintage == "v9+ with no record" else _v8
    a = archive(tmp_path / "a", [Repo("photos", SPLIT_2_OF_3, packs=0)])
    db = tmp_path / "meta-catalog.db"
    conn = sqlite3.connect(db)
    make(conn, a.mirror("photos"))
    conn.commit()
    conn.close()
    out = tmp_path / "out"
    out.mkdir()
    builder = MetaVolumeBuilder(out, project_root=tmp_path,
                                catalog_db_path=db, config=load_config(a.cfg))
    with said(caplog) as logged:
        builder._bundle_metadata()
    warned = [(lv, t) for lv, t in logged if "password split drift" in t]
    if make is _v8:
        assert warned == []
        return
    assert warned == [("WARNING", "WARNING: " + UNRECORDED.format(
        name="Family Photos", k=2, n=3,
        where="[repos.photos] or [defaults]"))]
    marker = out / "metadata" / PHOTOS / "LCSAS_BACKUP_SET.txt"
    assert "split=none\n" in marker.read_text(encoding="utf-8")


def test_the_meta_build_goes_on_past_a_damaged_split_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A meta catalog whose ``key_escrow`` cannot be read: no crash.
    The drift check reads it with the markers' tolerance, as no record,
    so the warning says what the marker states (split=none)."""
    a = archive(tmp_path / "a", [Repo("photos", SPLIT_2_OF_3, packs=0)])
    db = tmp_path / "meta-catalog.db"
    conn = sqlite3.connect(db)
    _v11(conn, a.mirror("photos"))
    conn.execute("DROP TABLE key_escrow")
    conn.execute("CREATE TABLE key_escrow (repo_id TEXT)")
    conn.commit()
    conn.close()
    out = tmp_path / "out"
    out.mkdir()
    builder = MetaVolumeBuilder(out, project_root=tmp_path,
                                catalog_db_path=db, config=load_config(a.cfg))
    with said(caplog) as logged:
        builder._bundle_metadata()
    warned = [t for _lv, t in logged if "password split drift" in t]
    assert warned == ["WARNING: " + UNRECORDED.format(
        name="Family Photos", k=2, n=3,
        where="[repos.photos] or [defaults]")]
    marker = out / "metadata" / PHOTOS / "LCSAS_BACKUP_SET.txt"
    assert "split=none\n" in marker.read_text(encoding="utf-8")


def test_status_says_nothing_from_defaults_while_a_table_is_in_doubt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused or unplaced table may be the one a repository with no
    table placed on it has (``stage`` refuses the table first): status
    gives no drift from ``[defaults]`` for it, as ``catalog rebuild``
    gives no warning.  A repository with its table placed still gets
    its line."""
    from types import SimpleNamespace

    from lcsas.cli.commands import status
    from lcsas.db import password_state

    tabled = SimpleNamespace(name="photos", key="photos",
                             message=lambda commands: "photos drift")
    untabled = SimpleNamespace(name="pics", key=None,
                               message=lambda commands: "pics drift")
    monkeypatch.setattr(
        password_state, "password_states",
        lambda *a, **k: SimpleNamespace(drifts=lambda: [tabled, untabled]))

    def join(**doubt: object) -> SimpleNamespace:
        fields = {"unanswered": (), "undecided": (), "refused": {},
                  "unplaced": ()}
        fields.update(doubt)
        return SimpleNamespace(
            unanswered=fields["unanswered"], undecided=fields["undecided"],
            refused=fields["refused"],
            unplaced_tables=lambda: fields["unplaced"])

    def names(j: SimpleNamespace) -> list[str]:
        config = object()
        return [d.repository for d in status._split_drift(
            None, config, j, "")]  # type: ignore[arg-type]

    assert names(join()) == ["photos", "pics"]
    assert names(join(refused={"photos-old": "refused"})) == ["photos"]
    assert names(join(unplaced=("papers",))) == ["photos"]
    assert names(join(unanswered=("m",))) == ["photos"]


# ---------------------------------------------------------------------------
# 4. A changed password: stage and status
# ---------------------------------------------------------------------------

KEEP_OLD = (
    "Discs burned before the change open only with the OLD password. Keep "
    "the old password card or share cards until a disc staged after the "
    "change is burned and a restore from that disc has passed with the new "
    "one."
)
CHANGED_AFTER_SPLIT = (
    "The password of '{name}' was changed after it was split on {on}: the "
    "share cards rebuild a password that no longer opens new discs. Split "
    "the new password (lcsas password split --repo {name}) and hand out new "
    "cards, or clear the record (lcsas password unsplit --repo {name}). If "
    "the cards were made after the change, show that with K of them (lcsas "
    "password split --repo {name} --record-existing --share-file CARD ...)."
)
STAGE_CHANGED = (
    "The password of '{name}' changed since it was registered: password "
    "cards and hints made before the change name the old one. If you have "
    "not made new ones since the change, make them now (lcsas password "
    "card --repo {name}). " + KEEP_OLD
)
STATUS_CHANGED = (
    "WARNING: the password of '{name}' changed since its key file was "
    "recorded, and no volume has been staged since: no disc staged after "
    "the change exists yet. If you have not made a new password card since "
    "the change, make one (lcsas password card --repo {name}). " + KEEP_OLD
)


def _changed_archive(root: Path) -> Archive:
    """Each mirror's key file is ``KEY_NOW``.  photos (split, recorded
    under its name, #571) and documents (not split; its table is named
    papers) record ``KEY_OLD``: their passwords changed.  videos records
    the key file its mirror holds, and letters records none."""
    return archive(root, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242), name_keyed=True,
             recorded_key=KEY_OLD),
        Repo("documents", key="papers", recorded_key=KEY_OLD),
        Repo("videos", SPLIT_3_OF_5, record=(3, 5, 7),
             recorded_key=KEY_NOW),
        Repo("letters", repo_id="letters-id"),
    ])


def _password_records(logged: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(level, text) for level, text in logged
            if "he password of '" in text]


def _status_json(a: Archive, capsys: pytest.CaptureFixture[str]) -> Any:
    capsys.readouterr()
    assert a.run("status", "--json") == 0
    return json.loads(capsys.readouterr().out)


def _recorded_keys(a: Archive) -> dict[str, str]:
    return dict(a.sql("SELECT name, encryption_key_id FROM repositories"))


def test_status_says_which_passwords_changed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    a = _changed_archive(tmp_path)
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert _password_records(logged) == [
        ("WARNING", "WARNING: " + CHANGED_AFTER_SPLIT.format(
            name="photos", on="2021-06-01") + " " + KEEP_OLD),
        ("WARNING", STATUS_CHANGED.format(name="papers")),
    ]
    assert _status_json(a, capsys)["password_changed"] == [
        {"repository": "photos", "split_on": "2021-06-01"},
        {"repository": "papers", "split_on": None},
    ]
    # status records nothing.
    assert _recorded_keys(a) == {
        "photos": KEY_OLD, "documents": KEY_OLD, "videos": KEY_NOW,
        "letters": ""}


def test_stage_refuses_a_changed_split_password(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    a = _changed_archive(tmp_path)
    for flags in ([], ["--dry-run"], ["--allow-split-drift"]):
        with said(caplog) as logged:
            assert a.stage(*flags) == 1, flags
        assert _password_records(logged) == [
            ("WARNING", STAGE_CHANGED.format(name="papers")),
            ("ERROR", CHANGED_AFTER_SPLIT.format(
                name="photos", on="2021-06-01") + " " + KEEP_OLD
             + " Nothing was staged."),
        ], flags
        assert _volumes(a) == 0
        assert _recorded_keys(a)["documents"] == KEY_OLD


def test_stage_warns_of_a_changed_ordinary_password_and_records_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    a = archive(tmp_path, [
        Repo("photos", recorded_key=KEY_OLD),
        Repo("documents", key="papers", recorded_key=KEY_OLD, packs=0),
        Repo("videos", recorded_key=KEY_NOW),
    ])
    with said(caplog) as logged:
        assert a.stage() == 0
    assert _password_records(logged) == [
        ("WARNING", STAGE_CHANGED.format(name="photos")),
        ("WARNING", STAGE_CHANGED.format(name="papers")),
    ]
    # The stage staged a volume: each mirror's key file is recorded, and
    # neither stage nor status says it again.
    assert _recorded_keys(a) == {
        "photos": KEY_NOW, "documents": KEY_NOW, "videos": KEY_NOW}
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert _password_records(logged) == []
    assert _status_json(a, capsys)["password_changed"] == []


def test_status_reads_no_retired_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pre-tag D4-2 (#427): a retired repository's password is not
    reported, and nothing under its mirror is looked at: not by
    ``status``, and not by a child it forks.  The bounded probe of a
    mirror's ``keys/`` stats in a forked child, and one probe of a
    retired mirror on a stale mount costs every ``status`` the probe's
    time limit.  The unit twin of the integration test of this name."""
    a = archive(tmp_path, [
        Repo("photos", recorded_key=KEY_OLD, retired=True),
        Repo("documents", recorded_key=KEY_OLD),
    ])
    retired = a.mirror("photos")
    with looks_under(retired, tmp_path / "looked") as looked:
        with said(caplog) as logged:
            assert a.run("status") == 0
        doc = _status_json(a, capsys)
        assert looked() == []
        # The control: when the bounded probe does look at the retired
        # mirror, from its child, that is seen.
        assert is_dir_bounded(retired / "keys") is True
        assert str(retired / "keys") in looked()
    assert _password_records(logged) == [
        ("WARNING", STATUS_CHANGED.format(name="documents"))]
    assert doc["password_changed"] == [
        {"repository": "documents", "split_on": None}]


def test_status_says_nothing_of_a_mirror_that_is_away_or_does_not_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror whose ``keys/`` is not there says nothing.  Nor does a
    stale mount (#427): every stat() under photos' mirror blocks for
    20 s, and ``status`` still ends within its bound, reporting the
    mirror that answers."""
    import lcsas.cli.commands.status as status_mod

    a = archive(tmp_path, [
        Repo("photos", recorded_key=KEY_OLD),
        Repo("documents", recorded_key=KEY_OLD),
    ])
    keys = a.mirror("documents") / "keys"
    keys.rename(keys.with_name("keys.away"))
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert _password_records(logged) == [
        ("WARNING", STATUS_CHANGED.format(name="photos"))]
    keys.with_name("keys.away").rename(keys)

    stale = str(a.mirror("photos"))
    real_stat = os.stat

    def hung_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if not isinstance(path, int) and os.fspath(path).startswith(stale):
            time.sleep(20)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", hung_stat)
    monkeypatch.setattr(status_mod, "MIRROR_PROBE_TIMEOUT_S", 1.0,
                        raising=False)
    start = time.monotonic()
    with said(caplog) as logged:
        assert a.run("status") == 0
    doc = _status_json(a, capsys)
    took = time.monotonic() - start
    monkeypatch.undo()
    # Two runs, each bounded by the probe's time limit (5 s at most).
    assert took < 15, f"status waited {took:.0f} s on the mirror"
    assert _password_records(logged) == [
        ("WARNING", STATUS_CHANGED.format(name="documents"))]
    assert doc["password_changed"] == [
        {"repository": "documents", "split_on": None}]


# ---------------------------------------------------------------------------
# 5. Staged before a password split: status, burn, import-receipts
# ---------------------------------------------------------------------------

STAGED = "2020-01-01T00:00:00.000+00:00"
STAGED_BEFORE = (
    "Burn session {sid} ({label}) was staged before the password of "
    "{names} was split ({on}): its discs do not show that split, so an "
    "heir reading them would not know which share cards rebuild the "
    "password."
)
ABORT = (
    " Discard it and stage again: 'lcsas session abort {sid}', then "
    "'lcsas stage --for-location Home'."
)
AGAIN = (
    " That volume was burned before, so do not burn it again from "
    "this session: {deprecate}stage the packs again with 'lcsas stage "
    "--for-location {location}' and burn the new volumes. 'lcsas stage "
    "--clean --session {sid}' removes this session's ISOs."
)
HEAD = STAGED_BEFORE.replace("{names}", "'photos'").replace(
    "{on}", "2021-06-01")
NEVER_BURNED = HEAD + ABORT
BURNED = HEAD + AGAIN
DEPRECATE = ("record its disc at Home as deprecated ('lcsas disc deprecate "
             "{label} Home'), then ")


def _late_records(logged: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(level, text) for level, text in logged
            if "was staged before the password" in text]


def _receipt(
    a: Archive, sid: str, label: str, burn_date: str,
    name: str | None = None,
) -> Path:
    """The receipt ``burn-iso --emit-receipt`` writes for the volume's
    ISO, burned at Home on *burn_date* (in the file *name*, when one
    volume has two)."""
    ((sha, size),) = a.sql(
        "SELECT iso_sha256, iso_size_bytes FROM session_volumes")
    path = a.root / "incoming" / (name or f"{label}_Home.json")
    BurnReceipt(
        volume_label=label, session_id=sid, location="Home",
        device="/dev/sr0", burn_date=burn_date, iso_sha256=sha,
        iso_size_bytes=size, verify_passed=True,
    ).write(path)
    return path


@pytest.mark.parametrize("name_keyed", [False, True],
                         ids=["record under the ID", "record under the name"])
def test_a_session_staged_before_a_split(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], name_keyed: bool,
) -> None:
    """One session, staged in 2020; photos' split is recorded at an
    instant in 2021.  First its volume was never burned; then a receipt
    says it was burned in 2022, at Home."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242),
             name_keyed=name_keyed),
        Repo("documents"),
    ])
    assert a.stage() == 0
    ((sid,),) = a.sql("SELECT session_id FROM burn_sessions")
    ((label,),) = a.sql("SELECT label FROM volumes")
    entry = {"session_id": sid, "labels": [label], "repositories": ["photos"],
             "split_on": "2021-06-01"}

    # Staged after the split (now): nothing is said.
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert _late_records(logged) == []
    assert _status_json(a, capsys)["staged_before_split"] == []

    a.sql("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    never = NEVER_BURNED.format(sid=sid, label=label)
    with said(caplog) as logged:
        assert a.run("status") == 0
    assert _late_records(logged) == [("WARNING", f"WARNING: {never}")]
    assert _status_json(a, capsys)["staged_before_split"] == [entry]
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Home") == 1
    assert _late_records(logged) == [("ERROR", f"{never} Nothing was burned.")]
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Home",
                     "--dry-run") == 0
    assert _late_records(logged) == [
        ("WARNING", f"WARNING: {never} A burn refuses this session.")]

    # burn-iso burned it all the same; its receipt arrives.
    receipt = _receipt(a, sid, label, "2022-01-01T00:00:00+00:00")
    with said(caplog) as logged:
        assert a.run("catalog", "import-receipts", str(receipt)) == 0
    at_home = BURNED.format(sid=sid, label=label, location="Home",
                            deprecate=DEPRECATE.format(label=label))
    assert _late_records(logged) == [("WARNING", f"WARNING: {at_home}")]
    assert a.sql("SELECT status FROM volumes") == [("VERIFIED",)]

    with said(caplog) as logged:
        assert a.run("status") == 0
    # #1159: its disc at Home was burned after the split, so the fix of
    # the kept session deprecates it there and stages for Home again.
    assert _late_records(logged) == [("WARNING", f"WARNING: {at_home}")]
    assert _status_json(a, capsys)["staged_before_split"] == [entry]
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Bank") == 1
    assert _late_records(logged) == [("ERROR", BURNED.format(
        sid=sid, label=label, location="Bank", deprecate="")
        + " Nothing was burned.")]
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Home",
                     "--reburn") == 1
    assert _late_records(logged) == [
        ("ERROR", f"{at_home} Nothing was burned.")]


@pytest.mark.parametrize("name_keyed", [False, True],
                         ids=["record under the ID", "record under the name"])
def test_a_disc_burned_before_the_split_is_not_warned_of(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name_keyed: bool,
) -> None:
    """#1152: staged in 2020, burned in 2020, split in 2021: the disc is
    like any disc burned before the split."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242),
             name_keyed=name_keyed),
        Repo("documents"),
    ])
    assert a.stage() == 0
    a.sql("UPDATE burn_sessions SET created_at = ?", (STAGED,))
    ((sid,),) = a.sql("SELECT session_id FROM burn_sessions")
    ((label,),) = a.sql("SELECT label FROM volumes")
    receipt = _receipt(a, sid, label, "2020-06-01T00:00:00+00:00")
    with said(caplog) as logged:
        assert a.run("catalog", "import-receipts", str(receipt)) == 0
    assert _late_records(logged) == []
    assert a.sql("SELECT status FROM volumes") == [("VERIFIED",)]


#: videos' catalog ID in the test below: with it the catalog IDs order
#: the three as videos, photos, documents.
VIDEOS_FIRST = "1b7e4d2a-6c3f-4b58-8d1e-2a9c5f7b3e60"
SPLIT_EARLIER = "2021-03-03T03:03:03.000+00:00"
SPLIT_LATER = "2021-09-09T09:09:09.000+00:00"
ALL_THREE = "'documents' and 'photos' and 'videos'"


def test_a_session_staged_before_several_splits(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Three passwords were split: videos' in March, documents' in June
    and photos' in September 2021 (photos' is recorded under its name,
    #571).  The texts name each repository split since the session was
    staged, in the order of the names, with the date of the newest of
    those splits.  The newest of all is photos': the middle one by name
    and by catalog ID, so neither order finds its date.  A repository
    retired since still counts.  A disc is warned of for the splits made
    before it was burned, and no other."""
    a = archive(tmp_path, [
        Repo("documents", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("photos", SPLIT_3_OF_5, record=(3, 5, 7), split_at=SPLIT_LATER,
             name_keyed=True),
        Repo("videos", SPLIT_2_OF_3, record=(2, 3, 99),
             split_at=SPLIT_EARLIER, repo_id=VIDEOS_FIRST),
    ])
    assert a.stage() == 0
    assert a.sql("SELECT name FROM repositories ORDER BY repo_id") == [
        ("videos",), ("photos",), ("documents",)]
    ((sid,),) = a.sql("SELECT session_id FROM burn_sessions")
    ((label,),) = a.sql("SELECT label FROM volumes")

    def head(names: str, on: str) -> str:
        return STAGED_BEFORE.format(sid=sid, label=label, names=names, on=on)

    def status(staged: str) -> tuple[list[tuple[str, str]], Any]:
        a.sql("UPDATE burn_sessions SET created_at = ?", (staged,))
        with said(caplog) as logged:
            assert a.run("status") == 0
        return (_late_records(logged),
                _status_json(a, capsys)["staged_before_split"])

    def entry(*names: str) -> dict[str, Any]:
        return {"session_id": sid, "labels": [label],
                "repositories": list(names), "split_on": "2021-09-09"}

    # Staged after all three, then between two of them: the later ones.
    abort = ABORT.format(sid=sid)
    assert status("2021-10-10T00:00:00.000+00:00") == ([], [])
    assert status("2021-07-07T00:00:00.000+00:00") == (
        [("WARNING", "WARNING: " + head("'photos'", "2021-09-09") + abort)],
        [entry("photos")])
    assert status("2021-04-04T00:00:00.000+00:00") == (
        [("WARNING", "WARNING: "
          + head("'documents' and 'photos'", "2021-09-09") + abort)],
        [entry("documents", "photos")])
    # Staged before all three.
    never = head(ALL_THREE, "2021-09-09") + abort
    all_three = ([("WARNING", f"WARNING: {never}")],
                 [entry("documents", "photos", "videos")])
    assert status(STAGED) == all_three

    # videos is retired since: its split still counts.
    a.sql("UPDATE repositories SET status = 'retired' WHERE name = 'videos'")
    assert a.sql("SELECT name, status FROM repositories ORDER BY name") == [
        ("documents", "active"), ("photos", "active"), ("videos", "retired")]
    assert status(STAGED) == all_three
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Home") == 1
    assert _late_records(logged) == [("ERROR", f"{never} Nothing was burned.")]

    # burn-iso burned it twice at Home, both times before photos' split:
    # in April 2021 (after videos' split alone) and in July (after
    # documents' too).  One warning names the volume once, the two
    # repositories, and the newer of their two dates.
    receipts = [_receipt(a, sid, label, f"2021-{month}-07T00:00:00+00:00",
                         name=f"{month}.json") for month in ("04", "07")]
    with said(caplog) as logged:
        assert a.run("catalog", "import-receipts",
                     *(str(r) for r in receipts)) == 0
    assert _late_records(logged) == [("WARNING", "WARNING: " + head(
        "'documents' and 'videos'", "2021-06-01") + AGAIN.format(
            sid=sid, location="Home",
            deprecate=DEPRECATE.format(label=label)))]
    # A burn from this session now would come after all three.
    assert status(STAGED) == (
        [("WARNING", "WARNING: " + head(ALL_THREE, "2021-09-09")
          + AGAIN.format(sid=sid, location="Home",
                         deprecate=DEPRECATE.format(label=label)))],
        [entry("documents", "photos", "videos")])
    with said(caplog) as logged:
        assert a.run("burn", "--session", sid, "--location", "Bank") == 1
    assert _late_records(logged) == [("ERROR", head(ALL_THREE, "2021-09-09")
                                      + AGAIN.format(sid=sid, location="Bank",
                                                     deprecate="")
                                      + " Nothing was burned.")]


# ---------------------------------------------------------------------------
# 6. catalog rebuild: a split that is on no disc
# ---------------------------------------------------------------------------

REBUILT_NO_RECORD = (
    "The rebuilt catalog records no password split for '{name}', but "
    "lcsas.toml says its password is split {k}-of-{n}: no disc read carries "
    "the record (the split was made after the newest of them), and 'lcsas "
    "stage' refuses until it is recorded. If its share cards were handed "
    "out, record that split again from one card, which makes no new "
    "shares: lcsas --config ... password split --repo {name} "
    "--record-existing --share-file <card>."
)


def test_catalog_rebuild_warns_of_each_split_no_disc_records(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """The disc was staged while only photos was split.  documents and
    videos were split after it: the rebuilt catalog has photos' record
    alone, and the warnings come in the order of the table names
    (documents, videos), not of the catalog IDs (videos, documents)."""
    a = archive(tmp_path / "a", [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents"), Repo("videos"),
    ])
    assert a.stage() == 0
    disc = tmp_path / "disc"
    shutil.copytree(a.disc(), disc)
    text = a.cfg.read_text()
    for name, split in (("documents", SPLIT_2_OF_3), ("videos", SPLIT_3_OF_5)):
        head = f'[repos.{name}]\nmirror_path = "{a.mirror(name)}"\n'
        assert head in text
        text = text.replace(head, head + split)
    a.cfg.write_text(text)

    rebuilt = tmp_path / "rebuilt.db"
    with said(caplog) as logged:
        assert a.run("catalog", "rebuild", str(disc),
                     "--output", str(rebuilt)) == 0
    assert [(level, text) for level, text in logged
            if "password split" in text] == [
        ("WARNING", REBUILT_NO_RECORD.format(name="documents", k=2, n=3)),
        ("WARNING", REBUILT_NO_RECORD.format(name="videos", k=3, n=5)),
    ]
    conn = sqlite3.connect(rebuilt)
    try:
        assert conn.execute("SELECT * FROM key_escrow").fetchall() == [
            (PHOTOS, 2, 3, 4242, SPLIT_AT)]
    finally:
        conn.close()


REBUILT_RETIRED = (
    "The rebuilt catalog records no password split for retired repository "
    "'{name}' ({repo_id}), but lcsas.toml says the password of "
    "[repos.{name}], the table with its name, is split {k}-of-{n}: no disc "
    "read carries the record (the split was made after the newest of "
    "them). A retired repository is never joined to a table by its name "
    "alone, so the split cannot be recorded by that name. Join the table "
    "first: if it is that retired repository, 'lcsas repo activate "
    "{repo_id}' joins it to back it up again. If the table is then joined "
    "to '{name}' ({repo_id}) and its share cards were handed out, record "
    "that split again from one of its cards, which makes no new shares: "
    "lcsas --config ... password split --repo {name} --record-existing "
    "--share-file <card>. If the scan joins it to another repository "
    "instead, that repository's own split, from its own cards, is what to "
    "record if the catalog lacks it."
)


@dataclass
class Rebuilt:
    #: The archive when its one disc was staged: no password is split.
    repos: list[Repo]
    #: The config line the split is then written under.
    under: str
    #: Each line of ``catalog rebuild`` that names a password split.
    says: list[str]


#: The warning follows the split drift ``stage`` refuses (#1157): each
#: active repository of the rebuilt catalog whose split lcsas.toml states
#: (its table, else ``[defaults]``) and no record holds, named by its
#: table, else its catalog name (``DRIFTS["no table"]``).  Up to rc15 it
#: followed only the ``[repos.X]`` tables, and the "no table" case said
#: nothing.
REBUILDS: dict[str, Rebuilt] = {
    # Split under [defaults], with no table: each repository by its
    # catalog name, in name order.
    "no table": Rebuilt(
        [Repo("photos", None), Repo("documents", None)],
        'label_prefix = "T"\n',
        [REBUILT_NO_RECORD.format(name="documents", k=3, n=5),
         REBUILT_NO_RECORD.format(name="photos", k=3, n=5)]),
    # A table named unlike the catalog name is joined by its mirror path,
    # and a rebuilt catalog holds no mirror path: the table is joined to
    # no repository there.
    "table named otherwise": Rebuilt(
        [Repo("photos"), Repo("documents", key="papers")],
        "[repos.papers]\nmirror_path = \"{documents}\"\n", []),
    # A table named after a retired repository is never joined to it by
    # the name alone (#1160 decision 13): it has its own text.
    "retired": Rebuilt(
        [Repo("photos"), Repo("documents", retired=True, packs=0)],
        "[repos.documents]\nmirror_path = \"{documents}\"\n",
        [REBUILT_RETIRED.format(name="documents", repo_id=DOCUMENTS,
                                k=3, n=5)]),
}


@pytest.mark.parametrize("case", list(REBUILDS))
def test_catalog_rebuild_split_warning_follows_the_tables(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    """The disc was staged while no password was split.  documents (with
    no table, every repository) is then split 3-of-5 in lcsas.toml, and
    no disc records that split."""
    rebuilt_case = REBUILDS[case]
    a = archive(tmp_path / "a", rebuilt_case.repos)
    assert a.stage() == 0
    disc = tmp_path / "disc"
    shutil.copytree(a.disc(), disc)
    under = rebuilt_case.under.format(documents=a.mirror("documents"))
    text = a.cfg.read_text()
    assert text.count(under) == 1
    a.cfg.write_text(text.replace(under, under + SPLIT_3_OF_5))
    assert load_config(a.cfg).repo_split(
        "papers" if case == "table named otherwise" else "documents",
    ) == (True, 3, 5)

    rebuilt = tmp_path / "rebuilt.db"
    with said(caplog) as logged:
        assert a.run("catalog", "rebuild", str(disc),
                     "--output", str(rebuilt)) == 0
    # Every line that speaks of a split, however it is worded (not
    # counting this test's own folder, whose name holds the word).
    assert [(level, line) for level, line in logged
            if "split" in line.replace(str(tmp_path), "")] == [
        ("WARNING", line) for line in rebuilt_case.says]
    conn = sqlite3.connect(rebuilt)
    try:
        assert conn.execute("SELECT * FROM key_escrow").fetchall() == []
        assert conn.execute(
            "SELECT name, mirror_path, status FROM repositories "
            "ORDER BY name").fetchall() == [
            ("documents", "",
             "retired" if case == "retired" else "active"),
            ("photos", "", "active")]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. password unsplit and password split --record-existing
# ---------------------------------------------------------------------------

HAS_A_SPLIT = (
    "Repository 'photos' has a recorded 2-of-3 split (split ID 04242, on "
    "{at}). Clearing it means burned discs will tell the heir the password "
    "is NOT split. Its share cards are not touched."
)
CLEARED = (
    "password unsplit: cleared the recorded 2-of-3 split of repository "
    f"'photos' (id {PHOTOS}, split ID 04242, split on {{at}})."
)
#: #1291: both cases, as unsplit is also the first step of recording the
#: same split again (then split stays true).  *cfg*: the --config typed.
UNSPLIT_NEXT = (
    "NEXT STEP: if the password is no longer split, make sure split is "
    "false for this repository in lcsas.toml ([repos.photos], else "
    "[defaults]), so the config and the catalog agree. If you are "
    "recording the same split again, leave split = true and record it now "
    "from one of its cards (this makes no new shares): lcsas --config "
    "{cfg} password split --repo photos --record-existing --share-file "
    "<one of its cards>\n"
)
DIFFERENT_SPLIT = (
    "The catalog records a different split of repository 'photos' (2-of-3, "
    "split ID 04242, on {at}). If that split was abandoned, clear it with "
    "'lcsas --config ... password unsplit --repo photos', then record these "
    "cards. Nothing was recorded."
)


@pytest.mark.parametrize("at", [SPLIT_AT, MIDNIGHT],
                         ids=["an instant", "midnight of a card's date"])
@pytest.mark.parametrize("name_keyed", [False, True],
                         ids=["record under the ID", "record under the name"])
def test_the_lines_that_print_when_a_split_was_made(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], at: str, name_keyed: bool,
) -> None:
    """``--record-existing`` with the card of another split, then
    ``unsplit``: each prints the stored time of the recorded split as it
    is stored."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242), split_at=at,
             name_keyed=name_keyed),
        Repo("documents"),
    ])
    card, _split_id = share_card(tmp_path, "2022-02-02")
    with said(caplog) as logged:
        assert a.run("password", "split", "--repo", "photos",
                     "--record-existing", "--share-file", str(card)) == 1
    assert [r for r in logged if r[0] == "ERROR"] == [
        ("ERROR", DIFFERENT_SPLIT.format(at=at))]
    assert a.sql("SELECT threshold, shares, slip39_id, split_at "
                 "FROM key_escrow") == [(2, 3, 4242, at)]

    capsys.readouterr()
    with said(caplog) as logged:
        rc, printed = stdout_of(a, "password", "unsplit", "--repo", "photos",
                                "--yes")
    assert rc == 0
    (warned, audit) = logged
    assert warned == ("WARNING", HAS_A_SPLIT.format(at=at))
    assert audit[0] == "WARNING"
    stamp, _, rest = audit[1].removeprefix("AUDIT ").partition(" ")
    assert audit[1].startswith("AUDIT ") and len(stamp) == 25, audit[1]
    assert rest == CLEARED.format(at=at)
    assert printed.endswith(UNSPLIT_NEXT.format(cfg=shlex.quote(str(a.cfg))))
    assert a.sql("SELECT COUNT(*) FROM key_escrow") == [(0,)]


def test_record_existing_stores_the_cards_day_and_when_it_was_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The storage of a split recorded from a card, under the catalog
    ID: the day the card prints and when the record was written,
    ``D/R`` (#1159; rc15 stored midnight UTC of the day).  Every line
    printed is as before."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, key="pictures"), Repo("documents"),
    ])
    card, split_id = share_card(tmp_path, "2022-02-02", repo="pictures")
    capsys.readouterr()
    before = utc_now()
    with said(caplog) as logged:
        rc, printed = stdout_of(
            a, "password", "split", "--repo", "pictures",
            "--record-existing", "--share-file", str(card))
    after = utc_now()
    assert rc == 0
    ((level, audit),) = logged
    stamp, _, rest = audit.removeprefix("AUDIT ").partition(" ")
    assert level == "WARNING" and audit.startswith("AUDIT ")
    assert len(stamp) == 29, audit
    assert rest == (
        "password split --record-existing: recorded the existing 2-of-3 "
        f"split of repository 'pictures' (split ID {split_id:05d}, split on "
        "2022-02-02) from its cards. No shares were made.")
    assert printed.endswith(
        "Recorded the existing 2-of-3 split of repository 'pictures' (split "
        f"ID {split_id:05d}). No shares were made: the cards already handed "
        "out stay valid, and burned discs will name this split.\n")
    stored = a.sql("SELECT * FROM key_escrow")
    ((_, k, n, sid, split_at),) = stored
    assert stored[0][0] == PHOTOS and (k, n, sid) == (2, 3, split_id)
    day, _, recorded = split_at.partition("/")
    assert day == "2022-02-02" and len(recorded) == len(before), split_at
    assert before <= recorded <= after, split_at

    # The same card again: nothing to do, nothing rewritten.
    with said(caplog, logging.INFO) as logged:
        assert a.run("password", "split", "--repo", "pictures",
                     "--record-existing", "--share-file", str(card)) == 0
    assert logged[-1] == (
        "INFO", "The catalog already records this 2-of-3 split (split ID "
        f"{split_id:05d}) of repository 'pictures'. Nothing to do.")
    assert a.sql("SELECT * FROM key_escrow") == stored

    # The record and the config agree: the stage goes ahead.
    with said(caplog) as logged:
        assert a.stage() == 0
    assert _drift_records(logged) == []


@pytest.mark.parametrize("command", [
    ("password", "unsplit", "--repo", "photos", "--yes"),
    ("repo", "remove", "photos", "--with-packs", "--yes"),
], ids=["password unsplit", "repo remove"])
def test_clearing_a_split_clears_its_own_row_alone(
    tmp_path: Path, command: tuple[str, ...],
) -> None:
    """#573, #1220: a split is cleared under the catalog ID, one an
    earlier build recorded under the name included (the upgrade moved it);
    never the row of another repository whose catalog ID is that name."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242), name_keyed=True),
        Repo("documents"),
    ])
    assert a.run(*command) == 0
    assert a.sql("SELECT repo_id FROM key_escrow") == []

    # 'legacy' has the catalog ID "photos": its split is its own.
    b = archive(tmp_path / "b", [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("legacy", SPLIT_3_OF_5, repo_id="photos", record=(3, 5, 9)),
    ])
    assert b.run(*command) == 0
    assert b.sql("SELECT * FROM key_escrow") == [
        ("photos", 3, 5, 9, SPLIT_AT)]


def test_ids_sort_unlike_names() -> None:
    """What the order checks above rely on."""
    assert sorted(IDS.values()) == [PHOTOS, VIDEOS, DOCUMENTS]
    assert sorted(IDS) == ["documents", "photos", "videos"]


if __name__ == "__main__":  # regenerate the golden pages
    import tempfile

    from lcsas.burn.orchestrator import BurnOrchestrator

    # What tests/unit/conftest.py does for every unit test: no real
    # xorriso or dvdisaster.
    patches = pytest.MonkeyPatch()
    patches.setattr("lcsas.burn.tool_versions.check_tool_versions",
                    lambda xorriso, dvdisaster, *, apply_ecc: None)
    patches.setattr(BurnOrchestrator, "_iso_pack_extents",
                    lambda self, iso, vol_label, volume_id: None)
    patches.setattr(BurnOrchestrator, "_check_ecc_added",
                    lambda self, iso, data_bytes, vol_label: None)
    patches.delenv("LCSAS_CONFIG", raising=False)
    GOLDEN.mkdir(parents=True, exist_ok=True)
    for golden_case in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            patches.setenv("XDG_CONFIG_HOME", tmp)
            for page_name, page_text in staged_texts(
                    Path(tmp) / "archive", golden_case).items():
                (GOLDEN / f"{golden_case}_{page_name}").write_bytes(
                    page_text.encode("utf-8"))
    patches.undo()
    sys.exit(0)
