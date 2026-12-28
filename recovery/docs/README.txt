LCSAS RECOVERY TOOLCHAIN
=========================

This folder tree has the restore programs of an LCSAS archive, their
source, and plain-text guides.  The programs are strict C89 and the
scripts POSIX sh, made to work for 50 years with few dependencies.

To restore your files, read RESTORE.txt (macOS, Linux) or
RESTORE_WINDOWS.txt (Windows).

GUIDES

  RESTORE.txt         restore on macOS or Linux, step by step
  RESTORE_WINDOWS.txt restore on Windows, step by step
  RESTORE_STANDARD_TOOLS.txt
                      restore by hand with stock restic or rustic
  BOOT.txt            restore on a computer with no system (a live USB
                      stick; the discs themselves are NOT bootable)
  TIERS.txt           which restore program runs when, and exit codes
  ENV_VARS.txt        the variables the scripts read
  MULTI_DISC_DESIGN.txt
                      how a restore works with many discs
  FORMAT.txt          what is on the discs
  CRYPTO.txt          the cryptography, with test vectors
  BUILD.txt           how to build the programs from source
  PHYSICAL_DISC_VALIDATION.txt
                      a test with real, damaged discs
  ../specs/           the standards used (FIPS, RFCs, ECMA)

SOURCE LAYOUT

  src/lcsas-restore/   the C89 restore program (tier 1)
    sha256, aes, pbkdf2, poly1305, scrypt  -- cryptography
    lcsas_io, b64, hex, path               -- support
    json_q                                 -- JSON reader
    zstd_dec                               -- zstd decompression
    repo                                   -- restic format reader
    tree                                   -- writes files and folders
    catalog                                -- reads the disc catalog
    disc_locator                           -- finds discs, asks for them
    main                                   -- command line
  src/lcsas-keyshare/  lcsas-shares, which rebuilds a password from
                       share cards
    slip39, wordlist                       -- the share format
    main                                   -- command line
  src/lcsas-ecc/       lcsas-ecc, which checks and repairs a disc image
    gf256, rs03                            -- the error correction
    main                                   -- command line

  scripts/             restore.sh (the one restore script; a META disc
                       has a copy at its root), restore.bat (Windows)
                       and restore_auto.sh (automation only)
  tests/               tests against published test vectors
  docs/                the guides above
  vendored/            other people's source: sqlite and zstd
  bin/<arch>/          the prebuilt programs

WHAT IT RUNS ON

  Linux x86_64, aarch64 and armv7; Windows x86_64; macOS x86_64 and
  arm64.  The disc has the programs and their source, but no compiler,
  operating system or kernel.
