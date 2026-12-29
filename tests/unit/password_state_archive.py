"""An archive on disk for the password state tests (rc16 C2, #1160).

Built with the catalog's stable writers and raw ``key_escrow`` rows, and
driven through ``main([...])``, so the tests that use it import nothing
the password state refactor moves or renames (it replaced
``lcsas.db.key_escrow`` and ``KeyEscrow`` with ``lcsas.db.password_state``
and renamed ``EscrowDriftError`` to ``SplitDriftError``; the
orchestrator's ``allow_*`` argument may follow).  xorriso is faked; the
staged tree is the disc.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.schema import create_all
from tests.unit.split_rows import upgrade_split_rows
from tests.unit.unverified_stage import STAGE

#: Catalog IDs whose order (photos, videos, documents) is not the order
#: of the names (documents, photos, videos).
PHOTOS = "3f2b8c1e-9a4d-4e7b-b6c2-0d5e7f1a2b3c"
VIDEOS = "5d1e7a3c-2f8b-4c69-a0e4-9b3d6f2c8e17"
DOCUMENTS = "a9c4e2d7-1b6f-4a83-9e5d-7c2b0f4e8a61"
IDS = {"photos": PHOTOS, "videos": VIDEOS, "documents": DOCUMENTS}

#: An instant in the catalog's own form (``utc_now``'s).
SPLIT_AT = "2021-06-01T12:34:56.789+00:00"
#: Key file names: 64-character hex ids, as rustic names them.  A disc
#: carries no other file from keys/, and stage refuses a mirror whose
#: keys/ holds none (#1200).
KEY_NOW, KEY_OLD, KEY_NEW = "c0" * 32, "c1" * 32, "c2" * 32

SPLIT_2_OF_3 = "split = true\nsplit_threshold = 2\nsplit_shares = 3\n"
SPLIT_3_OF_5 = "split = true\nsplit_threshold = 3\nsplit_shares = 5\n"
NOT_SPLIT = "split = false\n"


@dataclass
class Repo:
    """One repository of an :class:`Archive`.

    *table* is the body of its ``[repos.<key>]`` table after the mirror
    path, or None for no table; *key* is that table's name (the catalog
    name unless given).  *record* is ``(K, N, split ID)`` of its recorded
    split, written at *split_at* under its catalog ID, or with
    *name_keyed* under its catalog name, as a build before v1.0.0-rc3 did
    (#571), and then upgraded to schema v13 (#1220).  *packs* new pack files wait
    in its mirror.
    """

    name: str
    table: str | None = ""
    record: tuple[int, int, int] | None = None
    split_at: str = SPLIT_AT
    name_keyed: bool = False
    packs: int = 1
    key: str | None = None
    repo_id: str | None = None
    retired: bool = False
    #: ``repositories.encryption_key_id``; the mirror's key file is
    #: *key_file*.
    recorded_key: str = ""
    key_file: str = KEY_NOW


@dataclass
class Archive:
    root: Path
    cfg: Path
    db: Path
    repos: list[Repo] = field(default_factory=list)

    def run(self, *argv: str) -> int:
        """``lcsas --config <this archive's> *argv*``."""
        return int(main(["--config", str(self.cfg), *argv]))

    def stage(self, *argv: str) -> int:
        """``lcsas stage`` with a fake xorriso, and with the opt-out for
        mirrors no password opens (#1302)."""
        with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
                   _fake_create_iso):
            return self.run(*STAGE, *argv)

    def sql(
        self, query: str, params: tuple[object, ...] = (),
    ) -> list[tuple[Any, ...]]:
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return [tuple(r) for r in rows]
        finally:
            conn.close()

    def mirror(self, name: str) -> Path:
        return self.root / "mirror" / name

    def disc(self) -> Path:
        """The staged tree of the one volume staged."""
        (page,) = (self.root / "staging").glob("*/*/PASSWORD_INFO.txt")
        return page.parent

    def repo_id(self, name: str) -> str:
        (repo,) = [r for r in self.repos if r.name == name]
        return repo.repo_id or IDS[name]

    def add_packs(self, name: str, count: int, base: int = 100) -> None:
        conn = get_connection(self.db)
        try:
            _add_packs(conn, self.repo_id(name), self.mirror(name), count,
                       base)
        finally:
            conn.close()


def _fake_create_iso(
    self: object, source_dir: object, output_iso: str | Path,
    volume_label: str, **_kw: object,
) -> Path:
    Path(output_iso).write_bytes(b"\x00" * 2048)
    return Path(output_iso)


def _add_packs(
    conn: sqlite3.Connection, repo_id: str, mirror: Path, count: int,
    base: int,
) -> None:
    for i in range(base, base + count):
        content = (f"{repo_id}-{i:08x}".encode() * 8)[:64]
        sha = hashlib.sha256(content).hexdigest()
        (mirror / "data" / sha[:2]).mkdir(parents=True, exist_ok=True)
        (mirror / "data" / sha[:2] / sha).write_bytes(content)
        register_pack(conn, sha256=sha, size_bytes=64, repo_id=repo_id)
    conn.commit()


def write_split(
    db: Path, key: str, record: tuple[int, int, int], split_at: str,
) -> None:
    """One ``key_escrow`` row, as the catalog stores it."""
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO key_escrow (repo_id, threshold, shares, slip39_id, "
            "split_at) VALUES (?, ?, ?, ?, ?)", (key, *record, split_at))
        conn.commit()
    finally:
        conn.close()


def archive(
    root: Path, repos: list[Repo], *, defaults: str = "",
    survivability: bool = True,
) -> Archive:
    """The archive *repos* under *root*: mirrors, lcsas.toml, catalog."""
    (root / "staging").mkdir(parents=True)
    db = root / "catalog.db"
    cfg = root / "lcsas.toml"
    tables = ""
    conn = get_connection(db)
    create_all(conn)
    create_location(conn, "Home")
    create_location(conn, "Bank")
    for i, repo in enumerate(repos):
        mirror = root / "mirror" / repo.name
        for sub in ("index", "snapshots"):
            (mirror / sub).mkdir(parents=True)
            (mirror / sub / "dummy").write_text("{}")
        (mirror / "keys").mkdir()
        (mirror / "keys" / repo.key_file).write_text("{}")
        (mirror / "config").write_text("{}")
        (mirror / "data").mkdir()
        repo_id = repo.repo_id or IDS[repo.name]
        register_repo(conn, repo_id, repo.name, str(mirror),
                      repo.recorded_key)
        if repo.retired:
            set_repo_status(conn, repo_id, "retired")
        _add_packs(conn, repo_id, mirror, repo.packs, base=i * 16)
        if repo.table is not None:
            tables += (f"[repos.{repo.key or repo.name}]\n"
                       f'mirror_path = "{mirror}"\n{repo.table}')
    conn.close()
    for repo in repos:
        if repo.record is not None:
            write_split(db, repo.name if repo.name_keyed
                        else (repo.repo_id or IDS[repo.name]),
                        repo.record, repo.split_at)
    if any(repo.name_keyed for repo in repos):
        conn = sqlite3.connect(db)
        assert upgrade_split_rows(conn) == []
        conn.close()
    owner = ('[survivability]\narchive_owner = "Example Person"\n'
             'password_hints = "In the fire safe, top shelf"\n'
             if survivability else "")
    cfg.write_text(
        f'[paths]\nmirror_base = "{root / "mirror"}"\n'
        f'staging = "{root / "staging"}"\ncatalog = "{db}"\n'
        f"{owner}"
        '[defaults]\nmedia_type = "TEST_TINY"\nlocation = "Home"\n'
        'metadata_reserve_mb = 0\nlabel_prefix = "T"\n'
        f"{defaults}{tables}")
    return Archive(root, cfg, db, repos)


@contextlib.contextmanager
def said(
    caplog: pytest.LogCaptureFixture, level: int = logging.WARNING,
) -> Iterator[list[tuple[str, str]]]:
    """The ``(level name, message)`` of each record at *level* and above
    logged inside the block, in order."""
    out: list[tuple[str, str]] = []
    caplog.clear()
    with caplog.at_level(logging.INFO):
        yield out
    out.extend((r.levelname, r.getMessage()) for r in caplog.records
               if r.levelno >= level)
    caplog.clear()


def _noting(real: Callable[..., Any], under: str, log: Path) -> Callable[..., Any]:
    """*real* (an ``os`` function whose first argument is a path), which
    first writes that path to *log* when it is *under* or below it."""

    def looked(*args: Any, **kwargs: Any) -> Any:
        path = args[0] if args else kwargs.get("path")
        if isinstance(path, (str, bytes, os.PathLike)):
            text = os.fsdecode(path)
            if text == under or text.startswith(under + os.sep):
                # One write to a file opened for appending: whole, and in
                # order, from whichever process makes it.
                fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                             0o600)
                try:
                    os.write(fd, f"{text}\n".encode())
                finally:
                    os.close(fd)
        return real(*args, **kwargs)

    return looked


@contextlib.contextmanager
def looks_under(root: Path, log: Path) -> Iterator[Callable[[], list[str]]]:
    """Inside the block, each path at or below *root* that is looked at
    (``os.stat``, ``os.lstat``, ``os.listdir``, ``os.scandir``) is
    written to the file *log* (outside *root*), by this process and by
    every child it forks.  Yields a function that gives the paths looked
    at so far, in order.

    A list kept in memory misses the child: the bounded probe of a
    mirror (``lcsas.utils.fs.is_dir_bounded``) stats in a forked child,
    whose memory the test never sees, so a spy on ``os.stat`` that
    appends to a list passes while ``status`` probes the mirror.
    """
    with pytest.MonkeyPatch.context() as patched:
        for name in ("stat", "lstat", "listdir", "scandir"):
            patched.setattr(os, name, _noting(getattr(os, name), str(root),
                                              log))
        yield lambda: (log.read_text(encoding="utf-8").splitlines()
                       if log.is_file() else [])


def stdout_of(archive_: Archive, *argv: str) -> tuple[int, str]:
    """The exit code and what *argv* prints on stdout (``print``, not the
    log)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = archive_.run(*argv)
    return rc, out.getvalue()


def share_card(
    root: Path, split_on: str | None, repo: str = "photos",
) -> tuple[Path, int]:
    """One card of a new 2-of-3 split of *repo*'s password, made with no
    config (so it is written and not recorded), printing *split_on* as
    its date, or no date for None.  Returns the card and its split ID."""
    pw = root / f"{repo}.pw"
    pw.write_text("correct horse battery staple\n")
    out = root / f"cards-{len(list(root.glob('cards-*')))}"
    # 1: with no config the cards are written and nothing is recorded.
    if main(["password", "split", "--repo", repo, "--password-file", str(pw),
             "--threshold", "2", "--shares", "3", "--output", str(out)]) != 1:
        raise RuntimeError("password split with no config did not end as 1")
    card = sorted(out.glob(f"{repo}-share-*-card.txt"))[0]
    text = card.read_text(encoding="utf-8")
    line = re.search(r"^Split on +: \d{4}-\d\d-\d\d\n", text, re.M)
    split_id = re.search(r"^Split ID +: (\d+)$", text, re.M)
    if line is None or split_id is None:
        raise RuntimeError(f"{card} prints no split date or no split ID")
    card.write_text(text.replace(
        line.group(0), f"Split on   : {split_on}\n" if split_on else ""),
        encoding="utf-8")
    return card, int(split_id.group(1))
