"""test_meta_upstream_provenance.py -- bundled upstream bytes come from the pinned archives (#832).

FAILURE MODE CAUGHT
-------------------
`lcsas meta build` re-hashed each cached upstream archive against
recovery/UPSTREAM.sha256 (#372), then copied rustic, restic, CPython and
the musl loader from the folder fetch_upstream.sh unpacks beside the
archive.  Nothing tied that folder to the archive: an altered or stale
unpacked binary went onto the disc while the archive still matched.

WHAT THIS GATE ASSERTS
----------------------
  * The disc gets the archive's bytes, whatever the unpacked copy holds.
  * A cache whose unpacked copy differs from its archive fails the build,
    naming the file.
  * An unpacked copy with no pinned archive bundles nothing.
  * An archive member that would escape its folder fails the build.
  * `lcsas meta verify --strict` compares the bundled files with what the
    pinned archives unpack to, and says which archives it could not check,
    in its last line too.
  * It compares the dvdisaster source archive with its pin, from the disc
    alone (#1223).

Synthetic archives only (tests/fixtures/upstream_cache.py); no download.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tarfile
from pathlib import Path, PurePosixPath

import pytest

from lcsas.cli.main import main
from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder
from lcsas.meta.required_contents import APPROVED_TARGETS, MUSL_LOADER_ARCH
from lcsas.meta.upstream import (
    BundledCheck,
    PayloadEntry,
    UpstreamError,
    check_bundled_upstream,
    check_dvdisaster_source,
    write_payload,
)
from tests.fixtures.upstream_cache import add_upstream

LINUX = "x86_64-unknown-linux-musl"


def _bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the upstream bundler; return the disc's recovery/ folder."""
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "cache"))
    recovery_dst = tmp_path / "meta" / "recovery"
    recovery_dst.mkdir(parents=True, exist_ok=True)
    MetaVolumeBuilder(
        tmp_path / "meta", recovery_dir=tmp_path / "pins",
    )._bundle_upstream_binaries(recovery_dst)
    return recovery_dst


def _disc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bundled disc recovery/ that carries the pins, as a real one does."""
    recovery_dst = _bundle(tmp_path, monkeypatch)
    (recovery_dst / "UPSTREAM.sha256").write_bytes(
        (tmp_path / "pins" / "UPSTREAM.sha256").read_bytes()
    )
    return recovery_dst


def test_bundles_the_archive_bytes_not_the_unpacked_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no unpacked copy at all (fetch --no-extract) the disc still
    gets every file, straight from the archives."""
    add_upstream(tmp_path / "cache", tmp_path / "pins", LINUX,
                 restic=True, musl=True, extract=False,
                 rustic_body=b"\x7fELF the pinned rustic")
    bin_dir = _bundle(tmp_path, monkeypatch) / "bin" / LINUX
    assert (bin_dir / "rustic-static").read_bytes() == b"\x7fELF the pinned rustic"
    assert os.access(bin_dir / "rustic-static", os.X_OK)
    assert (bin_dir / "restic").read_bytes() == b"\x7fELF fake restic"
    assert (bin_dir / "python" / "bin" / "python3").is_file()
    assert os.readlink(bin_dir / "python" / "bin" / "python") == "python3"
    assert (bin_dir / "python" / "lib" / "ld-musl-x86_64.so.1").is_file()
    # The rustic archive's README and config/ stay off the disc, as before.
    assert sorted(p.name for p in bin_dir.iterdir()) == [
        "python", "restic", "rustic-static",
    ]


@pytest.mark.parametrize(
    ("category", "changed"),
    [
        ("rustic", "rustic/x86_64-unknown-linux-musl/rustic"),
        ("python", "python/x86_64-unknown-linux-musl/python/bin/python3"),
        ("restic", "restic/x86_64-unknown-linux-musl/restic"),
        ("musl", "musl/x86_64-unknown-linux-musl/ld-musl-x86_64.so.1"),
    ],
)
def test_changed_unpacked_copy_fails_naming_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    category: str, changed: str,
) -> None:
    """The acceptance case of #832: archive intact, unpacked binary
    altered -> the build stops and names the altered file."""
    cache = tmp_path / "cache"
    add_upstream(cache, tmp_path / "pins", LINUX, restic=True, musl=True)
    (cache / changed).write_bytes(b"altered after the fetch")
    with pytest.raises(MetaBuildError) as exc:
        _bundle(tmp_path, monkeypatch)
    assert str(cache / changed) in str(exc.value)
    assert "#832" in str(exc.value)


def test_extra_files_in_the_unpacked_copy_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file the archive does not hold (say __pycache__ left by running the
    cached python) neither fails the build nor reaches the disc."""
    cache = tmp_path / "cache"
    add_upstream(cache, tmp_path / "pins", LINUX)
    stray = cache / "python" / LINUX / "python" / "lib" / "__pycache__"
    stray.mkdir()
    (stray / "os.cpython-312.pyc").write_bytes(b"\x00")
    bin_dir = _bundle(tmp_path, monkeypatch) / "bin" / LINUX
    assert not (bin_dir / "python" / "lib" / "__pycache__").exists()


def test_rewritten_bytecode_in_the_unpacked_copy_is_tolerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running the cached CPython rewrites the .pyc files the archive
    ships (seen on the lab cache's Windows python).  That is not a sign
    of tampering: the build goes on.  The disc gets no bytecode at all
    (#815), neither the archive's nor the cache's."""
    import tarfile as _tarfile

    cache = tmp_path / "cache"
    add_upstream(cache, tmp_path / "pins", LINUX, rustic=False)
    # Re-pin a python archive that ships a .pyc, as the real ones do.
    pyc = b"\x00archive pyc"
    buf = io.BytesIO()
    with _tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, body in (("python/bin/python3",
                            b"#!/bin/sh\necho fake python3\n"),
                           ("python/lib/__pycache__/os.cpython-312.pyc", pyc)):
            info = _tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    data = buf.getvalue()
    archive = next((cache / "python" / LINUX).glob("*.tar.gz"))
    archive.write_bytes(data)
    rel = archive.relative_to(cache).as_posix()
    (tmp_path / "pins" / "UPSTREAM.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  {rel}\n"
    )
    cached_pyc = cache / "python" / LINUX / "python" / "lib" / "__pycache__"
    cached_pyc.mkdir(parents=True)
    (cached_pyc / "os.cpython-312.pyc").write_bytes(b"recompiled locally")

    bin_dir = _bundle(tmp_path, monkeypatch) / "bin" / LINUX
    assert (bin_dir / "python" / "bin" / "python3").is_file()
    assert pyc != b"recompiled locally"
    assert not (bin_dir / "python" / "lib" / "__pycache__").exists()


def test_unpacked_copy_without_pinned_archive_bundles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a pinned, verified archive can put a file on the disc."""
    cache = tmp_path / "cache"
    add_upstream(cache, tmp_path / "pins", LINUX)
    for archive in cache.rglob("*.tar.gz"):
        archive.unlink()
    recovery_dst = _bundle(tmp_path, monkeypatch)
    assert not (recovery_dst / "bin").exists()


def test_member_escaping_its_folder_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("python/../../escape")
        body = b"evil"
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    data = buf.getvalue()
    rel = f"python/{LINUX}/cpython-evil.tar.gz"
    (tmp_path / "cache" / rel).parent.mkdir(parents=True)
    (tmp_path / "cache" / rel).write_bytes(data)
    (tmp_path / "pins").mkdir()
    (tmp_path / "pins" / "UPSTREAM.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  {rel}\n"
    )
    with pytest.raises(MetaBuildError, match="unsafe member path"):
        _bundle(tmp_path, monkeypatch)
    assert not (tmp_path / "meta" / "escape").exists()


def _pin_python(
    tmp_path: Path,
    members: list[tuple[str, str | bytes | tuple[str, str] | None]],
) -> None:
    """Pin and cache a python archive of *members*: (name, link target
    for a str, ("hard", target) for a hardlink, file body for bytes,
    None for a folder)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, what in members:
            info = tarfile.TarInfo(name)
            if what is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            elif isinstance(what, tuple):
                info.type, info.linkname = tarfile.LNKTYPE, what[1]
                tar.addfile(info)
            elif isinstance(what, str):
                info.type, info.linkname = tarfile.SYMTYPE, what
                tar.addfile(info)
            else:
                info.size = len(what)
                tar.addfile(info, io.BytesIO(what))
    data = buf.getvalue()
    rel = f"python/{LINUX}/cpython-evil.tar.gz"
    (tmp_path / "cache" / rel).parent.mkdir(parents=True)
    (tmp_path / "cache" / rel).write_bytes(data)
    (tmp_path / "pins").mkdir()
    (tmp_path / "pins" / "UPSTREAM.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  {rel}\n"
    )


def test_a_chain_of_safe_looking_symlinks_cannot_write_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each link looks inside the tree by text alone: a -> . , and
    # a/a/b -> ../.. reads as ".".  On disk a/a is python/ itself, so b
    # lands at python/b pointing two folders up, and b/evil would be
    # written to bin/, outside bin/<target>/.
    _pin_python(tmp_path, [
        ("python", None),
        ("python/a", "."),
        ("python/a/a/b", "../.."),
        ("python/b/evil", b"evil"),
    ])
    with pytest.raises(MetaBuildError, match="below a symlink"):
        _bundle(tmp_path, monkeypatch)
    assert not list(tmp_path.rglob("evil"))


def test_a_symlink_through_another_symlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a/a/a/../../.. is "." by text, but a is python/ itself, so the
    # walk climbs three folders above it.
    _pin_python(tmp_path, [
        ("python", None),
        ("python/a", "."),
        ("python/b", "a/a/a/../../.."),
    ])
    with pytest.raises(MetaBuildError, match="through another symlink"):
        _bundle(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("members", "match"),
    [
        ([("python", None), ("python/x", "")], "no target"),
        ([("python", None), ("python/h", ("hard", "python/missing"))],
         "cannot read archive"),
    ],
)
def test_odd_members_fail_as_archive_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    members: list[tuple[str, str | bytes | tuple[str, str] | None]],
    match: str,
) -> None:
    """#1256 review: an empty link target and a hardlink to a member the
    archive lacks are archive errors, not raw exceptions."""
    _pin_python(tmp_path, members)
    with pytest.raises(MetaBuildError, match=match):
        _bundle(tmp_path, monkeypatch)


def test_the_links_real_archives_carry_still_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # python-build-standalone ships sibling links (bin/python3) and
    # links up and across real folders (share/terminfo); a link may
    # also end on another link.
    _pin_python(tmp_path, [
        ("python", None),
        ("python/bin", None),
        ("python/bin/python3.12", b"\x7fELF"),
        ("python/bin/python3", "python3.12"),
        ("python/bin/python", "python3"),
        ("python/share/terminfo/a", None),
        ("python/share/terminfo/a/adm1178", b"ti"),
        ("python/share/terminfo/1", None),
        ("python/share/terminfo/1/1178", "../a/adm1178"),
    ])
    bin_dir = _bundle(tmp_path, monkeypatch) / "bin" / LINUX / "python"
    assert (bin_dir / "bin" / "python").read_bytes() == b"\x7fELF"
    assert (bin_dir / "share/terminfo/1/1178").read_bytes() == b"ti"


def test_writing_stops_at_a_folder_that_resolves_outside(tmp_path: Path) -> None:
    # The last guard, for whatever the archive checks miss: here dest
    # already holds a link out of it.
    dest, outside = tmp_path / "dest", tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (dest / "out").symlink_to(outside)
    entry = PayloadEntry(PurePosixPath("out/x"), "file", data=b"x", mode=0o644)
    with pytest.raises(UpstreamError, match="outside"):
        write_payload([entry], dest)
    assert not (outside / "x").exists()


# ── meta verify --strict ─────────────────────────────────────────────


def test_strict_check_passes_on_a_fresh_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for target in (LINUX, "x86_64-pc-windows-gnu"):
        add_upstream(tmp_path / "cache", tmp_path / "pins", target,
                     restic=True, musl=target == LINUX)
    recovery_dst = _disc(tmp_path, monkeypatch)
    result = check_bundled_upstream(
        recovery_dst, tmp_path / "cache", APPROVED_TARGETS,
    )
    assert result.problems == []
    assert result.unchecked == []
    assert result.checked > 0


def test_strict_check_names_changed_and_extra_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_upstream(tmp_path / "cache", tmp_path / "pins", LINUX)
    recovery_dst = _disc(tmp_path, monkeypatch)
    bin_dir = recovery_dst / "bin" / LINUX
    (bin_dir / "rustic-static").write_bytes(b"swapped on the disc")
    (bin_dir / "python" / "bin" / "planted").write_bytes(b"not upstream")
    result = check_bundled_upstream(
        recovery_dst, tmp_path / "cache", APPROVED_TARGETS,
    )
    joined = "\n".join(result.problems)
    assert f"bin/{LINUX}/rustic-static: differs from rustic/{LINUX}/" in joined
    assert f"bin/{LINUX}/python/bin/planted: not in python/{LINUX}/" in joined
    assert len(result.problems) == 2


def test_strict_check_lists_archives_it_cannot_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_upstream(tmp_path / "cache", tmp_path / "pins", LINUX)
    recovery_dst = _disc(tmp_path, monkeypatch)
    result = check_bundled_upstream(
        recovery_dst, tmp_path / "no-cache", APPROVED_TARGETS,
    )
    assert result.problems == []
    assert result.checked == 0
    assert sorted(r.split("/")[0] for r in result.unchecked) == [
        "python", "rustic",
    ]


def test_meta_verify_strict_reports_upstream_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End to end through the CLI: a swapped rustic-static on an otherwise
    consistent disc (its MANIFEST.sha256 rewritten to match) fails."""
    add_upstream(tmp_path / "cache", tmp_path / "pins", LINUX)
    recovery_dst = _disc(tmp_path, monkeypatch)
    (recovery_dst / "bin" / LINUX / "rustic-static").write_bytes(b"swapped")
    (recovery_dst / "MANIFEST.sha256").write_text("")
    MetaVolumeBuilder(tmp_path / "meta")._regenerate_recovery_manifest(
        recovery_dst,
    )
    caplog.set_level(logging.INFO)
    assert main(["meta", "verify", str(tmp_path / "meta"), "--strict"]) == 1
    assert f"UPSTREAM bin/{LINUX}/rustic-static: differs from" in caplog.text
    assert "MISMATCH" not in caplog.text  # the manifest itself agrees

    caplog.clear()
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "no-cache"))
    main(["meta", "verify", str(tmp_path / "meta"), "--strict"])
    assert "Not checked against their pinned archives" in caplog.text
    assert "UPSTREAM bin/" not in caplog.text


# ── the dvdisaster source archive (#1223) ────────────────────────────

_SOURCE = "dvdisaster-0.0.0.tar.bz2"


def _source_disc(tmp_path: Path, on_disc: bytes | None, recorded: str) -> Path:
    """A disc root whose pin is of b"source", holding *on_disc*."""
    disc = tmp_path / "disc"
    (disc / "recovery").mkdir(parents=True)
    (disc / "recovery" / "UPSTREAM.sha256").write_text(
        f"{hashlib.sha256(b'source').hexdigest()}  dvdisaster/src/{_SOURCE}\n"
    )
    (disc / "volume_info.json").write_text(recorded)
    if on_disc is not None:
        (disc / "tools" / "src").mkdir(parents=True)
        (disc / "tools" / "src" / _SOURCE).write_bytes(on_disc)
    return disc


def _source_check(disc: Path) -> BundledCheck:
    result = BundledCheck()
    check_dvdisaster_source(disc, result)
    assert result.unchecked == []
    return result


_WITH_SOURCE = f'{{"dvdisaster_source": "{_SOURCE}"}}'


def test_the_dvdisaster_source_is_compared_with_its_pin(
    tmp_path: Path,
) -> None:
    good = _source_check(_source_disc(tmp_path / "a", b"source", _WITH_SOURCE))
    assert (good.checked, good.problems, good.not_on_disc) == (1, [], [])

    bad = _source_check(_source_disc(tmp_path / "b", b"other", _WITH_SOURCE))
    assert len(bad.problems) == 1
    assert f"tools/src/{_SOURCE}: differs from" in bad.problems[0]


@pytest.mark.parametrize(
    ("recorded", "is_a_problem"),
    [
        (_WITH_SOURCE, True),
        ('{"dvdisaster_source": null}', False),  # left off on purpose
        ('{"type": "meta"}', False),             # an older disc
        ("not json", False),
    ],
)
def test_a_lost_dvdisaster_source_is_told_from_one_left_off(
    tmp_path: Path, recorded: str, is_a_problem: bool,
) -> None:
    result = _source_check(_source_disc(tmp_path, None, recorded))
    assert bool(result.problems) == is_a_problem
    assert (result.not_on_disc == [f"tools/src/{_SOURCE}"]) != is_a_problem


def test_the_last_line_says_what_was_not_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A strict verify with no recovery cache compared no upstream file
    and still ended with a plain PASSED."""
    from lcsas.meta.builder import ROOT_MANIFEST, root_manifest
    from lcsas.meta.required_contents import (
        required_meta_paths,
        tier1_binary_paths,
    )
    from tests.unit.test_meta_root_manifest_1074 import minimal_header

    for target in APPROVED_TARGETS:
        add_upstream(tmp_path / "cache", tmp_path / "pins", target,
                     musl=target in MUSL_LOADER_ARCH)
    recovery_dst = _disc(tmp_path, monkeypatch)
    meta = tmp_path / "meta"
    headers = {rel: minimal_header(target) for target in APPROVED_TARGETS
               for rel in tier1_binary_paths(target)}
    for rel in required_meta_paths():
        path = meta / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(headers.get(rel, b"stub\n"))
    MetaVolumeBuilder(meta)._regenerate_recovery_manifest(recovery_dst)
    (meta / ROOT_MANIFEST).write_text(root_manifest(meta))
    caplog.set_level(logging.INFO)

    assert main(["meta", "verify", str(meta), "--strict"]) == 0, caplog.text
    last = caplog.records[-1].getMessage()
    assert last.startswith("Meta disc verify PASSED: "), last

    # rustic and python for six targets, musl's loader for two.
    monkeypatch.setenv("LCSAS_RECOVERY_CACHE", str(tmp_path / "no-cache"))
    assert main(["meta", "verify", str(meta), "--strict"]) == 0
    last = caplog.records[-1].getMessage()
    assert last.startswith(
        "Meta disc verify PASSED, but the files of 14 pinned archive(s) were "
        "NOT compared with them (not in the recovery cache)"), last

    # A plain verify compares no archive and claims none.
    assert main(["meta", "verify", str(meta)]) == 0
    assert caplog.records[-1].getMessage().startswith(
        "Meta disc verify PASSED: ")


def test_a_damaged_pin_file_is_a_problem_the_check_names(tmp_path: Path) -> None:
    """#1223: a strict verify says so once, beside its other findings."""
    from lcsas.meta.upstream import (
        check_bundled_upstream,
        check_dvdisaster_source,
    )

    recovery = tmp_path / "recovery"
    recovery.mkdir()
    (recovery / "UPSTREAM.sha256").write_text("\x00\x00damaged\n")
    result = check_bundled_upstream(recovery, tmp_path / "cache", (LINUX,))
    check_dvdisaster_source(tmp_path, result)
    [problem] = result.problems
    assert "line 1 is not a pin" in problem
