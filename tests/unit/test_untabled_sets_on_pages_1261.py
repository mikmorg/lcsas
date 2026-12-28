"""The disc pages name a backup set that has no ``[repos]`` table (#1261).

With ``[repos.X]`` tables in lcsas.toml, an active catalog repository
with no table (stage allows one only with
``--allow-unverified-repo-format``) has its backup set marker on every
disc, and the marker states its split.  Until #1261 START_HERE.txt,
PASSWORD_INFO.txt and the estate card left it out, so they could print
another set's share-card count for it, or no share text at all.  Now
they list it by its catalog name with its own recorded split
(owner decision 2026-12-18, option 1).

And PASSWORD_INFO.txt of a config with no table no longer says "No
backup sets are configured." above a split section that names them.

The pages of the usual configs (a table for every set, or no table at
all) do not move: ``test_password_state_characterization`` pins them.
"""

from __future__ import annotations

from pathlib import Path

from lcsas.cli.commands.estate import _render_card
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_memory_connection
from lcsas.db.password_state import PasswordStates, password_states
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.staging.metadata import (
    HolographicInjector,
    backup_set_names,
    split_view,
    untabled_sets,
)
from tests.unit.password_state_archive import (
    NOT_SPLIT,
    SPLIT_2_OF_3,
    SPLIT_3_OF_5,
    Repo,
    archive,
    stdout_of,
)
from tests.unit.split_rows import write_split_row

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(
    tmp_path: Path, tables: dict[str, tuple[bool, int, int]],
    *, defaults: tuple[bool, int, int] = (True, 3, 5),
) -> LCSASConfig:
    """[defaults] split *defaults*; one table per *tables* entry
    (name -> split, K, N)."""
    split, k, n = defaults
    return LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        key_split=split, key_threshold=k, key_shares=n,
        repositories={
            name: RepositoryConfig(
                name=name, mirror_path=tmp_path / "mirror" / name,
                key_split=s, key_threshold=tk, key_shares=tn,
            )
            for name, (s, tk, tn) in tables.items()
        },
    )


def _states(
    tmp_path: Path, config: LCSASConfig, names: tuple[str, ...],
    **records: tuple[int, int],
) -> PasswordStates:
    """The password states of a v9+ catalog that registers each of
    *names* (as ``uuid-<name>``, at ``mirror/<name>``) and records the
    splits *records* gives (name -> K/N), read by the config join: a
    name with no table in *config* is a catalog repository no table is
    joined to."""
    conn = get_memory_connection()
    create_all(conn)
    for name in names:
        register_repo(conn, f"uuid-{name}", name,
                      str(tmp_path / "mirror" / name))
    for split_id, (name, (k, n)) in enumerate(sorted(records.items()), 1):
        write_split_row(conn, f"uuid-{name}", k, n, split_id)
    return password_states(
        conn, config, TableJoin.of(conn, config, reads=Reads.NONE))


def _pages(
    tmp_path: Path, config: LCSASConfig, states: PasswordStates,
) -> dict[str, str]:
    root = tmp_path / "disc"
    root.mkdir()
    injector = HolographicInjector(root)
    injector.write_start_here(config, states)
    injector.write_key_info(config, states)
    return {f: (root / f).read_text(encoding="utf-8")
            for f in ("START_HERE.txt", "PASSWORD_INFO.txt")}


def _entry(info: str, name: str) -> str:
    """PASSWORD_INFO.txt's entry for backup set *name*."""
    at = info.index(f"Backup set: {name}\n")
    return info[at:info.index("\n\n", at)]


# ---------------------------------------------------------------------------
# The split view
# ---------------------------------------------------------------------------


def test_the_split_view_adds_the_set_with_no_table(tmp_path: Path) -> None:
    """The issue's example: [defaults] 3-of-5, photos' table 2-of-3
    (recorded 2-of-3), documents with no table (recorded 3-of-5).  Each
    set with its own K/N: no archive-wide 2-of-3."""
    config = _config(tmp_path, {"photos": (True, 2, 3)})
    states = _states(tmp_path, config, ("photos", "documents"),
                     photos=(2, 3), documents=(3, 5))
    assert [s.name for s in untabled_sets(config, states)] == ["documents"]
    assert backup_set_names(config, states) == ["documents", "photos"]
    view = split_view(config, states)
    assert view is not None
    assert view.by_repo == {"documents": (3, 5), "photos": (2, 3)}
    assert view.unsplit == ()
    assert view.uniform is None


def test_one_kn_only_when_one_set_is_listed(
    tmp_path: Path,
) -> None:
    # #1288: two sets split alike are two passwords, each with its own
    # cards: each listed, no archive-wide K/N.
    config = _config(tmp_path, {"photos": (True, 3, 5)})
    alike = _states(tmp_path, config, ("photos", "documents"),
                    photos=(3, 5), documents=(3, 5))
    view = split_view(config, alike)
    assert view is not None and view.uniform is None
    assert view.by_repo == {"documents": (3, 5), "photos": (3, 5)}
    assert view.unsplit == ()

    # documents (no table) has no record: not split, so no archive-wide
    # K/N, though the one table is split.
    unsplit = _states(tmp_path, config, ("photos", "documents"),
                      photos=(3, 5))
    view = split_view(config, unsplit)
    assert view is not None
    assert view.uniform is None
    assert view.by_repo == {"photos": (3, 5)}
    assert view.unsplit == ("documents",)


def test_no_untabled_set_without_a_table_or_a_catalog(tmp_path: Path) -> None:
    """With no table at all the sets stay ``_untabled_view``'s (no page
    lists them by name); with no catalog there is no catalog set."""
    no_tables = _config(tmp_path, {})
    states = _states(tmp_path, no_tables, ("photos", "documents"),
                     photos=(2, 3), documents=(2, 3))
    assert untabled_sets(no_tables, states) == ()
    assert backup_set_names(no_tables, states) == []
    config = _config(tmp_path, {"photos": (True, 2, 3)})
    assert untabled_sets(config, None) == ()
    assert backup_set_names(config, None) == ["photos"]


# ---------------------------------------------------------------------------
# The pages
# ---------------------------------------------------------------------------


def test_the_pages_list_each_set_with_its_own_split(tmp_path: Path) -> None:
    """The issue's example on START_HERE.txt and PASSWORD_INFO.txt."""
    config = _config(tmp_path, {"photos": (True, 2, 3)})
    states = _states(tmp_path, config, ("photos", "documents"),
                     photos=(2, 3), documents=(3, 5))
    pages = _pages(tmp_path, config, states)
    start, info = pages["START_HERE.txt"], pages["PASSWORD_INFO.txt"]
    assert "  Backup sets on these discs: documents, photos\n" in start
    assert "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS\n" in start
    assert "SPLIT PASSWORDS — SOME PASSWORDS ARE IN SHARE CARDS\n" in info
    for text in pages.values():
        assert "      documents : any 3 of 5 share cards\n" in text
        assert "      photos    : any 2 of 3 share cards\n" in text
        assert "ANY 2 of them" not in text
        assert "SPLIT into 3 share cards." not in text
        assert "Every other backup set" not in text
    assert _entry(info, "documents") == (
        "Backup set: documents\n"
        "  The owner's password file: (not named in the config)\n"
        "  Password: SPLIT into 5 share cards (any 3 rebuild it)")
    assert _entry(info, "photos").endswith(
        "  Password: SPLIT into 3 share cards (any 2 rebuild it)")
    # Two sets, and no password file named for documents: no claim
    # that one password opens both.
    assert "uses the same" not in info
    assert ("NOTE: You need the password of the backup set you want to\n"
            "restore.\n") in info


def test_an_unsplit_table_beside_a_split_set_with_no_table(
    tmp_path: Path,
) -> None:
    """photos' table says ``split = false``; documents (no table) is
    recorded 3-of-5.  Until #1261 the pages printed no share text at all;
    now documents' share text shows."""
    config = _config(tmp_path, {"photos": (False, 3, 5)})
    states = _states(tmp_path, config, ("photos", "documents"),
                     documents=(3, 5))
    view = split_view(config, states)
    assert view is not None
    assert view.by_repo == {"documents": (3, 5)}
    assert view.unsplit == ("photos",)
    pages = _pages(tmp_path, config, states)
    for text in pages.values():
        assert "      documents : any 3 of 5 share cards\n" in text
        assert ("Every other backup set (photos) has an ordinary "
                "password.") in text
    info = pages["PASSWORD_INFO.txt"]
    assert _entry(info, "photos").endswith(
        "  Password: an ordinary password (not split)")
    assert _entry(info, "documents").endswith(
        "  Password: SPLIT into 5 share cards (any 3 rebuild it)")


def test_a_table_for_every_set_lists_no_extra_set(tmp_path: Path) -> None:
    """Every catalog set has a table: no extra set.  Split alike, each
    set is listed with its own cards (#1288)."""
    config = _config(tmp_path, {"photos": (True, 2, 3),
                                "documents": (True, 2, 3)})
    states = _states(tmp_path, config, ("photos", "documents"),
                     photos=(2, 3), documents=(2, 3))
    assert untabled_sets(config, states) == ()
    pages = _pages(tmp_path, config, states)
    assert "  Backup sets on these discs: documents, photos\n" in pages[
        "START_HERE.txt"]
    for text in pages.values():
        assert "This archive's password is SPLIT" not in text
        assert "ANY 2 of them" not in text
        assert "      documents : any 2 of 3 share cards\n" in text
        assert "      photos    : any 2 of 3 share cards\n" in text


def test_the_estate_card_names_the_set_with_no_table(tmp_path: Path) -> None:
    config = _config(tmp_path, {"photos": (False, 3, 5)})
    states = _states(tmp_path, config, ("photos", "documents"),
                     documents=(3, 5))
    card = _render_card(config, states=states, disc_count=None,
                        retired=(), card_date="2026-01-01")
    assert "  Backup sets : documents, photos\n" in card
    assert "  documents: any 3 of 5 share cards rebuild its password\n" in card
    assert "  photos: an ordinary password (not split)\n" in card


# ---------------------------------------------------------------------------
# "No backup sets are configured."
# ---------------------------------------------------------------------------


def test_no_table_with_a_mixed_split_points_at_the_split_section(
    tmp_path: Path,
) -> None:
    """No table at all, and split drift: photos recorded 3-of-5,
    documents not split.  The split section names both sets, so the
    page no longer says none is configured."""
    config = _config(tmp_path, {}, defaults=(True, 2, 3))
    states = _states(tmp_path, config, ("photos", "documents"),
                     photos=(3, 5))
    info = _pages(tmp_path, config, states)["PASSWORD_INFO.txt"]
    assert "No backup sets are configured." not in info
    assert ("which password is needed to open it.\n\n"
            "The backup sets on these discs are named below,\n"
            "under SPLIT PASSWORDS.\n\n") in info
    assert "SPLIT PASSWORDS — SOME PASSWORDS ARE IN SHARE CARDS\n" in info
    assert "      photos : any 3 of 5 share cards\n" in info


def test_no_table_split_alike_names_each_set(
    tmp_path: Path,
) -> None:
    """No table, two sets split alike: each set has its own cards, so
    the split section names both (#1288), and the page points there
    instead of saying none is configured."""
    config = _config(tmp_path, {}, defaults=(True, 2, 3))
    states = _states(tmp_path, config, ("photos", "documents"),
                     photos=(2, 3), documents=(2, 3))
    info = _pages(tmp_path, config, states)["PASSWORD_INFO.txt"]
    assert "No backup sets are configured." not in info
    assert ("The backup sets on these discs are named below,\n"
            "under SPLIT PASSWORDS.\n") in info
    assert "This archive's password is SPLIT" not in info
    assert "      documents : any 2 of 3 share cards\n" in info
    assert "      photos    : any 2 of 3 share cards\n" in info


def test_no_table_one_set_split_says_none_is_configured(
    tmp_path: Path,
) -> None:
    """No table, one set split: the single-password text names no set,
    and the page is what it was (#1288 leaves one set alone)."""
    config = _config(tmp_path, {}, defaults=(True, 2, 3))
    states = _states(tmp_path, config, ("photos",), photos=(2, 3))
    info = _pages(tmp_path, config, states)["PASSWORD_INFO.txt"]
    assert "No backup sets are configured.\n" in info
    assert "named below" not in info
    assert "This archive's password is SPLIT into 3 share cards." in info


# ---------------------------------------------------------------------------
# Through 'lcsas stage' and 'lcsas estate card'
# ---------------------------------------------------------------------------


def test_a_staged_disc_and_the_card_state_the_markers_split(
    tmp_path: Path,
) -> None:
    """The issue's example, staged with no drift: the pages say what
    documents' marker says (3-of-5), not photos' 2-of-3 for the whole
    archive."""
    a = archive(tmp_path, [
        Repo("photos", SPLIT_2_OF_3, record=(2, 3, 4242)),
        Repo("documents", None, record=(3, 5, 311)),
    ], defaults=SPLIT_3_OF_5)
    assert a.stage() == 0
    disc = a.disc()
    marker = (disc / "metadata" / a.repo_id("documents")
              / "LCSAS_BACKUP_SET.txt").read_text(encoding="utf-8")
    assert "split=3-of-5\n" in marker
    start = (disc / "START_HERE.txt").read_text(encoding="utf-8")
    info = (disc / "PASSWORD_INFO.txt").read_text(encoding="utf-8")
    assert "  Backup sets on these discs: documents, photos\n" in start
    summary = (disc / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8")
    assert "BACKUP SETS\n-----------\n  documents\n  photos\n" in summary
    for text in (start, info):
        assert "      documents : any 3 of 5 share cards\n" in text
        assert "      photos    : any 2 of 3 share cards\n" in text
        assert "ANY 2 of them" not in text
    rc, card = stdout_of(a, "estate", "card")
    assert rc == 0
    assert "  Backup sets : documents, photos\n" in card
    assert "  documents: any 3 of 5 share cards rebuild its password\n" in card
    assert "  photos: any 2 of 3 share cards rebuild its password\n" in card


def test_a_staged_disc_with_an_unsplit_table_shows_the_share_text(
    tmp_path: Path,
) -> None:
    a = archive(tmp_path, [
        Repo("photos", NOT_SPLIT),
        Repo("documents", None, record=(3, 5, 311)),
    ], defaults=SPLIT_3_OF_5)
    assert a.stage() == 0
    disc = a.disc()
    for name in ("START_HERE.txt", "PASSWORD_INFO.txt"):
        text = (disc / name).read_text(encoding="utf-8")
        assert "      documents : any 3 of 5 share cards\n" in text, name
        assert ("Every other backup set (photos) has an ordinary "
                "password.") in text, name
