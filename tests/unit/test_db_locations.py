"""Tests for db/locations.py — location CRUD."""

from __future__ import annotations

import pytest

from lcsas.db.locations import (
    create_location,
    delete_location,
    ensure_location,
    get_location,
    list_locations,
)


class TestLocationCRUD:
    def test_create_and_get(self, conn):
        loc = create_location(conn, "Home_Shelf", "Main bookshelf")
        assert loc.name == "Home_Shelf"
        assert loc.description == "Main bookshelf"

        fetched = get_location(conn, "Home_Shelf")
        assert fetched.name == loc.name

    def test_get_nonexistent_raises(self, conn):
        with pytest.raises(ValueError, match="not found"):
            get_location(conn, "Nonexistent")

    def test_ensure_creates_if_missing(self, conn):
        loc = ensure_location(conn, "Bank_Vault", "Safe deposit box")
        assert loc.name == "Bank_Vault"

    def test_ensure_returns_existing(self, conn):
        create_location(conn, "Offsite", "Remote safe")
        loc = ensure_location(conn, "Offsite")
        assert loc.name == "Offsite"

    def test_ensure_without_commit_rolls_back_with_the_caller(self, conn):
        """#522: import-receipts keeps the insert in its per-receipt transaction."""
        loc = ensure_location(conn, "Vault_Q", commit=False)
        assert loc.name == "Vault_Q"
        conn.rollback()
        with pytest.raises(ValueError, match="not found"):
            get_location(conn, "Vault_Q")

    def test_ensure_commits_by_default(self, conn):
        ensure_location(conn, "Vault_R")
        conn.rollback()
        assert get_location(conn, "Vault_R").name == "Vault_R"

    def test_list_locations(self, conn):
        create_location(conn, "A_Location")
        create_location(conn, "B_Location")
        locs = list_locations(conn)
        assert len(locs) == 2
        assert locs[0].name == "A_Location"

    def test_delete_location(self, conn):
        create_location(conn, "Temp")
        delete_location(conn, "Temp")
        assert list_locations(conn) == []

    def test_duplicate_raises(self, conn):
        from lcsas.exceptions import InputError
        create_location(conn, "Home_Shelf")
        # #968: worded, not the UNIQUE constraint's IntegrityError.
        with pytest.raises(InputError, match="Location 'Home_Shelf' already exists"):
            create_location(conn, "Home_Shelf")


class TestLocationRenameRemove:
    """#491 item 8: `location rename` / `location remove`."""

    @staticmethod
    def _disc_at(conn, location: str) -> int:
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volume_events import add_event
        from lcsas.db.volumes import create_volume

        ensure_location(conn, location)
        vol = create_volume(conn, "LCSAS_BD25_2026_0001", "uuid-1", "BD25",
                            25_000_000_000, location=location)
        add_volume_copy(conn, vol.volume_id, location)
        add_event(conn, vol.volume_id, "VERIFY_PASS", location=location)
        return vol.volume_id

    def test_rename_carries_discs_events_and_volumes(self, conn):
        from lcsas.db.locations import rename_location

        create_location(conn, "Shelf", "the hall shelf")
        vid = self._disc_at(conn, "Shelf")
        moved = rename_location(conn, "Shelf", "Hall_Shelf")
        assert moved == 3
        names = [loc.name for loc in list_locations(conn)]
        assert names == ["Hall_Shelf"]
        assert get_location(conn, "Hall_Shelf").description == "the hall shelf"
        for table in ("volume_copies", "volume_events", "volumes"):
            rows = conn.execute(
                f"SELECT DISTINCT location FROM {table} WHERE volume_id = ?",
                (vid,),
            ).fetchall()
            assert [r[0] for r in rows] == ["Hall_Shelf"], table
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    def test_rename_refuses_missing_or_taken_names(self, conn):
        from lcsas.db.locations import rename_location

        create_location(conn, "A")
        create_location(conn, "B")
        with pytest.raises(ValueError, match="not found"):
            rename_location(conn, "Nope", "C")
        with pytest.raises(ValueError, match="already exists"):
            rename_location(conn, "A", "B")
        assert [loc.name for loc in list_locations(conn)] == ["A", "B"]

    def test_remove_refuses_a_location_with_history(self, conn):
        self._disc_at(conn, "Vault")
        with pytest.raises(ValueError, match="1 disc record"):
            delete_location(conn, "Vault")
        assert [loc.name for loc in list_locations(conn)] == ["Vault"]

    def test_remove_refuses_while_a_staged_volume_waits(self, conn):
        """#1227: its first disc is for this location."""
        from lcsas.db.volumes import create_volume

        create_location(conn, "Vault")
        create_volume(conn, "LCSAS_BD25_2026_0002", "uuid-2", "BD25",
                      25_000_000_000, location="Vault")
        with pytest.raises(ValueError, match=(
                "1 volume.*staged for.*'Vault'.*LCSAS_BD25_2026_0002"
                ".*session abort --volume LABEL.*location merge")):
            delete_location(conn, "Vault")
        assert [loc.name for loc in list_locations(conn)] == ["Vault"]
        # Burned, but no disc of it is on record: still waiting.
        conn.execute("UPDATE volumes SET status = 'BURNED'")
        with pytest.raises(ValueError, match="wait for their first disc"):
            delete_location(conn, "Vault")

    def test_remove_unknown_raises(self, conn):
        with pytest.raises(ValueError, match="not found"):
            delete_location(conn, "Nope")


def test_cli_location_rename_remove_and_unknown_status(tmp_path, capsys):
    from lcsas.cli.main import main

    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(
        "[paths]\n"
        f'mirror_base = "{tmp_path}"\nstaging = "{tmp_path}"\n'
        f'catalog = "{tmp_path / "catalog.db"}"\n'
    )
    c = ["--config", str(cfg)]
    assert main([*c, "init"]) == 0
    assert main([*c, "location", "add", "Old_Shelf"]) == 0
    assert main([*c, "location", "rename", "Old_Shelf", "New_Shelf"]) == 0
    assert main([*c, "location", "status", "Old_Shelf"]) == 1
    assert "not found" in capsys.readouterr().out
    assert main([*c, "location", "status", "New_Shelf"]) == 0
    assert main([*c, "location", "remove", "New_Shelf"]) == 0
    assert main([*c, "location", "remove", "New_Shelf"]) == 1


class TestNewLocationNames:
    """#1086: a location created on the way (``burn --create-location``,
    ``ensure_location``) obeys the rule of ``lcsas location add``.  Receipt
    file names carry the location, so ``Bank/Box`` broke the burn after
    its first disc."""

    @pytest.mark.parametrize("name", ["Bank/Box", "Bank\\Box", "..", " Bank"])
    def test_ensure_refuses_an_unsafe_new_name(self, conn, name):
        from lcsas.exceptions import InputError

        with pytest.raises(InputError):
            ensure_location(conn, name)
        assert list_locations(conn) == []

    @pytest.mark.parametrize("name", ["Bank/Box", " Bank"])
    def test_resolve_with_create_refuses_an_unsafe_new_name(self, conn, name):
        from lcsas.db.locations import resolve_location
        from lcsas.exceptions import InputError

        with pytest.raises(InputError):
            resolve_location(conn, name, create=True)
        assert list_locations(conn) == []

    def test_a_name_recorded_before_the_check_still_resolves(self, conn):
        """An older catalog may hold such a name: it is found, not refused."""
        from lcsas.db.locations import resolve_location

        conn.execute("INSERT INTO locations (name, description, created_at) "
                     "VALUES ('Old/Box', '', '2026-01-01T00:00:00Z')")
        conn.commit()
        assert ensure_location(conn, "Old/Box").name == "Old/Box"
        assert resolve_location(conn, "Old/Box", create=True).name == "Old/Box"

    def test_file_name_part_keeps_safe_names(self):
        from lcsas.utils.labels import file_name_part

        assert file_name_part("Home_Shelf") == "Home_Shelf"
        assert file_name_part("Offsite Safe-2") == "Offsite Safe-2"
        assert file_name_part("Bank/Box") == "Bank-Box"
        assert file_name_part("a\\b..c") == "a-b-c"
