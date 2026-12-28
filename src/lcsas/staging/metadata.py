"""Repository metadata and disc catalog injection for staging directories.

Every data disc includes a complete copy of all repository metadata and
the catalog, so a restore can start from any single data disc.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import textwrap
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lcsas.config.media import MediaType, human_bytes, media_type_text
from lcsas.config.settings import LCSASConfig
from lcsas.db.models import Pack, Volume
from lcsas.db.repos import RetiredSet
from lcsas.db.schema import STATISTICS_TABLES
from lcsas.db.snapshots import DISC_BLANKED_SNAPSHOT_COLUMNS
from lcsas.exceptions import StagingError
from lcsas.restore.standalone_builder import build_standalone
from lcsas.staging.builder import MirrorUnavailableError
from lcsas.staging.data_disc_contents import PACK_LIST, VOLUME_TYPE
from lcsas.staging.repo_marker import RepoMarker, write_repo_marker
from lcsas.utils.fs import PYTHON_BYTECODE, copy_file, ensure_dir
from lcsas.utils.pack_layout import (
    METADATA_SUBDIRS,
    is_rustic_file,
    rustic_files,
    skip_not_rustic,
)
from lcsas.utils.timestamps import parse_utc

if TYPE_CHECKING:
    from lcsas.config.settings import RepositoryConfig
    from lcsas.db.password_state import PasswordState, PasswordStates

# restore.standalone_builder is a stdlib-only leaf that generates the tier-3 reader
# copied onto every disc; staging depends on nothing else in restore/
# (tests/unit/test_import_boundaries.py).

_logger = logging.getLogger(__name__)

# Repository subdirectories that make up the repository metadata
_METADATA_DIRS = list(METADATA_SUBDIRS)
_METADATA_FILES = ["config"]
# The LCSAS source subpackages copied onto production discs.
_SOURCE_SUBPACKAGES = ("restore", "utils", "db")

# --- The share combiner on every data disc (#1001 item 6) -----------------
#
# Owner decision 2026-11-29: a data disc carries what rebuilds a split
# password with nothing but Python 3, so share cards are of use with no
# META disc.  combine_shares.py is the file the META disc carries; it
# imports only the ``keyshare`` package, which it finds beside itself;
# SHARE_FORMAT.md is the page on the share cards.  ``lcsas stage`` runs
# from the installed package, which has no ``docs/`` folder, so the
# page is kept as package data (tests/unit/test_heir_pages.py keeps it
# the same as docs/SHARE_FORMAT.md).
_LCSAS_PACKAGE = Path(__file__).resolve().parent.parent
_COMBINER_SOURCE = _LCSAS_PACKAGE / "meta" / "combine_shares.py"
_KEYSHARE_SOURCE = _LCSAS_PACKAGE / "keyshare"
_SHARE_FORMAT_SOURCE = Path(__file__).resolve().with_name("assets") / "SHARE_FORMAT.md"


def _os_reason(exc: OSError) -> str:
    """"Permission denied", not "[Errno 13] Permission denied: '/x'"."""
    return exc.strerror or str(exc)


#: Why a mirror's metadata cannot go on a disc when its ``keys/`` holds
#: no key file rustic reads (#1200).  It completes the sentence "its
#: mirror ... : <answer>".
KEYLESS_MIRROR = (
    "its 'keys' folder holds no key file rustic reads (a file named by "
    "a 64-character id), and without one no disc made from it could be "
    "decrypted"
)


def mirror_metadata_problem(mirror: Path) -> str | None:
    """Why the repository metadata in *mirror* cannot be read, or None.

    Owner decision Q6 (rc14): every disc carries every active
    repository's metadata, so ``stage`` refuses a mirror it cannot read
    (:meth:`HolographicInjector.inject_metadata` and the burn
    orchestrator's stage preflight).  Readable means the ``config`` file
    opens and ``index/``, ``snapshots/`` and ``keys/`` can be listed,
    with at least one key file rustic reads (#1200:
    :data:`KEYLESS_MIRROR`).  ``index/`` and ``snapshots/`` may be
    empty: a repository that was created (``rustic init``) but never
    backed up has all four.  The answer completes the sentence "its
    mirror ... : <answer>".
    """
    try:
        if not mirror.exists():
            return "the folder does not exist (is it mounted?)"
        if not mirror.is_dir():
            return "it is not a folder"
        with os.scandir(mirror) as it:
            if next(it, None) is None:
                # The mount point of a NAS that is not mounted.
                return "the folder is empty (is it mounted?)"
    except OSError as exc:
        return f"the folder cannot be read ({_os_reason(exc)})"
    try:
        if not (mirror / "config").is_file():
            return "it has no 'config' file, so it holds no rustic repository"
        with open(mirror / "config", "rb") as f:
            f.read(1)
    except OSError as exc:
        return f"its 'config' file cannot be read ({_os_reason(exc)})"
    for name in _METADATA_DIRS:
        path = mirror / name
        try:
            if not path.is_dir():
                return f"it has no '{name}' folder"
            with os.scandir(path) as it:
                # #1200: only rustic's own key files go on a disc, so a
                # keys/ holding none (a password file only, say) would
                # stage a disc that nothing can decrypt.
                if name == "keys" and not any(
                        is_rustic_file(Path(e.path)) for e in it):
                    return KEYLESS_MIRROR
        except OSError as exc:
            return f"its '{name}' folder cannot be read ({_os_reason(exc)})"
    return None


def _keyshare_files() -> list[Path]:
    """The files of the ``keyshare`` package, without bytecode."""
    return sorted(
        p for p in _KEYSHARE_SOURCE.iterdir()
        if p.is_file() and p.suffix not in (".pyc", ".pyo")
    )


def share_combiner_iso_bytes() -> int:
    """What ``HolographicInjector.write_share_combiner`` adds to a disc."""
    return (
        iso_file_bytes(_COMBINER_SOURCE.stat().st_size)
        + iso_file_bytes(_SHARE_FORMAT_SOURCE.stat().st_size)
        + ISO_DIR_BYTES  # keyshare/
        + sum(iso_file_bytes(p.stat().st_size) for p in _keyshare_files())
    )

# --- Measuring the disc metadata before bin-packing (#811) -----------------
#
# Every data disc carries the disc catalog, each repository's index,
# snapshot and key files, the recovery tools and the text files.  stage()
# measures them before it packs volumes, so a growing archive never
# overflows a disc.  The figures below were measured against
# ``xorriso -as mkisofs -r -J -joliet-long -iso-level 3`` (iso/xorriso.py).

#: ISO 9660 sector: every file takes whole sectors on the disc.
ISO_SECTOR_BYTES = 2048
#: An ISO of an empty folder is 374,784 bytes (system area, volume
#: descriptors, path tables and xorriso's tail padding); rounded up.
ISO_FIXED_BYTES = 400 * 1024
#: The directory records of one file or folder (ISO 9660, Joliet and Rock
#: Ridge together): about 390 bytes measured; rounded up.
ISO_ENTRY_BYTES = 512
#: A folder: its own sector in the ISO 9660 tree and in the Joliet tree,
#: plus its records in its parent (about 4,200 bytes measured).
ISO_DIR_BYTES = 2 * ISO_SECTOR_BYTES + ISO_ENTRY_BYTES
#: Catalog growth for each pack linked to a volume in this stage (one
#: ``volume_packs`` row and its index entry: about 36 bytes measured).
CATALOG_BYTES_PER_PACK = 64
#: Catalog growth for each volume of this stage (volume, session and event
#: rows: about 200 bytes measured for the volume row alone).
CATALOG_BYTES_PER_VOLUME = 4096
#: volume_info.json lists every pack of the disc by its SHA-256.
VOLUME_INFO_BYTES_PER_PACK = 80
#: START_HERE.txt, RESTORE_INSTRUCTIONS.txt, PASSWORD_INFO.txt,
#: CONFIG_SUMMARY.txt, DISC_CARE.txt, VOLUME_INFO.txt, the fixed part
#: of volume_info.json and metadata/RETIRED_SETS.txt: about 27 KB
#: together; with headroom for long owner-written hints.
TEXT_FILES_BYTES = 64 * 1024
#: Each repository's LCSAS_BACKUP_SET.txt.
REPO_MARKER_BYTES = 4096
#: #1231: each repository's LCSAS_PACKS.txt holds a line for each of its
#: packs on a disc: 64 hex digits, the size, a disc label (about 25
#: characters, longer with a long label_prefix), the separators and the
#: newline come to about 110 bytes; 160, so a pack on two discs or under
#: a long label fits too.
PACK_LIST_BYTES_PER_PACK = 160
#: Its comment lines (about 1,100 bytes), with room for the last sector.
PACK_LIST_HEADER_BYTES = 2048
#: #1322: what one extra copy adds to the disc metadata besides the pack
#: file: its catalog row, its line in volume_info.json and its label in
#: the pack list.  Counted twice over, for the margin the measurement
#: has (:attr:`DiscMetadataSize.margin`) and its rounding to sectors.
EXTRA_COPY_METADATA_BYTES = 2 * (
    CATALOG_BYTES_PER_PACK + VOLUME_INFO_BYTES_PER_PACK
    + PACK_LIST_BYTES_PER_PACK
)


def iso_file_bytes(size: int) -> int:
    """What a file of *size* bytes takes on an ISO: whole sectors plus its
    directory records."""
    sectors = -(-max(0, size) // ISO_SECTOR_BYTES)
    return sectors * ISO_SECTOR_BYTES + ISO_ENTRY_BYTES


def pack_disc_bytes(size: int) -> int:
    """What a pack of *size* bytes takes on an ISO, at most: its sectors,
    its records, and the ``data/<xx>/`` folder it may be the first in."""
    return iso_file_bytes(size) + ISO_DIR_BYTES


def _tree_iso_bytes(root: Path, *, skip_bytecode: bool = False) -> int:
    """ISO bytes of *root* and every file and folder under it (0 if
    missing)."""
    if not root.is_dir():
        return 0
    total = ISO_DIR_BYTES
    for dirpath, dirnames, filenames in os.walk(root):
        if skip_bytecode:
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        total += ISO_DIR_BYTES * len(dirnames)
        for name in filenames:
            if skip_bytecode and name.endswith((".pyc", ".pyo")):
                continue
            try:
                total += iso_file_bytes(os.path.getsize(os.path.join(dirpath, name)))
            except OSError:
                continue
    return total


def live_catalog_bytes(conn: sqlite3.Connection) -> int:
    """Bytes of the catalog's used pages, as of *conn*'s latest commit.

    Read through the connection, so rows still in the WAL count and an
    in-memory catalog works too; free pages do not count (the disc copy
    is vacuumed).
    """
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return max(0, pages - free) * page_size


@dataclass(frozen=True)
class DiscMetadataSize:
    """What the metadata of one data disc takes on the ISO (#811).

    An upper bound: the catalog as it will be after this stage's rows
    are added, every snapshot file (the #657 filter may leave some off),
    and the ISO 9660 overhead of all of it.
    """

    catalog: int
    repositories: int
    tools: int
    texts: int
    iso_overhead: int

    @property
    def total(self) -> int:
        return (self.catalog + self.repositories + self.tools + self.texts
                + self.iso_overhead)

    @property
    def margin(self) -> int:
        """Headroom on top of the measurement: a tenth of it."""
        return self.total // 10

    @property
    def reserve(self) -> int:
        """The measured reserve: the measurement plus its margin."""
        return self.total + self.margin

    def describe(self) -> str:
        return (
            f"catalog {self.catalog:,}, repository files "
            f"{self.repositories:,}, recovery tools {self.tools:,}, text "
            f"files {self.texts:,}, ISO overhead {self.iso_overhead:,} bytes"
        )


def measure_disc_metadata(
    conn: sqlite3.Connection,
    mirror_paths: Mapping[str, Path],
    *,
    pack_count: int,
    volume_count: int,
    with_source: bool,
) -> DiscMetadataSize:
    """Measure the metadata every data disc of a stage carries (#811).

    Args:
        conn: The master catalog.  Its size now, plus the rows this
            stage adds (*pack_count* volume links, *volume_count*
            volumes): the last disc of the stage carries all of them.
        mirror_paths: Every repository's mirror, by repo_id.  Every disc
            carries each repository's index, snapshot and key files and
            its config (``inject_metadata``).
        pack_count: Packs this stage puts on discs (an upper bound for
            one disc's volume_info.json too).
        volume_count: Volumes this stage is expected to make.
        with_source: The LCSAS source is copied (production media).
    """
    catalog = iso_file_bytes(
        live_catalog_bytes(conn)
        + pack_count * CATALOG_BYTES_PER_PACK
        + volume_count * CATALOG_BYTES_PER_VOLUME
    )

    repositories = 0
    if mirror_paths:
        repositories += ISO_DIR_BYTES  # metadata/
    for mirror in mirror_paths.values():
        repo = (ISO_DIR_BYTES + iso_file_bytes(REPO_MARKER_BYTES)
                + iso_file_bytes(PACK_LIST_HEADER_BYTES))
        found = False
        for name in _METADATA_DIRS:
            if (mirror / name).is_dir():
                found = True
                repo += _tree_iso_bytes(mirror / name)
        for name in _METADATA_FILES:
            path = mirror / name
            if path.is_file():
                found = True
                repo += iso_file_bytes(path.stat().st_size)
        if found:
            repositories += repo
    if mirror_paths:
        # #1231: the pack lists name every pack on a disc, of every
        # repository.  An upper bound: the packs in the catalog (those
        # this stage puts on discs are among them, and counted again).
        catalog_packs = int(
            conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0])
        repositories += ((catalog_packs + pack_count)
                         * PACK_LIST_BYTES_PER_PACK)
        # #1322: a line has room for two labels.  A pack with extra
        # copies is on more volumes, and its line names each of them.
        more_labels, label_bytes = conn.execute(
            """SELECT COALESCE((SELECT SUM(n - 2) FROM (
                      SELECT COUNT(*) AS n FROM volume_packs
                      GROUP BY pack_id HAVING n > 2)), 0),
                  COALESCE((SELECT MAX(LENGTH(label)) FROM volumes), 0) + 1"""
        ).fetchone()
        repositories += int(more_labels) * int(label_bytes)

    tools = iso_file_bytes(len(build_standalone().encode("utf-8")))
    # #1001: combine_shares.py, keyshare/ and SHARE_FORMAT.md, on every disc.
    tools += share_combiner_iso_bytes()
    if with_source:
        lcsas_pkg = Path(__file__).parent.parent
        tools += ISO_DIR_BYTES  # lcsas_src/
        for subpkg in _SOURCE_SUBPACKAGES:
            tools += _tree_iso_bytes(lcsas_pkg / subpkg, skip_bytecode=True)

    texts = TEXT_FILES_BYTES + pack_count * VOLUME_INFO_BYTES_PER_PACK
    return DiscMetadataSize(
        catalog=catalog,
        repositories=repositories,
        tools=tools,
        texts=texts,
        # The ISO's fixed part, and data/ itself (each pack's own
        # data/<xx>/ folder is counted with the pack: pack_disc_bytes).
        iso_overhead=ISO_FIXED_BYTES + ISO_DIR_BYTES,
    )


@dataclass(frozen=True)
class SplitView:
    """Which repositories' passwords are split into share cards (#587).

    ``uniform`` is the ``(K, N)`` when the archive has one password and
    it is split: exactly ONE backup set is listed (a repository table,
    or an active catalog repository with no table:
    :func:`untabled_sets`) and it is split, or a config with no
    repositories, no catalog repository and ``key_split`` set.  The heir
    text is then exactly the single-password text it always was.
    Otherwise (``uniform`` None) the text names each split backup set
    with its own K/N (``by_repo``) and the backup sets with an ordinary
    password (``unsplit``).  Several sets split alike are listed one by
    one too (#1288, owner decision (a)): each set has its own password
    and its own share cards, so two sets split 2-of-3 are six cards in
    two groups, not three cards for one password.
    """

    by_repo: dict[str, tuple[int, int]]
    unsplit: tuple[str, ...]
    uniform: tuple[int, int] | None


def split_view(
    config: LCSASConfig,
    states: PasswordStates | None = None,
) -> SplitView | None:
    """The archive's password splits, or None when no password is split.

    Every page states each backup set's stated split, ``state.split``
    (:func:`lcsas.db.password_state.password_states`): on a catalog that
    can record splits (schema v9+) the record decides alone, whatever
    lcsas.toml says; before v9, or with no catalog, the config's split
    (its ``[repos.<name>]`` table, else ``[defaults]``).  So the pages
    say what the backup set marker the restore scripts act on says
    (#1160 fork 1).  A set with no split of its own never shows another
    set's (#626): there is no archive-wide K/N to borrow.

    *config*: the config whose tables the page lists (the config join's
    ``heir_config``).  A table is looked up by the table name its state
    has (``state.config_name``) and listed by the name the pages give its
    set (:func:`_shown_tables`).  *states*: the password states, read
    with the same join; None is no catalog, the config's split.

    Beside the tables, the active catalog repositories with no table
    (:func:`untabled_sets`; stage allows one only with
    ``--allow-unverified-repo-format``), each by its catalog name with its
    stated split, as its marker names it (#1261).  One K/N for the whole
    archive only when exactly one set is listed and it is split
    (#1288): several sets split alike are each listed by name.

    A config with no repository table states the split of the active
    catalog repositories: one K/N for the whole archive when there is
    exactly one; otherwise each by its name, as its marker names it
    (#1288).  With no catalog repository, ``[defaults]``.
    """
    if states is None:
        from lcsas.db.password_state import password_states

        states = password_states(None, config)
    if not config.repositories:
        return _untabled_view(config, states)
    stated = {s.config_name: s.split for s in states
              if s.config_name is not None}
    listed: dict[str, tuple[int, int] | None] = {}
    for table, name in _shown_tables(config, states).items():
        if table in stated:
            split = stated[table]
            listed[name] = None if split is None else (split.k, split.n)
            continue
        says, k, n = config.repo_split(table)
        listed[name] = (k, n) if says else None
    # #1261: the sets with no table, whose markers are on the disc too.
    for state in untabled_sets(config, states):
        split = state.split
        listed[state.name] = None if split is None else (split.k, split.n)
    by_repo = {name: kn for name, kn in sorted(listed.items())
               if kn is not None}
    if not by_repo:
        return None
    unsplit = tuple(sorted(set(listed) - set(by_repo)))
    # #1288: one password only when one set is listed; each set has its
    # own cards, however alike their splits are.
    uniform = next(iter(by_repo.values())) if len(listed) == 1 else None
    return SplitView(by_repo=by_repo, unsplit=unsplit, uniform=uniform)


def untabled_sets(
    config: LCSASConfig, states: PasswordStates | None,
) -> tuple[PasswordState, ...]:
    """The active catalog repositories with no repository table, by
    name, when *config* has tables (#1261); none when it has none.

    Stage allows such a repository only with
    ``--allow-unverified-repo-format``.  Its backup set marker is on every
    disc (every active repository's is), so the pages that list the
    backup sets list it too, by its catalog name (``state.name``), as
    its marker names it.  A config with no table at all is
    :func:`_untabled_view`'s, and its pages list no set by name.
    """
    if not config.repositories or states is None:
        return ()
    return tuple(sorted(
        (s for s in states
         if s.repo_id is not None and s.active and s.config_name is None
         and s.name not in config.repositories),
        key=lambda s: s.name))


def _shown_tables(
    config: LCSASConfig, states: PasswordStates | None,
) -> dict[str, str]:
    """Each table of *config*, sorted, and the name the pages give its
    backup set: the table name, but the catalog name for a table named by
    its repository's catalog ID (#1217,
    :meth:`~lcsas.db.password_state.PasswordStates.shown_names`)."""
    names = states.shown_names() if states is not None else {}
    placed = {s.config_name: names[s.repo_id] for s in states or ()
              if s.repo_id is not None and s.config_name is not None}
    return {t: placed.get(t, t) for t in sorted(config.repositories)}


def _page_sets(
    config: LCSASConfig, states: PasswordStates | None,
) -> dict[str, RepositoryConfig | None]:
    """The backup sets a page names, sorted, each with its table: those of
    *config* (the config join's ``heir_config``, named by
    :func:`_shown_tables`) and :func:`untabled_sets`, which have none
    (#1261)."""
    sets: dict[str, RepositoryConfig | None] = {
        s.name: None for s in untabled_sets(config, states)}
    for table, name in _shown_tables(config, states).items():
        sets[name] = config.repositories[table]
    return dict(sorted(sets.items()))


def backup_set_names(
    config: LCSASConfig, states: PasswordStates | None,
) -> list[str]:
    """The names of :func:`_page_sets`."""
    return list(_page_sets(config, states))


def _untabled_view(
    config: LCSASConfig, states: PasswordStates,
) -> SplitView | None:
    """:func:`split_view` of a config with no repository table: the
    stated split of each active catalog repository, else
    ``[defaults]``."""
    catalog = sorted((s for s in states if s.repo_id is not None and s.active),
                     key=lambda s: s.name)
    if not catalog:
        if not config.key_split:
            return None
        return SplitView(by_repo={}, unsplit=(),
                         uniform=(config.key_threshold, config.key_shares))
    by_repo = {s.name: (s.split.k, s.split.n)
               for s in catalog if s.split is not None}
    if not by_repo:
        return None
    unsplit = tuple(sorted({s.name for s in catalog} - set(by_repo)))
    if len(catalog) == 1:
        # #1288: one set, so one password: the single-password text.
        return SplitView(by_repo={}, unsplit=(),
                         uniform=next(iter(by_repo.values())))
    return SplitView(by_repo=by_repo, unsplit=unsplit, uniform=None)


def _split_repo_list(view: SplitView, indent: str) -> list[str]:
    """One line per split repository: its name and its K of N."""
    width = max(len(name) for name in view.by_repo)
    return [
        f"{indent}{name.ljust(width)} : any {k} of {n} share cards"
        for name, (k, n) in view.by_repo.items()
    ]


#: Where the heir pages' commands find the META disc on Linux: the
#: path of the estate card's start command (#966, #1001).
META_MOUNT = "/media/$USER/LCSAS_META"


def _split_intro(
    view: SplitView, *, start_here: bool,
) -> tuple[str, list[str]]:
    """The heading of a share-card section and its first lines: which
    backup sets are split and how many cards rebuild each password.

    PASSWORD_INFO.txt and the meta disc's START_HERE.txt use a
    ``SPLIT PASSWORD(S) — ...`` heading; a data disc's START_HERE.txt
    (*start_here*) ``YOUR PASSWORD IS SPLIT INTO N SHARE CARDS`` or
    ``SOME PASSWORDS ARE SPLIT INTO SHARE CARDS``.
    """
    if view.uniform is not None:
        k, n = view.uniform
        heading = (
            f"YOUR PASSWORD IS SPLIT INTO {n} SHARE CARDS" if start_here
            else "SPLIT PASSWORD — YOUR PASSWORD IS IN SHARE CARDS"
        )
        return heading, [
            f"This archive's password is SPLIT into {n} share cards.",
            f"You need ANY {k} of them.  Fewer than {k} cards reveal nothing.",
        ]
    heading = (
        "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS" if start_here
        else "SPLIT PASSWORDS — SOME PASSWORDS ARE IN SHARE CARDS"
    )
    intro = [
        "The password of each backup set listed here is SPLIT into",
        "share cards:",
        "",
        *_split_repo_list(view, "    "),
        "",
    ]
    if view.unsplit:
        # Wrapped (#1010 pre-tag): with long set names it ran past the
        # page.  As wide as the lines around it (the section indents 2).
        intro += wrap_text(
            f"Every other backup set ({', '.join(view.unsplit)}) has an "
            "ordinary password.", "", width=60)
    intro += [
        "Each share card names its backup set: use the cards of the",
        "backup set you are restoring.  Fewer cards than it needs",
        "reveal nothing.",
    ]
    return heading, intro


def _section(heading: str, body: list[str]) -> list[str]:
    """A section of the heir text: the heading at column 0, a rule, and
    the text below it at column 2."""
    return [
        heading,
        "-" * len(heading),
        "",
        *(f"  {line}" if line else "" for line in body),
    ]


def share_card_pointer(view: SplitView, *, data_disc: bool) -> list[str]:
    """The share-card section of a START_HERE.txt (#1001).

    Which backup sets are split and how many cards each needs; that the
    restore asks for the cards itself; and where the by-hand steps are
    (PASSWORD_INFO.txt, on the same disc).  No command: at rc12 the
    by-hand commands filled 65 lines here, ahead of what to do next.

    A data disc (*data_disc*) carries the combiner itself
    (``write_share_combiner``; owner decision 2026-11-29), so its page
    also says how to rebuild the password with share cards and no META
    disc, for the manual steps of RESTORE_INSTRUCTIONS.txt.
    """
    heading, intro = _split_intro(view, start_here=data_disc)
    if data_disc:
        asks = [
            "The restore (restore.sh or restore.bat, on the META disc)",
            "asks for the share cards itself.  Only if it asks for a",
            "password instead, rebuild the password by hand:",
            "PASSWORD_INFO.txt on this disc has the steps.",
            "",
            "With share cards and no META disc, rebuild the password with",
            "the program on this disc, which needs only Python 3 (3.10 or",
            "newer).  Put the words of each card in a text file of its own,",
            "then run",
            "",
            "    python3 <disc>/combine_shares.py <card1> <card2>",
            "",
            "(<disc> is where this disc is mounted; give each card file by",
            "its full path).  It prints the password: use it as the",
            "password file in the manual steps of RESTORE_INSTRUCTIONS.txt",
            "on this disc.  The format of the share cards is in",
            "SHARE_FORMAT.md on this disc.",
        ]
    else:
        asks = [
            "The restore asks for the share cards itself.  Only if it",
            "asks for a password instead, rebuild the password by hand:",
            "PASSWORD_INFO.txt on this disc has the steps.",
        ]
    return _section(heading, [*intro, "", *asks])


def _share_card_section(view: SplitView, *, disc: str = META_MOUNT) -> list[str]:
    """PASSWORD_INFO.txt's share-card section: the by-hand steps (#819).

    *disc* is where the commands find the META disc on Linux
    (:data:`META_MOUNT`, as in the estate card's start command); one
    line says what to use when the disc does not open by itself.

    The K/N, that the restore asks for the cards itself, and the steps
    for a restore that asks for a password instead.  Since #1001 these
    commands are here only: each START_HERE.txt points at this file
    (:func:`share_card_pointer`).
    """
    heading, intro = _split_intro(view, start_here=False)
    if view.uniform is not None:
        k, _n = view.uniform
        gather = [
            f"STEP 1: gather any {k} share cards.  On the META disc, run",
            "  the share combiner for your machine:",
        ]
        which_cards = f"any {k} card files"
    else:
        gather = [
            "STEP 1: gather enough share cards of that backup set (the",
            "  list above says how many).  On the META disc, run the",
            "  share combiner for your machine:",
        ]
        which_cards = "the card files"
    body = [
        *intro,
        "",
        "The restore (restore.sh or restore.bat) asks for the share",
        "cards itself: type the words of each card when it asks.  If it",
        "asks for a password instead (an older disc, or a split that was",
        "never recorded), rebuild the password from the cards first, in",
        "two steps.",
        "",
        *gather,
        "",
        *_command_lines(f"{disc}/recovery/bin/<machine>/lcsas-shares",
                        "<card1> <card2>"),
        "",
        f"  Give {which_cards}, each by its full path, e.g.",
        "  ~/card1.txt (or pipe the share words in).  <machine> is the",
        "  folder under recovery/bin/ that names your computer:",
        "  x86_64-unknown-linux-musl for most PCs,",
        "  aarch64-unknown-linux-musl for 64-bit ARM, aarch64-apple-darwin",
        "  for an Apple Silicon Mac (on Windows: x86_64-pc-windows-gnu,",
        "  and the program is lcsas-shares.exe).",
        "",
        "  If the META disc does not open by itself, type",
        "      sudo mount /dev/sr0 /mnt",
        f"  and then use /mnt in place of {disc}",
        "  in every command on this page.",
        "",
        "  If that program will not run, the fallback is:",
        "",
        *_command_lines(f"python3 {disc}/combine_shares.py",
                        "<card1> <card2>"),
        "",
        "  If python3 is not installed, use the copy bundled on the",
        "  META disc.  <platform> is the same folder as <machine> above",
        "  (for most PCs that is x86_64-unknown-linux-musl):",
        "",
        f"      {disc}/recovery/bin/<platform>/python/bin/python3 \\",
        f"          {disc}/combine_shares.py <card1> <card2>",
        "",
        "  Either combiner prints the password and nothing else.  Save",
        "  it in your home folder (the disc cannot be written to), e.g.:",
        "",
        f"      {disc}/recovery/bin/<machine>/lcsas-shares \\",
        "          <card1> <card2> > ~/password.txt",
        "",
        "STEP 2: run the normal restore and use that password:",
        "",
        f"      sh {disc}/restore.sh",
        "",
        "  When restore.sh shows the  Password:  prompt, type the",
        "  password from STEP 1, or give the saved file by its full",
        "  path:",
        "",
        *_command_lines(f"sh {disc}/restore.sh",
                        "--password-file ~/password.txt"),
        "",
        "  If it asks for the share cards instead, type P, then the",
        "  password.",
        "",
        # The same file on both discs (#1010 pre-tag): the page is on
        # each of them, at a different place.
        "How the share cards work, for a programmer: SHARE_FORMAT.md",
        "at the top of every data disc, and source/docs/SHARE_FORMAT.md",
        "on the META disc.",
    ]
    return _section(heading, body)


#: START_HERE.txt on a data disc is at most this wide (#854).
START_HERE_WIDTH = 78


def _command_lines(command: str, args: str) -> list[str]:
    """A command of the share-card section at column 6, its arguments on
    a second line when one line would be wider than START_HERE_WIDTH
    (with the section's column-2 indent added)."""
    if 2 + 6 + len(command) + 1 + len(args) <= START_HERE_WIDTH:
        return [f"      {command} {args}"]
    return [f"      {command} \\", f"          {args}"]


def wrap_text(
    text: str, indent: str, *, first: str | None = None,
    width: int = START_HERE_WIDTH,
) -> list[str]:
    """*text* as lines no wider than *width*, each starting with *indent*.

    Keeps the text's own line breaks, and the indent of its lines
    relative to each other; a blank line stays blank.  *first*, when
    given, starts the first line in place of *indent* (a label such as
    ``"  Contents: "``).  A word longer than a line is broken.
    """
    out: list[str] = []
    for raw in textwrap.dedent(text.expandtabs(4)).splitlines():
        if not raw.strip():
            out.append("")
            continue
        own = raw[: len(raw) - len(raw.lstrip())]
        start = first if first is not None else indent + own
        first = None
        out += textwrap.wrap(
            raw.strip(), width=width, initial_indent=start,
            subsequent_indent=indent + own, break_on_hyphens=False,
        )
    return out


def share_recovery_lines(
    config: LCSASConfig,
    states: PasswordStates | None = None,
    *,
    disc: str = META_MOUNT,
) -> list[str]:
    """Plain-language steps for the heir to rebuild a split password.

    The share-card section (``_share_card_section``) of PASSWORD_INFO.txt,
    then a blank line.  Only
    emitted when a password is actually split (``split_view``); called
    without a split it shows the config's archive-wide K/N.  An archive
    of one split backup set gets the single-password text; any other
    (#587, #1288: several sets, even split alike) gets a list of the
    split repositories, each with its own K/N.

    Each K/N is the stated split of *states* (``split_view``: the record
    on a catalog that can record splits, KEY-08, #1160 fork 1), so the
    disc text reflects the split that was actually performed.  ``disc``:
    where the commands find the META disc (``_share_card_section``).
    """
    view = split_view(config, states) or SplitView(
        by_repo={}, unsplit=(),
        uniform=(config.key_threshold, config.key_shares),
    )
    return [*_share_card_section(view, disc=disc), ""]


def _packs_text(count: int) -> str:
    return f"{count:,} pack" if count == 1 else f"{count:,} packs"


def _prepared_text(created_at: str | None) -> str:
    """A volume's ``created_at`` as a person writes it (#818).

    The catalog holds ``2026-11-16T14:17:11.996+00:00`` (or, before #730,
    ``2026-11-16 14:17:11``, which is UTC too); the disc shows
    ``2026-11-16 14:17 UTC``.  A value with no time of day, or one that
    cannot be read, is shown as it is.  Nothing reads this line back:
    programs read ``created_at`` in volume_info.json.
    """
    if not created_at:
        return "(not recorded)"
    when = parse_utc(created_at) if ":" in created_at else None
    if when is None:
        return created_at
    return when.strftime("%Y-%m-%d %H:%M UTC")


#: #1317: heir-facing sentences on a disc's pages stay inside 66 columns.
LEFT_OFF_WIDTH = 66


@dataclass(frozen=True)
class LeftOffNote:
    """#1317: what one backup set's list on a data disc leaves out.

    ``count`` backups of the set ``name`` (``repo_id``), newer than
    every backup the disc lists, were left off its list, the newest of
    ``newest`` ("YYYY-MM-DD HH:MM", or "" when not known): the discs
    kept at ``location``, the only ones the stage counted (#1292), did
    not hold them in full.  The same count and date are in the set's
    marker (``repo_marker.RepoMarker.left_off``), which the restore
    scripts read.
    """

    repo_id: str
    name: str
    count: int
    newest: str
    location: str


def left_off_text(notes: Sequence[LeftOffNote]) -> str:
    """VOLUME_INFO.txt's sentences for the backups left off this disc
    (#1317), one paragraph for each backup set, or "" for none.

    A fact about the moment the disc was made, never a claim about now:
    the disc cannot know what was burned after it.
    """
    out: list[str] = []
    for note in sorted(notes, key=lambda n: (n.name, n.repo_id)):
        one = note.count == 1
        of = (f", {'' if one else 'the newest '}of {note.newest},"
              if note.newest else "")
        text = (
            f"When this disc was made, {note.count} newer "
            f"{'backup' if one else 'backups'} of '{note.name}'{of} "
            f"{'was' if one else 'were'} not yet on the discs kept at "
            f"{note.location}.  This disc does not list "
            f"{'it' if one else 'them'}.  The discs kept at another "
            f"location, or a later disc, may hold "
            f"{'it' if one else 'them'}."
        )
        out += [*wrap_text(text, "", width=LEFT_OFF_WIDTH), ""]
    return "".join(f"{line}\n" for line in out)


#: VOLUME_INFO.txt's line just after the left-off sentences, where
#: :meth:`HolographicInjector.rewrite_left_off` finds them.
_VOLUME_INFO_WRITTEN = "This file was written when the volume was prepared"


def _left_off_json(notes: Sequence[LeftOffNote]) -> list[dict[str, Any]]:
    """volume_info.json's ``backups_left_off`` for *notes*."""
    return [
        {"repo_id": n.repo_id, "name": n.name, "count": n.count,
         "newest": n.newest, "location": n.location}
        for n in sorted(notes, key=lambda n: (n.name, n.repo_id))
    ]


#: VOLUME_INFO.txt's line for the volume's place in its burn session.
_PLACE_LINE = re.compile(
    r"^  Volume:        (\d+) of (\d+) in its burn session$", re.MULTILINE)


def _place_line(position: tuple[int, int]) -> str:
    n, m = position
    return f"  Volume:        {n} of {m} in its burn session"


def render_volume_info_txt(
    volume: Volume,
    packs: Sequence[Pack] = (),
    burn_session_position: tuple[int, int] | None = None,
    repo_names: Mapping[str, str] | None = None,
    left_off: Sequence[LeftOffNote] = (),
) -> str:
    """The text of a data disc's VOLUME_INFO.txt (#491, UX 010).

    ``volume_info.json`` says the same for programs; this is for an heir
    who cannot read JSON.  It uses only what ``write_volume_info`` already
    has.  It is written while the volume is staged, BEFORE the burn, so
    the date is when the volume was prepared, never when a disc was burned.

    ``burn_session_position`` is ``(N, M)``: this is volume N of the M
    volumes staged together in its burn session.  ``None`` (no burn
    session, as in ``prepare``) leaves the line out.

    ``repo_names`` maps a repo_id to its name (the name in the folder's
    ``LCSAS_BACKUP_SET.txt``).  A repository whose name differs from its id is
    listed by name, then ``ID <id>`` and its pack count on lines of
    their own, so a UUID folder name can be matched to the set's name
    and every line stays inside 72 columns.

    ``left_off`` (#1317): the backup sets whose list on this disc leaves
    out newer backups; each gets a paragraph (:func:`left_off_text`).
    None: the text is what it was.
    """
    from lcsas import __version__

    # stage() passes the volume's place in its burn session; without it
    # (a direct call) the line is left out.
    place_line = ""
    if burn_session_position is not None:
        place_line = _place_line(burn_session_position) + "\n"

    prepared = _prepared_text(volume.created_at)

    pad = " " * 17
    if packs:
        per_repo: dict[str, list[int]] = {}
        for p in packs:
            if p.repo_id:
                count_bytes = per_repo.setdefault(p.repo_id, [0, 0])
                count_bytes[0] += 1
                count_bytes[1] += p.size_bytes
        names = repo_names or {}
        repo_rows: list[str] = []
        for repo, (count, size) in sorted(per_repo.items()):
            amount = f"{_packs_text(count)}, {human_bytes(size)}"
            name = (names.get(repo) or "").strip()
            # The name (wrapped: it may be 128 characters), then the ID
            # (a UUID is 36) and the amount on lines of their own, so
            # every line stays inside 72 columns.
            name_lines = textwrap.wrap(
                name, width=72 - len(pad), subsequent_indent="  ",
                break_on_hyphens=False,
            ) if name != repo else []
            if name_lines:
                repo_rows += [*name_lines, f"  ID {repo}", f"  {amount}"]
            else:
                repo_rows.append(f"{repo} ({amount})")
        repo_rows = repo_rows or ["(not recorded)"]
        repo_text = f"\n{pad}".join(repo_rows)
        total = sum(p.size_bytes for p in packs)
        pack_text = f"{_packs_text(len(packs))}, {human_bytes(total)} in all"
    else:
        repo_text = "(not listed in this file)"
        pack_text = "(not listed in this file)"

    return (
        "ABOUT THIS DISC\n"
        "===============\n"
        "\n"
        "This disc is part of an LCSAS backup archive.  Every disc with\n"
        "the same label holds the same data, so any one of them will do.\n"
        # #1313: a disc cannot know whether its location's discs are
        # complete later, so it says what they are made for, and what
        # to do when they are behind.
        "Discs with other labels may be another location's discs.  Each\n"
        "location's discs are made to hold the same backups, packed\n"
        "differently, and to be enough on their own for the backup sets\n"
        "kept there.  A location's discs can be behind for a time: if\n"
        "the disc you start with lists no backup of your backup set, or\n"
        "an older backup than you expect, start again with the\n"
        # #1317: a round after a prune can list fewer backups than the
        # same location's earlier discs.
        "highest-numbered disc kept at another location, or a\n"
        "lower-numbered disc kept at the same location.\n"
        "Labels are numbered in order.  Some numbers are never used (set\n"
        "aside for a disc that was not made), so a gap in the numbers does\n"
        "not by itself mean that a disc is missing.\n"
        "\n"
        f"  Label:         {volume.label}\n"
        f"{place_line}"
        f"  Prepared on:   {prepared}\n"
        f"  Made with:     LCSAS version {__version__}\n"
        f"  Media type:    {media_type_text(volume.media_type)}\n"
        f"  Backup sets:   {repo_text}\n"
        f"  Packs:         {pack_text}\n"
        "\n"
        f"{left_off_text(left_off)}"
        "This file was written when the volume was prepared, before the\n"
        "disc was burned.\n"
        "\n"
        "To get your files back, read START_HERE.txt on this disc first.\n"
        "volume_info.json describes this disc for computer programs.\n"
    )


def _retired_sets_text(retired: Sequence[RetiredSet]) -> str:
    """VOLUME_INFO.txt's block for the retired backup sets (#959)."""
    if not retired:
        return ""
    lines = ["", "Retired backup sets (their files are not on this disc):"]
    for rs in retired:
        lines += textwrap.wrap(rs.sentence(), width=70,
                               initial_indent="  ", subsequent_indent="    ",
                               break_on_hyphens=False)
    return "\n".join(lines) + "\n"


#: The name of the retired-set list in every disc's metadata/ (#992).
RETIRED_SETS_FILE = "RETIRED_SETS.txt"

_RETIRED_SETS_HEADER = """\
# RETIRED_SETS.txt: the backup sets of this archive that were retired
# (#992, #959).  A retired set's files are not on this disc (a copy of
# its metadata may be); they are on older discs.  restore.sh and
# restore.bat read this file: a disc
# that holds only retired sets is this archive's, not another's.
# One line for each retired set, four fields separated by "|":
#   id|label|date|name
# id     the set's folder name under metadata/ on its discs
# label  the last disc that holds its files: to restore the set, use
#        that disc as the "newest data disc" ("-": no disc in service
#        holds its files)
# date   the date that disc was prepared, YYYY-MM-DD ("-": none)
# name   the set's name: the rest of the line
# Lines that start with "#" are comments.  With no line after them, no
# set was retired when this disc was made.
"""


def render_retired_sets_file(retired: Sequence[RetiredSet]) -> str:
    """metadata/RETIRED_SETS.txt (#992): one ``id|label|date|name`` line
    per retired set.  The fixed fields come first and the free text
    (the name) last, so a POSIX sh ``read`` and a cmd ``for /f`` split
    it alike; an empty field is ``-``, as cmd joins two delimiters."""
    lines = [_RETIRED_SETS_HEADER]
    for rs in retired:
        name = " ".join(rs.name.splitlines())
        lines.append(f"{rs.repo_id}|{rs.last_label or '-'}|"
                     f"{rs.last_date or '-'}|{name}\n")
    return "".join(lines)


def write_retired_sets_file(metadata_dir: Path,
                            retired: Sequence[RetiredSet]) -> None:
    """Write :func:`render_retired_sets_file` into *metadata_dir*, fsync'd."""
    metadata_dir.mkdir(parents=True, exist_ok=True)
    with open(metadata_dir / RETIRED_SETS_FILE, "w", encoding="utf-8",
              newline="\n") as f:
        f.write(render_retired_sets_file(retired))
        f.flush()
        os.fsync(f.fileno())


#: #1231: the first line of every pack list, then " complete=yes" or
#: " complete=no".  The 1 is the format; a reader that finds another
#: first line does not trust the list.
PACK_LIST_MARKER = "# lcsas-pack-list 1"

_PACK_LIST_HEADER = """\
# LCSAS_PACKS.txt: the packs of this backup set that are on data discs
# (#1231), as they stood when this disc was prepared.  A restore program
# that cannot read the disc catalog (catalog.db) learns from this file
# which packs of the set are on discs and which discs hold them.
# The first line says whether the list is complete: complete=yes when
# every snapshot in snapshots/ needs only packs listed here;
# complete=no when that could not be checked (the set's password was
# not at hand when the disc was prepared).
# One line for each pack, three fields separated by "|":
#   sha256|size|labels
# sha256  the pack's file name: data/<its first two characters>/<sha256>
#         on a disc
# size    its size in bytes
# labels  the discs that hold it, separated by one space; any of them
#         will do
# Lines that start with "#" are comments.  With no line after them, no
# pack of this set is on a disc yet.
"""


@dataclass(frozen=True)
class PackList:
    """A pack list as read back (:func:`read_pack_list`).

    *complete*: the first line says ``complete=yes``.  *packs*:
    ``{sha256: (size_bytes, labels)}``.
    """

    complete: bool
    packs: dict[str, tuple[int, list[str]]]


_PACK_ID = re.compile(r"[0-9a-f]{64}")
_DISC_LABEL = re.compile(r"[A-Z0-9_]+")


def _pack_list_field(value: str, what: str, pattern: re.Pattern[str]) -> str:
    """*value*, checked as one field of a pack list line against the
    pattern FORMAT.txt states for it (a pack id: 64 lowercase hex
    digits; a disc label: A-Z, 0-9 and "_"), so no field holds a "|",
    a space or a control character that would split the line another
    way in sh, awk or cmd."""
    if not pattern.fullmatch(value):
        raise StagingError(
            f"Cannot write {PACK_LIST}: the {what} {value!r} is not of the "
            f"form {pattern.pattern}.")
    return value


def render_pack_list(
    packs: Mapping[str, tuple[int, Sequence[str]]], *, complete: bool,
) -> str:
    """metadata/<repo_id>/LCSAS_PACKS.txt (#1231).

    The first line is ``# lcsas-pack-list 1 complete=yes`` (or
    ``=no``): *complete* only when every snapshot the disc carries for
    the set needs only packs of *packs* (the stage walked the set's
    index).  Comment lines follow, then one ``sha256|size|label[
    label...]`` line per pack of *packs* (``{sha256: (size_bytes,
    labels)}``), in sha256 order, the labels sorted and each named
    once.  A pack with no label is left out: it is on no disc.  Every
    line ends with a newline, so a POSIX sh ``read`` loop sees the last
    one."""
    lines = [f"{PACK_LIST_MARKER} complete={'yes' if complete else 'no'}\n",
             _PACK_LIST_HEADER]
    for sha256 in sorted(packs):
        size, labels = packs[sha256]
        names = sorted({_pack_list_field(lab, "disc label", _DISC_LABEL)
                        for lab in labels})
        if not names:
            continue
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise StagingError(
                f"Cannot write {PACK_LIST}: the size {size!r} of pack "
                f"{sha256} is not a whole number of bytes.")
        lines.append(f"{_pack_list_field(sha256, 'pack id', _PACK_ID)}|"
                     f"{size}|{' '.join(names)}\n")
    return "".join(lines)


def read_pack_list(path: Path) -> PackList:
    """The pack list (:func:`render_pack_list`) at *path*.  Lines that
    start with "#" are comments; the first line that is not blank
    gives *complete* (False unless it is exactly the
    ``complete=yes`` marker)."""
    complete: bool | None = None
    packs: dict[str, tuple[int, list[str]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if complete is None:
            complete = line == f"{PACK_LIST_MARKER} complete=yes"
        if line.startswith("#"):
            continue
        sha256, size, labels = line.split("|")
        packs[sha256] = (int(size), labels.split(" "))
    return PackList(complete=bool(complete), packs=packs)


def write_pack_list_file(
    path: Path, packs: Mapping[str, tuple[int, Sequence[str]]], *,
    complete: bool,
) -> None:
    """Write :func:`render_pack_list` of *packs* at *path*, fsync'd."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_pack_list(packs, complete=complete))
        f.flush()
        os.fsync(f.fileno())


def keep_pack_list_labels(path: Path, keep: Collection[str]) -> bool:
    """Rewrite the pack list at *path* naming only the discs in *keep*
    (#1231: a stage that stopped part-way never made some of the discs
    its kept volumes' lists name, #813).  A pack left with no disc is
    dropped; the list stays as complete as it was (the snapshots that
    needed it are taken off the disc too).  True when the file
    changed."""
    before = read_pack_list(path)
    after = {sha: (size, [lab for lab in labels if lab in keep])
             for sha, (size, labels) in before.packs.items()}
    if after == before.packs:
        return False
    write_pack_list_file(path, after, complete=before.complete)
    return True


def _password_note(config: LCSASConfig, untabled: int = 0) -> list[str]:
    """PASSWORD_INFO.txt's NOTE on how the repositories' passwords relate.

    It may tell the heir that one password opens every repository only
    when the config proves it (#491): two or more repositories, each with
    a configured ``password_file``, all naming the same file.  Likewise it
    says each has its own password file only when all are configured and
    no two are the same.  Anything else gets the claim-free sentence, and
    a single repository needs no note.  Paths are compared in full (two
    files can share a name), normalised lexically only: the config loader
    already made them absolute, and touching the filesystem here could
    hang on a stale mount (#427).

    *untabled*: how many backup sets listed have no table
    (:func:`untabled_sets`, #1261).  The config names no password file
    for them, so it proves nothing about theirs.
    """
    files = [repo.password_file for repo in config.repositories.values()]
    files += [None] * untabled
    if len(files) < 2:
        return []
    known = [os.path.normpath(str(f)) for f in files if f is not None]
    if len(known) == len(files) and len(set(known)) == 1:
        return [
            "NOTE: Every backup set listed above uses the same",
            "password file, so its one password opens all of them.",
        ]
    if len(known) == len(files) and len(set(known)) == len(known):
        return [
            "NOTE: Each backup set listed above has its own password",
            "file.  You need the password of the backup set you want",
            "to restore.",
        ]
    return [
        "NOTE: You need the password of the backup set you want to",
        "restore.",
    ]


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _backup_to(src: sqlite3.Connection, dst: Path) -> None:
    """Copy the database of *src* to a new file *dst* (#812).

    SQLite's online backup: a consistent copy of every row committed
    as *src* sees it, whatever other connections are doing.  No
    ``-wal`` or ``-shm`` file is left beside *dst*.
    """
    if dst.exists():
        dst.unlink()
    out = sqlite3.connect(dst)
    try:
        src.backup(out)
    finally:
        out.close()
    with open(dst, "rb+") as fh:
        os.fsync(fh.fileno())


def _use_rollback_journal(db: Path) -> None:
    """Switch the SQLite file *db* from WAL to a rollback journal (#534)."""
    conn = sqlite3.connect(db)
    try:
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
    finally:
        conn.close()
    if str(mode).lower() != "delete":
        raise RuntimeError(
            f"could not switch {db} to a rollback journal "
            f"(journal_mode is {mode!r}); a WAL catalog cannot be read "
            "on a read-only disc"
        )


# #958: the columns of the computer that staged a disc, blank ("") in
# each disc catalog: a mirror's path, a session's staging folder and a
# staged ISO's path.  No restore tier reads them; the owner's master
# catalog keeps them (the config owns a mirror's path, and ``lcsas
# scan`` writes it again on a catalog rebuilt from discs).  The columns
# stay, so the schema is unchanged.
DISC_BLANKED_PATH_COLUMNS: tuple[tuple[str, str], ...] = (
    ("repositories", "mirror_path"),
    ("burn_sessions", "staging_dir"),
    ("session_volumes", "iso_path"),
)


def _iso_check_details_to_names(conn: sqlite3.Connection) -> None:
    """Cut the ISO path in the detail of each ISO image check written
    before schema v12 (#1202) to the ISO's file name.

    ``lcsas verify --iso`` recorded ``ISO verify: <full path>`` (and
    ``verify --all`` ``Batch ISO verify: <path>`` or ``Batch SHA-256
    verify: <path>``), the staging folder of this computer, in an event
    every later disc catalog carries.  Since v12 the event names the file
    only (:func:`~lcsas.db.volume_events.iso_check_detail`).  The master
    keeps the old text, as it keeps the other paths (#958)."""
    from lcsas.db.volume_events import LEGACY_ISO_CHECK_DETAILS

    for prefix in LEGACY_ISO_CHECK_DETAILS:
        for event_id, detail in conn.execute(
            "SELECT event_id, detail FROM volume_events "
            "WHERE substr(detail, 1, ?) = ?", (len(prefix), prefix),
        ).fetchall():
            path = str(detail)[len(prefix):].strip()
            name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            if name != path:
                conn.execute(
                    "UPDATE volume_events SET detail = ? WHERE event_id = ?",
                    (f"{prefix} {name}", event_id),
                )


def _blank_disc_columns(db: Path) -> None:
    """Blank the private columns in the disc catalog *db* (#733, #958).

    Sets each snapshot column of ``DISC_BLANKED_SNAPSHOT_COLUMNS`` to its
    blank value in every snapshot row, and each path column of
    ``DISC_BLANKED_PATH_COLUMNS`` to "", then rebuilds the file with
    ``VACUUM``.  An UPDATE alone leaves the old text in the file's free
    space, where any hex viewer would find it; ``secure_delete`` zeroes
    what the UPDATE frees and ``VACUUM`` drops every free page, including
    those the master catalog had before the copy.  SQLite's statistics
    tables are dropped (#1225).  Raises if a row keeps
    a value, so a disc never carries one by accident.  A table or column
    the file does not have is left out.
    """
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA secure_delete=ON")

        def columns(table: str) -> set[str]:
            return {
                str(row[1])
                for row in conn.execute(f"PRAGMA table_info({table})")
            }

        # (table, [(column, blank value)]) for each table that has some.
        blanks: list[tuple[str, list[tuple[str, str]]]] = []
        snap_cols = columns("snapshots")
        snap = [
            (col, value)
            for col, value in DISC_BLANKED_SNAPSHOT_COLUMNS.items()
            if col in snap_cols
        ]
        if snap:
            blanks.append(("snapshots", snap))
        for table, col in DISC_BLANKED_PATH_COLUMNS:
            if col in columns(table):
                blanks.append((table, [(col, "")]))
        for table, cols in blanks:
            assignments = ", ".join(f"{col} = ?" for col, _ in cols)
            conn.execute(
                f"UPDATE {table} SET {assignments}",
                [value for _, value in cols],
            )
        if "detail" in columns("volume_events"):
            _iso_check_details_to_names(conn)
        # #1225: the master's planner statistics, of no use to a restore;
        # sqlite_stat4 can hold values of the rows it sampled.
        for table in STATISTICS_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
        conn.execute("VACUUM")
        for table, cols in blanks:
            kept = " OR ".join(f"{col} IS NOT ?" for col, _ in cols)
            left = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {kept}",
                [value for _, value in cols],
            ).fetchone()[0]
            if left:
                raise RuntimeError(
                    f"{left} {table} row(s) in {db} still carry "
                    f"{', '.join(col for col, _ in cols)} after blanking"
                )
        if "detail" in columns("volume_events"):
            from lcsas.db.volume_events import LEGACY_ISO_CHECK_DETAILS

            for prefix in LEGACY_ISO_CHECK_DETAILS:
                (left,) = conn.execute(
                    "SELECT COUNT(*) FROM volume_events "
                    "WHERE substr(detail, 1, ?) = ? "
                    "AND (instr(detail, '/') > 0 OR instr(detail, ?) > 0)",
                    (len(prefix), prefix, "\\"),
                ).fetchone()
                if left:
                    raise RuntimeError(
                        f"{left} volume_events row(s) in {db} still carry "
                        f"an ISO path after it was cut to its file name"
                    )
    finally:
        conn.close()


# --- The index a volume carries is the one stage checked (#1177) ----------

class MirrorIndexChangedError(StagingError):
    """A mirror's index changed while ``stage`` ran (#1177): a backup or
    prune wrote to it while the snapshots were chosen, or a prune
    deleted index files a volume must carry."""


#: The next step after :class:`MirrorIndexChangedError`.  A prune may
#: have deleted packs the catalog still lists as not on a disc; 'lcsas
#: scan' records them as pruned, or 'stage' would refuse them as lost.
MIRROR_INDEX_CHANGED_HINT = (
    "When the backup or prune has finished, run 'lcsas scan', then "
    "'lcsas stage'."
)


def metadata_file_names(repo_root: Path, sub: str) -> frozenset[str]:
    """The names of rustic's files in *repo_root*'s *sub* folder
    (``index`` or ``snapshots``; none when there is no such folder):
    those named by a 64-character id (#1200,
    :func:`~lcsas.utils.pack_layout.is_rustic_file`).  Anything else is
    not rustic's and is left out: a hidden file (a sync tool's
    temporary file, rsync's ``.name.XXXXXX``), and a password or other
    stray file, which must not reach a disc.  Raises OSError when the
    folder cannot be listed."""
    folder = repo_root / sub
    if not folder.is_dir():
        return frozenset()
    return frozenset(p.name for p in folder.iterdir() if is_rustic_file(p))


def check_index_kept(
    staging_root: Path,
    checked: Mapping[str, frozenset[str]],
    repo_names: Mapping[str, str],
    label: str,
) -> None:
    """Refuse a volume whose copied index lacks a file stage checked.

    *checked* maps each repo_id to the index file names its mirror held
    just before ``stage`` worked out which snapshots go on the discs
    (#657); ``inject_metadata(index_allow=...)`` copied only those.  The
    file names are content hashes and rustic never rewrites a file in
    place, so a name missing from the copy in
    ``metadata/<repo_id>/index/`` was deleted from the mirror after that
    check: by a prune, which wrote the index again for packs that may be
    on no disc.  A repository with no ``metadata/<repo_id>/`` folder in
    the staging tree is skipped: ``inject_metadata`` copied nothing for
    it.
    """
    gone: dict[str, list[str]] = {}
    for repo_id, names in sorted(checked.items()):
        repo_meta = staging_root / "metadata" / repo_id
        if not repo_meta.is_dir():
            continue
        missing = sorted(names - metadata_file_names(repo_meta, "index"))
        if missing:
            gone[repo_id] = missing
    if not gone:
        return
    parts = [
        f"'{repo_names.get(repo_id, repo_id)}' ({len(missing)} file(s): "
        + ", ".join(m[:12] for m in missing[:5])
        + ("..." if len(missing) > 5 else "") + ")"
        for repo_id, missing in gone.items()
    ]
    raise MirrorIndexChangedError(
        f"Volume {label}: the mirror's index changed during the stage (a "
        f"prune ran). Index files that were in the mirror when this stage "
        f"chose the snapshots for its discs are gone: {'; '.join(parts)}. "
        f"Without them this disc could not restore the snapshots it "
        f"would carry. The volume was not staged.",
        recovery_hint=MIRROR_INDEX_CHANGED_HINT,
    )


def _copy_named(src: Path, dst: Path, names: frozenset[str]) -> None:
    """Copy the files *names* from folder *src* to folder *dst*.  A file
    that is not there (deleted, by a prune) is left out."""
    ensure_dir(dst)
    for name in sorted(names):
        try:
            copy_file(src / name, dst / name)
        except FileNotFoundError:
            continue


class HolographicInjector:
    """Injects repository metadata and catalog into a staging directory."""

    def __init__(self, staging_root: Path) -> None:
        self._root = staging_root
        self._metadata_dir = staging_root / "metadata"

    def _write_text(self, name: str, text: str) -> None:
        """Write *text* to the staging root's file *name*, fsync'd."""
        with open(self._root / name, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())

    def inject_metadata(
        self,
        mirror_paths: dict[str, Path],
        required_repos: set[str] | None = None,
        markers: Mapping[str, RepoMarker] | None = None,
        snapshot_allow: Mapping[str, set[str]] | None = None,
        index_allow: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """Copy repository metadata from each mirror into the staging tree.

        Args:
            mirror_paths: Dict of {repo_id: mirror_root_path}.
                Each mirror_root should contain index/, snapshots/, keys/, config.
            required_repos: IDs of the repositories every disc must
                describe: every active repository, and those with packs
                on this volume (owner decision Q6, rc14).  For these, a
                mirror whose metadata cannot be read
                (:func:`mirror_metadata_problem`), or no mirror in
                *mirror_paths* at all, raises
                :class:`MirrorUnavailableError` instead of being silently
                skipped.  Repositories not listed (retired ones) keep the
                lenient skip.
            markers: Each repository's backup set marker, by repo_id
                (``repo_marker.repo_markers``).  It is written as
                ``metadata/<repo_id>/LCSAS_BACKUP_SET.txt``.  A repository with
                no marker here gets no file: restore works without it.
            snapshot_allow: #657 — for a repository listed here, only the
                snapshot files named in its set are copied: the snapshots
                whose packs are all on discs (or on this burn session's
                discs).  A repository not listed gets every snapshot file.
            index_allow: #1177 — for a repository listed here, only the
                index files named in its set are copied: those the
                snapshot check read.  One no longer in the mirror is
                left out (:func:`check_index_kept` then refuses the
                volume).  A repository not listed gets every index file.

        A repository with nothing to copy (a retired repository whose
        mirror is gone) gets no ``metadata/<repo_id>/`` folder at all, so
        no folder on the disc is empty.

        From ``keys/``, ``index/`` and ``snapshots/`` only rustic's own
        files are copied, those named by a 64-character id (#1200,
        :func:`~lcsas.utils.pack_layout.is_rustic_file`).  A password
        file kept in ``keys/`` would otherwise go on every disc in
        plaintext; each file left out is named in a warning.
        """
        required = required_repos or set()
        # Checked for every required repository before anything is
        # copied, so a refusal leaves no half-filled metadata/ behind.
        for repo_id in sorted(required):
            mirror_root = mirror_paths.get(repo_id)
            problem = (
                "neither the config nor the catalog places its mirror"
                if mirror_root is None
                else mirror_metadata_problem(mirror_root)
            )
            if problem is not None:
                raise MirrorUnavailableError(
                    repo_id,
                    mirror_root,
                    [],
                    detail=(
                        f"its repository metadata cannot be read: {problem}; "
                        f"the disc would not describe it"
                    ),
                )
        for repo_id, mirror_root in mirror_paths.items():
            repo_meta_dir = self._metadata_dir / repo_id
            dirs = [d for d in _METADATA_DIRS if (mirror_root / d).is_dir()]
            files = [f for f in _METADATA_FILES if (mirror_root / f).is_file()]
            if not dirs and not files:
                continue  # nothing to copy: no empty folder on the disc
            ensure_dir(repo_meta_dir)
            allow = (snapshot_allow or {}).get(repo_id)
            index_names = (index_allow or {}).get(repo_id)
            if index_names is not None and "index" in dirs:
                # #1177: exactly the index the snapshot check read; the
                # folder is kept even when empty.  #1200: and only
                # rustic's own files, whatever the list names; each
                # other file in the mirror's index/ is warned of.
                ours = {p.name for p in rustic_files(mirror_root / "index")}
                _copy_named(mirror_root / "index", repo_meta_dir / "index",
                            index_names & ours)
            for name in dirs:
                if name == "index" and index_names is not None:
                    continue
                if name == "snapshots" and allow is not None:
                    # #657: a snapshot whose packs are not all on discs
                    # would make "latest" ask for a disc that does not
                    # exist.  Keep the folder even when empty, so a
                    # reader says "no snapshots" rather than "no folder".
                    ensure_dir(repo_meta_dir / name)
                    for snap in rustic_files(mirror_root / name):
                        if snap.name in allow:
                            copy_file(snap, repo_meta_dir / name / snap.name)
                    continue
                # #1200: only rustic's own files, so a password file
                # kept in keys/ never reaches a disc.  Each volume has a
                # new staging folder, so a folder already there is an
                # error (FileExistsError), never written over.
                shutil.copytree(mirror_root / name, repo_meta_dir / name,
                                ignore=skip_not_rustic)
            for name in files:
                copy_file(mirror_root / name, repo_meta_dir / name)

            marker = (markers or {}).get(repo_id)
            if marker is not None:
                write_repo_marker(repo_meta_dir, marker)

    def inject_catalog(self, source: sqlite3.Connection | Path) -> None:
        """Write the disc catalog to the staging root.

        *source* is the master catalog: an open connection (what
        ``stage`` passes) or the path of the catalog file.  The copy is
        made with SQLite's online backup (#812), which copies every
        committed row the connection sees, including rows still in the
        write-ahead log.  A plain file copy after a WAL checkpoint missed
        the newest rows (the volume being staged) whenever another
        process held a read transaction, because the checkpoint then
        stops early.  A path that is not an SQLite file is copied as it
        is.

        The owner's master catalog runs in WAL mode (``db/connection.py``)
        and the copy keeps that mode in the file header.  SQLite cannot
        open a WAL-mode file on read-only media without ``immutable=1`` (it must
        create the ``-shm``/``-wal`` files beside it), so tier 1's
        disc-swap hints and a stock ``sqlite3`` could not read the catalog
        on a burned disc (#534).  The copy is switched to a rollback
        journal, which opens read-only anywhere.

        The copy does not carry the snapshots' source folders, tags and
        descriptions (#733): those columns are blanked, so a disc shows
        them only to someone with the repository password, inside
        rustic's encrypted snapshot files.  Nor does it carry this
        computer's paths (#958): mirror paths, staging folders and ISO
        paths are blank (``DISC_BLANKED_PATH_COLUMNS``).  The master
        catalog keeps them.  The blanking ends with ``VACUUM``, so the
        copy has no free pages.
        """
        dst = self._root / "catalog.db"
        if isinstance(source, Path):
            with source.open("rb") as fh:
                is_sqlite = fh.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
            if not is_sqlite:
                copy_file(source, dst)
                return
            from lcsas.db.disc_catalog import sqlite_file_uri

            # Quoted: a '#' or '?' in the path opened another, empty
            # file (#1093).
            src = sqlite3.connect(sqlite_file_uri(source, "mode=ro"), uri=True)
            try:
                _backup_to(src, dst)
            finally:
                src.close()
        else:
            _backup_to(source, dst)
        _use_rollback_journal(dst)
        _blank_disc_columns(dst)

    def write_volume_info(
        self,
        volume: Volume,
        packs: Sequence[Pack] = (),
        burn_session_position: tuple[int, int] | None = None,
        repo_names: Mapping[str, str] | None = None,
        retired: Sequence[RetiredSet] = (),
        left_off: Sequence[LeftOffNote] = (),
    ) -> None:
        """Write volume_info.json and VOLUME_INFO.txt to the staging root.

        This allows any disc to identify itself and its contents
        without consulting the catalog.  The JSON is for programs; the
        plain-text twin says the same for an heir (#491).

        Args:
            volume: The volume record.
            packs: Optional sequence of packs on this volume.  When
                provided, the JSON includes ``pack_count``,
                ``total_bytes``, ``repositories``, and
                ``sha256_manifest``.
            burn_session_position: Optional ``(N, M)``: this is volume N
                of the M volumes in its burn session.  Only the text
                file shows it.
            repo_names: Optional ``{repo_id: name}``, the names in the
                repositories' ``LCSAS_BACKUP_SET.txt``.  Only the text file
                shows them.
            left_off: #1317: the backup sets whose list on this disc
                leaves out newer backups.  The text file says so in a
                sentence each, the JSON in ``backups_left_off``; with
                none, neither file changes.
        """
        # This file (like the disc catalog) is written BEFORE the burn:
        # ``status`` is always STAGING here, and the catalog's
        # ``volumes.location`` column for this volume holds the
        # location the volume was staged FOR (``stage --for-location``,
        # else the configured default), never a burn confirmation.  Where each disc actually
        # went lives in ``volume_copies`` in the owner's master catalog
        # and in the durable burn receipts (``<db dir>/receipts/``) —
        # deliberately NO location field is written here.  [BURN-08]
        # #969: "type" says which kind of disc this is, as the META
        # disc's "meta" does.  Older data discs have no "type" key, so
        # no reader may need it (staging/data_disc_contents.py).
        info: dict[str, Any] = {
            "type": VOLUME_TYPE,
            "uuid": volume.uuid,
            "label": volume.label,
            "media_type": volume.media_type,
            "capacity_bytes": volume.capacity_bytes,
            "status": volume.status,
            "created_at": volume.created_at,
        }

        if packs:
            info["pack_count"] = len(packs)
            info["total_bytes"] = sum(p.size_bytes for p in packs)
            info["repositories"] = sorted(
                {p.repo_id for p in packs if p.repo_id}
            )
            info["sha256_manifest"] = sorted(p.sha256 for p in packs)

        # #959: retired backup sets, whose metadata later discs do not
        # carry, and the disc each one is restored from.
        if retired:
            info["retired_backup_sets"] = [
                {"name": rs.name, "last_label": rs.last_label}
                for rs in retired
            ]

        # #1317: the backups this disc's lists leave out.  ``location``
        # is the one whose discs the stage counted (#1292), a fact of
        # the stage; it is not where this disc went (BURN-08, above).
        if left_off:
            info["backups_left_off"] = _left_off_json(left_off)

        self._write_text("volume_info.json", json.dumps(info, indent=2))

        text = render_volume_info_txt(
            volume, packs, burn_session_position, repo_names, left_off
        )
        text += _retired_sets_text(retired)
        self._write_text("VOLUME_INFO.txt", text)

    def left_off_notes(self) -> list[LeftOffNote]:
        """#1317: the notes this tree's volume_info.json carries
        (``backups_left_off``), as :meth:`write_volume_info` wrote them;
        none when the key is not there."""
        info = json.loads(
            (self._root / "volume_info.json").read_text(encoding="utf-8"))
        return [
            LeftOffNote(
                repo_id=str(e["repo_id"]), name=str(e["name"]),
                count=int(e["count"]), newest=str(e["newest"]),
                location=str(e["location"]))
            for e in info.get("backups_left_off", [])
        ]

    def session_position(self) -> tuple[int, int] | None:
        """The ``(N, M)`` of this tree's VOLUME_INFO.txt ("Volume: N of
        M in its burn session"), or None when the page has no such
        line."""
        try:
            text = (self._root / "VOLUME_INFO.txt").read_text(
                encoding="utf-8")
        except FileNotFoundError:
            return None
        found = _PLACE_LINE.search(text)
        return (int(found[1]), int(found[2])) if found else None

    def rewrite_session_position(self, position: tuple[int, int]) -> None:
        """Make VOLUME_INFO.txt say *position* in place of the place it
        gives the volume in its burn session.

        For a volume kept from a stage that stopped part-way
        (``BurnOrchestrator._refinalise_round``): the line was written
        for the session as planned ("1 of 3"), and the session now has
        only the volumes kept.  Nothing else on the page changes, and no
        other file on the disc gives the session's size
        (volume_info.json has no such field).
        """
        text = (self._root / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        new, count = _PLACE_LINE.subn(_place_line(position), text, count=1)
        if not count:
            raise StagingError(
                f"VOLUME_INFO.txt in {self._root} is not as it was "
                "written: it has no line for the volume's place in its "
                "burn session."
            )
        self._write_text("VOLUME_INFO.txt", new)

    def rewrite_left_off(self, left_off: Sequence[LeftOffNote]) -> None:
        """#1317: make volume_info.json and VOLUME_INFO.txt say *left_off*
        in place of the notes they carry, and each set's marker the same
        count and date; a set with no note loses its lines.

        For a volume kept from a stage that stopped part-way
        (``BurnOrchestrator._refinalise_round``): its lists were cut to
        what the kept volumes complete after these files were written,
        so the count they give can be too low, or missing.  Nothing else
        in the three files changes: with the same notes they are byte
        for byte what :meth:`write_volume_info` and the marker writer
        wrote.
        """
        from lcsas.staging.repo_marker import rewrite_marker_left_off

        info_path = self._root / "volume_info.json"
        info = json.loads(info_path.read_text(encoding="utf-8"))
        old = self.left_off_notes()
        text = (self._root / "VOLUME_INFO.txt").read_text(encoding="utf-8")
        head, found, tail = text.partition(_VOLUME_INFO_WRITTEN)
        old_text = left_off_text(old)
        if not found or not head.endswith(old_text):
            raise StagingError(
                f"VOLUME_INFO.txt in {self._root} is not as it was "
                "written: its sentences about the backups left off this "
                "disc cannot be brought up to date."
            )
        head = head[:len(head) - len(old_text)]
        info.pop("backups_left_off", None)
        if left_off:
            info["backups_left_off"] = _left_off_json(left_off)
        by_id = {n.repo_id: n for n in left_off}
        for repo_id in sorted({n.repo_id for n in old} | set(by_id)):
            repo_dir = self._metadata_dir / repo_id
            if not (repo_dir / "LCSAS_BACKUP_SET.txt").is_file():
                continue
            note = by_id.get(repo_id)
            rewrite_marker_left_off(
                repo_dir, note.count if note else 0,
                note.newest if note else "")
        self._write_text("volume_info.json", json.dumps(info, indent=2))
        self._write_text(
            "VOLUME_INFO.txt", head + left_off_text(left_off) + found + tail)

    def write_retired_sets(self, retired: Sequence[RetiredSet]) -> None:
        """Write metadata/RETIRED_SETS.txt, the retired backup sets by id
        (#992): the restore scripts count their ids among this archive's
        sets.  Written on every disc, with no set line when none is
        retired."""
        write_retired_sets_file(self._metadata_dir, retired)

    def write_pack_lists(
        self, packs: Mapping[str, Mapping[str, tuple[int, Sequence[str]]]],
        complete: Collection[str],
    ) -> None:
        """Write metadata/<repo_id>/LCSAS_PACKS.txt (#1231) for each
        repository in *packs* (``{repo_id: {sha256: (size_bytes,
        labels)}}``) whose metadata folder this disc carries, marked
        ``complete=yes`` for the repo_ids in *complete*; see
        :func:`render_pack_list`."""
        for repo_id in sorted(packs):
            repo_meta_dir = self._metadata_dir / repo_id
            if repo_meta_dir.is_dir():
                write_pack_list_file(repo_meta_dir / PACK_LIST, packs[repo_id],
                                     complete=repo_id in complete)

    def write_lcsas_source(self) -> None:
        """Copy the LCSAS restore subpackage source onto the disc.

        Bundles ``src/lcsas/restore/`` and ``src/lcsas/utils/`` so that
        a technically capable person can inspect, patch, or re-run the
        restore logic without any pre-installed packages.  If the source
        tree is not found at install time (e.g. editable install moved)
        this step is skipped with a warning rather than failing the burn.
        """
        # Locate the installed lcsas package source.
        lcsas_pkg = Path(__file__).parent.parent  # src/lcsas/
        dst_root = self._root / "lcsas_src"

        for subpkg in _SOURCE_SUBPACKAGES:
            src = lcsas_pkg / subpkg
            if src.is_dir():
                dst = dst_root / subpkg
                if not dst.exists():
                    shutil.copytree(
                        str(src), str(dst), symlinks=True,
                        ignore=PYTHON_BYTECODE,
                    )
            else:
                _logger.warning(
                    "LCSAS source subpackage not found at %s — "
                    "source will not be bundled on this disc.",
                    src,
                )

    def write_standalone_restorer(self) -> None:
        """Write the tier 3 Python reader to the staging root.

        This file (``python_reader.py``) is generated from ``_aes_pure.py`` and
        ``restic_fallback.py`` and has zero dependencies on the
        ``lcsas`` package.  It provides a last-resort restore path
        that works with nothing but Python 3.10+ stdlib.
        """
        text = build_standalone()
        self._write_text("python_reader.py", text)

    def write_share_combiner(self) -> None:
        """Copy the share combiner and its format page to the staging root.

        ``combine_shares.py`` (the META disc's file, unchanged), the
        ``keyshare`` package it imports, as ``keyshare/`` beside it, and
        ``SHARE_FORMAT.md`` (#1001 item 6).  With these a split password
        is rebuilt from its share cards on any computer with Python
        3.10 or newer (``keyshare`` uses ``zip(strict=True)``, as the
        Python reader needs 3.10) and no META disc:
        ``python3 <disc>/combine_shares.py <cards>``.
        The script puts its own folder on the import path, so it runs
        from a read-only disc.  A missing source stops the stage: the
        disc's pages name these files.
        """
        missing = [str(p) for p in (_COMBINER_SOURCE, _SHARE_FORMAT_SOURCE,
                                    _KEYSHARE_SOURCE / "__init__.py",
                                    _KEYSHARE_SOURCE / "wordlist.txt")
                   if not p.is_file()]
        if missing:
            raise FileNotFoundError(
                "the share combiner's files are missing from the LCSAS "
                "install: " + ", ".join(missing)
            )
        copy_file(_COMBINER_SOURCE, self._root / "combine_shares.py")
        copy_file(_SHARE_FORMAT_SOURCE, self._root / "SHARE_FORMAT.md")
        ensure_dir(self._root / "keyshare")
        for src in _keyshare_files():
            copy_file(src, self._root / "keyshare" / src.name)

    def write_restore_instructions(self) -> None:
        """Write a human-readable RESTORE_INSTRUCTIONS.txt to the staging root.

        This file is placed on every data disc so that anyone who finds
        a disc alone can understand what it contains and what is needed
        to restore data from it.
        """
        text = """\
LCSAS Data Disc — Restore Instructions
======================================

This disc is part of an LCSAS (Linux Cold Storage Archival Suite) archive.
It contains encrypted, deduplicated backup pack files and a copy of the
archive's catalog.

IMPORTANT: If these instructions are confusing, take ALL the discs plus
the password to a computer professional.  Any Linux system
administrator or IT professional should be able to follow these steps.
See START_HERE.txt on this disc for more context about this archive.

WHAT YOU NEED TO RESTORE
------------------------

1. This disc (and possibly others — check catalog.db for the full list)
2. Your encryption PASSWORD.  The password itself is NOT written on any
   disc.  The discs DO carry password-locked key files — that is what the
   password opens.  Anyone holding a disc can try password guesses against
   those key files forever, so the password must be long and random.
   See source/docs/DISC_CONFIDENTIALITY.md (on the META disc) for
   the full stolen-disc threat model.
   If the password is split into share cards (PASSWORD_INFO.txt on this
   disc then has a section on them) and you have no META disc, rebuild
   it with combine_shares.py on this disc: see step 5 of "HOW TO RESTORE
   (manual)" below.
3. The LCSAS META disc (contains all required tools), OR:
   - Python 3.10 or newer, for python_reader.py on this disc, OR
   - rustic (https://rustic.cli.rs/) or restic (https://restic.net/)

HOW TO RESTORE (with the META disc)
-----------------------------------

If you have the LCSAS META disc (if you have several, use the newest
one that was kept with these data discs), insert it and run the
interactive restore script.  On Linux:

    sh /media/$USER/LCSAS_META/restore.sh

If the disc does not open by itself, mount it and run the script
from there:

    sudo mount /dev/sr0 /mnt
    sh /mnt/restore.sh

(START_HERE.txt on the META disc has the command for Windows and for
macOS.)

It first copies its tools to a folder on this computer
(~/lcsas-tools), so the META disc can come out of the drive.
Then it asks, one question at a time: for your NEWEST data disc (the
latest year in its label, then the highest number), and if that disc
may be an older one, what to do (see "A WRONG OR MIXED-UP DISC" in
recovery/docs/RESTORE.txt on the META disc); for the backup set when
there is more than one, for the folder to restore into, and for its
password, or for the share cards when the password is split.  Then it
pauses for each data disc it needs: eject the current disc, insert
the named data disc, and press Enter.  It is done when it says
"The restore is finished.", and the disc can then come out of the
drive.

To stop, type q at a disc prompt.  To carry on later, with no META
disc, run:  sh ~/lcsas-tools/resume.sh

If you prefer a password file over the interactive prompt, set
LCSAS_PASSWORD_FILE=/path/to/password.txt before invoking restore.sh.

HOW TO RESTORE (pure Python — no native binaries needed)
---------------------------------------------------------

With no META disc, the Python reader on this disc (python_reader.py)
restores with nothing but Python 3.10 or newer, which most Linux
computers have (python3 --version says which).  It needs no other
program, and it asks for each data disc it needs.

1. Put in your NEWEST data disc: the latest year in its label, then
   the highest number.  Each disc knows only the backups made before it
   was burned, so an older disc restores an older backup, and nothing
   says so.  (With discs from two locations, read VOLUME_INFO.txt on
   this disc first.)  Most computers open the disc by themselves, at
   /media/$USER/ and its label (on some, /run/media/$USER/; on a Mac,
   /Volumes/): DISC in these steps stands for that folder.  If it does
   not open, mount it and use /mnt for DISC:
       sudo mount /dev/sr0 /mnt

2. Copy the backup set's folder and the reader from that disc to this
   computer, so the disc can come out of the drive.  Each folder in
   metadata/ is one backup set, named by its id: REPO_ID in these steps
   is the backup set's id.  The first command lists them, with the name
   from the LCSAS_BACKUP_SET.txt file in each folder:
       grep -H '^name=' DISC/metadata/*/LCSAS_BACKUP_SET.txt
       mkdir -p ~/lcsas-set
       cp -R DISC/metadata/REPO_ID DISC/python_reader.py ~/lcsas-set/
       chmod -R u+w ~/lcsas-set
   Keep the id as the folder's name: the reader takes the backup set's
   id from it.
   A backup set that is not listed may have been retired: then
   DISC/metadata/RETIRED_SETS.txt has a line for it, id|label|date|name,
   and the label is the last disc that holds its files.  Start again
   from step 1 with that disc as the newest data disc.  If you do not
   have it, use the highest-numbered data disc you have that is listed
   for it on the estate card.

3. Save the password in a file, ~/password.txt, with nothing else in
   it.  If it is split into share cards, rebuild it from the cards as
   step 5 of the manual steps below says.

4. Run the reader:
       python3 ~/lcsas-set/python_reader.py --repo ~/lcsas-set/REPO_ID \\
           --password-file ~/password.txt --restore-folder ~/restored \\
           --mount-point /media/$USER
   (Use the folder the disc opened in, without its label, for
   --mount-point: /run/media/$USER, /Volumes on a Mac, or /mnt.)  It
   restores the newest backup on that disc into ~/restored.  When it
   needs a disc that is not in the drive, it names it and waits: take
   the disc out, put in the one it names, wait until it has opened
   (mounted by hand: sudo umount /mnt, then mount the next disc), and
   press ENTER.  q then ENTER stops; the same command carries on where
   it stopped.

HOW TO RESTORE (manual)
------------------------

With rustic or restic instead of the Python reader.  They read the
packs from one folder, so the packs of every disc are copied into it
first: that needs as much free space as the discs hold.

1. Put in your NEWEST data disc: the latest year in its label, then
   the highest number.  (With discs from two locations, read
   VOLUME_INFO.txt on this disc first.)  DISC stands for the folder it
   opens in, as in "HOW TO RESTORE (pure Python)" above; if it does not
   open, mount it and use /mnt for DISC:
       sudo mount /dev/sr0 /mnt
   For a disc image (an .iso file) instead of a disc, extract it into
   a folder of its own and use that folder for DISC:
       xorriso -osirrox on -indev IMAGE.iso -extract / ~/disc1

2. Inspect catalog:
       sqlite3 DISC/catalog.db "SELECT label FROM volumes"

3. Copy the backup set's folder (index, snapshots, keys, config) from
   the NEWEST data disc only: each disc knows only the backups made
   before it was burned, so the folder from an older disc restores an
   older backup, and nothing says so.  Each folder in metadata/ is one
   backup set, named by its id.  REPO_ID is the backup set's id.  The
   LCSAS_BACKUP_SET.txt file in the folder gives the backup set's name:
       grep -H '^name=' DISC/metadata/*/LCSAS_BACKUP_SET.txt
       mkdir -p ~/lcsas-set
       cp -R DISC/metadata/REPO_ID ~/lcsas-set/
       chmod -R u+w ~/lcsas-set/REPO_ID
   A backup set that is not listed may have been retired: then
   DISC/metadata/RETIRED_SETS.txt has a line for it, id|label|date|name,
   and the label is the last disc that holds its files.  Start again
   from step 1 with that disc as the newest data disc.  If you do not
   have it, use the highest-numbered data disc you have that is listed
   for it on the estate card.

4. Copy the pack files of every disc, the newest one too, into the
   same folder: put in each data disc in turn, and run, for each one,
   with DISC the folder it opened in.  On a disc the packs are in
   data/<first 2 characters>/<name>; keep that layout.  A pack on two
   discs is the same file, and the copy from the disc copied last is
   the one kept.  What is copied off a disc is read-only, so chmod
   makes it writable again before the next disc is copied:
       mkdir -p ~/lcsas-set/REPO_ID/data
       cp -R DISC/data/. ~/lcsas-set/REPO_ID/data/
       chmod -R u+w ~/lcsas-set/REPO_ID/data
   If cp reports an error reading a disc, a pack it cut short may have
   replaced the good copy from a disc copied before it.  Copy every disc
   that reports errors FIRST, then every other disc again: their good
   copies then replace what it cut short.  Leave a disc out only if
   another disc with the same label holds the same data: a pack only it
   holds is lost otherwise.  If two discs with the same data are damaged
   in different packs, no order works: repair one disc's image with
   dvdisaster (dvdisaster -i IMAGE.iso -f: each disc carries its own
   error correction), or restore with the Python reader instead (HOW TO
   RESTORE (pure Python) above) with both discs mounted at once (two
   drives, or images of them), each named with its own --mount-point:
   when a copy of a pack is damaged, it reads the other disc's copy.

5. Only if the password is split into share cards: rebuild it from the
   cards with the program on this disc, which needs only Python 3 (3.10
   or newer).  Put the words of each card in a text file of its own
   (PASSWORD_INFO.txt on this disc says how many cards are needed), give
   each file by its full path, and save the password it prints:
       python3 DISC/combine_shares.py ~/card1.txt ~/card2.txt > ~/password.txt
   SHARE_FORMAT.md on this disc describes the share cards.

6. Restore (~/password.txt is a file that holds the password):
       rustic restore latest ~/restored -r ~/lcsas-set/REPO_ID --password-file ~/password.txt

DISC CONTENTS
--------------

  data/                     Pack files (encrypted, each named by its SHA-256)
  metadata/                 Each backup set's index, snapshot, and key
                            files: one folder per backup set, and an
                            LCSAS_BACKUP_SET.txt in each gives its name;
                            LCSAS_PACKS.txt lists its packs and the
                            discs that hold them
  catalog.db                Disc catalog (SQLite), as of this disc's burn
  VOLUME_INFO.txt           This disc's label and contents, in plain text
  volume_info.json          Machine-readable volume identity and manifest
  START_HERE.txt            Plain-language description of this archive
  PASSWORD_INFO.txt         Which password each backup set needs
  CONFIG_SUMMARY.txt        Archive configuration summary
  DISC_CARE.txt             Storage and handling guidance for optical media
  python_reader.py          Python restore script (no binaries needed)
  combine_shares.py         Rebuilds a split password from its share cards
  keyshare/                 Python code that combine_shares.py uses
  SHARE_FORMAT.md           How the share cards work, for a programmer
  RESTORE_INSTRUCTIONS.txt  This file

For the encryption/pack file format specification, see
source/docs/RESTIC_FORMAT_SPEC.md on the LCSAS META disc.
"""
        self._write_text("RESTORE_INSTRUCTIONS.txt", text)

    def write_start_here(
        self,
        config: LCSASConfig,
        states: PasswordStates | None = None,
        retired: Sequence[RetiredSet] = (),
    ) -> None:
        """Write a plain-language START_HERE.txt to the staging root.

        This file is written in simple English for a non-technical
        person (e.g. a family member who finds these discs after the
        owner's death).  It is built line by line (#854): headings at
        column 0, text at column 2 or deeper, nothing past column
        :data:`START_HERE_WIDTH`.  The owner's own text (name,
        description, password hint, contact) is wrapped to fit, keeping
        its line breaks.

        Args:
            config: LCSAS configuration with survivability fields.
            states: the password states (``password_states``), read
                with the config join *config* came from; the split-password
                block states each set's ``state.split`` (``split_view``,
                #1160 fork 1).  None: no catalog, the config's split.
                With tables, the backup sets line names the active
                catalog repositories with no table too
                (``backup_set_names``, #1261).
            retired: the retired backup sets (#959).
        """
        from lcsas.config.owner_text import OwnerText

        owner_text = OwnerText.of(config)
        owner = owner_text.archive_owner or "the person who created this archive"
        description = owner_text.archive_description or (
            "digital files backed up using LCSAS (Linux Cold Storage Archival Suite)"
        )
        # #960: a placeholder is no hint; say so instead of reassuring.
        key_hints = owner_text.password_hints or (
            "The archive's owner gave no hint of where the password is kept.\n"
            "Check for a USB drive, paper printout, or password manager entry\n"
            "labeled 'LCSAS', 'backup password', or 'archive password'."
        )
        contact = owner_text.technical_contact or (
            "Any Linux system administrator or IT professional should be\n"
            "able to follow the instructions in RESTORE_INSTRUCTIONS.txt."
        )

        bar = "═" * 58
        lines = [
            f"╔{bar}╗",
            f"║{'START HERE':^58}║",
            f"╚{bar}╝",
            "",
            "WHAT ARE THESE DISCS?",
            "---------------------",
            "",
            "  These discs contain backup copies of digital files created",
            *wrap_text(f"by {owner}.", "  "),
            "",
            *wrap_text(description, "  ", first="  Contents: "),
            "",
        ]
        if config.repositories:
            # #1261: with the sets that have no table, as their markers
            # on this disc name them.
            names = ", ".join(backup_set_names(config, states))
            lines += [
                *wrap_text(names, "    ",
                            first="  Backup sets on these discs: "),
                "",
            ]
        if retired:
            # #959: a retired set's files are not on this disc.  A copy
            # of its metadata may be (#1029 item 6: its mirror is still
            # there), so the line says "files", as VOLUME_INFO.txt does.
            lines.append("  Retired backup sets (their files are not on this disc):")
            for rs in retired:
                lines += wrap_text(rs.sentence(), "      ", first="    ")
            lines.append("")
        lines += [
            "  VOLUME_INFO.txt on this disc gives this disc's label,",
            "  when it was prepared, and what it holds.",
            "",
        ]

        # #1001: what to do next comes first, straight after what the
        # discs are; at rc12 it was at line 118, below the combiner
        # commands.
        lines += [
            "WHAT TO DO NEXT",
            "----------------",
            "",
            # #1317: not "a script called restore.sh": on Windows it
            # is restore.bat, and the META disc's own page says which.
            "  - Look for a disc labeled \"META\" — it contains the recovery",
            "    tools.  Put it in and open START_HERE.txt on it: that",
            "    page says what to run on your computer.  If you find",
            "    more than one META disc, use the newest one that was",
            "    kept with these data discs.",
            "",
            "  - If you cannot find the META disc, the file",
            "    RESTORE_INSTRUCTIONS.txt on this disc has step-by-step",
            "    manual restore instructions.",
            "",
        ]

        # Archives with a split password say which sets are split and
        # where the by-hand steps are (PASSWORD_INFO.txt), under this
        # file's own heading (#819, #1001).  Archives whose password is
        # not split must NOT show share instructions.
        view = split_view(config, states)
        if view is not None:
            lines += [*share_card_pointer(view, data_disc=True), ""]

        lines += [
            "HOW TO GET YOUR FILES BACK",
            "--------------------------",
            "",
            "  1. You need the ENCRYPTION PASSWORD to unlock the data on",
            "     these discs.  Your password is NOT written on any disc.",
            "     The discs DO carry password-locked key files — that is",
            "     what your password opens.  Anyone who holds a disc can",
            "     try password guesses against it forever, so the password",
            "     must be long and random.  (For the full stolen-disc",
            "     threat model, see source/docs/DISC_CONFIDENTIALITY.md on",
            "     the META disc.)",
            "",
            "     Where to find the password:",
            *wrap_text(key_hints, "     "),
            "",
            # #1313: one location's discs, not every disc there is.
            "  2. You need all the data discs kept at one location (or at",
            "     least the ones containing the files you want).",
            "     VOLUME_INFO.txt on this disc says more about locations.",
            "     If a disc is missing, the restore can skip it: see A DISC",
            "     IS MISSING in RESTORE.txt on the META disc.",
            "",
            "  3. You need a computer running Windows, macOS, or Linux",
            "     (or someone who can help you use one).",
            "",
            "IMPORTANT: If this is confusing, take ALL the discs and the",
            "password to a computer professional.  They do NOT need",
            "to understand this system — the instructions are on the discs.",
            "",
            "  Who can help:",
            *wrap_text(contact, "  "),
            "",
            "WARNING: WITHOUT THE PASSWORD, THE DATA ON THESE DISCS",
            "CANNOT BE RESTORED.  EVER.  BY ANYONE.  Keep the password safe.",
            "",
            "ABOUT THIS DISC'S CATALOG",
            "-------------------------",
            "",
            # #1317: no "printed receipt filed with the discs": the
            # routine prints none.
            "  NOTE: this disc's catalog was written BEFORE this disc",
            "  was burned.  It cannot list where the discs burned with",
            "  this one are kept; the catalog on any NEWER disc (one",
            "  whose label has a later year or a higher number) can.",
            "",
            "DISC CARE",
            "---------",
            "",
            "  - Store discs vertically (like books), not stacked flat.",
            "  - Keep in a cool, dry, dark place.",
            "  - Handle by the edges — do not touch the data surface.",
            "  - No kind of disc is proven to last 100 years, M-DISC",
            "    included.  See DISC_CARE.txt for how to check them.",
        ]
        self._write_text("START_HERE.txt", "\n".join(lines) + "\n")

    def write_key_info(
        self,
        config: LCSASConfig,
        states: PasswordStates | None = None,
    ) -> None:
        """Write PASSWORD_INFO.txt mapping repositories to their passwords.

        Args:
            config: LCSAS configuration with repository definitions.
            states: the password states (``password_states``), read
                with the config join *config* came from; the page states
                each set's ``state.split`` (``split_view``, #1160 fork 1).
                None: no catalog, the config's split.

        With tables, an active catalog repository with no table gets an
        entry too, by its catalog name (``backup_set_names``, #1261).
        With no table, the page lists no set by name; when the split
        section names sets (split drift), its first sentence points
        there instead of saying none is configured.
        """
        view = split_view(config, states)
        # A mixed archive (#587) says, in each repository's own entry,
        # whether its password is split.
        mixed = view is not None and view.uniform is None
        lines = [
            "PASSWORD INFORMATION",
            "====================",
            "",
            "This file lists each backup set on these discs and",
            "which password is needed to open it.",
            "",
        ]

        if not config.repositories:
            if view is not None and (view.by_repo or view.unsplit):
                # #1261: no table, but the split section below names
                # the sets (each split as its catalog records).
                lines.append("The backup sets on these discs are named "
                             "below,")
                lines.append("under SPLIT PASSWORDS.")
            else:
                lines.append("No backup sets are configured.")
            lines.append("")
        else:
            # #1261: a set with no table is listed too, by its catalog
            # name; the config names no password file for it.
            for name, repo in _page_sets(config, states).items():
                lines.append(f"Backup set: {name}")
                if repo is not None and repo.password_file:
                    # #955: the owner's file, which the heir does not
                    # have; the heir types the password itself.
                    # Wrapped (#1010 pre-tag): a long file name ran past
                    # the page.
                    lines += wrap_text(
                        "The owner's password file (not on these discs): "
                        f"{repo.password_file.name}", "    ", first="  ")
                else:
                    lines.append(
                        "  The owner's password file: (not named in the config)"
                    )
                if mixed and view is not None:
                    if name in view.by_repo:
                        k, n = view.by_repo[name]
                        lines.append(
                            f"  Password: SPLIT into {n} share cards "
                            f"(any {k} rebuild it)"
                        )
                    else:
                        lines.append("  Password: an ordinary password (not split)")
                lines.append("")

        from lcsas.config.owner_text import OwnerText

        owner_text = OwnerText.of(config)
        if owner_text.password_hints:
            lines.append("WHERE TO FIND THE PASSWORD(S)")
            lines.append("-----------------------------")
            lines += wrap_text(owner_text.password_hints, "")
            lines.append("")

        # #491: say that one password opens every repository ONLY when the
        # config proves it.  Otherwise the sentence sends an heir to try one
        # password on repositories it does not open.
        note = _password_note(config, len(untabled_sets(config, states)))
        if note:
            lines.extend(note)
            lines.append("")
        lines.append("ABOUT THE PASSWORD AND THESE DISCS")
        lines.append("----------------------------------")
        lines.append("Your password is NOT written on any disc.  The discs DO")
        lines.append("carry password-locked key files — that is what your")
        lines.append("password opens.  Anyone who holds a disc can try password")
        lines.append("guesses against it forever, so the password must be long")
        lines.append("and random.  See source/docs/DISC_CONFIDENTIALITY.md (on")
        lines.append("the META disc) for the full stolen-disc threat model.")
        lines.append("")

        if view is not None:
            lines.extend(share_recovery_lines(config, states))

        self._write_text("PASSWORD_INFO.txt", "\n".join(lines))

    def write_config_summary(
        self, config: LCSASConfig, *,
        restore_doc: str = "RESTORE_INSTRUCTIONS.txt",
        list_sets: bool = True,
        states: PasswordStates | None = None,
        media_type: MediaType | None = None,
    ) -> None:
        """Write a sanitized config summary to the staging root.

        Includes repository names, media type, and survivability fields
        but strips filesystem paths (which are host-specific and useless
        on a standalone disc).

        Args:
            config: LCSAS configuration.
            restore_doc: the file on the same disc that tells how to
                restore: a data disc's RESTORE_INSTRUCTIONS.txt, the META
                disc's START_HERE.txt (#966: the META disc has no
                RESTORE_INSTRUCTIONS.txt).
            list_sets: False on the META disc, which names no backup set
                (#1032 Q7a): one added after it was made would be missing.
            states: the password states the other pages were written
                with: an active catalog repository with no table is
                listed too (#1261, :func:`backup_set_names`), as on
                START_HERE.txt.
            media_type: a data disc's own media type, the volume's
                (#1293): a collection's volume is staged on the
                collection's media type, not ``[defaults]``'s.  None
                (the META disc) names ``[defaults] media_type``.
        """
        shown = media_type or config.default_media_type
        lines = [
            "LCSAS CONFIGURATION SUMMARY",
            "===========================",
            "",
            f"Media type:      {shown.name}",
            "ECC:             dvdisaster RS03, filling the disc",
            f"Label prefix:    {config.label_prefix}",
            "",
        ]

        # The owner's text, wrapped under its label (#1010 pre-tag: a long
        # contact ran past the page; a description's later lines started
        # at the margin).
        from lcsas.config.owner_text import OwnerText

        owner_text = OwnerText.of(config)
        indent = " " * len("Archive description: ")
        for label, value in (
            ("Archive owner:       ", owner_text.archive_owner),
            ("Archive description: ", owner_text.archive_description),
            ("Technical contact:   ", owner_text.technical_contact),
        ):
            if value:
                lines += wrap_text(value, indent, first=label)
        if owner_text.archive_owner or owner_text.archive_description:
            lines.append("")

        sets = backup_set_names(config, states) if list_sets else []
        if sets:
            lines.append("BACKUP SETS")
            lines.append("-----------")
            lines += [f"  {name}" for name in sets]
            lines.append("")

        lines.append("NOTE: Filesystem paths are omitted because they are")
        lines.append("specific to the original system and not useful for")
        lines.append(f"restoration. See {restore_doc} instead.")
        lines.append("")

        self._write_text("CONFIG_SUMMARY.txt", "\n".join(lines))

    def write_disc_care(
        self, config: LCSASConfig | None = None, *,
        media_type: MediaType | None = None,
    ) -> None:
        """Write DISC_CARE.txt with media storage guidance.

        This standalone file provides detailed disc care instructions
        beyond the brief summary in START_HERE.txt.  When the discs
        it speaks for use a 100 GB BDXL media type (``BDXL100`` /
        ``MDISC100``), the DRIVE AVAILABILITY section leads with a hard
        warning that a BDXL-capable drive is mandatory; the generic
        BDXL caveat is always there.

        Args:
            config: the META disc's config (#1293): it speaks for every
                disc of the archive, so it warns when ``[defaults]`` or
                any ``[collections.<name>]`` uses 100 GB media.  #1313:
                when only some of those types are 100 GB media (a
                ``media_types`` list counts type by type), it says that
                some discs are, and that a drive without BDXL support
                reads the others.  Ignored when *media_type* is given.
                ``None`` (a META disc built without config) yields only
                the generic caveat.
            media_type: a data disc's own media type, the volume's
                (#1293): it warns when that disc is 100 GB media,
                whatever ``[defaults]`` says.  It speaks of that disc
                only (#1313): it cannot know the other discs' types.
        """
        # uses_bdxl: every disc is 100 GB media (or, for a data disc,
        # this one is); some_bdxl: some discs of the archive are.
        some_bdxl = False
        if media_type is not None:
            uses_bdxl = media_type.needs_bdxl
        elif config is not None:
            # #1312: any type a collection lists, not only its largest.
            listed = {config.default_media_type, *(
                media
                for c in config.collections.values()
                for media in c.media_for(config.default_media_type))}
            uses_bdxl = all(media.needs_bdxl for media in listed)
            some_bdxl = not uses_bdxl and any(
                media.needs_bdxl for media in listed)
        else:
            uses_bdxl = False

        text = """\
DISC CARE & STORAGE GUIDE
=========================

These discs contain irreplaceable backup data.  Proper storage
significantly extends their readable life.

HANDLING
--------

  - Hold discs by the edges or the center hole only.
  - NEVER touch the shiny data surface (bottom of disc).
  - Do not bend, flex, or stack heavy objects on discs.
  - Do not write on the label side with a ballpoint pen
    (pressure can damage the data layer).  Use only soft
    felt-tip markers designed for optical media.

STORAGE
-------

  - Store discs VERTICALLY (like books on a shelf), not
    stacked flat.  Flat stacking puts pressure on surfaces.
  - Use a quality disc binder with individual sleeves, or
    standard jewel cases.
  - Avoid paper or cardboard sleeves for long-term storage
    (they can scratch and trap moisture).

ENVIRONMENT
-----------

  - Temperature: 15-25 C (60-77 F) ideal.  Avoid extremes.
  - Humidity: 30-50% relative humidity.  Too dry causes
    brittleness; too humid encourages mold and corrosion.
  - Light: Store in a DARK place.  UV light degrades organic
    dyes used in recordable Blu-ray and DVD media.
  - Avoid: attics (heat), basements (moisture), garages
    (temperature swings), direct sunlight, near windows.

MEDIA LONGEVITY
---------------

  Durability comes from REDUNDANCY and READING DISCS BACK (see
  PERIODIC VERIFICATION), not from media choice.  Keeping more
  discs in more locations helps far more than any disc brand.
  Re-burn onto fresh discs after any read error, but never
  just because a disc is old, whatever its media type.

  - M-DISC: manufacturer-rated 1000+ years.  This rating is
    vendor marketing that cannot be independently confirmed
    (the manufacturer is defunct); the recording layer is
    similar to standard BD-R HTL (50-100 years).  Treat
    M-DISC as a good BD-R HTL, not as immortal.
  - Standard BD-R HTL: ~50-100 years with proper storage.
  - Standard BD-R LTH: ~10-30 years (organic dye, less stable).
  - DVD+R / DVD-R: ~10-50 years depending on dye quality.

  M-DISC is a reasonable premium option, not a substitute
  for keeping multiple copies.

PERIODIC VERIFICATION
---------------------

  Even with proper storage, verify discs periodically:

  - Every 2-5 years: verify a few discs (a spot-check).
  - Every 5-10 years: verify every disc (read each one back
    in full).  Keep any disc that reads back cleanly,
    however old it is.
  - After ANY read error: re-burn ALL the data onto fresh
    discs at once.  Discs from the same media batch may be
    failing together.

  Use dvdisaster to check ECC integrity:

    dvdisaster -i /dev/sr0 -t

  Any error it reports counts as a read error, even one that
  dvdisaster can still repair.

DRIVE AVAILABILITY
------------------
"""

        if uses_bdxl and media_type is not None:
            text += """\

  THIS ARCHIVE USES 100 GB BDXL MEDIA.  The binder drive MUST
  list BDXL support, or it will not read this disc.
"""
        elif uses_bdxl:
            text += """\

  THIS ARCHIVE USES 100 GB BDXL MEDIA.  The binder drive MUST
  list BDXL support, or it will read none of these discs.
"""
        elif some_bdxl:
            text += """\

  SOME DISCS OF THIS ARCHIVE ARE 100 GB BDXL DISCS.  A drive
  without BDXL support cannot read those, and reads the others.
  The binder drive should list BDXL support.
"""

        text += """\

  As optical drives disappear from consumer hardware:

  - Keep at least one USB Blu-ray drive in your disc binder
    or wherever the discs are kept.
  - 100 GB discs (BDXL / M-DISC 100) require a BDXL-capable
    drive.  Many BD drives are NOT BDXL-capable -- check the
    spec sheet before buying a replacement.
  - A 100 GB disc concentrates 4x the data of a BD25, so any
    single 100 GB disc lost takes 4x as much with it -- keep
    at least the same copy count you would for BD25.
  - Internal SATA BD drives with a USB-SATA adapter also work.
"""
        self._write_text("DISC_CARE.txt", text)
