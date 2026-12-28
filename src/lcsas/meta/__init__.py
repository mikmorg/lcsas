"""Meta disc: the disc with the recovery tools, instructions and source.

A meta disc is burned alongside the data discs for each location,
providing everything needed to restore data without ANY system-installed
software — the only missing piece is the password.

Contents of a meta disc:
    START_HERE.txt      The one-page start
    restore.sh          The one restore driver (POSIX sh, from recovery/scripts/)
    restore.bat         The restore script for Windows
    DISC_CARE.txt       How to store and handle the discs
    VOLUME_INFO.txt     What this disc is, in plain text
    volume_info.json    Self-describing disc metadata
    combine_shares.py   The share-card combiner (Python)
    keyshare/           The Python package it imports
    python_reader.py    The tier-3 Python reader
    lcsas/          LCSAS source code
    recovery/       Recovery tools: tier-1 binaries, restore_auto.sh
                    (automation), docs (RESTORE.txt, RESTORE_WINDOWS.txt)
    tools/src/      The pinned dvdisaster source
    source/         The developer files: README.md, pyproject.toml, docs/
"""
