"""#1222: ``lcsas volume show`` prints what is recorded about a volume.

A dozen messages say "Recorded as a volume event", and no command showed
the events: the owner needed sqlite3 to read them.
"""

from __future__ import annotations

import gzip
import os
import sqlite3
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location
from lcsas.db.schema import create_all
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_copies import add_volume_copy, destroy_copy
from lcsas.db.volume_events import add_event
from lcsas.db.volumes import create_volume

#: The v10 disc catalog kept for good: no disc_id on events (v12), and no
#: uuid or lost on discs (v11).
V10 = (Path(__file__).resolve().parents[1] / "fixtures" / "catalogs"
       / "schema-v10" / "catalog.db.gz")


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    """VOL_A, staged for Home, with a disc there that failed a check and a
    disc at Bank that is lost; VOL_B, only staged."""
    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    for place in ("Home", "Bank"):
        create_location(conn, place)
    session = create_session(conn, media_type="BD25", staging_dir="/s",
                             session_id="sess-1")
    for label, status in (("VOL_A", "VERIFIED"), ("VOL_B", "STAGING")):
        vol = create_volume(conn, label=label, uuid=f"uuid-{label}",
                            media_type="BD25", capacity_bytes=1000,
                            location="Home", status=status)
        add_session_volume(conn, session.session_id, vol.volume_id, "")
        if label == "VOL_B":
            continue
        home = add_volume_copy(conn, vol.volume_id, "Home",
                               burn_date="2026-01-02T10:00:00.000+00:00",
                               media_serial="LOT-7")
        add_volume_copy(conn, vol.volume_id, "Bank",
                        burn_date="2026-01-03T10:00:00.000+00:00")
        add_event(conn, vol.volume_id, "NOTE",
                  detail="staged with --allow-low-ecc",
                  event_date="2026-01-01T09:00:00.000+00:00")
        add_event(conn, vol.volume_id, "VERIFY_FAIL", location="Home",
                  detail="3 sectors\n  unreadable", disc_id=home.id,
                  event_date="2026-02-01T08:30:00.000+00:00")
        destroy_copy(conn, vol.volume_id, "Bank", lost=True)
    conn.commit()
    conn.close()
    return db


def _dump(db: Path) -> list[str]:
    """Every table and row: opening a catalog may change its journal mode,
    never what it holds."""
    conn = sqlite3.connect(db)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _show(db: Path, label: str, capsys: pytest.CaptureFixture[str],
          ) -> tuple[int, list[str]]:
    """The exit code and the lines: of stderr when it was refused."""
    capsys.readouterr()
    before = _dump(db)
    rc = main(["--catalog", str(db), "volume", "show", label])
    assert _dump(db) == before, "volume show changed the catalog"
    got = capsys.readouterr()
    return rc, (got.err if rc else got.out).splitlines()


def test_it_shows_the_volume_its_discs_and_its_events(catalog, capsys) -> None:
    rc, lines = _show(catalog, "VOL_A", capsys)
    assert rc == 0
    flat = [" ".join(line.split()) for line in lines]
    assert flat[:5] == ["Volume VOL_A", "status: VERIFIED", "media type: BD25",
                        "staged for: Home", "session: sess-1 [PARTIAL]"]
    assert "1 in service Home 2026-01-02 never LOT-7" in flat
    assert "2 lost Bank 2026-01-03 never -" in flat
    # The newest first: the lost disc (now), the failed check, the note.
    events = flat[flat.index("Events, the newest first (times in UTC):") + 1:]
    assert len(events) >= 3
    assert "lost" in events[0]
    assert events[-2:] == [
        "2026-02-01 08:30 VERIFY_FAIL (disc 1 at Home): 3 sectors unreadable",
        "2026-01-01 09:00 NOTE: staged with --allow-low-ecc"]


def test_a_lost_volume_is_called_lost(catalog, capsys) -> None:
    conn = get_connection(catalog)
    destroy_copy(conn, 1, "Home", lost=True)
    conn.commit()
    conn.close()
    rc, lines = _show(catalog, "VOL_A", capsys)
    assert rc == 0
    assert "  status:      LOST" in lines


def test_a_volume_with_no_disc_and_no_event(catalog, capsys) -> None:
    rc, lines = _show(catalog, "VOL_B", capsys)
    assert rc == 0
    assert "No disc of this volume is recorded." in lines
    assert "No event is recorded." in lines


@pytest.mark.parametrize(("label", "said"), [
    ("VOL_X", "Volume 'VOL_X' not found."),
    ("LCSAS_META", "'lcsas location discs LOCATION' lists"),
])
def test_a_label_of_no_volume(catalog, capsys, label, said) -> None:
    rc, lines = _show(catalog, label, capsys)
    assert rc == 1
    assert said in " ".join(lines)


def test_a_catalog_of_an_older_release(tmp_path, capsys) -> None:
    """A disc's own catalog may be older than v11 and v12.  It is read as
    it is, never migrated."""
    db = tmp_path / "catalog.db"
    db.write_bytes(gzip.decompress(V10.read_bytes()))
    rc, lines = _show(db, "LCSAS_TEST_TINY_2026_0001", capsys)
    assert rc == 0
    flat = [" ".join(line.split()) for line in lines]
    assert "1 in service Home_Shelf 2026-11-23 never -" in flat
    assert ("2026-11-23 18:25 NOTE: Status changed: BURNING \u2192 VERIFIED"
            in flat)


@pytest.fixture
def mounted(tmp_path: Path):
    """The v10 disc catalog as on a mounted disc: neither the file nor its
    folder can be written."""
    disc = tmp_path / "disc"
    disc.mkdir()
    db = disc / "catalog.db"
    db.write_bytes(gzip.decompress(V10.read_bytes()))
    db.chmod(0o444)
    disc.chmod(0o555)
    if os.access(db, os.W_OK):
        disc.chmod(0o755)
        pytest.skip("root can write a read-only file")
    yield db
    disc.chmod(0o755)


def test_the_catalog_on_a_mounted_disc(mounted, capsys) -> None:
    """The switch to write-ahead logging stopped it: "attempt to write a
    readonly database", with a hint about free space."""
    before = mounted.read_bytes()
    rc, lines = _show(mounted, "LCSAS_TEST_TINY_2026_0001", capsys)
    assert rc == 0
    assert "Events, the newest first (times in UTC):" in lines
    assert mounted.read_bytes() == before
    assert [p.name for p in mounted.parent.iterdir()] == ["catalog.db"]


def test_a_command_that_writes_still_refuses_it(mounted) -> None:
    """Only a reader passes *reading*: a writer stops at the open, before
    it has done any work."""
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        get_connection(mounted)
