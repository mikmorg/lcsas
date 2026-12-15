"""A META rebuild into an existing output folder brings metadata/ up to
date (#1075).

``_bundle_metadata`` copied each repository's keys, index and snapshots
only where the output had none, and never cleared ``metadata/``.  Built
into the same folder again after a password change and a new snapshot,
the META tree kept the old key file, missed the new snapshot, still
reported the set as bundled, and kept the folder of a set dropped from
the catalog (which the restore scripts then offered as a backup set).
The builder now removes ``metadata/`` first, as its other bundling steps
clear their own folders.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lcsas.meta.builder import MetaVolumeBuilder

#: File names: 64-character hex ids, as rustic names them.  A META disc
#: carries nothing else from keys/ and snapshots/ (#1200).
K_OLD, K_NEW, K, P_KEY = (c * 64 for c in "0123")
S1, S2, P1 = (c * 64 for c in "abc")


def _mirror(root: Path, keys: list[str], snapshots: list[str]) -> Path:
    for sub in ("keys", "snapshots", "index"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "config").write_text("repo-config\n")
    for name in keys:
        (root / "keys" / name).write_text(f"key {name}\n")
    for name in snapshots:
        (root / "snapshots" / name).write_text(f"snapshot {name}\n")
    return root


def _catalog(db: Path, repos: dict[str, Path]) -> Path:
    db.unlink(missing_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE repositories (repo_id TEXT, mirror_path TEXT)")
    conn.executemany("INSERT INTO repositories VALUES (?, ?)",
                     [(r, str(p)) for r, p in repos.items()])
    conn.commit()
    conn.close()
    return db


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_a_rebuild_takes_the_new_key_and_snapshot_and_drops_old_sets(
    tmp_path: Path,
) -> None:
    family = _mirror(tmp_path / "mirrors" / "family", [K_OLD], [S1])
    photos = _mirror(tmp_path / "mirrors" / "photos", [P_KEY], [P1])
    db = _catalog(tmp_path / "catalog.db", {"family": family, "photos": photos})
    out = tmp_path / "meta"
    out.mkdir()

    MetaVolumeBuilder(out, project_root=tmp_path,
                      catalog_db_path=db)._bundle_metadata()
    assert _names(out / "metadata" / "family" / "keys") == [K_OLD]
    assert (out / "metadata" / "photos").is_dir()

    # The password changed (new key file, old one removed), a snapshot
    # was added, and the photos set left the catalog.
    (family / "keys" / K_OLD).unlink()
    (family / "keys" / K_NEW).write_text("key k_new\n")
    (family / "snapshots" / S2).write_text("snapshot s2\n")
    db = _catalog(db, {"family": family})

    builder = MetaVolumeBuilder(out, project_root=tmp_path, catalog_db_path=db)
    builder._bundle_metadata()

    repo = out / "metadata" / "family"
    assert _names(repo / "keys") == [K_NEW]
    assert _names(repo / "snapshots") == [S1, S2]
    assert not (out / "metadata" / "photos").exists()
    assert [r.repo_id for r in builder.metadata_results] == ["family"]


def test_a_rebuild_with_no_catalog_leaves_no_old_metadata(
    tmp_path: Path,
) -> None:
    family = _mirror(tmp_path / "mirrors" / "family", [K], [S1])
    db = _catalog(tmp_path / "catalog.db", {"family": family})
    out = tmp_path / "meta"
    out.mkdir()
    MetaVolumeBuilder(out, project_root=tmp_path,
                      catalog_db_path=db)._bundle_metadata()
    assert (out / "metadata" / "family" / "keys" / K).is_file()

    MetaVolumeBuilder(out, project_root=tmp_path)._bundle_metadata()
    assert not (out / "metadata").exists()
