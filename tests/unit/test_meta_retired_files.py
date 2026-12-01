"""The meta disc's restore driver, and the files older builds wrote.

#689 retired the two bash drivers (``restore_legacy.sh``,
``restore-auto.sh``): the disc has one restore driver, the recovery/
tree's ``restore.sh``.  #1008 (rc14) retired ``README_RESTORE.md`` and
``README_RESTORE.txt`` (START_HERE.txt covers them) and moved
``README.md``, ``pyproject.toml`` and ``docs/`` into ``source/``.  A
rebuild into an old output folder removes what older builds left there.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.meta.builder import (
    _DOC_ITEMS,
    _RETIRED_META_FILES,
    SOURCE_DIR,
    MetaBuildError,
    MetaVolumeBuilder,
)


def test_meta_tree_without_recovery_fails_loud(tmp_path: Path) -> None:
    """#689: with no recovery/ tree there is no restore driver to ship.
    The builder used to write the legacy bash driver as restore.sh; it
    now stops with a MetaBuildError, before writing anything."""
    out = tmp_path / "meta"
    builder = MetaVolumeBuilder(out, recovery_dir=tmp_path / "no-recovery")
    with pytest.raises(MetaBuildError, match="restore driver"):
        builder.build()
    assert not out.exists(), "the check must run before the slow bundling"

    out.mkdir()
    with pytest.raises(MetaBuildError, match="recovery/ tree"):
        builder._write_restore_script()
    assert not (out / "restore.sh").exists()


def test_the_readme_restore_files_are_retired() -> None:
    assert "README_RESTORE.md" in _RETIRED_META_FILES
    assert "README_RESTORE.txt" in _RETIRED_META_FILES


def test_rebuild_into_an_old_folder_removes_what_older_builds_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The normal build: the recovery/ tree is bundled, restore.sh is the
    recovery/ driver, and none of the retired files is left, nor the
    developer files at the top that #1008 moved into source/."""
    out = tmp_path / "meta"
    out.mkdir()
    # What an rc13 build left at the top of its output folder.
    for rel in _RETIRED_META_FILES:
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text("old\n")
    (out / "README.md").write_text("old\n")
    (out / "pyproject.toml").write_text("old\n")
    (out / "docs" / "guides").mkdir(parents=True)
    (out / "docs" / "guides" / "old.md").write_text("old\n")

    cache = tmp_path / "empty-cache"  # no upstream binaries: keeps it small
    cache.mkdir()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(cache))
    builder = MetaVolumeBuilder(out)
    builder._bundle_recovery_toolchain_artifacts()
    if not (out / "recovery" / "scripts" / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")
    builder._bundle_docs()
    builder._write_restore_script()

    assert "LCSAS_RESTORE_BUILD_SHA" in (out / "restore.sh").read_text()
    left = [rel for rel in _RETIRED_META_FILES if (out / rel).exists()]
    assert not left, f"retired files on the meta disc: {left}"
    for name in _DOC_ITEMS:
        assert not (out / name).exists(), f"{name} left at the top"
        assert (out / SOURCE_DIR / name).exists(), f"{name} not in source/"
    assert not (out / SOURCE_DIR / "docs" / "guides" / "old.md").exists()
