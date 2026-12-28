"""Config values of the wrong type or impossible K/N are named errors (#682).

``lcsas config check`` used to pass K=5 of N=3, read ``split = "false"``
as true, and crash with a raw TypeError on a quoted number.  Each bad value
must now stop the load with a message that names the key, and no example
may reach main()'s "Unexpected error" (traceback) path.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.config.settings import key_split_pair_error, load_config


def _write(tmp_path: Path, defaults: str = "", repos: str = "") -> Path:
    mirror = tmp_path / "mirror"
    (mirror / "family").mkdir(parents=True, exist_ok=True)
    (mirror / "work").mkdir(parents=True, exist_ok=True)
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        textwrap.dedent(f"""\
            [paths]
            mirror_base = "{mirror}"
            staging = "{staging}"
            catalog = "{tmp_path / 'catalog.db'}"

            [defaults]
            media_type = "TEST_TINY"
            metadata_reserve_mb = 0
            """)
        + textwrap.dedent(defaults)
        + "\n"
        + (repos or textwrap.dedent(f"""\
            [repos.family]
            mirror_path = "{mirror / 'family'}"
            """))
    )
    return cfg


# (id, [defaults] lines, [repos] text or None, key the message must name)
_BAD_DEFAULTS = [
    ("k-greater-than-n", "split_threshold = 5\nsplit_shares = 3\n", "split_threshold"),
    ("k-one-n-five", "split_threshold = 1\nsplit_shares = 5\n", "split_threshold"),
    ("n-forty", "split_threshold = 2\nsplit_shares = 40\n", "split_shares"),
    ("k-n-zero", "split_threshold = 0\nsplit_shares = 0\n", "split_threshold"),
    ("split-of-one", "split = true\nsplit_threshold = 1\nsplit_shares = 1\n",
     "one share splits nothing"),
    ("key-split-string", 'split = "false"\n', "split"),
    ("threshold-quoted", 'split_threshold = "3"\n', "split_threshold"),
    ("shares-quoted", 'split_shares = "5"\n', "split_shares"),
    ("reserve-quoted", 'metadata_reserve_mb = "100"\n', "metadata_reserve_mb"),
    ("label-prefix-number", "label_prefix = 7\n", "label_prefix"),
]


def _replace_defaults(cfg: Path, lines: str) -> None:
    """Swap in *lines* for any [defaults] key they set."""
    text = cfg.read_text()
    for line in lines.strip().splitlines():
        key = line.split("=", 1)[0].strip()
        kept = [
            ln for ln in text.splitlines()
            if ln.split("=", 1)[0].strip() != key
        ]
        text = "\n".join(kept) + "\n"
    text = text.replace("[defaults]\n", "[defaults]\n" + lines, 1)
    cfg.write_text(text)


@pytest.mark.parametrize(
    ("defaults", "key"),
    [pytest.param(d, k, id=i) for i, d, k in _BAD_DEFAULTS],
)
def test_bad_defaults_value_fails_config_check_naming_the_key(
    tmp_path, capsys, defaults, key,
):
    cfg = _write(tmp_path)
    _replace_defaults(cfg, defaults)

    with pytest.raises(ValueError, match=key):
        load_config(cfg)

    capsys.readouterr()
    rc = main(["--config", str(cfg), "config", "check"])
    err = capsys.readouterr().err

    assert rc != 0
    assert key in err
    assert "Unexpected error" not in err  # no traceback path


def test_media_type_number_fails_naming_the_key(tmp_path, capsys):
    cfg = _write(tmp_path)
    cfg.write_text(cfg.read_text().replace('media_type = "TEST_TINY"', "media_type = 25"))

    capsys.readouterr()
    rc = main(["--config", str(cfg), "config", "check"])
    err = capsys.readouterr().err

    assert rc != 0
    assert "media_type" in err
    assert "Unexpected error" not in err


def test_duplicate_mirror_path_fails_naming_both_repositories(tmp_path, capsys):
    mirror = tmp_path / "mirror" / "family"
    cfg = _write(tmp_path, repos=textwrap.dedent(f"""\
        [repos.family]
        mirror_path = "{mirror}"

        [repos.photos]
        mirror_path = "{mirror}/"
        """))

    capsys.readouterr()
    rc = main(["--config", str(cfg), "config", "check"])
    err = capsys.readouterr().err

    assert rc != 0
    assert "[repos.photos] mirror_path" in err
    assert "[repos.family]" in err
    assert "Unexpected error" not in err


def test_repo_override_with_impossible_pair_names_the_repository(tmp_path):
    mirror = tmp_path / "mirror"
    cfg = _write(tmp_path, repos=textwrap.dedent(f"""\
        [repos.work]
        mirror_path = "{mirror / 'work'}"
        split = true
        split_shares = 1
        """))

    with pytest.raises(ValueError, match=r"\[repos\.work\] split_threshold/split_shares"):
        load_config(cfg)


def test_repo_key_split_string_is_named(tmp_path):
    mirror = tmp_path / "mirror"
    cfg = _write(tmp_path, repos=textwrap.dedent(f"""\
        [repos.work]
        mirror_path = "{mirror / 'work'}"
        split = "false"
        """))

    with pytest.raises(ValueError, match=r"\[repos\.work\] split"):
        load_config(cfg)


@pytest.mark.parametrize(("k", "n"), [(1, 1), (2, 2), (2, 5), (3, 5), (16, 16)])
def test_usable_pairs_pass(k, n):
    assert key_split_pair_error(k, n) is None


@pytest.mark.parametrize(("k", "n"), [(5, 3), (1, 5), (2, 40), (0, 0), (2, 17)])
def test_impossible_pairs_fail(k, n):
    assert key_split_pair_error(k, n) is not None


def test_valid_split_config_still_loads(tmp_path):
    cfg = _write(
        tmp_path,
        defaults="split = true\nsplit_threshold = 2\nsplit_shares = 3\n",
    )
    config = load_config(cfg)
    assert config.repo_split("family") == (True, 2, 3)
    assert config.metadata_reserve_bytes == 0


def test_one_repository_split_into_one_share_is_refused(tmp_path):
    """#1221: split = true of the [defaults]' 1-of-1 splits nothing."""
    mirror = tmp_path / "mirror"
    repos = textwrap.dedent(f"""\
        [repos.work]
        mirror_path = "{mirror / 'work'}"
        """)
    one = "split_threshold = 1\nsplit_shares = 1\n"
    config = load_config(_write(tmp_path, defaults=one, repos=repos))
    assert config.repo_split("work") == (False, 1, 1)

    cfg = _write(tmp_path, defaults=one, repos=repos + "split = true\n")
    with pytest.raises(ValueError, match=r"\[repos\.work\].*one share"):
        load_config(cfg)


def test_config_check_names_a_catalog_file_that_is_no_catalog(
    tmp_path, capsys,
):
    """#1221: with no collections, it said the config was valid."""
    cfg = _write(tmp_path)
    (tmp_path / "mirror" / "family").mkdir(parents=True, exist_ok=True)
    db = tmp_path / "catalog.db"
    db.write_bytes(b"not a database at all" * 100)
    assert main(["--config", str(cfg), "config", "check"]) == 1
    got = capsys.readouterr()
    assert f"The catalog at {db} is damaged or is not a catalog" in got.err
    assert "Configuration is valid." not in got.out


def test_config_check_names_an_empty_file_at_the_catalogs_path(
    tmp_path, capsys,
):
    cfg = _write(tmp_path)
    (tmp_path / "mirror" / "family").mkdir(parents=True, exist_ok=True)
    (tmp_path / "catalog.db").touch()
    assert main(["--config", str(cfg), "config", "check"]) == 1
    got = capsys.readouterr()
    assert "is not an LCSAS catalog" in got.err
    assert "Configuration is valid." not in got.out


def test_defaults_one_share_is_fine_when_every_repository_differs(tmp_path):
    mirror = tmp_path / "mirror"
    cfg = _write(
        tmp_path,
        defaults="split = true\nsplit_threshold = 1\nsplit_shares = 1\n",
        repos=textwrap.dedent(f"""\
            [repos.work]
            mirror_path = "{mirror / 'work'}"
            split = false
            """))
    assert load_config(cfg).repo_split("work") == (False, 1, 1)
