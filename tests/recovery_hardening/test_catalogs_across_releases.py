"""Every release's disc catalog, read by the newest readers (#961).

``tests/fixtures/catalogs/`` holds the disc catalog each release made
(``<release>.db.gz``, from a real scratch install) and synthetic
next-version ones made from it (``<release>-<change>.db.gz``): what a next version
may do and every older reader must live with.  See ``make_catalogs.py``
there; at each release, add that release's catalog.

Over each catalog this runs:

- the committed x86_64 tier-1 binary (``LCSAS_RESTORE_BIN`` overrides),
  on the backup set ``alpha`` with every pack missing: the version it
  reads (``[catalog] schema vN``) and the discs its first disc prompt
  names;
- the Python reader (tier 3, the ``python_reader.py`` a META disc
  carries), the same way;
- ``lcsas catalog rebuild`` on a disc carrying the catalog: the volumes
  it merges, or the refusal naming the disc.

No rustic, no xorriso: the repository is the disc's own metadata of the
set (config, keys, index, snapshots), committed beside the catalogs.

Each release's catalog is tied to its tag (#1103): ``<release>.json``
names the final release tag vX.Y.Z it belongs to and the commit it was
made at, and every final release tag in git has a catalog made at that
tag's commit.  Before, the release list was this folder's contents, so a
release with no catalog passed, and v1.0's was made from pre-rc12 code.
A catalog for a release not tagged yet is provisional: once the tag
exists it must be made again at the tag (make_catalogs.py's docstring).
CI's recovery-hardening job fetches the tags for this.

``schema-v13/`` holds a schema v13 disc catalog kept for good (#1356),
with its set's metadata: v1.0's own is made again at its tag, and a later
release writes a newer schema.  It is never remade and is not a release
(no tag); it is read like a release's catalog.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from lcsas.db.schema import CURRENT_SCHEMA_VERSION
from tests.contract.disc_catalog import named_discs

pytestmark = pytest.mark.skipif(
    not (sys.platform.startswith("linux")
         and platform.machine() in ("x86_64", "AMD64")),
    reason="runs the committed x86_64 Linux tier-1 binary")

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "catalogs"
COMMITTED_TIER1 = ROOT / "recovery" / "bin" / "x86_64" / "lcsas-restore"

#: Rebuild's words for a disc it refuses because the catalog is newer.
NEWER = "written by a newer LCSAS (schema v14)"


@dataclass(frozen=True)
class Expect:
    version: int
    #: None: rebuild merges every volume; else the refusal names the disc
    #: and this value (table.column holds 'value').
    refused_for: str | None = None


#: What each catalog of a release is, by the part of its name after the
#: release.  A new kind of next-version change needs its row here.
KINDS: dict[str, Expect] = {
    "": Expect(13),
    "next-row": Expect(14),
    "next-columns": Expect(14),
    "next-table-index": Expect(14),
    "next-media-type": Expect(14),
    "next-volume-status": Expect(14, "volumes.status holds 'SHELVED'"),
    "next-disc-status": Expect(14, "volume_copies.status holds 'LENT'"),
    "next-event-type": Expect(14, "volume_events.event_type holds 'RELABELLED'"),
}


def _releases() -> dict[str, dict[str, object]]:
    return {p.stem: json.loads(p.read_text())
            for p in sorted(FIXTURES.glob("*.json"))}


def _catalogs() -> list[tuple[str, str, str]]:
    """(file name, release, kind) of every committed catalog."""
    found = []
    for path in sorted(FIXTURES.glob("*.db.gz")):
        name = path.name[:-len(".db.gz")]
        release = next(r for r in sorted(_releases(), key=len, reverse=True)
                       if name == r or name.startswith(r + "-"))
        found.append((path.name, release, name[len(release) + 1:]))
    return found


CATALOGS = _catalogs()

#: The kept disc catalogs (#1356, the module docstring) -> their schema
#: version.
KEPT = {"schema-v13": 13}


def _info(release: str) -> dict[str, object]:
    """A release's ``<release>.json``, or a kept catalog's, which names
    its own copy of the set's metadata."""
    if release in KEPT:
        info: dict[str, object] = json.loads(
            (FIXTURES / release / "catalog.json").read_text())
        return info
    return _releases()[release]


def _expect(release: str, kind: str) -> Expect:
    return Expect(KEPT[release]) if release in KEPT else KINDS[kind]


#: Every catalog read: each release's, and the kept ones.
READ_CATALOGS = [*CATALOGS, *((f"{k}/catalog.db.gz", k, "") for k in KEPT)]


def test_every_release_has_its_catalogs() -> None:
    """Each release's catalog and every next-version kind are there, and
    no catalog is of a kind this test does not know."""
    assert _releases(), "no release catalog committed"
    for release in _releases():
        kinds = {k for _, r, k in CATALOGS if r == release}
        assert kinds == set(KINDS), (release, sorted(kinds ^ set(KINDS)))


#: A final release tag; release candidates (vX.Y.Z-rcN) make no catalog.
RELEASE_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


def tag_problems(releases: dict[str, dict[str, object]],
                 tags: dict[str, str]) -> list[str]:
    """Why the catalogs are not tied to the release tags, or [].

    *releases* maps a catalog's release name to its ``<release>.json``;
    *tags* maps each final release tag in git to its commit.
    """
    problems: list[str] = []
    made_for: dict[str, str] = {}
    for name, info in sorted(releases.items()):
        tag, made = info.get("tag"), info.get("made_at")
        if not (isinstance(tag, str) and RELEASE_TAG.match(tag)
                and (tag == name or tag.startswith(name + "."))):
            problems.append(f"{name}.json: tag {tag!r} is not a final release tag of {name}")
            continue
        if not (isinstance(made, str) and re.fullmatch(r"[0-9a-f]{40}", made)):
            problems.append(f"{name}.json: made_at {made!r} is not a commit id")
            continue
        made_for[tag] = name
        if tag in tags and tags[tag] != made:
            problems.append(
                f"{name}.json was made at {made[:12]}, but {tag} is {tags[tag][:12]}: "
                "make the catalogs again at the tag (make_catalogs.py)")
    for tag in sorted(set(tags) - set(made_for)):
        problems.append(f"release {tag} has no catalog: make it at the tag "
                        "(make_catalogs.py --release)")
    return problems


def _git_tags() -> dict[str, str] | None:
    """{tag: commit} of every v* tag, or None outside a git checkout."""
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "for-each-ref",
             "--format=%(refname:short) %(objectname) %(*objectname)", "refs/tags/v*"],
            check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    tags = {}
    for line in out.splitlines():
        name, obj, *peeled = line.split()
        tags[name] = peeled[0] if peeled else obj  # an annotated tag's commit
    return tags


def test_every_release_tag_has_its_catalog_made_at_the_tag() -> None:
    tags = _git_tags()
    if os.environ.get("GITHUB_ACTIONS"):
        assert tags, ("no v* tags in this checkout: the job must fetch them "
                      "(actions/checkout fetches none)")
    if tags is None:
        pytest.skip("not a git checkout")
    final = {t: c for t, c in tags.items() if RELEASE_TAG.match(t)}
    problems = tag_problems(_releases(), final)
    assert not problems, "\n".join(problems)


def test_tag_problems_catches_each_drift() -> None:
    good = "a" * 40
    other = "b" * 40
    ok = {"v1.0": {"tag": "v1.0.0", "made_at": good}}
    assert tag_problems(ok, {"v1.0.0": good}) == []
    # Not tagged yet: provisional, passes.
    assert tag_problems(ok, {}) == []
    # Tagged at another commit: made from other code.
    assert "make the catalogs again" in tag_problems(ok, {"v1.0.0": other})[0]
    # A release tag with no catalog.
    assert "v1.1.0 has no catalog" in tag_problems(ok, {"v1.0.0": good, "v1.1.0": other})[0]
    # A catalog not tied to a tag, or tied to a candidate or another release.
    for bad in ({}, {"tag": "v1.0.0-rc12", "made_at": good},
                {"tag": "v1.1.0", "made_at": good}, {"tag": "v1.0.0", "made_at": "c9e6"}):
        assert tag_problems({"v1.0": bad}, {}), bad


def _unpack(name: str, dst: Path) -> Path:
    with gzip.open(FIXTURES / name, "rb") as f:
        dst.write_bytes(f.read())
    return dst


def _tier1() -> Path:
    env_bin = os.environ.get("LCSAS_RESTORE_BIN")
    found = Path(env_bin) if env_bin else COMMITTED_TIER1
    assert found.is_file(), f"no tier-1 binary at {found}"
    return found


def _repo(work: Path, release: dict[str, object]) -> tuple[Path, Path]:
    """A copy of the set's disc metadata with no packs, and its password."""
    base = FIXTURES / str(release.get("repo_base", "repo"))
    repo = work / "repo" / str(release["repo_id"])
    shutil.copytree(base / str(release["repo_id"]), repo)
    (repo / "data").mkdir()
    return repo, base / "password"


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("LCSAS_")}


def _run_reader(reader: str, catalog: Path, release: dict[str, object],
                work: Path) -> subprocess.CompletedProcess[str]:
    repo, pwfile = _repo(work, release)
    snapshot = str(release["snapshots"][0])  # type: ignore[index]
    if reader == "tier1":
        empty = work / "no-discs"
        empty.mkdir()
        cmd = [str(_tier1()), "--repo", str(repo), "--password-file",
               str(pwfile), "--mount-parent", str(empty),
               "--interactive", "on", "--auto-mount", "off", "--verbose"]
    else:
        from tests.contract.restore_contract import tier3_script

        cmd = [sys.executable, "-I", str(tier3_script(work.parent / "t3")),
               "--repo", str(repo), "--password-file", str(pwfile),
               "--interactive", "on"]
    cmd += ["--catalog", str(catalog), "--snapshot", snapshot,
            "--restore-folder", str(work / "target")]
    return subprocess.run(cmd, input="q\n", capture_output=True, text=True,
                          env=_env(), timeout=300)


def _first_disc(release: dict[str, object]) -> tuple[str, ...]:
    """The discs holding the first snapshot's tree: the first session's
    one volume, the oldest label."""
    return (min(release["labels"]),)  # type: ignore[type-var]


@pytest.mark.parametrize(("name", "release", "kind"), READ_CATALOGS)
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_readers_name_the_disc(tmp_path: Path, reader: str, name: str,
                               release: str, kind: str) -> None:
    """Both readers read the catalog and name the disc holding the pack
    they want first; tier 1 reads the catalog's version as its highest
    row."""
    info = _info(release)
    catalog = _unpack(name, tmp_path / "catalog.db")
    res = _run_reader(reader, catalog, info, tmp_path / "w")
    output = res.stdout + res.stderr
    assert named_discs(output) == _first_disc(info), output
    if reader == "tier1":
        assert f"[catalog] schema v{_expect(release, kind).version}\n" in res.stderr, (
            res.stderr)
        assert "newer than this recovery binary" not in res.stderr, res.stderr


def _labels(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return sorted(str(r[0]) for r in conn.execute("SELECT label FROM volumes"))
    finally:
        conn.close()


@pytest.mark.parametrize(("name", "release", "kind"), READ_CATALOGS)
def test_catalog_rebuild_reads_the_disc(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str,
    release: str, kind: str,
) -> None:
    """``catalog rebuild`` merges every volume the catalog knows, or,
    for a value this LCSAS does not know, refuses the disc by its label
    and says it is newer."""
    from lcsas.cli.main import main

    info = _info(release)
    disc = tmp_path / "disc"
    disc.mkdir()
    _unpack(name, disc / "catalog.db")
    (disc / "volume_info.json").write_text(json.dumps(info["disc"]))
    out = tmp_path / "rebuilt.db"
    with caplog.at_level(logging.INFO):
        rc = main(["catalog", "rebuild", "--output", str(out), str(disc)])
    want = _expect(release, kind)
    label = info["disc"]["label"]  # type: ignore[index]
    if want.refused_for is None:
        assert rc == 0, caplog.text
        assert _labels(out) == info["labels"], caplog.text
        if want.version > CURRENT_SCHEMA_VERSION:
            assert "written by a newer LCSAS" in caplog.text, caplog.text
    else:
        assert rc != 0, caplog.text
        refusal = [r.getMessage() for r in caplog.records
                   if NEWER in r.getMessage()]
        assert refusal, caplog.text
        assert f"disc {label}" in refusal[0], refusal
        assert want.refused_for in refusal[0], refusal
        assert not out.exists() or _labels(out) == [], caplog.text


def _with_more_discs(name: str, dst: Path) -> Path:
    """The release's catalog as this LCSAS opens it to write (migrated,
    when it is of an older schema), then given a second disc of its first
    volume at that volume's location and a META disc."""
    from lcsas.db.connection import get_connection
    from lcsas.db.meta_discs import record_meta_disc
    from lcsas.db.schema import ensure_schema
    from lcsas.db.volume_copies import add_volume_copy

    _unpack(name, dst)
    conn = get_connection(dst)
    try:
        assert ensure_schema(conn) == CURRENT_SCHEMA_VERSION
        vid, loc = conn.execute(
            "SELECT volume_id, location FROM volume_copies ORDER BY id"
        ).fetchone()
        add_volume_copy(conn, vid, loc,
                        burn_date="2026-12-01T00:00:00+00:00")
        record_meta_disc(conn, loc)
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM volume_copies WHERE volume_id = ? "
            "AND location = ?", (vid, loc)).fetchone()[0] == 2
    finally:
        conn.close()
    return dst


RELEASE_CATALOGS = [(n, r) for n, r, k in READ_CATALOGS if k == ""]


def test_a_kept_catalog_is_what_it_is_kept_for(tmp_path: Path) -> None:
    for kept, version in KEPT.items():
        conn = sqlite3.connect(
            _unpack(f"{kept}/catalog.db.gz", tmp_path / "catalog.db"))
        try:
            assert conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0] == version
        finally:
            conn.close()
        assert kept not in _releases()


@pytest.mark.parametrize(("name", "release"), RELEASE_CATALOGS)
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_readers_name_the_disc_with_two_discs_at_one_place(
    tmp_path: Path, reader: str, name: str, release: str,
) -> None:
    """Both readers read a release's catalog with two discs of one
    volume at one location and a META disc recorded (#969)."""
    info = _info(release)
    catalog = _with_more_discs(name, tmp_path / "catalog.db")
    res = _run_reader(reader, catalog, info, tmp_path / "w")
    output = res.stdout + res.stderr
    assert named_discs(output) == _first_disc(info), output
    if reader == "tier1":
        assert f"[catalog] schema v{CURRENT_SCHEMA_VERSION}\n" in res.stderr, (
            res.stderr)


@pytest.mark.parametrize(("name", "release"), RELEASE_CATALOGS)
def test_catalog_rebuild_keeps_two_discs_at_one_place(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str,
    release: str,
) -> None:
    from lcsas.cli.main import main

    info = _info(release)
    disc = tmp_path / "disc"
    disc.mkdir()
    _with_more_discs(name, disc / "catalog.db")
    (disc / "volume_info.json").write_text(json.dumps(info["disc"]))
    out = tmp_path / "rebuilt.db"
    with caplog.at_level(logging.INFO):
        assert main(["catalog", "rebuild", "--output", str(out),
                     str(disc)]) == 0, caplog.text
    assert _labels(out) == info["labels"], caplog.text
    # Every disc the catalog knows, the two just recorded too.
    counts = []
    for db in (disc / "catalog.db", out):
        conn = sqlite3.connect(db)
        try:
            counts.append([conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                           for t in ("volume_copies", "meta_discs")])
        finally:
            conn.close()
    assert counts[0] == counts[1]
    assert counts[0][0] >= 2 and counts[0][1] >= 1
