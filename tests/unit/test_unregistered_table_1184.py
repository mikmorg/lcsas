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
from collections.abc import Callable
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import list_packs
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from tests.unit.password_state_archive import (
    KEY_NEW,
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
    out = capsys.readouterr().out
    assert "no catalog repository is joined" not in out
    assert "Next: stage the 2 pack(s)" in out


def test_scan_still_says_its_other_closing_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A registered repository with no table (a #1009 gap; here the old
    name of a renamed table, whose mirror moved) is still said, as the
    fix may be that line; the exit code is 1 for the unplaced table."""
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
    out = capsys.readouterr().out
    assert "no catalog repository is joined" not in out
    assert "Next: stage the 1 pack(s)" in out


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


def test_stage_warns_and_stages_the_registered_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Plain and ``--dry-run``: a WARNING line with the ``repo add`` to
    run, and the registered set is staged all the same."""
    a = archive(tmp_path, [Repo("documents")])
    mirror = _with_unregistered_table(a, "newset")
    warning = f"WARNING: {_sentence('newset', mirror)}"

    rc, text = _logged(caplog, lambda: a.stage("--dry-run"))
    assert rc == 0
    assert warning in text
    assert not list((tmp_path / "staging").glob("*/*/PASSWORD_INFO.txt"))

    rc, text = _logged(caplog, a.stage)
    assert rc == 0
    assert warning in text
    assert "  Backup sets on these discs: documents\n" in (
        a.disc() / "START_HERE.txt").read_text(encoding="utf-8")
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
    assert json.loads(out)["unregistered_tables"] == [
        {"table": "newset", "mirror_path": str(mirror)}]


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
