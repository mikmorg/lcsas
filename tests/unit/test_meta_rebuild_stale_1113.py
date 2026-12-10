"""A META rebuild into an existing output folder keeps no stale file (#1113).

Each build step writes its own files, and some skip what is already
there: ``ToolBundler`` kept an old ``tools/lib/pythonX.Y`` and
``keyshare``, and a build with no config kept the ``PASSWORD_INFO.txt``
and ``CONFIG_SUMMARY.txt`` of an earlier build that had one.  The root
``MANIFEST.sha256`` (#1074) then hashed those files, so they looked
current.  ``build()`` now removes every name a META build writes at the
top (``GENERATED_TOP_LEVEL``) before writing, and refuses to start in a
folder holding anything else.

The rule tested: after a rebuild, the folder holds exactly what a build
of the same inputs into an empty folder holds, file for file, byte for
byte, except for the files that carry the build time.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from lcsas.config.settings import LCSASConfig
from lcsas.meta.builder import (
    GENERATED_TOP_LEVEL,
    ROOT_MANIFEST,
    MetaBuildError,
    MetaVolumeBuilder,
)
from tests.unit.test_meta_builder import _survivability_config
from tests.unit.test_meta_top_level import (
    CATALOG_TOP_LEVEL,
    CONFIG_TOP_LEVEL,
    META_TOP_LEVEL,
)

#: The files whose bytes carry the build time (volume_info.json's
#: created_at, VOLUME_INFO.txt's date) and the root manifest, which
#: hashes them.  Their paths must still match.
_TIMESTAMPED = frozenset({"volume_info.json", "VOLUME_INFO.txt", ROOT_MANIFEST})


def _build(out: Path, cache: Path, monkeypatch: pytest.MonkeyPatch,
           config: LCSASConfig | None) -> Path:
    """The real ``build()``, less the ~200 MB tool bundling: tools/ gets
    a fixed stand-in standard library, as ToolBundler lays it out."""
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
    builder = MetaVolumeBuilder(out, config=config,
                                allow_no_dvdisaster_source=True)
    if not (builder.project_root / "recovery" / "scripts" / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")

    def _tools() -> None:
        stdlib = out / "tools" / "lib" / "python3.12"
        (stdlib / "keyshare").mkdir(parents=True, exist_ok=True)
        (stdlib / "os.py").write_text("# stdlib\n")
        (stdlib / "keyshare" / "__init__.py").write_text("# keyshare\n")
        (out / "tools" / "bin").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(builder, "_bundle_tools", _tools)
    return builder.build()


def _tree(root: Path) -> dict[str, bytes | None]:
    """Every path under *root*: a file's bytes, None for a folder."""
    return {
        p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


def _manifest_paths(root: Path) -> list[str]:
    return [line.split("  ", 1)[1]
            for line in (root / ROOT_MANIFEST).read_text().splitlines()]


def _assert_same_as_fresh(rebuilt: Path, fresh: Path) -> None:
    got, want = _tree(rebuilt), _tree(fresh)
    assert sorted(set(got) - set(want)) == [], "left over from the first build"
    assert sorted(set(want) - set(got)) == [], "missing from the rebuild"
    differ = sorted(rel for rel in got
                    if got[rel] != want[rel] and rel not in _TIMESTAMPED)
    assert differ == []
    assert _manifest_paths(rebuilt) == _manifest_paths(fresh)


def test_a_rebuild_matches_a_fresh_build_of_the_same_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three builds into one folder: config A, a different config B, then
    no config.  After each, the folder equals a fresh build of the same
    inputs; files planted in tools/ after the first build are gone."""
    cache = tmp_path / "empty-cache"
    cache.mkdir()
    config_a = _survivability_config(tmp_path)
    config_b = dataclasses.replace(
        config_a, archive_owner="Carol Curator",
        technical_contact="Dave <dave@example.org>")
    out = tmp_path / "meta"

    _build(out, cache, monkeypatch, config_a)
    assert (out / "PASSWORD_INFO.txt").is_file()
    assert "Alice Archivist" in (out / "CONFIG_SUMMARY.txt").read_text()
    # What an older build's ToolBundler left and the new one would skip.
    stdlib = out / "tools" / "lib" / "python3.12"
    (stdlib / "stale_module.py").write_text("# from the first build\n")
    (stdlib / "keyshare" / "stale_wordlist.txt").write_text("old\n")
    (out / "tools" / "lib" / "python3.11").mkdir()
    (out / "tools" / "lib" / "python3.11" / "os.py").write_text("old\n")

    for n, config in enumerate((config_b, None), start=1):
        _build(out, cache, monkeypatch, config)
        fresh = _build(tmp_path / f"fresh-{n}", cache, monkeypatch, config)
        _assert_same_as_fresh(out, fresh)

    # The last build had no config: neither config page survives, and
    # the root manifest vouches for neither.
    assert not (out / "PASSWORD_INFO.txt").exists()
    assert not (out / "CONFIG_SUMMARY.txt").exists()
    assert not (out / "tools" / "lib" / "python3.11").exists()
    assert not (stdlib / "stale_module.py").exists()
    assert not (stdlib / "keyshare" / "stale_wordlist.txt").exists()
    listed = _manifest_paths(out)
    assert "./PASSWORD_INFO.txt" not in listed
    assert "./CONFIG_SUMMARY.txt" not in listed


def test_a_rebuild_with_a_different_config_rewrites_its_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "empty-cache"
    cache.mkdir()
    config_a = _survivability_config(tmp_path)
    out = tmp_path / "meta"
    _build(out, cache, monkeypatch, config_a)
    _build(out, cache, monkeypatch,
           dataclasses.replace(config_a, archive_owner="Carol Curator"))
    summary = (out / "CONFIG_SUMMARY.txt").read_text()
    assert "Carol Curator" in summary and "Alice Archivist" not in summary


def test_a_folder_holding_other_files_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name no META build writes is not the builder's to remove, and
    the root manifest would list it: the build stops before removing
    anything, naming it."""
    cache = tmp_path / "empty-cache"
    cache.mkdir()
    out = tmp_path / "meta"
    _build(out, cache, monkeypatch, None)
    before = _tree(out)
    (out / "notes.txt").write_text("mine\n")
    (out / "photos").mkdir()

    with pytest.raises(MetaBuildError, match=r"holds notes\.txt, photos,"):
        _build(out, cache, monkeypatch, None)

    after = _tree(out)
    assert after.pop("notes.txt") == b"mine\n"
    assert after.pop("photos") is None
    assert after == before


def test_a_refused_build_leaves_the_earlier_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clearing runs after build()'s checks: a build stopped for a
    missing restore driver removes nothing."""
    cache = tmp_path / "empty-cache"
    cache.mkdir()
    out = tmp_path / "meta"
    _build(out, cache, monkeypatch, None)
    before = _tree(out)
    with pytest.raises(MetaBuildError, match="restore driver"):
        MetaVolumeBuilder(out, recovery_dir=tmp_path / "no-recovery").build()
    assert _tree(out) == before


def test_every_name_a_build_writes_is_cleared() -> None:
    """test_meta_top_level.py pins what a build writes at the top; each
    of those names must be one the builder removes before a rebuild, or
    a rebuild would refuse its own earlier output."""
    written = {n.rstrip("/") for n in
               META_TOP_LEVEL | CONFIG_TOP_LEVEL | CATALOG_TOP_LEVEL}
    assert written <= GENERATED_TOP_LEVEL
