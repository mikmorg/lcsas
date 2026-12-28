"""One list of restore journeys runs through restore.sh and restore.bat alike (#895).

The scripts must not drift apart where the person at the keyboard would
notice.

Each journey of ``tests/contract/journeys.py`` runs through
``restore.sh`` (under a pseudoterminal) and ``restore.bat`` (under wine),
against the same archive: real rustic sets, burned by the real pipeline
and unpacked into folders that stand in for discs, built once per
session.  Each run must ask the same questions in the same order (by
key phrase), end with the same exit code, restore the set byte-exact
and leave the tools folder as the journey says, except where the
journey records a difference (``differs``) and the reason for it.

Needs rustic and xorriso (the archives) and, for the restore.bat runs,
wine and the committed Windows programs; each part skips without them.
The tier-2b journey's restore.sh run also needs restic (#1231).  CI's
``recovery-hardening`` job (.github/workflows/test.yml) has all five.
Not named ``test_restore_*.py``: ``make shell-coverage`` runs that
glob again, and these runs add no trace (restore.sh runs under a pty,
not through the traced ``subprocess.run``).
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.contract.journeys import (
    ALTERED,
    ARCHIVES,
    JOURNEYS,
    LATE,
    LATE_STEPS,
    LETTERS,
    SESSIONS,
    Archive,
    Journey,
    alter_archive,
    build_archive,
    build_sessions,
    mismatches,
    run_journey_bat,
    run_journey_sh,
    writable,
)

# The wine prefix of the restore.bat journeys (one for the module; each
# run resets its drive letters, %TEMP%, the Desktop and the default
# tools folder).
from tests.recovery_hardening.test_restore_bat_journey_wine import (  # noqa: F401
    fresh,
    wine,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WIN_BIN = REPO_ROOT / "recovery" / "bin" / "x86_64-windows"
#: The PATH run_journey_sh gives restore.sh (build_restore_env's), and
#: the stock readers on it that would be tier 2b (Journey.no_host_reader).
_SH_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_HOST_READERS = ("restic", "rustic")

_ARCHIVE_TOOLS = all(shutil.which(t) for t in ("rustic", "xorriso"))
_WINE_OK = shutil.which("wine") is not None and all(
    (WIN_BIN / p).is_file()
    for p in ("lcsas-restore.exe", "lcsas-shares.exe", "lcsas-ecc.exe"))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _ARCHIVE_TOOLS,
                       reason="the journey archives need rustic and xorriso"),
]


class _Archives:
    """Each archive of ARCHIVES or ALTERED, built the first time a
    journey needs it."""

    def __init__(self, base: Path) -> None:
        self._base = base
        self._built: dict[str, Archive] = {}

    def __getitem__(self, key: str) -> Archive:
        if key not in self._built:
            work = self._base / key.replace(" ", "-").replace(",", "")
            if key in ALTERED:
                alt = ALTERED[key]
                self._built[key] = alter_archive(self[alt.base], alt.how, work)
            elif key in SESSIONS:
                self._built[key] = build_sessions(SESSIONS[key], work)
            else:
                self._built[key] = build_archive(ARCHIVES[key], work)
        return self._built[key]

    def close(self) -> None:
        for archive in self._built.values():
            for d in (archive.meta, *archive.discs.values(), *archive.foreign.values()):
                writable(d)


@pytest.fixture(scope="session")
def archives(tmp_path_factory: pytest.TempPathFactory):
    built = _Archives(tmp_path_factory.mktemp("journey-archives"))
    try:
        yield built
    finally:
        built.close()


_bat_runs = [0]


def _check(journey: Journey, result, archive: Archive) -> None:
    bad = mismatches(journey, result, archive)
    then = ""
    if result.then is not None:
        then = (f"\n--- carrying on: output (last 4000 characters) ---\n"
                f"{result.then.output[-4000:]}")
    assert not bad, (
        f"{journey.name} through restore.{result.script} "
        f"({result.seconds:.0f} s):\n  " + "\n  ".join(bad)
        + f"\n--- output (last 6000 characters) ---\n{result.output[-6000:]}" + then)


@pytest.mark.parametrize("journey", JOURNEYS, ids=[j.name for j in JOURNEYS])
def test_journey_restore_sh(journey: Journey, archives: _Archives,
                            tmp_path: Path) -> None:
    if journey.restic_on_path and shutil.which("restic") is None:
        pytest.skip("the journey runs restore.sh with a restic on PATH (tier 2b)")
    if journey.no_host_reader:
        found = [t for t in _HOST_READERS if shutil.which(t, path=_SH_PATH)]
        if found:
            pytest.skip(f"{found[0]} is on restore.sh's PATH ({_SH_PATH}) on this "
                        "host: tier 2b would be here")
    archive = archives[journey.archive]
    result = run_journey_sh(journey, archive, tmp_path)
    _check(journey, result, archive)


def test_a_set_added_after_the_meta_disc_owner_side(archives: _Archives) -> None:
    """rc14 Q9: the owner's side of the archive the late-set journeys
    restore from.  ``repo add`` and ``password split`` of the late set end
    with the estate-card reminder (Q7); ``stage`` refuses while its mirror
    is an empty mount point, and changes nothing (Q6); the old META disc
    knows nothing of it, and each session-2 disc holds the metadata of
    every set, the late one with its split (d)."""
    import shlex

    archive = archives[LATE]
    config = shlex.quote(str(archive.meta.parents[1] / "install" / "lcsas.toml"))
    lead = (f"Next: print the estate card again (lcsas --config {config} "
            f"estate card --output <your cards folder>/estate-card.txt) ")
    tails = {"repo add": f"so it names repository {LETTERS}.",
             "password split": f"so it shows the share cards of repository {LETTERS}."}
    for step, tail in tails.items():
        said = archive.said[step]
        assert said.rc == 0, said
        assert said.out.rstrip("\n").splitlines()[-1] == lead + tail, (step, said.out)
        assert said.out.count("Next: print the estate card again") == 1, said.out
    said = archive.said["stage, mirror unreadable"]
    text = said.out + said.err
    mirror = archive.meta.parents[1] / "install" / "repos" / LETTERS
    assert said.rc == 1, said
    assert (f"The mirror of repository '{LETTERS}' at {mirror} cannot be read: "
            f"the folder is empty (is it mounted?).") in text, text
    assert "Nothing was staged." in text, text
    assert said.unchanged is True, "the refused stage changed the catalog or staging"
    assert set(LATE_STEPS) == set(archive.said)

    sets = {name: archive.sets[name] for name in ("documents", "pictures", LETTERS)}
    late_id = sets[LETTERS].repo_id
    assert not (archive.meta / "metadata" / late_id).exists()
    first = [lab for lab, n in archive.session_of.items() if n == 1]
    second = [lab for lab, n in archive.session_of.items() if n == 2]
    assert len(first) == 1 and len(second) >= 2, archive.session_of
    assert set(archive.session_of) == set(archive.discs)

    def snaps(disc: Path, repo_id: str) -> set[str]:
        return {p.name for p in (disc / "metadata" / repo_id / "snapshots").iterdir()}

    for label in second:
        disc = archive.discs[label]
        for name, s in sets.items():
            meta = disc / "metadata" / s.repo_id
            assert (meta / "config").is_file(), (label, name)
            assert any((meta / "keys").iterdir()), (label, name)
            assert any((meta / "index").iterdir()), (label, name)
            want = (snaps(archive.discs[first[0]], s.repo_id) if name != LETTERS
                    else snaps(archive.discs[second[0]], s.repo_id))
            assert snaps(disc, s.repo_id) == want and len(want) == 1, (label, name)
        marker = (disc / "metadata" / late_id / "LCSAS_BACKUP_SET.txt").read_text()
        assert "split=2-of-3" in marker.splitlines(), marker


@pytest.mark.skipif(not _WINE_OK,
                    reason="restore.bat journeys need wine and the committed "
                           "Windows programs")
@pytest.mark.parametrize("journey", JOURNEYS, ids=[j.name for j in JOURNEYS])
def test_journey_restore_bat(journey: Journey, archives: _Archives,
                             request: pytest.FixtureRequest) -> None:
    archive = archives[journey.archive]
    prefix = request.getfixturevalue("fresh")
    _bat_runs[0] += 1
    result = run_journey_bat(journey, archive, prefix, _bat_runs[0])
    _check(journey, result, archive)

