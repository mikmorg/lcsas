"""Tests for config and media type modules."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from lcsas.config.media import MediaType
from lcsas.config.settings import (
    LCSASConfig,
    load_config,
    validate_config,
)


class TestMediaType:
    def test_test_tiny_capacity(self):
        assert MediaType.TEST_TINY.capacity_bytes == 2_097_152

    def test_test_tiny_ecc(self):
        assert MediaType.TEST_TINY.ecc_overhead_pct == 0

    def test_test_tiny_usable_equals_capacity(self):
        """With 0% ECC, usable == capacity."""
        assert MediaType.TEST_TINY.usable_bytes == MediaType.TEST_TINY.capacity_bytes

    def test_test_tiny_is_test(self):
        assert MediaType.TEST_TINY.is_test is True

    def test_bd25_is_not_test(self):
        assert MediaType.BD25.is_test is False

    def test_all_members_have_positive_capacity(self):
        for mt in MediaType:
            assert mt.capacity_bytes > 0, f"{mt.name} has non-positive capacity"

    def test_usable_never_exceeds_capacity(self):
        for mt in MediaType:
            assert mt.usable_bytes <= mt.capacity_bytes, f"{mt.name} usable > capacity"

    def test_lookup_by_name(self):
        assert MediaType["BD25"] is MediaType.BD25
        assert MediaType["TEST_TINY"] is MediaType.TEST_TINY

    def test_label_name_defaults_to_enum_name(self):
        assert MediaType.BD25.label_name == "BD25"
        assert MediaType.BD50.label_name == "BD50"
        assert MediaType.TEST_TINY.label_name == "TEST_TINY"


class TestConfigDefaults:
    def test_default_metadata_reserve(self, tmp_path):
        cfg = LCSASConfig(
            mirror_base_path=tmp_path / "mirror",
            staging_path=tmp_path / "staging",
            db_path=tmp_path / "db.db",
        )
        assert cfg.metadata_reserve_bytes == 104_857_600


class TestLoadConfig:
    def test_load_from_toml(self, tmp_path):
        config_toml = textwrap.dedent("""\
        [paths]
        mirror_base = "/mnt/mirror"
        staging = "/mnt/staging"
        catalog = "/var/lib/lcsas/catalog.db"

        [defaults]
        media_type = "TEST_TINY"
        label_prefix = "TEST"
        metadata_reserve_mb = 1

        [repos.family]
        mirror_path = "/mnt/mirror/family"
        password_file = "/root/keys/family.key"

        [repos.work]
        mirror_path = "/mnt/mirror/work"
        """)
        config_file = tmp_path / "lcsas.toml"
        config_file.write_text(config_toml)

        cfg = load_config(config_file)
        assert cfg.default_media_type is MediaType.TEST_TINY
        assert cfg.label_prefix == "TEST"
        assert cfg.metadata_reserve_bytes == 1_048_576
        assert "family" in cfg.repositories
        assert "work" in cfg.repositories
        assert cfg.repositories["family"].password_file == Path("/root/keys/family.key")
        assert cfg.repositories["work"].password_file is None

    def test_load_survivability_fields(self, tmp_path):
        config_toml = textwrap.dedent("""\
        [paths]
        mirror_base = "/mnt/mirror"
        staging = "/mnt/staging"
        catalog = "/var/lib/lcsas/catalog.db"

        [survivability]
        archive_owner = "Jane Doe"
        archive_description = "Family photos 2000-2025"
        password_hints = "In the home safe"
        technical_contact = "Bob (bob@example.com)"
        """)
        config_file = tmp_path / "lcsas.toml"
        config_file.write_text(config_toml)

        cfg = load_config(config_file)
        assert cfg.archive_owner == "Jane Doe"
        assert cfg.archive_description == "Family photos 2000-2025"
        assert cfg.key_storage_hints == "In the home safe"
        assert cfg.technical_contact == "Bob (bob@example.com)"

    def test_survivability_fields_default_empty(self, tmp_path):
        config_toml = textwrap.dedent("""\
        [paths]
        mirror_base = "/mnt/mirror"
        staging = "/mnt/staging"
        catalog = "/var/lib/lcsas/catalog.db"
        """)
        config_file = tmp_path / "lcsas.toml"
        config_file.write_text(config_toml)

        cfg = load_config(config_file)
        assert cfg.archive_owner == ""
        assert cfg.archive_description == ""
        assert cfg.key_storage_hints == ""
        assert cfg.technical_contact == ""

    def test_invalid_media_type(self, tmp_path):
        config_file = tmp_path / "bad.toml"
        config_file.write_text('[defaults]\nmedia_type = "FLOPPY"\n')
        with pytest.raises(ValueError, match="Unknown media type"):
            load_config(config_file)


class TestTomlKeyValidation:
    """Tests for unknown TOML key warnings."""

    def test_unknown_section_warns(self, tmp_path, caplog):
        import logging
        config_file = tmp_path / "unk.toml"
        config_file.write_text('[paths]\n[zebra_section]\nfoo = 1\n')
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "Unknown config sections" in caplog.text
        assert "zebra_section" in caplog.text

    def test_unknown_defaults_key_warns(self, tmp_path, caplog):
        import logging
        config_file = tmp_path / "unk2.toml"
        config_file.write_text('[defaults]\ntypo_key = "val"\n')
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "Unknown [defaults] keys" in caplog.text
        assert "typo_key" in caplog.text

    def test_valid_config_no_warnings(self, tmp_path, caplog):
        import logging
        config_file = tmp_path / "good.toml"
        config_file.write_text(textwrap.dedent("""\
            [paths]
            mirror_base = "/mnt/mirror"
            staging = "/mnt/staging"
            catalog = "/tmp/test.db"

            [defaults]
            media_type = "BD25"
        """))
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "typo" not in caplog.text
        assert "Unknown" not in caplog.text


class TestXdgDbPath:
    """Test XDG-compliant default database path."""

    def test_xdg_data_home_used(self, tmp_path, monkeypatch):
        from lcsas.config.settings import _xdg_db_path
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
        result = _xdg_db_path()
        assert result == str(tmp_path / "xdg_data" / "lcsas" / "catalog.db")

    def test_fallback_to_home(self, monkeypatch):
        from lcsas.config.settings import _xdg_db_path
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        result = _xdg_db_path()
        assert ".local/share/lcsas/catalog.db" in result


class TestNegativeConfig:
    """Tests for invalid/incomplete configuration scenarios."""

    def test_invalid_media_type_raises(self, tmp_path):
        """Unknown media_type value should raise ValueError, not silently default."""
        config_file = tmp_path / "bad.toml"
        config_file.write_text(textwrap.dedent("""\
            [paths]
            mirror_base = "/mnt/mirror"
            staging = "/mnt/staging"
            catalog = "/tmp/test.db"

            [defaults]
            media_type = "BLUERAY_TYPO"
        """))
        with pytest.raises(ValueError, match="Unknown media type"):
            load_config(config_file)

    def test_missing_mirror_path_is_reported(self, tmp_path):
        """A repo mirror_path that doesn't exist is reported as an error.

        The check used to run (as a warning) inside ``load_config``; it now
        lives only in ``validate_config``, which every mirror-touching
        command gates on.  See test_config_lazy_mirror_probe.py for why
        loading must not touch the path.
        """
        config_file = tmp_path / "warn.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            mirror_base = "{tmp_path}"
            staging = "{tmp_path}"
            catalog = "{tmp_path / 'test.db'}"

            [repos.missing_mirror]
            mirror_path = "/absolute/nonexistent/mirror/path/12345"
        """))
        errors = validate_config(load_config(config_file))
        assert any("mirror_path does not exist" in e for e in errors)

    def test_missing_password_file_is_reported(self, tmp_path):
        """A password_file that doesn't exist is reported as an error."""
        mirror = tmp_path / "mirror"
        mirror.mkdir()
        config_file = tmp_path / "warn.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            mirror_base = "{tmp_path}"
            staging = "{tmp_path}"
            catalog = "{tmp_path / 'test.db'}"

            [repos.family]
            mirror_path = "{mirror}"
            password_file = "{tmp_path / 'nonexistent.key'}"
        """))
        errors = validate_config(load_config(config_file))
        assert any("password_file does not exist" in e for e in errors)

    def test_missing_required_mirror_path_key(self, tmp_path):
        """A repo block without mirror_path names the repo (#515).  It was a
        bare KeyError, which the CLI showed as "Unexpected error: 'mirror_path'";
        a ValueError becomes an actionable ConfigError, as for #429."""
        config_file = tmp_path / "bad.toml"
        config_file.write_text(textwrap.dedent("""\
            [repos.no_mirror]
            password_file = "/tmp/key.txt"
        """))
        with pytest.raises(ValueError, match=r"\[repos.no_mirror\] has no mirror_path"):
            load_config(config_file)

    def test_missing_mirror_base_warns(self, tmp_path, caplog):
        """Omitting paths.mirror_base emits a warning about defaulting."""
        import logging

        config_file = tmp_path / "no_mirror_base.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            staging = "{tmp_path}"
            catalog = "{tmp_path / 'test.db'}"
        """))
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "mirror_base" in caplog.text
        assert "not set" in caplog.text

    def test_no_mirror_base_beside_a_table_does_not_warn(self, tmp_path, caplog):
        """#1222: with a [repos] table nothing reads mirror_base."""
        import logging

        from lcsas.config.settings import validate_config

        for sub in ("staging", "family"):
            (tmp_path / sub).mkdir()
        config_file = tmp_path / "no_mirror_base.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            staging = "{tmp_path / 'staging'}"
            catalog = "{tmp_path / 'test.db'}"

            [repos.family]
            mirror_path = "{tmp_path / 'family'}"
        """))
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            config = load_config(config_file)
        assert caplog.text == ""
        assert validate_config(config) == []

    def test_missing_staging_warns(self, tmp_path, caplog):
        """Omitting paths.staging emits a warning about defaulting."""
        import logging

        config_file = tmp_path / "no_staging.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            mirror_base = "{tmp_path}"
            catalog = "{tmp_path / 'test.db'}"
        """))
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "staging" in caplog.text
        assert "not set" in caplog.text

    def test_explicit_paths_no_default_warnings(self, tmp_path, caplog):
        """When both mirror_base and staging are set, no default warnings emitted."""
        import logging

        config_file = tmp_path / "full.toml"
        config_file.write_text(textwrap.dedent(f"""\
            [paths]
            mirror_base = "{tmp_path}"
            staging = "{tmp_path}"
            catalog = "{tmp_path / 'test.db'}"
        """))
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            load_config(config_file)
        assert "not set" not in caplog.text


class TestConfigEdgeCases:
    def test_load_nonexistent_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_config(tmp_path / "nonexistent.toml")

    def test_load_malformed_toml(self, tmp_path):
        import tomllib

        bad = tmp_path / "bad.toml"
        bad.write_text("[[[[invalid toml")
        with pytest.raises(tomllib.TOMLDecodeError):
            load_config(bad)

    def test_media_type_enum_properties(self):
        """Verify all media type properties are consistent."""
        for mt in MediaType:
            assert mt.usable_bytes <= mt.capacity_bytes
            assert mt.ecc_overhead_pct >= 0
            assert mt.usable_bytes >= 0
