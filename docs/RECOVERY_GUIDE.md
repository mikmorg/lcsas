# LCSAS — Recovery Guide

> **Audience:** Anyone who has LCSAS backup discs and needs to get their
> files back.  Start here; this guide routes you to the right
> step-by-step walkthrough for your OS and situation.

> **The heir's step-by-step procedure is not repeated here.** It lives in one
> place: `recovery/docs/RESTORE.txt` (Linux and macOS) and
> `recovery/docs/RESTORE_WINDOWS.txt` (Windows). Both are on the META disc.
> In the repository they are
> [recovery/docs/RESTORE.txt](../recovery/docs/RESTORE.txt) and
> [recovery/docs/RESTORE_WINDOWS.txt](../recovery/docs/RESTORE_WINDOWS.txt).
> This guide covers which walkthrough fits your situation, troubleshooting,
> and disc-layout reference.

---

## Before You Start

You need **three things** to restore your files:

| What | Where to find it |
|------|------------------|
| **The backup discs** | A disc binder or case.  Look for discs labeled `LCSAS_*`. |
| **The encryption password** | A separate USB drive, paper printout, or password manager.  Check `START_HERE.txt` on any disc for hints left by the owner. |
| **A computer** | Linux, macOS, or Windows — see the route below. |

> **No password?**  Stop here.  The data **cannot** be restored
> without the password — by anyone, ever.  Search thoroughly before
> giving up: home safe, bank safe deposit box, attorney's office,
> shared password manager.

> **Password split into share cards?**  If `PASSWORD_INFO.txt` on your
> highest-numbered data disc says the password is split, gather the
> stated number of share cards
> (printed pages titled "SHARE CARD"; older cards say "KEY SHARE").
> The restore script asks for the cards itself when the disc marks the
> set's password as split: type the words of each card when it asks.
> If it asks for a password instead (an older disc), rebuild the
> password first with the combiner bundled on the META disc —
> `recovery/bin/<machine>/lcsas-shares card1.txt card2.txt`
> (`<machine>` is the folder under `recovery/bin/` for your computer,
> `x86_64-unknown-linux-musl` for most PCs; on Windows, run
> `lcsas-shares.exe`, see the Windows walkthrough).  If the binary
> won't run, the fallback is `python3 combine_shares.py card1.txt
> card2.txt` (Python 3.10 or newer).  With no META disc,
> `python3 combine_shares.py card1.txt card2.txt` on any data disc made
> since rc13 does the same.  Either prints the password — then continue
> below as normal.

---

## Which walkthrough should I follow?

Pick the row that matches your situation, then follow the linked doc.

| Your computer | Your starting state | Walkthrough |
|---|---|---|
| Linux (any distro) | You have the discs + the META disc + a working OS | [docs/guides/recovery-runbook.md](guides/recovery-runbook.md) |
| macOS (Intel or Apple Silicon) | You have the discs + the META disc + a working OS | [docs/workflows/restore-host-macos.md](workflows/restore-host-macos.md) |
| Windows | You have the discs + the META disc + a working OS | [docs/workflows/restore-windows.md](workflows/restore-windows.md) |
| No working OS | Lost the host machine entirely | [docs/workflows/restore-live-usb.md](workflows/restore-live-usb.md) (use another computer or a live-Linux USB — the discs are NOT bootable) |
| Any OS with Python | You only have one or two data discs (no META disc) | [docs/workflows/restore-disc-only.md](workflows/restore-disc-only.md) (tier-3 Python fallback) |
| Linux with LCSAS installed | Your archival machine is alive and just want files back | [docs/workflows/restore-host-linux.md](workflows/restore-host-linux.md) (`lcsas restore` — easy mode) |

If none of those fit your situation, see
[the WORKFLOWS matrix](WORKFLOWS.md) for the full list.

---

## The short version

Mount the newest META disc and run `restore.sh` from it. It asks you to
swap the META disc for your NEWEST data disc (the latest year in its label,
then the highest number), or, with a data disc already in, whether that disc
is the highest-numbered one you have; if that disc may be an older one, it asks what to
do (see "A WRONG OR MIXED-UP DISC" in `RESTORE.txt`). With discs kept at two
locations, the highest-numbered disc can be one of a location whose discs are
behind: see "WHICH DISC DO I START WITH?" there. Then it asks for the
backup set, the folder to restore into and the password (or the share
cards), and then for each further data disc it needs, by its label. The
exact commands, the questions it asks, and how to resume a
stopped restore are in `recovery/docs/RESTORE.txt` (Linux and macOS) and
`recovery/docs/RESTORE_WINDOWS.txt` (Windows). Follow those.

[recovery-runbook.md](guides/recovery-runbook.md) adds owner-side context
for Linux restores.

---

## Troubleshooting (OS-agnostic)

### "Permission denied" when running restore.sh

The disc may be mounted without execute permission:

```sh
# Option 1: invoke via sh (always works)
sh /mnt/restore.sh

# Option 2: remount with exec
sudo mount -o remount,exec /mnt
```

### "wrong password" or "unable to open key"

- Double-check you're using the correct password for the backup set you
  chose at the `Choose a backup set` prompt.
- If the archive has several backup sets, they may use different
  passwords.  Check `PASSWORD_INFO.txt` on your highest-numbered data
  disc for which password goes with which backup set.
- If you have the password in a file (e.g. on a USB drive), set
  `LCSAS_PASSWORD_FILE=/path/to/file` before launching `restore.sh` to skip
  the interactive prompt.

### "missing pack" or "incomplete data"

The script needs a disc that hasn't been inserted yet.  The disc-swap
prompt names the specific disc it wants:

```
Insert the right disc and press ENTER to retry.
```

Eject the current disc and insert the named one.  On Linux and macOS
the restore notices the disc once your computer has mounted it and
carries on by itself; if nothing happens within a few seconds (or on
Windows), press Enter.  Each disc it finds is named by its label
(`mounted the disc labelled <label> at <path>`), so a wrong disc
shows up straight away, followed by `still not found`.  If a disc is
damaged, check whether another disc with the same label is kept at
another location (the recommended practice is burning ≥2 discs with
each label and keeping them at separate locations; the catalog
records where each disc is).

### The bundled binary won't run on this system

The META disc ships per-target binaries
(see the original design RFC (historical) [`docs/history/CROSS_PLATFORM_META_RFC.md`](history/CROSS_PLATFORM_META_RFC.md)
for the supported matrix).  If none works on your CPU/OS, the
script automatically falls back to tier 3, the Python reader
(`python_reader.py`), which needs only Python 3.10+.

### Tier 3 (the Python reader) is very slow

With an OpenSSL on the computer (the `openssl` command, or the
library that comes with the bundled Windows Python), the Python
fallback restores photos and other data that does not compress at
about 8 MB/s and text at about 1 MB/s.  Without one it uses its
built-in AES: about 2 hours per GB.  The reader says which AES it
uses in one line at the start.  See `recovery/docs/TIERS.txt`,
"TIER 3: SPEED".  If you have a working system, prefer the C/Rust
tiers (the default).  See [restore-disc-only.md](workflows/restore-disc-only.md)
for the tier-3-only flow.

### Need a working Linux box?

See [Appendix A — Getting Linux](#appendix-a--getting-linux).

For more situations, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

---

## Appendix A — Getting Linux

If you don't have a Linux computer, the easiest path:

1. **Download Ubuntu Desktop** from <https://ubuntu.com/download/desktop>
2. **Create a bootable USB** using Rufus (Windows) or balenaEtcher (any OS)
3. **Boot from the USB** — you can "Try Ubuntu" without installing it
4. Open a terminal (Ctrl+Alt+T) and follow
   [recovery-runbook.md](guides/recovery-runbook.md)

Alternatively, use a virtual machine:

- **VirtualBox** (free): <https://www.virtualbox.org/>
- Create a new VM, give it 4 GB RAM, boot the Ubuntu ISO
- The VM has full access to your files and USB drives

> **For Apple Silicon Macs:** use UTM (<https://mac.getutm.app/>) for
> a Linux VM, or just follow
> [restore-host-macos.md](workflows/restore-host-macos.md) directly
> — the META disc ships native aarch64 macOS binaries.

---

## Appendix B — Disc Layout (Reference)

Every LCSAS data disc contains:

```
LCSAS_BD25_2026_0001.iso
├── START_HERE.txt           Read this first (plain English)
├── PASSWORD_INFO.txt        Which password unlocks which backup set
├── RESTORE_INSTRUCTIONS.txt How to restore, also with no META disc
├── CONFIG_SUMMARY.txt       Archive settings summary
├── DISC_CARE.txt            How to store discs safely
├── python_reader.py         Tier 3 Python reader (no dependencies)
├── combine_shares.py        Rebuilds a split password from share cards
│                            (Python 3.10 or newer; since rc13)
├── keyshare/                The Python code combine_shares.py uses
├── SHARE_FORMAT.md          The share-card format, for rebuilding by hand
├── VOLUME_INFO.txt          This disc's label and contents, in plain text
├── volume_info.json         Machine-readable disc identity
├── catalog.db               Disc catalog (SQLite): which disc holds each pack
├── data/                    Encrypted backup data
│   └── ab/abc123...         Pack files (named by pack ID)
└── metadata/
    ├── RETIRED_SETS.txt     The retired backup sets, by id, and the disc to
    │                        start each from (id|label|date|name lines)
    └── <id>/                One folder per backup set, named by its id
        ├── LCSAS_BACKUP_SET.txt   The backup set's name, and whether its
        │                    password is split
        ├── config
        ├── keys/
        ├── index/
        └── snapshots/
```

The **META disc** holds no catalog.  It contains:

```
LCSAS_META.iso
├── restore.sh               Start here (Linux, macOS).  Interactive restore script.
├── restore.bat              Start here (Windows).
├── VOLUME_INFO.txt          What this disc is and when it was built
├── metadata/<id>/           Every backup set's metadata, as of this disc
├── recovery/bin/<triple>/   Per-platform recovery binaries
├── recovery/docs/           On-disc reference (RESTORE.txt, TIERS.txt, …)
├── combine_shares.py        Rebuilds a split password from share cards
├── keyshare/                The Python code combine_shares.py uses
├── tools/src/               dvdisaster's source code, for a programmer
├── source/                  The developer files (README.md, pyproject.toml, docs/)
└── lcsas/                   Full LCSAS source code
```

The META disc ships binaries for six platforms (Linux
x86_64/aarch64/armv7 musl, macOS Intel + Apple Silicon, Windows
x86_64).  See the original design RFC (historical): [`docs/history/CROSS_PLATFORM_META_RFC.md`](history/CROSS_PLATFORM_META_RFC.md).

---

## Appendix C — Quick Reference Card

Print this and tape it to the inside of your disc binder:

```
┌─────────────────────────────────────────────────────────┐
│          LCSAS BACKUP DISC — QUICK RESTORE              │
│                                                         │
│  1. Find the encryption password                        │
│     (USB / paper / password manager — see               │
│      START_HERE.txt on the META disc)                   │
│                                                         │
│  2. Find the newest META disc (labeled "LCSAS_META")    │
│                                                         │
│  3. On a Linux computer, insert META and run:           │
│                                                         │
│     sh /media/$USER/LCSAS_META/restore.sh               │
│                                                         │
│     If the disc does not open by itself, type:          │
│     sudo mount /dev/sr0 /mnt                            │
│     sh /mnt/restore.sh                                  │
│                                                         │
│  4. When asked, swap META for the data disc with the    │
│     newest label (latest year, then highest number).    │
│                                                         │
│  5. Choose the backup set and the folder to restore     │
│     into (ENTER: ~/restored), then type its password.   │
│     When asked, eject + insert the named data disc,     │
│     press Enter.  Repeat per disc.                      │
│                                                         │
│  6. Files appear in the folder you chose.               │
│                                                         │
│  On macOS or Windows?  See RECOVERY_GUIDE.md "Which     │
│  walkthrough should I follow?" table.                   │
│                                                         │
│  No META disc?  See restore-disc-only.md (Python tier). │
│  No working OS?  See restore-live-usb.md (live USB).    │
│  Confused?  Take discs + password to any IT pro.        │
└─────────────────────────────────────────────────────────┘
```
