"""A password split per repository (#587).

One archive can hold repositories whose password is split into share cards
next to repositories with an ordinary password.  ``key_split`` /
``key_threshold`` / ``key_shares`` under ``[repos.<name>]`` override the
``[defaults]`` values for that repository.  Checks:

- the config parses and resolves the per-repository keys;
- the burn's drift guard compares each repository with its own setting;
- the disc text (data-disc START_HERE + PASSWORD_INFO, meta-disc START_HERE)
  and the estate card name each split repository with its K/N and the
  repositories with an ordinary password;
- an archive split alike throughout renders exactly the archive-wide text
  it always did, whether the split is set under [defaults] or per repository;
- the recorded split's K/N wins over the config's (KEY-08, #573).
"""

from __future__ import annotations

import dataclasses
import sqlite3
import tomllib
from pathlib import Path

from lcsas.cli.main import _estate_card_text, main
from lcsas.config.settings import (
    LCSASConfig,
    RepositoryConfig,
    load_config,
    unknown_toml_keys,
)
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.password_state import PasswordStates, password_states
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all, ensure_schema
from lcsas.meta.builder import MetaVolumeBuilder
from lcsas.staging.metadata import (
    HolographicInjector,
    share_recovery_lines,
    split_view,
)
from tests.unit.split_rows import write_split_row

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _repo(tmp_path: Path, name: str, **split: object) -> RepositoryConfig:
    return RepositoryConfig(
        name=name,
        mirror_path=tmp_path / "mirror" / name,
        password_file=Path(f"/keys/{name}.key"),
        **split,  # type: ignore[arg-type]
    )


def _mixed_config(tmp_path: Path) -> LCSASConfig:
    """photos split 2-of-3 in its own table; documents left on [defaults]."""
    return LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        key_split=False,
        key_threshold=2,
        key_shares=5,
        repositories={
            "photos": _repo(
                tmp_path, "photos",
                key_split=True, key_threshold=2, key_shares=3,
            ),
            "documents": _repo(tmp_path, "documents"),
        },
    )


def _states(config: LCSASConfig, **records: tuple[int, int]) -> PasswordStates:
    """The password states of a v9+ catalog that registers each table of
    *config* (as ``uuid-<name>``, at its mirror path) and records the
    splits *records* gives (name -> K/N), read by the config join."""
    conn = get_memory_connection()
    create_all(conn)
    for name, repo in sorted(config.repositories.items()):
        register_repo(conn, f"uuid-{name}", name, str(repo.mirror_path))
    for split_id, (name, (k, n)) in enumerate(sorted(records.items()), 1):
        write_split_row(conn, f"uuid-{name}", k, n, split_id)
    return password_states(
        conn, config, TableJoin.of(conn, config, reads=Reads.NONE))


def _render(
    tmp_path: Path, config: LCSASConfig, name: str,
    states: PasswordStates | None = None,
) -> dict:
    root = tmp_path / name
    root.mkdir()
    injector = HolographicInjector(root)
    injector.write_start_here(config, states)
    injector.write_key_info(config, states)
    return {
        f: (root / f).read_text(encoding="utf-8")
        for f in ("START_HERE.txt", "PASSWORD_INFO.txt")
    }


def _write_toml(tmp_path: Path, body: str) -> Path:
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        "[paths]\n"
        f'mirror_base = "{tmp_path / "mirror"}"\n'
        f'staging = "{tmp_path / "staging"}"\n'
        f'catalog = "{tmp_path / "catalog.db"}"\n' + body
    )
    return cfg


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_repo_table_overrides_defaults(tmp_path: Path) -> None:
    cfg = _write_toml(tmp_path, (
        "[survivability]\npassword_hints = 'Test hint: sealed envelope'\n"
        "[defaults]\nsplit = false\nsplit_threshold = 2\nsplit_shares = 5\n"
        '[repos.photos]\nmirror_path = "p"\n'
        "split = true\nsplit_threshold = 2\nsplit_shares = 3\n"
        '[repos.documents]\nmirror_path = "d"\n'
    ))
    config = load_config(cfg)
    assert config.repo_split("photos") == (True, 2, 3)
    assert config.repo_split("documents") == (False, 2, 5)
    assert config.repo_split("not-configured") == (False, 2, 5)
    raw = tomllib.loads(cfg.read_text())
    assert unknown_toml_keys(raw) == []


def test_repo_table_can_turn_an_archive_wide_split_off(tmp_path: Path) -> None:
    cfg = _write_toml(tmp_path, (
        "[survivability]\npassword_hints = 'Test hint: sealed envelope'\n"
        "[defaults]\nsplit = true\nsplit_threshold = 3\nsplit_shares = 5\n"
        '[repos.photos]\nmirror_path = "p"\n'
        '[repos.documents]\nmirror_path = "d"\nsplit = false\n'
    ))
    config = load_config(cfg)
    assert config.repo_split("photos") == (True, 3, 5)
    assert config.repo_split("documents")[0] is False


# ---------------------------------------------------------------------------
# Drift guard
# ---------------------------------------------------------------------------


def _catalog_with_split(conn: sqlite3.Connection) -> list[str]:
    create_all(conn)
    register_repo(conn, "uuid-photos", "photos", "/m/photos")
    register_repo(conn, "uuid-documents", "documents", "/m/documents")
    write_split_row(conn, "uuid-photos", 2, 3, 4242)
    return ["uuid-photos", "uuid-documents"]


def _drift_text(
    conn: sqlite3.Connection, config: LCSASConfig, repo_ids: list[str],
) -> str | None:
    """The drift sentence ``stage`` refuses with for *repo_ids*, or None."""
    drift = password_states(
        conn, config, TableJoin.of(conn, config, reads=Reads.NONE),
    ).first_drift(within=repo_ids)
    return None if drift is None else drift.text


def test_mixed_archive_has_no_drift(tmp_path: Path) -> None:
    conn = get_memory_connection()
    repo_ids = _catalog_with_split(conn)
    config = _mixed_config(tmp_path)
    assert _drift_text(conn, config, repo_ids) is None
    # Without the repository tables, the archive-wide [defaults] say
    # "not split" and the recorded photos split is drift, as before #587.
    assert _drift_text(
        conn, dataclasses.replace(config, repositories={}), repo_ids,
    ) is not None


def test_per_repo_kn_mismatch_is_drift_naming_the_table(tmp_path: Path) -> None:
    conn = get_memory_connection()
    repo_ids = _catalog_with_split(conn)
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db",
        repositories={
            "photos": _repo(tmp_path, "photos", key_split=True,
                            key_threshold=2, key_shares=4),
            "documents": _repo(tmp_path, "documents"),
        },
    )
    msg = _drift_text(conn, config, repo_ids)
    assert msg is not None
    assert "'photos'" in msg and "2-of-4" in msg and "2-of-3" in msg
    assert "[repos.photos] or [defaults]" in msg


def test_unsplit_repo_with_a_record_is_still_drift(tmp_path: Path) -> None:
    conn = get_memory_connection()
    repo_ids = _catalog_with_split(conn)
    write_split_row(conn, "uuid-documents", 2, 5, 99)
    config = _mixed_config(tmp_path)
    msg = _drift_text(conn, config, repo_ids)
    assert msg is not None and "'documents'" in msg and "split=false" in msg


def _join(conn: sqlite3.Connection, **mirrors: str) -> TableJoin:
    """The config join of tables named *mirrors* (name -> mirror path)."""
    return TableJoin.of(conn, LCSASConfig(
        mirror_base_path=Path("/m"), staging_path=Path("/st"),
        db_path=Path("/a.db"),
        repositories={k: RepositoryConfig(name=k, mirror_path=Path(m))
                      for k, m in mirrors.items()},
    ), reads=Reads.NONE)


def test_card_recorded_kn() -> None:
    conn = get_memory_connection()
    _catalog_with_split(conn)
    # Pre-#571 records were keyed by the repository's name.
    write_split_row(conn, "legacy", 3, 5, 7)
    join = _join(conn, photos="/m/photos", documents="/m/documents",
                 legacy="/m/legacy")
    assert password_states(conn, None, join).card_recorded_kn() == {
        "photos": (2, 3), "legacy": (3, 5),
    }


def test_catalog_name_may_differ_from_the_config_key() -> None:
    """`repo add` takes any name: the join is on the mirror path first."""
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "uuid-p", "Family Photos", "/m/photos")
    write_split_row(conn, "uuid-p", 2, 3, 1)
    assert _join(conn, photos="/m/photos/").config_names() == {
        "uuid-p": "photos",
    }
    assert password_states(
            conn, None, _join(conn, photos="/m/photos")).card_recorded_kn() == {
        "photos": (2, 3),
    }
    # Name fallbacks when the mirror path doesn't match: exact, then any case.
    assert _join(conn, **{"family photos": "/x"}).config_names() == {
        "uuid-p": "family photos",
    }


# ---------------------------------------------------------------------------
# Disc text
# ---------------------------------------------------------------------------


def test_mixed_archive_disc_text_names_each_repository(tmp_path: Path) -> None:
    texts = _render(tmp_path, _mixed_config(tmp_path), "mixed")
    start, info = texts["START_HERE.txt"], texts["PASSWORD_INFO.txt"]
    assert "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS" in start
    assert "SPLIT PASSWORDS — SOME PASSWORDS ARE IN SHARE CARDS" in info
    for text in (start, info):
        assert "photos : any 2 of 3 share cards" in text
        assert "Every other backup set (documents) has an ordinary password." in text
        assert "This archive's password" not in text
        assert "any 2 of 5" not in text
    # #1001: the by-hand commands are in PASSWORD_INFO.txt only.
    assert "lcsas-shares" in info
    assert "lcsas-shares" not in start
    assert "PASSWORD_INFO.txt on this disc has the steps." in start
    assert "Password: SPLIT into 3 share cards (any 2 rebuild it)" in info
    assert "Password: an ordinary password (not split)" in info
    # Each repository's line sits in its own entry.
    photos = info.index("Backup set: photos")
    documents = info.index("Backup set: documents")
    split_line = info.index("Password: SPLIT")
    plain_line = info.index("Password: an ordinary")
    assert photos < split_line and documents < plain_line < photos


def test_recorded_kn_wins_per_repository(tmp_path: Path) -> None:
    config = _mixed_config(tmp_path)
    texts = _render(tmp_path, config, "rec", _states(config, photos=(3, 4)))
    for text in texts.values():
        assert "photos : any 3 of 4 share cards" in text
        assert "any 2 of 3" not in text


def test_unrecorded_set_never_borrows_another_sets_record(
    tmp_path: Path,
) -> None:
    """#626: two split sets, only photos has a record (3 of 4).  Before
    #1160 fork 1 the burn also passed that record as one archive-wide
    K/N (``escrow_override``), which a set with no record of its own
    could borrow.  Now each page states each set's own stated split
    (``state.split``) and nothing else: no page writer takes an
    archive-wide K/N, so the borrowing cannot be expressed."""
    import inspect

    for writer in (split_view, share_recovery_lines,
                   HolographicInjector.write_start_here,
                   HolographicInjector.write_key_info):
        params = inspect.signature(writer).parameters
        assert "escrow_override" not in params, writer.__name__
        assert "recorded" not in params, writer.__name__
        assert "states" in params, writer.__name__

    config = _mixed_config(tmp_path)
    config.repositories["videos"] = _repo(
        tmp_path, "videos", key_split=True, key_threshold=3, key_shares=5,
    )
    # The record wins (v9+): videos has none, so it is not split (split
    # drift, which 'stage' refuses), and never shows photos' 3 of 4.
    states = _states(config, photos=(3, 4))
    view = split_view(config, states)
    assert view is not None
    assert view.by_repo == {"photos": (3, 4)}
    texts = _render(tmp_path, config, "borrow", states)
    info = texts["PASSWORD_INFO.txt"]
    for text in texts.values():
        assert "photos : any 3 of 4 share cards" in text
        assert "videos : any" not in text
    videos = info[info.index("Backup set: videos"):]
    videos = videos[:videos.index("\n\n")]
    assert "Password: an ordinary password (not split)" in videos
    # No catalog: each set's own config split, never another's.
    view = split_view(config)
    assert view is not None
    assert view.by_repo == {"photos": (2, 3), "videos": (3, 5)}


def test_repositories_split_differently_get_the_list(tmp_path: Path) -> None:
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db", key_split=True,
        repositories={
            "a": _repo(tmp_path, "a", key_threshold=2, key_shares=3),
            "b": _repo(tmp_path, "b", key_threshold=3, key_shares=5),
        },
    )
    view = split_view(config)
    assert view is not None and view.uniform is None and view.unsplit == ()
    start = _render(tmp_path, config, "diff")["START_HERE.txt"]
    assert "a : any 2 of 3 share cards" in start
    assert "b : any 3 of 5 share cards" in start
    assert "Every other repository" not in start


def test_split_alike_renders_what_defaults_renders(tmp_path: Path) -> None:
    """Per-repository tables that split every repository alike render
    byte-for-byte what [defaults] key_split renders.  Two sets are two
    passwords, each with its own cards: both list each set (#1288,
    owner decision (a)), never one archive-wide password."""
    per_repo = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db",
        repositories={
            n: _repo(tmp_path, n, key_split=True, key_threshold=3,
                     key_shares=5)
            for n in ("alpha", "bravo")
        },
    )
    archive_wide = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db", key_split=True, key_threshold=3,
        key_shares=5,
        repositories={n: _repo(tmp_path, n) for n in ("alpha", "bravo")},
    )
    a = _render(tmp_path, per_repo, "per_repo")
    b = _render(tmp_path, archive_wide, "archive_wide")
    assert a == b
    assert "This archive's password" not in a["PASSWORD_INFO.txt"]
    assert "      alpha : any 3 of 5 share cards\n" in a["PASSWORD_INFO.txt"]
    assert "      bravo : any 3 of 5 share cards\n" in a["PASSWORD_INFO.txt"]
    assert "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS" in a["START_HERE.txt"]


def test_one_split_set_renders_the_single_password_text(
    tmp_path: Path,
) -> None:
    """#1288: exactly one set, split: the single-password text."""
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db",
        repositories={"alpha": _repo(tmp_path, "alpha", key_split=True,
                                     key_threshold=3, key_shares=5)},
    )
    view = split_view(config)
    assert view is not None and view.uniform == (3, 5)
    pages = _render(tmp_path, config, "one")
    assert "This archive's password is SPLIT into 5 share cards." in pages[
        "PASSWORD_INFO.txt"]
    assert "YOUR PASSWORD IS SPLIT INTO 5 SHARE CARDS" in pages[
        "START_HERE.txt"]
    assert "SOME PASSWORDS" not in pages["START_HERE.txt"]


def test_no_split_anywhere_shows_no_share_text(tmp_path: Path) -> None:
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=tmp_path,
        db_path=tmp_path / "a.db",
        repositories={n: _repo(tmp_path, n) for n in ("alpha", "bravo")},
    )
    assert split_view(config) is None
    for text in _render(tmp_path, config, "none").values():
        assert "SHARE CARD" not in text
        assert "lcsas-shares" not in text


# ---------------------------------------------------------------------------
# Meta disc
# ---------------------------------------------------------------------------


def _catalog_file(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    register_repo(conn, "uuid-photos", "photos", "/m/photos")
    register_repo(conn, "uuid-documents", "documents", "/m/documents")
    write_split_row(conn, "uuid-photos", 3, 4, 4242)
    conn.commit()
    conn.close()
    return db


def _meta_pages(out: Path, config: LCSASConfig, catalog: Path) -> dict:
    out.mkdir()
    MetaVolumeBuilder(
        out, config=config, catalog_db_path=catalog,
    )._write_start_here()
    return {
        f: (out / f).read_text(encoding="utf-8")
        for f in ("START_HERE.txt", "PASSWORD_INFO.txt", "CONFIG_SUMMARY.txt")
    }


def test_meta_pages_name_no_backup_set_or_split(tmp_path: Path) -> None:
    """#1032 Q7a: the META disc's START_HERE.txt, PASSWORD_INFO.txt and
    CONFIG_SUMMARY.txt name no backup set, password or split.  A set added
    (or split) after the META disc was made changes none of them, so the META disc is
    rebuilt only for a new LCSAS version; the per-set text is on the
    data discs, whose pages the META pages point at."""
    catalog = _catalog_file(tmp_path)
    config = _mixed_config(tmp_path)
    later = dataclasses.replace(config, repositories={
        **config.repositories,
        "music": _repo(tmp_path, "music",
                       key_split=True, key_threshold=3, key_shares=5),
    })
    before = _meta_pages(tmp_path / "m1", config, catalog)
    assert _meta_pages(tmp_path / "m2", later, catalog) == before
    for name, text in before.items():
        for word in ("photos", "documents", "share cards:", "any 3 of 4",
                     "SPLIT PASSWORD", "lcsas-shares", "combine_shares"):
            assert word not in text, (name, word)
        if name == "CONFIG_SUMMARY.txt":
            continue  # it sends the reader to START_HERE.txt
        flat = " ".join(text.split())
        assert ("Use the highest-numbered data disc you have: it knows "
                "every backup set.") in flat, (name, text)
        assert "PASSWORD_INFO.txt" in flat, name
    # What the META pages leave out is on every data disc.
    data = _render(tmp_path, config, "data", _states(config, photos=(3, 4)))
    assert "photos : any 3 of 4 share cards" in data["START_HERE.txt"]
    assert "Backup set: documents" in data["PASSWORD_INFO.txt"]
    assert "lcsas-shares" in data["PASSWORD_INFO.txt"]


# ---------------------------------------------------------------------------
# Estate card
# ---------------------------------------------------------------------------


def _card(**kw) -> str:
    base = dict(
        owner="O", description="D", technical_contact="T",
        repositories=["documents", "photos"], key_storage_hints="H",
        key_split=False, key_threshold=2, key_shares=5,
        label_prefix="LCSAS", disc_count=3, card_date="2026-11-03",
    )
    base.update(kw)
    return _estate_card_text(**base)  # type: ignore[arg-type]


def test_estate_card_lists_each_repository() -> None:
    card = _card(split_repos={"photos": (2, 3)}, unsplit_repos=("documents",))
    assert "SOME PASSWORDS ARE SPLIT INTO SHARE CARDS" in card
    assert "photos: any 2 of 3 share cards rebuild its password" in card
    assert "documents: an ordinary password (not split)" in card
    assert "THE PASSWORD IS SPLIT" not in card
    assert "lcsas-shares" in card


def test_estate_card_cli_mixed_archive_uses_the_record(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "d").mkdir()
    cfg = _write_toml(tmp_path, (
        "[survivability]\npassword_hints = 'Test hint: sealed envelope'\n"
        "[defaults]\nsplit = false\n"
        "[repos.photos]\n"
        f'mirror_path = "{tmp_path / "p"}"\n'
        "split = true\nsplit_threshold = 3\nsplit_shares = 4\n"
        "[repos.documents]\n"
        f'mirror_path = "{tmp_path / "d"}"\n'
    ))
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    ensure_schema(conn)
    register_repo(conn, "uuid-photos", "photos", str(tmp_path / "p"))
    # #1184: the card lists the sets the catalog holds.
    register_repo(conn, "uuid-documents", "documents", str(tmp_path / "d"))
    write_split_row(conn, "uuid-photos", 3, 4, 1)
    conn.commit()
    conn.close()
    out = tmp_path / "card.txt"
    assert main(["--config", str(cfg), "estate", "card", "--output", str(out)]) == 0
    card = out.read_text(encoding="utf-8")
    assert "photos: any 3 of 4 share cards rebuild its password" in card
    assert "documents: an ordinary password (not split)" in card


def test_estate_card_cli_uniform_archive_prints_recorded_kn(
    tmp_path: Path,
) -> None:
    """#573: the card prints the split actually performed, not the config."""
    (tmp_path / "p").mkdir()
    cfg = _write_toml(tmp_path, (
        "[survivability]\npassword_hints = 'Test hint: sealed envelope'\n"
        "[defaults]\nsplit = true\nsplit_threshold = 2\nsplit_shares = 5\n"
        "[repos.photos]\n"
        f'mirror_path = "{tmp_path / "p"}"\n'
    ))
    conn = get_connection(tmp_path / "catalog.db")
    ensure_schema(conn)
    register_repo(conn, "uuid-photos", "photos", str(tmp_path / "p"))
    write_split_row(conn, "uuid-photos", 3, 5, 1)
    conn.commit()
    conn.close()
    out = tmp_path / "card.txt"
    assert main(["--config", str(cfg), "estate", "card", "--output", str(out)]) == 0
    card = out.read_text(encoding="utf-8")
    assert "Any 3 of 5 share cards reconstruct the" in card
    assert "Any 2 of 5" not in card
