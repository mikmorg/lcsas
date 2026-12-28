"""Tests for the ``lcsas volume`` command (``lcsas.cli.commands.volume``)."""

from __future__ import annotations

from lcsas.cli.main import main


def _blast_radius_catalog(db_path):
    """Catalog with one single-copy disc and one doubly-copied disc.

    VOL_SINGLE (VERIFIED, 1 ACTIVE copy)  : sole holder of packs s1, s2
    VOL_DOUBLE (VERIFIED, 2 ACTIVE copies): holds pack d1 (2 physical
        discs → already redundant) plus pack shared1, which also lives
        on VOL_SINGLE.
    Returns ``{label: volume_id}``.
    """
    from lcsas.db.connection import get_connection
    from lcsas.db.locations import create_location
    from lcsas.db.packs import register_pack
    from lcsas.db.repos import register_repo
    from lcsas.db.schema import create_all
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volume_packs import bulk_link_packs
    from lcsas.db.volumes import create_volume
    from lcsas.utils.labels import generate_uuid

    conn = get_connection(str(db_path))
    try:
        create_all(conn)
        create_location(conn, "Home_Shelf")
        create_location(conn, "Offsite_Safe")
        register_repo(conn, "repo-photos", "photos", "/mnt/mirror/photos")
        register_repo(conn, "repo-docs", "docs", "/mnt/mirror/docs")

        vols = {}
        for label in ("VOL_SINGLE", "VOL_DOUBLE"):
            vols[label] = create_volume(
                conn, label=label, uuid=generate_uuid(),
                media_type="BD25", capacity_bytes=25_000_000_000,
                status="VERIFIED",
            ).volume_id
        add_volume_copy(conn, vols["VOL_SINGLE"], "Home_Shelf")
        add_volume_copy(conn, vols["VOL_DOUBLE"], "Home_Shelf")
        add_volume_copy(conn, vols["VOL_DOUBLE"], "Offsite_Safe")

        packs = {
            "s1": register_pack(conn, sha256="51" * 32,
                                size_bytes=1_000_000_000,
                                repo_id="repo-photos"),
            "s2": register_pack(conn, sha256="52" * 32,
                                size_bytes=500_000_000, repo_id="repo-docs"),
            "d1": register_pack(conn, sha256="d1" * 32,
                                size_bytes=2_000_000_000,
                                repo_id="repo-photos"),
            "shared1": register_pack(conn, sha256="ee" * 32,
                                     size_bytes=250_000_000,
                                     repo_id="repo-photos"),
        }
        bulk_link_packs(conn, vols["VOL_SINGLE"],
                        [packs["s1"].pack_id, packs["s2"].pack_id,
                         packs["shared1"].pack_id])
        bulk_link_packs(conn, vols["VOL_DOUBLE"],
                        [packs["d1"].pack_id, packs["shared1"].pack_id])
        return vols
    finally:
        conn.close()


class TestVolumeImpact:
    def test_volume_impact_lists_at_risk_packs(self, tmp_path, capsys):
        """`volume impact` reports only the packs whose sole live home is
        the named volume, grouped by repo with byte totals."""
        db = tmp_path / "test.db"
        _blast_radius_catalog(db)

        assert main(["--catalog", str(db), "volume", "impact", "VOL_SINGLE"]) == 0
        captured = capsys.readouterr()
        out = captured.out + captured.err

        # s1 (photos, 1 GB) + s2 (docs, 0.5 GB) at risk; shared1 lives
        # on VOL_DOUBLE too, so it must NOT count.
        assert "2 pack(s) (1.5 GB) become unrestorable" in out
        assert "repository photos" in out and "1 pack(s) (1.0 GB)" in out
        assert "repository docs" in out and "1 pack(s) (0.5 GB)" in out
        # Copy inventory with verification age (FMA-05 tie-in).
        assert "Home_Shelf" in out and "never verified" in out

    def test_small_packs_do_not_read_as_zero_gb(self, tmp_path, capsys):
        """#1227: a few MB printed as "(0.00 GB)" here and in ``status
        --redundancy``, as if nothing were at risk."""
        from lcsas.db.connection import get_connection

        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        conn = get_connection(str(db))
        try:
            conn.execute("UPDATE packs SET size_bytes = 1500000 "
                         "WHERE sha256 = ?", ("51" * 32,))
            conn.execute("UPDATE packs SET size_bytes = 2500 "
                         "WHERE sha256 = ?", ("52" * 32,))
            conn.commit()
        finally:
            conn.close()

        assert main(["--catalog", str(db), "volume", "impact", "VOL_SINGLE"]) == 0
        out = capsys.readouterr().out
        assert "2 pack(s) (1.5 MB) become unrestorable" in out
        assert "1 pack(s) (2.5 KB)" in out
        assert main(["--catalog", str(db), "status", "--redundancy"]) == 0
        out = capsys.readouterr().out
        assert "only durable holder of 2 pack(s) (1.5 MB)" in out
        assert "0.00 GB" not in out

    def test_volume_impact_no_unique_data(self, tmp_path, capsys):
        """A disc whose packs all have other live homes reports NONE."""
        from lcsas.db.connection import get_connection
        from lcsas.db.volume_packs import bulk_link_packs

        db = tmp_path / "test.db"
        vols = _blast_radius_catalog(db)
        conn = get_connection(str(db))
        try:
            # Move d1's uniqueness away: link it onto VOL_SINGLE as well.
            row = conn.execute(
                "SELECT pack_id FROM packs WHERE sha256 = ?", ("d1" * 32,)
            ).fetchone()
            bulk_link_packs(conn, vols["VOL_SINGLE"], [row["pack_id"]])
        finally:
            conn.close()

        assert main(["--catalog", str(db), "volume", "impact", "VOL_DOUBLE"]) == 0
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert "Blast radius: NONE" in out

    def test_volume_impact_unknown_volume_errors(self, tmp_path, capsys):
        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        assert main(["--catalog", str(db), "volume", "impact", "NO_SUCH"]) == 1
        captured = capsys.readouterr()
        assert "not found" in captured.out + captured.err


def _write_impact_config(tmp_path, *, with_mirror: bool) -> str:
    """TOML config wiring repository 'photos' to a mirror + password file."""
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    mirror = tmp_path / "mirror" / "photos"
    if with_mirror:
        mirror.mkdir(parents=True, exist_ok=True)
    pw = tmp_path / "photos.key"
    pw.write_text("secret\n")
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{staging}"
catalog = "{tmp_path / 'test.db'}"

[repos.photos]
mirror_path = "{mirror}"
password_file = "{pw}"
""")
    return str(cfg)


class TestVolumeImpactSnapshots:
    def _seed_snapshots(self, db):
        from lcsas.db.connection import get_connection
        from tests.unit.snapshot_rows import add_snapshot

        conn = get_connection(str(db))
        try:
            add_snapshot(conn, "snapS", "repo-photos",
                            hostname="nas", timestamp="2026-01-01T00:00:00Z",
                            paths='["/home/pics"]')
            add_snapshot(conn, "snapT", "repo-photos",
                            hostname="nas", timestamp="2026-02-01T00:00:00Z",
                            paths='["/home/other"]')
        finally:
            conn.close()

    @staticmethod
    def _walk(*entries):
        """``snapshot_packs`` (#948) answering *entries*: (id, packs,
        unreadable)."""
        from lcsas.packs.snapshot_coverage import SnapshotPacks

        return [
            SnapshotPacks(snapshot_id=sid, time="", packs=frozenset(packs),
                          unreadable=frozenset(bad))
            for sid, packs, bad in entries
        ]

    def test_volume_impact_snapshots_at_risk(self, tmp_path, capsys):
        """--snapshots lists exactly the snapshots whose required packs
        intersect the at-risk set (snapshot→pack mapping via the same
        walk ``restore plan`` uses, once per repository)."""
        from unittest.mock import patch

        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        self._seed_snapshots(db)
        cfg = _write_impact_config(tmp_path, with_mirror=True)

        walk = self._walk(
            ("snapS", ["51" * 32], []),  # needs s1, at risk on VOL_SINGLE
            ("snapT", ["d1" * 32], []),  # only the doubly-held pack
        )
        with patch("lcsas.packs.snapshot_coverage.snapshot_packs",
                   return_value=walk) as walker:
            result = main(["--config", cfg, "--catalog", str(db),
                           "volume", "impact", "VOL_SINGLE", "--snapshots"])

        assert result == 0
        walker.assert_called_once()  # one walk for the repository
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert "snapS" in out
        assert "/home/pics" in out
        assert "would become unrestorable" in out
        # snapT references no at-risk pack — it must not be listed.
        assert "snapT" not in out
        # The docs repo has no at-risk... (docs HAS s2 at risk but no
        # config entry) → degrade message for it, never an exception.
        assert "catalog-only" in out

    def test_volume_impact_unchecked_snapshot_is_not_called_safe(
        self, tmp_path, capsys,
    ):
        """A snapshot whose trees cannot all be read, or that is not in
        the mirror, is reported as unchecked: never "no snapshot
        references an at-risk pack"."""
        from unittest.mock import patch

        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        self._seed_snapshots(db)
        cfg = _write_impact_config(tmp_path, with_mirror=True)

        walk = self._walk(("snapS", ["d1" * 32], ["?tree:" + "ee" * 32]))
        with patch("lcsas.packs.snapshot_coverage.snapshot_packs",
                   return_value=walk):
            result = main(["--config", cfg, "--catalog", str(db),
                           "volume", "impact", "VOL_SINGLE", "--snapshots"])

        assert result == 0
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert "no snapshot references an at-risk pack" not in out
        assert "snapT: not in the mirror" in out
        assert "2 could not be checked" in out

    def test_volume_impact_unreadable_repository_degrades(
        self, tmp_path, capsys,
    ):
        from unittest.mock import patch

        from lcsas.packs.snapshot_coverage import SnapshotPacksError

        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        self._seed_snapshots(db)
        cfg = _write_impact_config(tmp_path, with_mirror=True)

        with patch("lcsas.packs.snapshot_coverage.snapshot_packs",
                   side_effect=SnapshotPacksError("no key file opens it")):
            result = main(["--config", cfg, "--catalog", str(db),
                           "volume", "impact", "VOL_SINGLE", "--snapshots"])

        assert result == 0
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert "cannot tell which snapshots are affected" in out
        assert "no snapshot references an at-risk pack" not in out

    def test_volume_impact_snapshots_degrades_without_mirror(
        self, tmp_path, capsys
    ):
        """Mirror not mounted → clear degrade message, exit 0, and the
        pack-level report still prints."""
        from unittest.mock import patch

        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        self._seed_snapshots(db)
        cfg = _write_impact_config(tmp_path, with_mirror=False)

        with patch("lcsas.packs.snapshot_coverage.snapshot_packs") as walker:
            result = main(["--config", cfg, "--catalog", str(db),
                           "volume", "impact", "VOL_SINGLE", "--snapshots"])

        assert result == 0
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert ("snapshot impact needs the live mirror — pack-level "
                "report above is catalog-only") in out
        assert "2 pack(s) (1.5 GB) become unrestorable" in out
        walker.assert_not_called()


class TestVolumeImpactConfigJoin:
    """#997: ``volume impact --snapshots`` finds a ``[repos.<key>]`` table
    whose key differs from the catalog name, joined as in ``scan``."""

    KEY = "a" * 64

    @staticmethod
    def _aliased_config(tmp_path, *, key_file: str | None = None) -> str:
        """Config key ``pics`` for catalog repository ``photos``."""
        staging = tmp_path / "staging"
        staging.mkdir(exist_ok=True)
        mirror = tmp_path / "mirror" / "pics"
        mirror.mkdir(parents=True, exist_ok=True)
        if key_file is not None:
            (mirror / "keys").mkdir()
            (mirror / "keys" / key_file).write_text("{}")
        pw = tmp_path / "pics.key"
        pw.write_text("secret\n")
        cfg = tmp_path / "lcsas.toml"
        cfg.write_text(f"""
[paths]
mirror_base = "{tmp_path / 'mirror'}"
staging = "{staging}"
catalog = "{tmp_path / 'test.db'}"

[repos.pics]
mirror_path = "{mirror}"
password_file = "{pw}"
""")
        return str(cfg)

    @staticmethod
    def _set_catalog_repo(db, *, mirror_path: str, key_id: str = "") -> None:
        from lcsas.db.connection import get_connection

        conn = get_connection(str(db))
        try:
            conn.execute(
                "UPDATE repositories SET mirror_path = ?, "
                "encryption_key_id = ? WHERE repo_id = 'repo-photos'",
                (mirror_path, key_id),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _impact(cfg, db, capsys):
        from unittest.mock import patch

        walk = TestVolumeImpactSnapshots._walk(("snapS", ["51" * 32], []))
        with patch("lcsas.packs.snapshot_coverage.snapshot_packs",
                   return_value=walk) as walker:
            result = main(["--config", cfg, "--catalog", str(db),
                           "volume", "impact", "VOL_SINGLE", "--snapshots"])
        assert result == 0
        captured = capsys.readouterr()
        return walker, captured.out + captured.err

    @staticmethod
    def _catalog(tmp_path):
        db = tmp_path / "test.db"
        _blast_radius_catalog(db)
        TestVolumeImpactSnapshots()._seed_snapshots(db)
        return db

    def test_joined_by_mirror_path(self, tmp_path, capsys):
        """After 'scan' the catalog records the mirror path: the table
        joins by it although its key is not the catalog name."""
        db = self._catalog(tmp_path)
        cfg = self._aliased_config(tmp_path)
        self._set_catalog_repo(db, mirror_path=str(tmp_path / "mirror" / "pics"))

        walker, out = self._impact(cfg, db, capsys)
        walker.assert_called_once()
        assert walker.call_args.args[0] == tmp_path / "mirror" / "pics"
        assert "repository photos: 1 snapshot(s) would become unrestorable" in out
        assert "repository photos: snapshot impact needs the live mirror" not in out

    def test_joined_by_key_id_on_a_rebuilt_catalog(self, tmp_path, capsys):
        """A catalog rebuilt from discs has no mirror path: the table
        joins by the key file in its mirror (#982)."""
        db = self._catalog(tmp_path)
        cfg = self._aliased_config(tmp_path, key_file=self.KEY)
        self._set_catalog_repo(db, mirror_path="", key_id=self.KEY)

        walker, out = self._impact(cfg, db, capsys)
        walker.assert_called_once()
        assert "repository photos: 1 snapshot(s) would become unrestorable" in out

    def test_no_table_joins_it(self, tmp_path, capsys):
        """Neither path, name nor key id: the degrade message, as before."""
        db = self._catalog(tmp_path)
        cfg = self._aliased_config(tmp_path, key_file="b" * 64)
        self._set_catalog_repo(db, mirror_path="", key_id=self.KEY)

        walker, out = self._impact(cfg, db, capsys)
        walker.assert_not_called()
        assert ("repository photos: snapshot impact needs the live mirror — "
                "pack-level report above is catalog-only (repository or "
                "password_file missing from --config)") in out
