"""``meta build --project-root X`` builds from one source tree (#1095).

``lcsas/src`` and ``recovery/`` came from X, but ``python_reader.py``
(tier 3), ``combine_shares.py`` and the bundled ``keyshare`` came from
the ``lcsas`` this process imported, and ``@@BUILD_SHA@@`` was read from
that package's folder.  With an ``lcsas`` installed from another commit,
one disc carried two source trees and named the wrong commit.  The
build now refuses a project root whose ``src/lcsas`` is not the running
package, and the SHA comes from the project root.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import lcsas
from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder

REPO_ROOT = Path(__file__).resolve().parents[2]


def _other_tree(root: Path) -> Path:
    """A project root with a restore driver and its own src/lcsas."""
    driver = root / "recovery" / "scripts" / "restore.sh"
    driver.parent.mkdir(parents=True)
    driver.write_text("#!/bin/sh\necho @@BUILD_SHA@@\n")
    (root / "src" / "lcsas").mkdir(parents=True)
    (root / "src" / "lcsas" / "__init__.py").write_text("")
    return root


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        text=True,
        env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@example.invalid",
             "HOME": str(root), "PATH": "/usr/bin:/bin"},
    ).stdout.strip()


def test_a_project_root_that_is_not_the_running_lcsas_is_refused(
    tmp_path: Path,
) -> None:
    other = _other_tree(tmp_path / "other-checkout")
    out = tmp_path / "meta"
    builder = MetaVolumeBuilder(out, project_root=other,
                                allow_no_dvdisaster_source=True)
    with pytest.raises(MetaBuildError) as exc:
        builder.build()
    message = str(exc.value)
    assert "#1095" in message
    assert str(Path(lcsas.__file__).resolve().parent) in message
    assert f"PYTHONPATH={other / 'src'}" in message
    assert not out.exists(), "refused before anything was written"


def test_the_project_root_of_the_running_lcsas_is_accepted() -> None:
    running = Path(lcsas.__file__).resolve().parents[2]
    MetaVolumeBuilder(Path("/nonexistent"),
                      project_root=running)._require_running_source()
    # The default (no --project-root) is the running package's tree,
    # whatever the layout it is installed in.
    MetaVolumeBuilder(Path("/nonexistent"))._require_running_source()


def test_the_default_root_is_not_checked_outside_a_src_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """An installed lcsas (site-packages/lcsas/) with no --project-root:
    the check does not refuse it; the restore-driver check speaks for a
    tree with no recovery/."""
    monkeypatch.setattr(lcsas, "__file__",
                        str(tmp_path / "site-packages" / "lcsas" / "__init__.py"))
    MetaVolumeBuilder(tmp_path / "meta")._require_running_source()
    with pytest.raises(MetaBuildError, match="#1095"):
        MetaVolumeBuilder(tmp_path / "meta",
                          project_root=REPO_ROOT)._require_running_source()


def test_the_build_sha_comes_from_the_project_root(tmp_path: Path) -> None:
    other = _other_tree(tmp_path / "other-checkout")
    _git(other, "init", "-q")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "x")
    sha = _git(other, "rev-parse", "--short", "HEAD")

    out = tmp_path / "meta"
    (out / "recovery" / "scripts").mkdir(parents=True)
    (out / "recovery" / "scripts" / "restore.sh").write_text(
        "#!/bin/sh\necho @@BUILD_SHA@@\n")
    builder = MetaVolumeBuilder(out, project_root=other)
    assert builder._build_sha() == sha
    builder._write_restore_script()
    assert f"echo {sha}\n" in (out / "restore.sh").read_text()

    # #1223: a file that does not go on the disc changes nothing; an
    # edited one that does is said.
    (other / "scratch.txt").write_text("x")
    assert builder._build_sha() == sha
    (other / "src" / "lcsas" / "__init__.py").write_text("x = 1\n")
    assert builder._build_sha() == f"{sha}-dirty"


def test_a_project_root_inside_another_checkout_has_no_sha(
    tmp_path: Path,
) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q")
    (outer / "f").write_text("x")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-q", "-m", "x")
    inner = _other_tree(outer / "unpacked-tarball")
    assert MetaVolumeBuilder(tmp_path / "meta",
                             project_root=inner)._build_sha() == "unknown"
    assert MetaVolumeBuilder(tmp_path / "meta",
                             project_root=tmp_path / "nogit")._build_sha() == "unknown"
