"""A ``[repos.<name>]`` table never registered with ``repo add`` (#1184).

No catalog repository is joined to it, so no scan or stage takes it and
no disc holds it.  ``config check`` errors on it (#1236,
``test_config_join_heir_sets.py``); here: ``scan`` ends with the ``repo
add`` to run and exits 1 (and ``scan --repo`` naming it refuses before
anything is scanned), ``stage`` warns and stages the registered sets, and
``status`` names it in the text and in ``--json``.  A table at a symlink
of a registered mirror is no such table: ``status`` reads nothing unless
its join leaves a table unplaced, and then asks the join that resolves
mirror paths.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import list_packs
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all
from tests.unit.password_state_archive import (
    KEY_NEW,
    KEY_NOW,
    KEY_OLD,
    Archive,
    Repo,
    archive,
    stdout_of,
)
from tests.unit.test_cli_scan import _make_mirror, _write_config


def _sentence(table: str, mirror: Path) -> str:
    """What every command says of a table never registered."""
    return (
        f"[repos.{table}]: no catalog repository is joined to it (none has "
        f"its mirror path {mirror}, its name or its catalog ID), so 'lcsas "
        "scan' and 'lcsas stage' leave it out: no disc holds its backups "
        "or lists it. If it is a repository the catalog does not have yet, "
        f"register it with 'lcsas repo add {table} {mirror}'."
    )


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------


def _scan_setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    """alpha registered, [repos.beta] never 'repo add'ed; each mirror has
    one pack.  Returns (config, catalog, beta's mirror)."""
    db_path = tmp_path / "catalog.db"
    mirror_a = _make_mirror(tmp_path, "alpha", ["a2" * 32])
    mirror_b = _make_mirror(tmp_path, "beta", ["b2" * 32])
    config_path = _write_config(
        tmp_path, db_path, {"alpha": mirror_a, "beta": mirror_b})
    # A password file each, so no #1009 gap ends the scan before its
    # "Next: stage" line.
    password = tmp_path / "password.txt"
    password.write_text("seven random words for this test only\n")
    password.chmod(0o600)
    config_path.write_text(config_path.read_text().replace(
        'password_file = ""', f'password_file = "{password}"'))
    main(["init", "--catalog", str(db_path)])
    conn = get_connection(db_path)
    create_all(conn)
    register_repo(conn, "alpha", "alpha", str(mirror_a), "")
    conn.close()
    return config_path, db_path, mirror_b


def _packs(db_path: Path) -> int:
    conn = get_connection(db_path)
    try:
        return len(list_packs(conn))
    finally:
        conn.close()


def test_scan_ends_with_the_repo_add_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The registered set is scanned; the unregistered table is named at
    the end with the command to run, there is no "Next: stage" line, and
    the exit code is 1, as for the other findings the owner must act on
    (75 stays "try again")."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots"])
    got = capsys.readouterr()
    out = got.out + got.err
    assert rc == 1
    assert _packs(db_path) == 1  # alpha's
    assert "across 1 repository(ies) (1 skipped, not registered: beta)" in out
    lines = out.rstrip("\n").splitlines()
    assert lines[-1] == _sentence("beta", mirror_b)
    assert "Next: stage" not in out

    # Registered as it says: the scan exits 0 and names the next step.
    assert main(["--catalog", str(db_path), "repo", "add", "beta",
                 str(mirror_b)]) == 0
    capsys.readouterr()
    assert main(["--config", str(config_path), "--catalog", str(db_path),
                 "scan", "--no-snapshots"]) == 0
    printed = capsys.readouterr()
    assert "no catalog repository is joined" not in printed.err
    assert "Next: stage the 2 pack(s)" in printed.out


def test_scan_still_says_its_other_closing_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A catalog repository with no table ('gamma', registered here
    directly: a #1009 gap) is still said beside the unregistered table
    (a gap on a renamed table's old name may be the fix); the exit code
    is 1 for the unplaced table."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    conn = get_connection(db_path)
    register_repo(conn, "gamma", "gamma", str(tmp_path / "old-gamma"), "")
    conn.commit()
    conn.close()
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots"])
    got = capsys.readouterr()
    out = got.out + got.err
    assert rc == 1
    assert _sentence("beta", mirror_b) in out
    assert ("WARNING: lcsas.toml has no [repos.<name>] table for 'gamma', "
            "so repository 'gamma' was not scanned.") in out
    assert "Next: stage" not in out


def test_an_unplaced_table_wins_over_75(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1089, #1184: alpha's mirror is not mounted (which alone exits 75:
    test_cli_scan.py::TestPruneSyncGuards), and [repos.beta] was never
    registered: exit 1, and both are said."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    argv = ["--config", str(config_path), "--catalog", str(db_path),
            "scan", "--no-snapshots"]
    assert main(argv) == 1
    capsys.readouterr()
    shutil.rmtree(tmp_path / "mirror" / "alpha" / "data")
    assert main(argv) == 1
    got = capsys.readouterr()
    out = got.out + got.err
    assert "The scan of alpha was incomplete" in out
    assert _sentence("beta", mirror_b) in out
    assert "Next: stage" not in out


def test_a_retired_set_of_a_rebuilt_catalog_is_no_rename(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A catalog rebuilt from discs has no mirror paths, and a retired
    repository never gets a table (one named after it is refused,
    decision 13): a new [repos.beta] is told to 'repo add', not to rename
    the table to the retired set's name."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    conn = get_connection(db_path)
    register_repo(conn, "id-old", "oldset", "", "")
    set_repo_status(conn, "id-old", "retired")
    conn.commit()
    conn.close()
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots"])
    got = capsys.readouterr()
    out = got.out + got.err
    assert rc == 1
    assert out.rstrip("\n").splitlines()[-1] == _sentence("beta", mirror_b)
    assert "rename the" not in out
    assert "do not 'repo add'" not in out

    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots", "--repo", "beta"])
    got = capsys.readouterr()
    assert rc == 1
    assert _sentence("beta", mirror_b) in got.out + got.err


def test_an_active_set_of_a_rebuilt_catalog_offers_the_rename_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#958: an active catalog repository with no mirror path and no
    table may be [repos.beta] renamed: the rename comes first, and 'repo
    add' only otherwise; '--repo beta' says it once, with no "Skipping."
    before "Nothing was scanned."."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    conn = get_connection(db_path)
    register_repo(conn, "id-pics", "pictures", "", "")
    conn.commit()
    conn.close()
    otherwise = (" Otherwise, if it is a repository the catalog does not "
                 "have yet, register it with 'lcsas repo add beta "
                 f"{mirror_b}'.")
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots"])
    got = capsys.readouterr()
    out = got.out + got.err
    assert rc == 1
    # Then the #1009 gap of 'pictures' (no table), last.
    assert (
        "[repos.beta] was not scanned, and no disc holds its backups. If it "
        "is one of the catalog repositories named above, rename the table "
        "to its catalog name and scan again." + otherwise + "\n") in out
    assert "table for 'pictures'" in out

    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots", "--repo", "beta"])
    got = capsys.readouterr()
    lines = (got.out + got.err).rstrip("\n").splitlines()
    assert rc == 1
    assert lines[-2].endswith(
        "rename the [repos.beta] table to its catalog name and scan "
        "again; do not 'repo add' it." + otherwise)
    assert lines[-1] == "Nothing was scanned."
    assert "Skipping." not in got.out + got.err


@pytest.mark.parametrize("names", [["beta"], ["alpha", "beta"]])
def test_scan_repo_naming_an_unregistered_table_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], names: list[str],
) -> None:
    """``scan --repo beta`` scanned nothing and exited 0; now it refuses
    before anything is scanned, also when a registered set is named too."""
    config_path, db_path, mirror_b = _scan_setup(tmp_path)
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots", "--repo", *names])
    got = capsys.readouterr()
    out = got.out + got.err
    assert rc == 1
    assert _sentence("beta", mirror_b) in out
    assert out.rstrip("\n").splitlines()[-1] == "Nothing was scanned."
    assert "Total scanned" not in out
    assert _packs(db_path) == 0


def test_scan_repo_of_a_registered_set_says_nothing_of_the_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A ``--repo`` scan names only its tables, as for the #1009 gaps."""
    config_path, db_path, _mirror_b = _scan_setup(tmp_path)
    rc = main(["--config", str(config_path), "--catalog", str(db_path),
               "scan", "--no-snapshots", "--repo", "alpha"])
    assert rc == 0
    got = capsys.readouterr()
    assert "no catalog repository is joined" not in got.err
    assert "Next: stage the 1 pack(s)" in got.out


# ---------------------------------------------------------------------------
# stage and status
# ---------------------------------------------------------------------------


def _with_unregistered_table(a: Archive, name: str) -> Path:
    """Add ``[repos.<name>]`` with a mirror as ``rustic init`` leaves it
    to *a*'s lcsas.toml, without ``repo add``."""
    mirror = a.root / "mirror" / name
    for sub in ("data", "index", "snapshots", "keys"):
        (mirror / sub).mkdir(parents=True)
    (mirror / "keys" / KEY_NEW).write_text("{}")
    (mirror / "config").write_text("{}")
    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.{name}]\nmirror_path = "{mirror}"\n')
    return mirror


def _logged(
    caplog: pytest.LogCaptureFixture, run: Callable[[], int],
) -> tuple[int, str]:
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = run()
    return rc, caplog.text


def _messages(
    caplog: pytest.LogCaptureFixture, run: Callable[[], int],
) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = run()
    return rc, [r.getMessage() for r in caplog.records]


def test_stage_warns_and_stages_the_registered_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Plain and ``--dry-run``: a WARNING line with the ``repo add`` to
    run, and the registered set is staged all the same."""
    a = archive(tmp_path, [Repo("documents")])
    mirror = _with_unregistered_table(a, "newset")
    warning = f"WARNING: {_sentence('newset', mirror)}"

    # Last, where it is read, and once.
    rc, said = _messages(caplog, lambda: a.stage("--dry-run"))
    assert rc == 0
    assert said[-1] == warning
    assert said.count(warning) == 1
    assert not list((tmp_path / "staging").glob("*/*/PASSWORD_INFO.txt"))

    rc, said = _messages(caplog, a.stage)
    assert rc == 0
    assert said[-1] == warning
    assert said.count(warning) == 1
    assert said[-2].startswith("Next: burn the discs with: ")
    assert "  Backup sets on these discs: documents\n" in (
        a.disc() / "START_HERE.txt").read_text(encoding="utf-8")
    assert a.sql("SELECT COUNT(*) FROM volume_packs") == [(1,)]


def test_stage_repo_names_only_its_tables(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """As a ``--repo`` scan: no word of the other tables."""
    a = archive(tmp_path, [Repo("documents")])
    _with_unregistered_table(a, "newset")
    rc, text = _logged(caplog, lambda: a.stage("--repo", "documents"))
    assert rc == 0
    assert "no catalog repository is joined" not in text


def test_stage_collection_takes_a_table_at_a_symlink_of_its_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """A collection naming [repos.docs], at a symlink of the mirror path
    'repo add' recorded for 'documents', stages it: the collection is
    checked on the join stage stages by (Reads.PATHS), not refused as
    "not registered" (#1184 review)."""
    a = archive(tmp_path, [Repo("documents", table=None)])
    link = tmp_path / "link-to-documents"
    link.symlink_to(a.mirror("documents"))
    a.cfg.write_text(
        a.cfg.read_text()
        + f'[repos.docs]\nmirror_path = "{link}"\n'
        + '[collections.home]\nlocation = "Home"\n'
          'media_type = "TEST_TINY"\nrepos = ["docs"]\n')
    rc, text = _logged(caplog, lambda: a.stage("--collection", "home"))
    assert "is not registered" not in text
    assert rc == 0
    assert a.sql("SELECT COUNT(*) FROM volume_packs") == [(1,)]


def test_status_names_the_table_in_the_text_and_the_json(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing else waits: without the table status says "Nothing waits
    ..."; with it, a WARNING with the ``repo add``, and not that."""
    a = archive(tmp_path, [Repo("documents", packs=0)])
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert "Nothing waits to be staged or burned." in text
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    assert json.loads(out)["unregistered_tables"] == []

    mirror = _with_unregistered_table(a, "newset")
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert f"WARNING: {_sentence('newset', mirror)}" in text
    assert "Nothing waits" not in text
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    doc = json.loads(out)
    assert doc["unregistered_tables"] == [
        {"table": "newset", "mirror_path": str(mirror), "scan_first": False}]
    assert doc["unchecked_tables"] == []


def test_status_does_not_name_a_table_at_a_symlink_of_a_registered_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """[repos.docs] is catalog repository 'documents' (whose mirror path
    'repo add' recorded resolved), by a symlink: only the join that
    resolves mirror paths places it, and it is not reported."""
    a = archive(tmp_path, [Repo("documents", table=None, packs=0)])
    link = tmp_path / "link-to-documents"
    link.symlink_to(a.mirror("documents"))
    a.cfg.write_text(a.cfg.read_text()
                     + f'[repos.docs]\nmirror_path = "{link}"\n')
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert "no catalog repository is joined" not in text
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    assert json.loads(out)["unregistered_tables"] == []


def test_status_json_says_when_a_scan_may_join_the_table(
    tmp_path: Path,
) -> None:
    """A catalog repository with no table records a key file (a table
    renamed in a catalog rebuilt from discs): the scan may join the table
    to it by its key files, so it may be registered after all."""
    a = archive(tmp_path, [
        Repo("documents", recorded_key=KEY_NOW, packs=0),
        Repo("videos", table=None, recorded_key=KEY_OLD, packs=0),
    ])
    mirror = _with_unregistered_table(a, "newset")
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    assert json.loads(out)["unregistered_tables"] == [
        {"table": "newset", "mirror_path": str(mirror), "scan_first": True}]


def test_status_says_when_a_mirror_did_not_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table's own mirror does not answer its bounded probe: whether
    it is registered is not known, and status says so (text and JSON),
    never "Nothing waits"."""
    from lcsas.utils import fs

    a = archive(tmp_path, [Repo("documents", packs=0)])
    mirror = _with_unregistered_table(a, "newset")
    monkeypatch.setattr(
        fs, "is_dir_bounded",
        lambda path, _t: None if path == mirror else path.is_dir())
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert (f"WARNING: could not tell whether [repos.newset] is registered: "
            f"its mirror {mirror} did not answer. Check that the mirrors are "
            "mounted, then run 'lcsas status' again.") in text
    assert "no catalog repository is joined" not in text
    assert "Nothing waits" not in text
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    doc = json.loads(out)
    assert doc["unregistered_tables"] == []
    assert doc["unchecked_tables"] == [
        {"table": "newset", "mirror_path": str(mirror),
         "did_not_answer": [str(mirror)], "checked": True,
         "reason": f"its mirror {mirror} did not answer"}]


def test_status_names_the_mirror_that_timed_out_not_one_never_asked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """newset's mirror hangs and spends the whole time bound, so other's
    mirror is never probed: other is "not checked", and the mirror named
    is newset's, never its own."""
    from types import SimpleNamespace

    from lcsas.config import table_join
    from lcsas.utils import fs

    a = archive(tmp_path, [Repo("documents", packs=0)])
    hung = _with_unregistered_table(a, "newset")
    other = _with_unregistered_table(a, "other")
    clock = [100.0]

    def probe(path: Path, timeout: float) -> bool | None:
        assert path != other, "probed a mirror with no time left"
        if path == hung:
            clock[0] += timeout  # a stale mount: all of it
            return None
        return path.is_dir()

    monkeypatch.setattr(table_join, "time",
                        SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert (f"WARNING: could not tell whether [repos.other] is registered: "
            f"it was not checked: the mirror checks ran out of time after "
            f"{hung} did not answer.") in text
    assert f"{other} did not answer" not in text
    assert (f"[repos.newset] is registered: its mirror {hung} did not "
            "answer.") in text
    assert "Nothing waits" not in text
    rc, out = stdout_of(a, "status", "--json")
    assert rc == 0
    unchecked = {u["table"]: u for u in json.loads(out)["unchecked_tables"]}
    assert unchecked["other"]["checked"] is False
    assert unchecked["other"]["did_not_answer"] == [str(hung)]
    assert unchecked["newset"]["checked"] is True


def test_status_never_touches_a_retired_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-tag D4-2: a retired set's mirror (a stale mount, say) is
    neither probed nor resolved, so it cannot hide the warning."""
    from lcsas.utils import fs

    a = archive(tmp_path, [Repo("documents", packs=0),
                           Repo("photos", table=None, retired=True,
                                packs=0)])
    retired = a.mirror("photos")
    mirror = _with_unregistered_table(a, "newset")
    real_resolve = Path.resolve

    def probe(path: Path, _t: float) -> bool | None:
        assert retired not in (path, *path.parents), "probed a retired mirror"
        return path.is_dir()

    def resolve(self: Path, strict: bool = False) -> Path:
        assert self != retired, "resolved a retired mirror"
        return real_resolve(self, strict)

    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    monkeypatch.setattr(Path, "resolve", resolve)
    rc, text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert f"WARNING: {_sentence('newset', mirror)}" in text


def test_status_reads_no_mirror_when_every_table_is_placed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#427: the join at Reads.NONE places every table, so no mirror path
    is probed or resolved; only the password check probes ``keys/``."""
    from lcsas.utils import fs

    a = archive(tmp_path, [Repo("documents", packs=0)])
    probed: list[Path] = []
    resolved: list[Path] = []
    real_probe = fs.is_dir_bounded
    real_resolve = Path.resolve

    def probe(path: Path, timeout: float = 5.0) -> bool | None:
        probed.append(path)
        return real_probe(path, timeout)

    def resolve(self: Path, strict: bool = False) -> Path:
        resolved.append(self)
        return real_resolve(self, strict)

    monkeypatch.setattr(fs, "is_dir_bounded", probe)
    monkeypatch.setattr(Path, "resolve", resolve)
    rc, _text = _logged(caplog, lambda: a.run("status"))
    assert rc == 0
    assert probed == [a.mirror("documents") / "keys"]
    mirrors = a.root / "mirror"
    assert [p for p in resolved if p == mirrors or mirrors in p.parents] == []
