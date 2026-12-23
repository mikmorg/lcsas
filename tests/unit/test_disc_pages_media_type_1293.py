"""#1293: a data disc's CONFIG_SUMMARY.txt and DISC_CARE.txt give that
disc's own media type.

Both pages used ``[defaults] media_type``.  ``stage --collection`` stages
a collection on its own media type and leaves the config alone, so with
``[defaults] media_type = "BD25"`` and a collection on ``MDISC100`` the
100 GB discs said ``Media type: BD25`` and lacked the hard "you need a
BDXL drive" warning, while VOLUME_INFO.txt on the same disc said
MDISC100 (or the reverse: false warnings on the 25 GB discs).

Decided fix (owner, 2026-12-21): a data disc's two pages take the
volume's media type.  The META disc is generic (no catalog): it keeps
the generic caveat and, built with a config, warns when ``[defaults]``
or any collection uses 100 GB media.
"""

from __future__ import annotations

from pathlib import Path

from lcsas.config.media import MediaType
from lcsas.config.settings import CollectionConfig, LCSASConfig
from lcsas.staging.metadata import HolographicInjector
from tests.unit.test_collections import _BANK, _setup, _stage

WARNING = "THIS ARCHIVE USES 100 GB BDXL MEDIA"
#: #1313: the META disc's warning when only some media types are 100 GB.
SOME_WARNING = "SOME DISCS OF THIS ARCHIVE ARE 100 GB BDXL DISCS"
GENERIC_CAVEAT = "check the\n    spec sheet before buying a replacement"


def _two_collections(tmp_path: Path, *, offsite: MediaType) -> LCSASConfig:
    """A BD25 default, and an offsite collection on *offsite*."""
    return LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.BD25,
        collections={
            "home": CollectionConfig(name="home", location="home shelf",
                                     repos=("photos",)),
            "offsite": CollectionConfig(name="offsite", location="offsite",
                                        repos=("photos",),
                                        media_type=offsite),
        },
    )


def _pages(
    root: Path, config: LCSASConfig, media_type: MediaType | None,
) -> tuple[str, str]:
    """(CONFIG_SUMMARY.txt, DISC_CARE.txt) as a data disc of *media_type*
    gets them; None: as the META disc gets them."""
    root.mkdir()
    injector = HolographicInjector(root)
    if media_type is None:
        injector.write_config_summary(config, restore_doc="START_HERE.txt",
                                      list_sets=False)
        injector.write_disc_care(config)
    else:
        injector.write_config_summary(config, media_type=media_type)
        injector.write_disc_care(media_type=media_type)
    return ((root / "CONFIG_SUMMARY.txt").read_text(encoding="utf-8"),
            (root / "DISC_CARE.txt").read_text(encoding="utf-8"))


def test_a_100_gb_collections_disc_says_so_under_a_bd25_default(
    tmp_path: Path,
) -> None:
    config = _two_collections(tmp_path, offsite=MediaType.MDISC100)
    summary, care = _pages(tmp_path / "offsite", config, MediaType.MDISC100)
    assert "Media type:      MDISC100\n" in summary
    assert WARNING in care
    assert GENERIC_CAVEAT in care


def test_a_bd25_disc_gets_no_bdxl_warning_beside_a_100_gb_collection(
    tmp_path: Path,
) -> None:
    config = _two_collections(tmp_path, offsite=MediaType.MDISC100)
    summary, care = _pages(tmp_path / "home", config, MediaType.BD25)
    assert "Media type:      BD25\n" in summary
    assert WARNING not in care
    assert GENERIC_CAVEAT in care


def test_a_bd25_collection_disc_under_a_100_gb_default(tmp_path: Path) -> None:
    """The reverse: no false warning on a 25 GB collection's discs."""
    config = LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.BDXL100,
    )
    summary, care = _pages(tmp_path / "disc", config, MediaType.BD25)
    assert "Media type:      BD25\n" in summary
    assert WARNING not in care


def test_the_meta_disc_warns_when_any_collection_uses_100_gb_media(
    tmp_path: Path,
) -> None:
    config = _two_collections(tmp_path, offsite=MediaType.MDISC100)
    summary, care = _pages(tmp_path / "meta", config, None)
    # #1313: the home collection is on 25 GB media, so the warning is
    # the one for a mixed archive, not "none of these discs".
    assert SOME_WARNING in care
    assert WARNING not in care
    assert GENERIC_CAVEAT in care
    # The META disc's summary still names [defaults] media_type.
    assert "Media type:      BD25\n" in summary


def test_the_meta_disc_has_no_warning_when_nothing_uses_100_gb_media(
    tmp_path: Path,
) -> None:
    config = _two_collections(tmp_path, offsite=MediaType.BD50)
    _summary, care = _pages(tmp_path / "meta", config, None)
    assert WARNING not in care
    assert SOME_WARNING not in care
    assert GENERIC_CAVEAT in care


def test_a_collection_with_no_media_type_follows_the_default(
    tmp_path: Path,
) -> None:
    """A collection with no media_type uses [defaults]': a BDXL100
    default warns on the META disc through it as well as directly."""
    config = LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.BDXL100,
        collections={"home": CollectionConfig(
            name="home", location="home shelf", repos=("photos",))},
    )
    _summary, care = _pages(tmp_path / "meta", config, None)
    assert WARNING in care


def test_stage_collection_writes_the_volumes_media_type(tmp_path: Path) -> None:
    """Through ``stage --collection``: a 100 GB ``[defaults]`` and a
    collection on TEST_TINY.  Every page of the staged disc names the
    volume's media type, as VOLUME_INFO.txt does, with no BDXL warning."""
    cfg, _db = _setup(tmp_path, _BANK)
    cfg.write_text(cfg.read_text().replace(
        'media_type = "CD700"', 'media_type = "MDISC100"', 1))
    assert _stage(cfg, "--collection", "bank") == 0
    (summary,) = (tmp_path / "staging").glob("*/*/CONFIG_SUMMARY.txt")
    disc = summary.parent
    assert "Media type:      TEST_TINY\n" in summary.read_text(encoding="utf-8")
    assert "Media type:    TEST_TINY " in (
        disc / "VOLUME_INFO.txt").read_text(encoding="utf-8")
    assert WARNING not in (disc / "DISC_CARE.txt").read_text(encoding="utf-8")
