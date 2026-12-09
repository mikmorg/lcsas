LCSAS RECOVERY TOOLCHAIN
=========================

This directory tree contains a strict-C89 + POSIX-sh recovery
toolchain for LCSAS archives.  It is designed for 50-year archival
survivability: minimal dependencies, primary-source-driven crypto,
plain-text documentation.

QUICK START

  # Build (host architecture):
  make

  # Run tests:
  make test

  # Restore from a META disc:
  sh scripts/restore.sh --restore-folder /path/to/folder /path/to/recovery

DOCUMENTATION

  BUILD.txt           -- compilation and cross-compilation
  RESTORE.txt         -- macOS / Linux manual restore walkthrough
  RESTORE_WINDOWS.txt -- Windows restore walkthrough
  TIERS.txt           -- recovery tier hierarchy + Python-free guarantee
  BOOT.txt            -- no-OS restore procedure (live-USB; the
                         discs themselves are NOT bootable)
  FORMAT.txt          -- on-disc data formats (restic + LCSAS)
  CRYPTO.txt          -- cryptographic primitives with test vectors
  ../specs/           -- bundled reference specs (FIPS, RFCs, ECMA)

SOURCE LAYOUT

  src/lcsas-restore/   the C89 recovery binary
    sha256, aes, pbkdf2, poly1305, scrypt  -- crypto
    io, b64, hex, path                     -- support
    json_q                                  -- JSON tokenizer
    repo                                    -- restic repository reader
    tree                                    -- recursive restorer
    main                                    -- CLI

  scripts/             POSIX-sh drivers: restore.sh (the one restore
                       driver; a META disc copies it to its root),
                       restore_auto.sh (automation only), restore.bat
  tests/               FIPS/RFC test vectors
  docs/                plain-text documentation
  vendored/            third-party source (Phase 2)
  bin/<arch>/          prebuilt binaries (output of cross-compile)

  (The former boot/ live-boot scaffolding was dropped -- never
  bootable, never built -- and deleted in 2026.  The LCSAS
  source code keeps it only at the tag archive/pre-1.0-history.
  It does not ship on discs.)

DESIGN DECISIONS

The full design plans were removed from the LCSAS source code in
2026; they remain at the tag archive/pre-1.0-history.
Summary:

  Architectures:   six approved targets: Linux x86_64 / aarch64 / armv7
                   (musl), Windows x86_64-gnu, macOS x86_64 / arm64.
                   riscv64 is not shipped (no upstream rustic or
                   CPython artifact yet; see docs/development/
                   roadmap.md in the source repository).
  Bootstrap:       prebuilt + source; no compiler bundled
  Userland:        none vendored (BusyBox was planned, never added;
                   the boot stack was dropped)
  Kernel:          none built (Linux LTS 6.6 + FreeBSD 13.4 were
                   planned; configs deleted with the boot stack)
  Language:        strict C89 + POSIX sh (no bashisms)

PHASE STATUS

  Phase 1 (MVP):  COMPLETE
    - All cryptographic primitives implemented and tested.
    - Restic v1 repository restore working.
    - POSIX-sh driver scripts.
    - Plain-text docs.

  Phase 2 (Hardening): COMPLETE
    - zstd 1.5.6 vendored; restic v2 (compressed) repositories restore
      round-trip.
    - SQLite 3.46.0 vendored; disc catalog query module (catalog.c).
    - lcsas-iso9660 mini-reader.  (Removed in v1.0.0, #1078: it read
      neither Rock Ridge nor Joliet names, so it could not open the
      packs on an LCSAS disc, and no script used it.)
    - lcsas-init C89 init for the live-boot initramfs.  (Never used:
      no userland or kernel was ever built.  The init source was
      deleted with the live-boot stack -- see the Phase 3 note.)
    - Reproducible-build verification (make repro-check).
    - End-to-end integration test against a Python-built synthetic
      restic repository, covering both v1 and v2 layouts.

  Phase 3 (Multi-arch + FreeBSD): SOURCE COMPLETE
    - Cross-compile Makefile targets for aarch64 / riscv64 (using
      musl-cross or zig cc).  (The riscv64 target was removed in
      2026; it was never one of the six approved targets.)
    - Linux 6.6 LTS kernel configs for all three arches.
    - FreeBSD 13.4 kernel config and bootloader configuration.
    - Boot menus (isolinux.cfg / grub.cfg) wired for all four boot
      paths: Linux primary, FreeBSD alternate, shell, direct restore.
    - Initramfs assembly script + manifest (reproducible cpio.gz).

    The live-boot items above (kernel configs, boot menus, initramfs
    assembly) were DROPPED in 2026: the boot stack was never built
    and no LCSAS disc was ever bootable.  The scaffolding was
    deleted; the source repository keeps it only at the tag
    archive/pre-1.0-history.  The no-OS restore path is now a
    current live-Linux USB stick.
    See docs/BOOT.txt.
