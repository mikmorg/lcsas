"""The top level of a META disc is the owner's listing (#1008, rc14).

The owner decided (2026-12-01, "tidy") what an heir sees on opening the
META disc: the start page, the two restore scripts, the notes, the two
Python entry points tier 3 and the share combiner use, and the folders.
``README_RESTORE.md`` and ``README_RESTORE.txt`` are gone (START_HERE.txt
covers them) and the developer files (``README.md``, ``pyproject.toml``,
``docs/``) are under ``source/``.  ``python_reader.py``,
``combine_shares.py`` and ``lcsas/`` stay at the top: the restore
scripts and tier 3 use those paths.

``MANIFEST.sha256`` joined them in rc15 (#1074): the SHA-256 of every
file outside ``recovery/``, the root ``restore.sh`` the heir runs among
them, which no manifest covered before.

``keyshare/`` joined them in rc18 (#1224): the package
``combine_shares.py`` imports, beside it as on a data disc, in place of
a copy inside ``tools/lib/``.  ``tools/`` holds only ``src/``, the pinned
dvdisaster source, so a build without that source has no ``tools/``.

A build with a config adds the two notes it is given (PASSWORD_INFO.txt,
CONFIG_SUMMARY.txt), and a build with a catalog adds ``metadata/``.
Nothing else may appear at the top without changing this test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.meta.builder import MetaVolumeBuilder

#: Exactly what a META disc built with no config and no catalog holds at
#: its top level; a folder ends in "/" (as ``ls -1Ap`` prints it).
META_TOP_LEVEL = frozenset({
    "START_HERE.txt",
    "MANIFEST.sha256",
    "restore.sh",
    "restore.bat",
    "DISC_CARE.txt",
    "VOLUME_INFO.txt",
    "volume_info.json",
    "combine_shares.py",
    "keyshare/",
    "python_reader.py",
    "lcsas/",
    "recovery/",
    "source/",
})

#: What a build with the dvdisaster source adds: every build that was not
#: told --allow-no-dvdisaster-source.
SOURCE_TOP_LEVEL = frozenset({"tools/"})

#: What a build with a config adds (_write_start_here) ...
CONFIG_TOP_LEVEL = frozenset({"PASSWORD_INFO.txt", "CONFIG_SUMMARY.txt"})
#: ... and what a build with a catalog adds (_bundle_metadata).
CATALOG_TOP_LEVEL = frozenset({"metadata/"})


def top_level(root: Path) -> frozenset[str]:
    """The names at the top of *root*, a folder's with a trailing "/"."""
    return frozenset(
        p.name + "/" if p.is_dir() else p.name for p in root.iterdir()
    )


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
           config: object = None) -> Path:
    """The real ``build()`` with an empty upstream-binary cache."""
    cache = tmp_path / "empty-cache"
    cache.mkdir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
    out = tmp_path / "meta"
    builder = MetaVolumeBuilder(
        out, config=config,  # type: ignore[arg-type]
        allow_no_dvdisaster_source=True,
    )

    if not (builder.project_root / "recovery" / "scripts" / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")
    return builder.build()


def test_the_top_level_is_the_owners_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _build(tmp_path, monkeypatch)
    assert top_level(out) == META_TOP_LEVEL
    assert len(META_TOP_LEVEL) == 13


def test_tools_holds_only_the_dvdisaster_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lcsas.meta import builder as builder_mod

    monkeypatch.setattr(builder_mod, "read_verified_archive",
                        lambda _cache, _pin: b"source")
    monkeypatch.setattr(MetaVolumeBuilder, "_bundle_upstream_binaries",
                        lambda self, dst: None)
    out = _build(tmp_path, monkeypatch)
    assert top_level(out) == META_TOP_LEVEL | SOURCE_TOP_LEVEL
    assert top_level(out / "tools") == {"src/"}


def test_a_config_build_adds_only_its_two_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_meta_builder import _survivability_config

    out = _build(tmp_path, monkeypatch, _survivability_config(tmp_path))
    assert top_level(out) == META_TOP_LEVEL | CONFIG_TOP_LEVEL


def test_the_developer_files_are_under_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import PurePosixPath

    from lcsas.meta.builder import relink_disc_markdown

    out = _build(tmp_path, monkeypatch)
    repo = Path(__file__).resolve().parents[2]
    assert (out / "source" / "pyproject.toml").read_bytes() == (
        repo / "pyproject.toml").read_bytes()
    # README.md's links into recovery/ are fixed for the disc (#1045).
    with open(repo / "README.md", encoding="utf-8", newline="") as fh:
        readme = relink_disc_markdown(fh.read(), PurePosixPath("README.md"))
    assert (out / "source" / "README.md").read_bytes() == readme.encode()
    for name in ("DISC_CONFIDENTIALITY.md", "SHARE_FORMAT.md",
                 "TROUBLESHOOTING.md", "RESTIC_FORMAT_SPEC.md"):
        assert (out / "source" / "docs" / name).read_bytes() == (
            repo / "docs" / name).read_bytes(), name
    assert top_level(out / "source") == frozenset(
        {"README.md", "pyproject.toml", "docs/"})
