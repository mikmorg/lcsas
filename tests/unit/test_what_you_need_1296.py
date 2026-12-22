"""#1296: what the heir needs, and the Windows repair wording.

* The META disc's START_HERE.txt "WHAT YOU NEED" names a drive that
  reads the discs (BDXL for 100 GB discs) and free space of about the
  archive's size plus the restored files, with the archive's size
  taken from the catalog when the disc is built, worded as an estimate.
* RESTORE_WINDOWS.txt's repair step says ImgBurn is free but not
  open-source and one example, what to answer at read errors, and
  that the imaging program is the one extra program needed; its
  "You DO need" list names the drive and the free space.
* RESTORE.txt's PREREQUISITES name the drive and the archive's size.
* PHYSICAL_DISC_VALIDATION.txt (drill #473) has a Windows imaging and
  repair step.
"""

from __future__ import annotations

from pathlib import Path

from lcsas.db.connection import get_connection
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import ensure_schema
from lcsas.db.volumes import create_volume
from lcsas.meta.builder import MetaVolumeBuilder, about_size

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "recovery" / "docs"


def _flat(text: str) -> str:
    return " ".join(text.split())


def _catalog(path: Path) -> Path:
    """A catalog with packs on discs: a pack on two discs (another
    location's copy), and a pack only on a destroyed disc."""
    conn = get_connection(path)
    ensure_schema(conn)
    register_repo(conn, "uuid-photos", "photos", "/mirror/photos")
    a = register_pack(conn, "a" * 64, 30 * 10**9, "uuid-photos")
    b = register_pack(conn, "b" * 64, 12 * 10**9, "uuid-photos")
    gone = register_pack(conn, "c" * 64, 500 * 10**9, "uuid-photos")
    home = create_volume(conn, "LCSAS-2026-0001", "u1", "BD50", 50 * 10**9,
                         status="VERIFIED")
    offsite = create_volume(conn, "LCSAS-2026-0002", "u2", "BD50",
                            50 * 10**9, location="Offsite",
                            status="BURNED")
    destroyed = create_volume(conn, "LCSAS-2026-0003", "u3", "BD50",
                              50 * 10**9, status="DESTROYED")
    for vol, pack in ((home, a), (home, b), (offsite, a), (destroyed, gone)):
        conn.execute("INSERT INTO volume_packs (volume_id, pack_id) "
                     "VALUES (?, ?)", (vol.volume_id, pack.pack_id))
    conn.commit()
    conn.close()
    return path


def _what_you_need(text: str) -> str:
    return text[text.index("WHAT YOU NEED"):text.index("IF A DISC WILL NOT READ")]


def test_about_size() -> None:
    assert about_size(42 * 10**9) == "42.0 GB"
    assert about_size(2_345 * 10**9) == "2.3 TB"
    assert about_size(512 * 10**6) == "512 MB"
    assert about_size(10) == "less than 1 MB"


def test_meta_start_here_gives_the_archive_size_from_the_catalog(
    tmp_path: Path,
) -> None:
    """Each pack counted once (the offsite copy of pack a is the same
    pack), a destroyed disc's pack not at all: 30 + 12 = 42 GB."""
    builder = MetaVolumeBuilder(
        tmp_path / "meta", catalog_db_path=_catalog(tmp_path / "catalog.db"))
    need = _what_you_need(builder._render_meta_start_here(None))
    assert ("    When this disc was made, the archive was about\n"
            "    42.0 GB; more if discs were added since.\n") in need
    assert "Typical archives" not in need
    flat = _flat(need)
    assert ("about the size of the whole archive (the restore keeps a "
            "copy of what it reads from the discs), plus the size of the "
            "files you restore.") in flat


def test_meta_start_here_without_a_catalog_keeps_the_typical_sizes(
    tmp_path: Path,
) -> None:
    need = _what_you_need(
        MetaVolumeBuilder(tmp_path / "meta")._render_meta_start_here(None))
    assert "    Typical archives are 10 GB to several TB.\n" in need
    assert "When this disc was made" not in need


def test_meta_start_here_with_no_pack_on_a_disc_keeps_the_typical_sizes(
    tmp_path: Path,
) -> None:
    conn = get_connection(tmp_path / "catalog.db")
    ensure_schema(conn)
    conn.close()
    builder = MetaVolumeBuilder(tmp_path / "meta",
                                catalog_db_path=tmp_path / "catalog.db")
    assert "Typical archives are 10 GB to several TB." in (
        builder._render_meta_start_here(None))


def test_meta_start_here_names_a_bdxl_drive(tmp_path: Path) -> None:
    need = _flat(_what_you_need(
        MetaVolumeBuilder(tmp_path / "meta")._render_meta_start_here(None)))
    assert ("100 GB discs (BDXL, M-DISC 100) need a drive that says it "
            "reads BDXL: many Blu-ray drives do not.") in need


def test_restore_windows_repair_wording() -> None:
    text = (DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    flat = _flat(text)
    assert "open-source ImgBurn" not in flat
    assert "dvdisaster or any other program" not in flat
    assert ("ImgBurn (Read mode: Disc -> Image) is one example: it is "
            "free, but it is NOT open-source.") in flat
    assert ("The one extra program you need is a disc-imaging program, "
            "for step a") in flat
    assert ("choose to continue or ignore (in ImgBurn: Ignore), every "
            "time it asks.  The unreadable sectors then stay blank in "
            "the image, and the repair in step b fills them in from the "
            "repair data.").replace("  ", " ") in flat
    # The quoted restore.bat command is unchanged.
    assert "           restore.bat --check-disc C:\\temp\\disc.iso\n" in text


def test_restore_windows_you_do_need() -> None:
    text = (DOCS / "RESTORE_WINDOWS.txt").read_text(encoding="utf-8")
    need = _flat(text[text.index("You DO need:"):
                      text.index("QUICK START (90 SECONDS)")])
    assert "need a drive that says it reads BDXL" in need
    assert ("Free disk space of about the size of the whole archive, plus "
            "the size of the files you restore.") in need
    assert "START_HERE.txt on the META disc may give an estimate" in need


def test_restore_txt_prerequisites() -> None:
    text = (DOCS / "RESTORE.txt").read_text(encoding="utf-8")
    pre = _flat(text[text.index("PREREQUISITES"):
                     text.index("WHAT'S ON THE META DISC")])
    assert "need a drive that says it reads BDXL" in pre
    assert ("plan on free space of about the archive's size plus the "
            "files you restore.") in pre


def test_drill_473_has_a_windows_repair_step() -> None:
    text = (DOCS / "PHYSICAL_DISC_VALIDATION.txt").read_text(encoding="utf-8")
    step = text[text.index("  STEP 4W --"):text.index("  STEP 5 --")]
    assert "      restore.bat --check-disc C:\\temp\\disc.iso\n" in step
    flat = _flat(step)
    assert "choose to continue or ignore" in flat
    # A pack cache left by an earlier run would make it pass falsely.
    assert 'rmdir /s /q "%LOCALAPPDATA%\\lcsas-tools"' in step
    assert "--no-metadata" in flat
    assert "STEP 4W restore.bat --check-disc" in text  # in the run log
