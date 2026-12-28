# Windows Restore Workflows

> **Single source for the steps:** the heir's step-by-step procedure is `recovery/docs/RESTORE.txt` (Linux and macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc. In the repository: [RESTORE.txt](../../recovery/docs/RESTORE.txt), [RESTORE_WINDOWS.txt](../../recovery/docs/RESTORE_WINDOWS.txt). This file is the maintainer companion: variant axes, expected outcomes, and the tests that validate the Windows path. If it differs from RESTORE_WINDOWS.txt, RESTORE_WINDOWS.txt wins.

This document covers restoring LCSAS-backed data on a Windows host. The
intended audience is the **non-technical heir** scenario: an heir
(anyone who is handed the discs with no preparation) who owns a Windows
laptop, has the password, but does not have Linux, WSL, admin
rights, developer tools, or any pre-existing LCSAS installation. The
recovery toolchain ships a prebuilt `lcsas-restore.exe` and a
`restore.bat` orchestrator on the META disc; the entire restore path
is "insert the META disc, double-click `restore.bat`, answer its
questions, swap discs when asked."

The heir-facing walkthrough is `recovery/docs/RESTORE_WINDOWS.txt` on
the META disc. This document is its companion for people who maintain
or check the Windows path: what `restore.bat` does, in order, and what
tests cover it.

Sibling docs:

- [`restore-host-linux.md`](restore-host-linux.md) – Linux host with the
  binaries on hand.
- [`restore-live-usb.md`](restore-live-usb.md) – a wiped machine:
  boot a live-Linux USB (no LCSAS disc is bootable).
- [`restore-disc-only.md`](restore-disc-only.md) – disc-only walkthrough
  ignoring host preinstall.

**References.** This document names `restore.bat`'s `REM -----` section
headings and its `:labels` (for example `:find_newest`) rather than line
numbers, which move with every change. `grep -n "^:find_newest"
recovery/scripts/restore.bat` finds one.

## Table of contents

1. [Common context](#common-context)
2. [The restore, step by step](#the-restore-step-by-step)
3. [Carrying on a restore that stopped](#carrying-on-a-restore-that-stopped)
4. [A run that does not relocate (`in-place\`)](#a-run-that-does-not-relocate-in-place)
5. [More than one optical drive](#more-than-one-optical-drive)
6. [Exit codes](#exit-codes)
7. [Manual Python fallback (not orchestrated by `restore.bat`)](#manual-python-fallback-not-orchestrated-by-restorebat)
8. [Path / drive-letter handling differences from Linux](#path--drive-letter-handling-differences-from-linux)
9. [Where restore.bat and restore.sh differ](#where-restorebat-and-restoresh-differ)
10. [Test coverage and gaps](#test-coverage-and-gaps)
11. [Consolidated source refs](#consolidated-source-refs)

## Common context

The Windows recovery stack is the file `recovery/scripts/restore.bat`
(also at the META disc's root) plus three prebuilt programs:
`lcsas-restore.exe` (tier 1), `lcsas-shares.exe` (the share card
combiner) and `lcsas-ecc.exe` (the disc repair tool for
`restore.bat --check-disc`). They live at
`recovery/bin/x86_64-windows/` in the **source tree** (build-host output
dir); the META disc builder bundles them onto the disc under the rust
target triple `recovery\bin\x86_64-pc-windows-gnu\`, next to the
upstream `rustic-static.exe` (tier 2). On-disc paths always use the
triple (see `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository for the design
rationale). Sizes in the source tree: `lcsas-restore.exe` about 1.4 MB,
`lcsas-shares.exe` and `lcsas-ecc.exe` about 0.1 MB each.

The orchestrator runs a two-tier cascade:

| Tier | What runs                                              | When on Windows |
|------|--------------------------------------------------------|-----------------|
| 1    | `bin\<triple>\lcsas-restore.exe`                       | Always first    |
| 2    | `bin\<triple>\rustic-static.exe` (cross-check)         | After a tier-1 failure, or with no `lcsas-restore.exe`: for a backup set whose folder holds its own `data\`, or (rc16, #1231) whose packs are all in one place already (below) |

A backup set read from the discs (the normal layout: `metadata\<id>\` on
each disc, packs in each disc's `data\`) has no `data\` in its folder.
`rustic-static.exe` cannot ask for discs, so for such a set a tier-1
failure is final: the script stops at `:tier1_stopped`, keeps the tools
folder and says how to carry on (#615). When `lcsas-restore.exe` is
missing (quarantined by antivirus, say), a set read from the discs stops
at once, under the banner and before the folder and the password
questions: `:tier1_missing` says the program is missing and may have
been removed by antivirus, points to `RESTORE_WINDOWS.txt` and exits 64,
as C5 ("never run tier 2 against a metadata-only set") wants (#631; up
to rc9 the check sat inside the tier-1 step and the script went to tier
2). A set with its own `data\` still goes to tier 2.

A `lcsas-restore.exe` that is there but does not start counts as missing
(#1219): `:t1_check` runs it with `--help` before the newest-disc
question, under the banner, and once more after the password (`T1_HERE`;
`T1_BAD` when it is there and does not start), twice with two seconds
between when the first try fails. `:tier1_missing` then says "is there
but does not start" and names antivirus, Smart App Control and a Windows
that cannot run it.

Since rc16 (#1231, the owner's "small junction version") both stops
give way to tier 2 when ONE place already holds every pack of the set's
pack list (`metadata\<id>\LCSAS_PACKS.txt`, first line exactly
`# lcsas-pack-list 1 complete=yes`, at least one pack; from the set's
folder, else a data disc in a drive; from a data disc only when that
disc's folder holds every snapshot of the set's folder, `:t2_covers`,
else the next drive's list is tried, `:t2_place_meta`):
the pack cache (`LCSAS_PACK_CACHE_DIR`, else `<tools>\pack-cache`, which
holds the discs tier 1 has read), or one data disc in a drive
(`:t2_place`; places are never mixed; the place found after tier 1 is
used as it is, and one found at the banner, before the folder and
password questions, is checked again, every pack, and looked for again
when it no longer holds them). `:t2_build` copies
`config`, `keys\` and `index\` from the list's folder and `snapshots\`
from the set's folder (so rustic restores the snapshot the run named)
into `<tools>\tier2-repo\<id>\` and makes `data\` there a junction
(`mklink /J`, no admin) to that place's `data\`, after checking, before
anything is made, that the longest path in it (a snapshot's,
`T2_DIR\snapshots\<64>`) is under 260 characters, and after the copies
that a snapshot file and an index file are there, not only their
folders (`xcopy /i` makes those whatever happens); `rustic-static.exe` restores
from it with `--no-cache`. Ctrl-C in tier 1 (-1073741510) never starts
tier 2: it is `:tier1_stopped`, as restore.sh's 130. No pack
is copied and no disc is asked for, so a set spread over several discs
with no full pack cache has no tier 2 on Windows, and `:t2_say_why` says
so. The junction is removed by `:t2_clear` (plain `rmdir`, then the
copied items by name; never `rmdir /s` on `tier2-repo` or a set folder in
it) after tier 2 runs, at the start of every run and before the tools
folder goes (both `<tools>\tier2-repo` and `<tools>\in-place\tier2-repo`,
whatever kind of run this is); while either is still there no `.done` is
written and `in-place\` stays. When tier 2 fails too after tier 1
failed, the stop is tier 1's, with tier 1's code. With no
`lcsas-restore.exe`, a tier 2 that does not restore the set (or a set
that cannot be put together for it) ends in `:tier1_missing`, exit 64,
saying `rustic-static.exe` was tried (`T2_RAN`) or could not be run, with
the reason (`T2_TRIED` alone), never in "no working
recovery method"; `--list-snapshots` with no `lcsas-restore.exe` goes to
`:tier1_missing` before `:t2_place`. There is no tier 3 in the .bat:
the Python reader ships on the disc, but `restore.bat` does not launch
it (it would need a Python install the host may not have); heirs who
need it run `python_reader.py` by hand (see
[Manual Python fallback](#manual-python-fallback-not-orchestrated-by-restorebat)).

**Split passwords:** when a backup set's `LCSAS_BACKUP_SET.txt` (in its
`metadata\<id>\` folder) says `split=K-of-N`, `restore.bat` asks for K
share cards itself and rebuilds the password with
`bin\x86_64-pc-windows-gnu\lcsas-shares.exe` (`:shares_ask`, #607).
When only `PASSWORD_INFO.txt` says the password is split (an older
disc, or a split that was never recorded), the heir rebuilds it first
by hand; the .bat prints that hint at the password prompt. See
`recovery/docs/RESTORE_WINDOWS.txt` ("SHARE CARDS (SPLIT PASSWORDS)"),
[`docs/SHARE_FORMAT.md`](../SHARE_FORMAT.md), and
[`docs/guides/recovery-runbook.md`](../guides/recovery-runbook.md).

Architecture detection (section "Detect target (arch + OS)") maps
`PROCESSOR_ARCHITECTURE` (`AMD64`/`x86`/`ARM64`) and
`PROCESSOR_ARCHITEW6432` to the `x86_64-pc-windows-gnu` target triple
(Windows 11 on ARM runs x86-64 programs itself, #1219; where they do not
start, `:t1_check` says so), and `LCSAS_PLATFORM` overrides the
choice. The triple is known before the relocation, which copies only
that triple's programs. The binary itself is the C codebase with the
Win32/POSIX shim `recovery/src/lcsas-restore/posix_compat.h` papering
over `mkdir`, `lseek` (to `_lseeki64` for 64-bit pack offsets),
`symlink` (stubbed to `-1`/`EPERM`), `chmod` (no-op), and `fsync`
(`_commit`).

Windows version floor is **Windows 10 1709 / October 2017** (or Windows
7 SP1 / 8 / 8.1 with KB2999226), because UCRT
(`api-ms-win-crt-*.dll`) is a load-time dependency
(`recovery/docs/RESTORE_WINDOWS.txt`, "WHY 1709?";
`docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository, target platforms).

## The restore, step by step

**Purpose:** Restore files on a Windows 10/11 machine from the META disc
and the data discs, with **one** optical drive (the usual cheap-laptop
layout) or several.

**Prerequisites:**

- Windows 10 build 1709 or later, or Windows 11 (any build), 64-bit.
  On an ARM computer Windows 11 (untested; no aarch64 Windows binary
  ships).
- A USB optical drive (or built-in) that reads the disc format the
  archive was burned to.
- The META disc plus the data discs.
- The password, or enough of the set's share cards.
- No admin rights, no installer, no toolchain.
- Free space on the drive that holds `%LOCALAPPDATA%` (usually C:) for
  the tools folder: about 25 MB for the programs and the backup sets'
  metadata, plus the pack cache, which grows to about the size of the
  backup set (and, with room to spare, of the data discs read, #1219). `restore.bat` checks the space before the password
  (#660): the folder and the pack cache each need about the chosen
  set's size (from the catalog, through `--list-pending-packs
  --repo-id`, #798; the whole archive's when the catalog does not know
  the set's folder name), so one drive that holds both needs twice
  that. When a drive is short it gives the numbers and, as the size is
  an estimate, asks `Carry on anyway? [y/N]`: `y` goes on, anything
  else stops. `LCSAS_SKIP_SPACE_CHECK=1` skips
  the check; `RESTORE_WINDOWS.txt` ("RESTORE FOLDER NOTES")
  explains it, and "HOW LONG AND HOW MUCH SPACE" there says how to put
  the pack cache on another drive.

**Steps:**

1. Insert the newest META disc (labelled `LCSAS_META`; if it fails, use
   the META disc burned closest in date to the data discs). Put it in the
   drive you will use for the data discs. `restore.bat` passes tier 1
   only the drives that hold a disc when it starts (`if exist X:\` is
   false for an empty drive); tier 1 itself also looks at the root of
   every optical drive each time it looks for a disc, so an empty
   second drive is still found.
   Optionally check the script and binary with `certutil -hashfile`
   against `recovery\MANIFEST.sha256` (`RESTORE_WINDOWS.txt`, "CHECK THE
   BINARY BEFORE RUNNING IT").
2. Double-click `restore.bat` in File Explorer (or run it from CMD /
   PowerShell). If SmartScreen says "Windows protected your PC," click
   **More info → Run anyway**. The tools are unsigned on purpose:
   Authenticode certificates expire on a 1-3 year cycle.
3. **QuickEdit warning** (section "A click in this window pauses the
   restore", #613). The first lines say that a click in the window
   selects text and pauses the restore (the window title then starts
   with "Select"), and that Esc or a right-click carries on. The script
   does not change the console's settings. The relocated copy does not
   say it again.
4. **The tools folder** (section "The tools folder", #609). `TOOLS` is
   `%LOCALAPPDATA%\lcsas-tools` (or `LCSAS_TOOLS_DIR`). Because the
   folder is deleted at the end, the script uses only a folder that is
   absent, empty, or holds `.lcsas-tools`, the marker it writes there
   first (`:claim_tools`). Any other folder, and a whole drive such as
   `E:\`, is refused with exit 1 before anything in it changes
   (`:tools_taken`). Only the copy that runs from `TOOLS` (relocated, or
   `--resume`) and `--check-disc` skip this check.
5. **The copy off the disc** (section "Single-drive guard: copy the
   tools off the disc"). The script tries to write a probe file next to
   itself, with its error output sent to nul, so a read-only disc
   prints nothing (up to rc5 every start printed "Access is denied.",
   #611). If the probe can be written (a writable copy) or
   `LCSAS_NO_RELOCATE=1`, it does not relocate (see
   [`in-place\`](#a-run-that-does-not-relocate-in-place)). Otherwise:
   - It finds the recovery root on the disc for both places the script
     lives (`..` from `recovery\scripts\restore.bat`, `recovery\` from
     the disc-root `restore.bat`, #531) and the disc's `metadata\`.
   - **Reuse.** When `TOOLS` already holds a whole copy whose
     `restore.bat` is byte-identical to this one (`fc /b`) and whose
     `archive.txt` matches this META disc's `volume_info.json`
     `created_at` (`:archive_id`), it says `using the recovery files
     already copied to ...`, adds only the META disc's sets the copy
     lacks, and relaunches.
   - **Fresh copy** (`:tools_fresh`). Otherwise it removes what an
     earlier copy left, by name, keeping `pack-cache\` only when that
     copy's `lcsas-restore.exe` is byte-identical to the disc's. It
     writes `.lcsas-tools` first, then copies, naming each file on
     screen (`:copy_one`, #612): the three programs of
     `bin\<triple>\` and `rustic-static.exe` (since rc16, #1231: tier 2
     may read a set from the pack cache or a data disc; `:copy_spare`
     copies it under a `.part` name and renames it only when its size is
     the disc's and `ren` succeeds, and a failed copy never makes the copy
     as a whole bad);
     `docs\RESTORE_WINDOWS.txt`; each
     `metadata\<id>\` (`xcopy`); a `catalog.db` beside `bin\` if there
     is one; `archive.txt`; and `restore.bat` last, so a copy cut short
     is never taken for a whole one. That is about 25 MB (rustic-static.exe
     about 20 of it). Up to rc5 the
     relocation copied the whole `recovery\bin` with `robocopy` or
     `xcopy`, 744 MB and 17,063 files for six kinds of computer, with
     nothing on screen, into a random `%TEMP%` folder that every run
     deleted. The copy now uses `copy` and `xcopy` only: wine runs them,
     so the local tests check it.
   - A copy with no `.exe` in it, or one that failed (a copy that
     errors, or comes out a different size), is removed, and the script
     stays on the disc: `could not copy the recovery programs to ... --
     staying on disc.` The restore still works, but the disc cannot
     come out until it has finished.
   - It prints `copied recovery files to <TOOLS>` and `The META disc
     can come out of the drive now.`
   - **The relaunch line** (`:relaunch`) ends the copy on the disc with
     `(goto) 2>nul`, `cd`s to `%SystemDrive%\`, sets `LCSAS_RELOCATED`
     to the disc's drive letter (e.g. `D:\`) and `call`s the copy in
     `TOOLS` with the same arguments. Nothing is read from the disc
     after that. When the copy returns, the same line deletes `TOOLS`
     only when both `.done` and `.lcsas-tools` are in it (the copy
     writes `.done` after a restore that finished), and hands back the
     copy's exit code with `cmd /c exit` (#532, #545). The relocated
     copy takes `LCSAS_RELOCATED` into its own `setlocal` scope and out
     of the caller's environment. The full path of the file given with
     `--password-file` goes over the same way, in
     `LCSAS_PASSWORD_FILE_ARG` (#1219): the copy runs from
     `%SystemDrive%\`, where a name without its folder is another file.
     The script also sets `NoDefaultCurrentDirectoryInExePath` in its own
     scope, so `cmd` never runs a `findstr.bat` or the like from the
     folder it was started in (#1226).
6. **The newest data disc** (section "The newest data disc", #605; C2).
   The META disc's copy of each backup set is as old as the META disc,
   and with one drive no data disc is in at the start. So, run from a
   META disc (relocated, or with no `Label:` line in `VOLUME_INFO.txt`
   and `recovery\scripts\restore.bat` at the root) with no data disc in
   any drive, the script asks:

   ```
   Take the META disc out and put in your NEWEST data disc: the
   highest-numbered one you have.  It knows every backup set.  File
   Explorer shows only the first 16 characters of the label; the full
   label is printed on the disc.
   With discs from two locations, the other location's highest-numbered
   disc may list a newer backup: see "THE NEWEST DATA DISC FIRST" in
   RESTORE_WINDOWS.txt.

   Press ENTER when it is in; S then ENTER to skip (use the copies
   on the META disc); Q then ENTER to quit.
   Newest data disc:
   ```

   Not relocated, it begins `Put your NEWEST data disc in the drive`, as
   restore.sh does then (#1227): a writable copy of the META disc has no
   disc to take out, and with `LCSAS_NO_RELOCATE=1` on the disc itself
   the META disc must stay in.

   The `With discs from two locations` sentence (`:say_two_locations`,
   #1313) is printed once before the next question too: label numbers
   run across the locations, and a disc lists only the backups its own
   location's discs hold in full (#1292), so the highest-numbered disc
   can be one of a location that is behind.

   With a labelled data disc already in (rc14 Q7a, Q10; `:newest_in`)
   it names the newest of the discs in and asks:

   ```
   The disc in the drive is LCSAS_CD700_2026_0003.
   Use the highest-numbered disc you have: it knows every backup set.
   If LCSAS_CD700_2026_0003 is the highest, press ENTER.
   Otherwise put in the higher one, then press ENTER.
   Newest data disc:
   ```

   - `:find_newest` / `:consider_disc` look at D: to Z:. A data disc is
     one with `data\`, or with `volume_info.json` and no
     `recovery\scripts\restore.bat`. `:read_label` takes the label from
     the `  Label:` line of its `VOLUME_INFO.txt` (else
     `volume_info.json` `"label"`), never the drive's own name, which
     Joliet cuts to 16 characters, the same for every CD of a year.
     `:label_ok` keeps a label only when it holds nothing but
     `A-Z a-z 0-9 _`. `:parse_label` reads the year and number from the
     right; ties keep the lower drive letter.
   - On ENTER it prints `[lcsas-restore] newest data disc: <label> in
     drive D:`, or says no data disc is in yet, or that the disc has no
     LCSAS label, and asks again. `S` skips, `Q` stops with exit 65
     (`:newest_quit`). cmd cannot tell an empty answer from the end of
     the input, so after five tries it goes on with the META copies.
   - At the question with a data disc in, ENTER with the same disc in
     keeps it; a disc no lower than the highest shown so far is taken;
     a lower-numbered one is said (`<label> is lower-numbered than
     <label>.`) and the question is asked again about it. The third
     ENTER goes on with the disc that is in (with none, the META
     copies). `Q` stops with exit 65. Read from a pipe or a file, the
     first empty answer keeps the disc that is in (up to rc13 the
     newest of the discs in was taken with no question).
     `LCSAS_NEWEST_DISC_PROMPT=0` skips the step (the discs in are
     used), a resumed run (`--resume`) skips it, and a run that stayed
     on the disc asks only with a data disc in another drive. With no
     labelled data disc in, the box is shown only when
     `lcsas-restore.exe` or `rustic-static.exe` is in `bin\<arch>\`:
     `rustic-static.exe` alone counts, as since rc16 it restores a set
     whose packs are all on one data disc in a drive (`:t2_place`; #631,
     #1274), but not for `--list-snapshots`, which only
     `lcsas-restore.exe` does. With a labelled data disc in (or any data
     disc in, for a run that stayed on the disc), `:newest_in` asks only
     with `lcsas-restore.exe`: tier 2 reads from one place and asks for
     no disc, so the disc in is kept (#1274). Without the question, a
     set read from the discs that no place holds stops with 64 at the
     banner.
   - `:merge_newest` / `:merge_set` then bring the tools folder's
     `metadata\` up to date: for each set on that disc, its
     `snapshots\` and `index\` come from that disc only, its `keys\` are
     the union of both copies, and its `LCSAS_BACKUP_SET.txt` and `config`
     come along. Each set's new copy is built in `metadata-new\` and
     swapped in whole; a disc that cannot be read leaves the old copy as
     it was. A set only on the META disc keeps its META copy. Never a
     union of `index\` or `snapshots\`. The disc's label goes into
     `merged-from.txt`; a later run never merges an older disc over it.
   - `:take_retired` (#1218): when that disc's `RETIRED_SETS.txt` names a
     set the META disc holds, the set was retired after the META disc was
     built. The list is kept as `retired-from-disc.txt` beside the META
     disc's, and `:retired_line` reads both.
7. **The backup set** (section "Find the restic repository",
   `:choose_set`, #606). Candidates are folders with `keys\` and
   `index\`: legacy layouts first, then the merged copy, then this
   disc's `metadata\`, then `D:\metadata\` to `Z:\metadata\`; the first
   copy of each id wins. With more than one, the menu shows each set's
   `name_cmd` from its `LCSAS_BACKUP_SET.txt` (`:read_marker`; only when the
   marker's `id=` is the folder name; a set with no marker shows its id)
   and its split:

   ```
   This archive contains more than one backup set:
      [1] documents
      [2] photos (password split: any 2 of 3 share cards)

   Type the number of the one to restore, or Q then ENTER to quit.
   Which one do you want to restore? [1]:
   ```

   It takes a number.  ENTER takes the one in brackets: the first set not
   restored in this run (`PICK_DEF`). `Q` stops with exit 65
   (`:menu_quit`). `LCSAS_BACKUP_SET` picks a set without the menu, by its
   id or `name_cmd` (`:match_set`), else by its `name=` line
   (`:match_name`, case-blind); no match exits 1 with the list.

   **A disc that lists no backup of the set** (`:empty_list`, #1313).
   When the chosen set's `snapshots\` holds no file, and that copy is
   on a labelled data disc or was read from one (`<id>.from.txt` beside
   it), the script says so before the folder question and asks for
   another data disc:

   ```
   The data disc labelled LCSAS_CD700_2026_0007 lists no backup of 'photos'.
   When it was made, the discs kept at its location did not hold a
   whole backup of this backup set.  Another data disc may list one.

   Take it out and put in another data disc: the highest-numbered one
   kept at another location or, failing that, a lower-numbered one.
   ENTER: another disc is in: look at it.
   Q then ENTER: quit.
   ENTER or Q:
   ```

   The newest labelled data disc in a drive that lists a backup of the
   set (`:find_listing`) is used: the tools folder's copy is made again
   from it (`:merge_set`), else the set's folder on the disc is `REPO`.
   With such a disc in another drive already, nothing is asked. Else
   ENTER looks again; the newest disc in then (`:find_newest`), when it
   lists none either, is named in its turn. `Q` stops with exit 65 (`:menu_quit`; after a set
   was restored it ends the run with 0). The third empty answer in a
   row with the same disc still in, or the fifth with no data disc in,
   ends the run with exit 1 and nothing restored (`:empty_fail`). Not
   asked for `--snapshot ID`, for `--list-snapshots`, by a resumed run,
   for the META disc's own copy, or with neither `lcsas-restore.exe`
   nor `rustic-static.exe`.
8. **The folder** (section "Ask for target directory", `:ask_target`).
   `Type a folder, or ENTER for the one in brackets; Q then ENTER
   quits.` then `Restore to which folder? [<default>]:`. The default is
   `%USERPROFILE%\Documents\restored`. Quotes typed around the folder
   and trailing backslashes are dropped (a `\` before the closing quote
   would swallow the rest of tier 1's command line, #615). A whole
   drive (`E:\`) is refused and asked again; so is a folder without a
   drive letter or a `\\` prefix. `Q` stops with exit 65
   (`:target_quit`). A resumed run takes the folder from `resume.cfg`.
9. **The non-empty-folder guard** (section "Non-empty-target guard",
   UX-07). A folder that holds files and no `.lcsas-restore-marker`
   gets a warning; anything but `YES` stops with exit 65.
   `LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER=1` skips it. The marker is written
   empty (`restore.sh`'s names the sets restored there).
10. **The pack cache and the catalog copy** (section "Pack cache and
    the local copy of the catalog", #610). The pack cache is
    `TOOLS\pack-cache` unless `LCSAS_PACK_CACHE_DIR` names another
    folder; the script makes it and checks it exists (tier 1 can only
    make the last folder of the path). Tier 1 copies a data disc into
    it the first time it sees the disc, so each disc goes in about
    once. The catalog tier 1 gets is a copy, `TOOLS\catalog.db`, never
    a file on a disc (tier 1 keeps it open, which would hold the disc in
    the drive). It is copied from the newest data disc found in step 6;
    else, when carrying on or when `merged-from.txt` exists, the copy
    already in `TOOLS` is kept; else the last `catalog.db` found on D:
    to Z:.
11. **The drives tier 1 searches** (section "Where tier 1 looks for
    discs", #604). `DISC_LETTERS` is the META disc's own letter
    (`LCSAS_RELOCATED`) always, the letters a resumed run saved, and
    every other letter that holds a data disc at launch. Each goes to
    tier 1 as `--pack-search X:\`, and as `--mount-parent X:\` too once
    the pack cache folder exists (without a cache, tier 1 would open a
    disc's `catalog.db` in place). The META letter also goes as
    `--meta-disc X:\`, the very same string, so tier 1 skips it only
    while the META disc is in it. All `X:\` arguments are unquoted, so
    a `\"` cannot swallow the command line. The script prints
    `[lcsas-restore] drives searched for discs: D:\ ...`. Up to rc5 the
    META letter was left out, so a one-drive restore could never find a
    data disc (#604). `LCSAS_INTERACTIVE=on|off|auto` is passed as
    `--interactive`.
12. **`resume.cfg` and the launcher** (section "How to carry on if the
    restore stops", `:save_resume`; relocated runs only). Before the
    password is asked, the script writes `TOOLS\resume.cfg` (the set's
    id, the target folder, the META letter and the drive letters;
    never the password), reads it back, and writes `TOOLS\Resume LCSAS
    restore.bat`, with a copy on the Desktop (the folder Explorer has
    in HKCU `Shell Folders`, else, or when that folder is not there,
    `%USERPROFILE%\Desktop`). `cmd` writes and reads both files in the
    active code page, so the launcher's first command sets the page they
    were written in (`CP_NOW`), and the usual tools folder is written as
    `%LOCALAPPDATA%\lcsas-tools`; another tools folder is read back
    too, and no launcher is offered when it does not come back the same
    (#1062, #1226).
13. **The password** (section "The password", #607, #608). It reaches
    the programs in a file in `%TEMP%` (`lcsas-pw-*.txt`), deleted on
    every way out; the first pass also deletes any `lcsas-pw-*.txt` and
    `lcsas-shares-*` a closed window left. The source is the first of
    `LCSAS_PASSWORD_FILE` (copied byte for byte with `copy /b`),
    `LCSAS_PASSWORD`, `LCSAS_SHARES_DIR`, the share cards
    (when the marker says the set is split), and the keyboard. The
    script says once that a typed password is visible; once a typed one
    (or typed share cards) is accepted, `:clear_typed` runs `cls` and
    `doskey /reinstall` and says again what is restored, and each warning
    that still holds: the META disc must stay in, no pack cache, disc
    prompts without labels, a crash at the password check (#1226). Before tier 1
    starts, `lcsas-restore.exe --list-snapshots` tries it
    (`:pw_check`): exit 77 means a key rejected it, and the script says
    `That password is wrong: it does not open the backup set <name>.`
    and asks again. A wrong or unreadable preset falls back to the
    keyboard, as in restore.sh when a person is there. An empty answer asks again; `Q`, or the third empty
    answer in a row, ends with exit 77 (`:pw_gave_up`).
    - **Share cards** (`:shares_ask`): `The password for <name> is
      split into N share cards; you need any K of them (Split ID
      NNNNN).`, then for each card `Share cards typed so far: i of
      the K needed.` / `Type the words of any share card you have not
      typed yet, on one line,` / `then ENTER (or Q to quit).` and
      `Words of the card:` (no card is asked for by a number, #1002).
      Each card goes in its own file in a new
      `%TEMP%\lcsas-shares-*` folder and is checked alone with
      `lcsas-shares.exe <file>`: exit 3 names the mistyped word and
      asks for that card again; any code but 0, 1 and 3 means the
      combiner does not work here (`:keyshare_broken`): the script asks
      for the password, and says to quit, rebuild it into a file and
      start again with `--password-file` (`:say_rebuild`). Then the K
      cards are combined; cards that do not fit together are asked for again. `P` types
      the rebuilt password instead.
    - **`LCSAS_SHARES_DIR`**: every file in the folder is a card (more
      than K is fine). A file with a mistake (exit 3) is named and left
      out, and the others are combined (`:shares_dir_one`, #627); when
      they do not rebuild the password the script falls back to the
      keyboard. A file that does not copy (its name has letters the
      window's code page lacks) is named and left out too
      (`:shares_dir_unread`, #1062).
14. **Tier 1** (section "Tier 1: prebuilt lcsas-restore.exe"). It runs
    `lcsas-restore.exe --repo ... --password-file ... --restore-folder ...
    --snapshot latest` with the arguments of steps 10-11. Its disc box
    reads, for example:

    ```
    +----------------------------------------------------------+
    | A disc is required for the next file.                    |
    | It is on any disc labelled:                              |
    |   LCSAS_CD700_2026_0001                                  |
    |                                                          |
    | Currently searching:                                     |
    |   D:\                                                    |
    |                                                          |
    | Insert the right disc and press ENTER to retry.          |
    | If you do not have it: type 's' then ENTER.  The files   |
    | that need it are skipped and listed at the end.          |
    | Type 'q' then ENTER to stop for now.                     |
    +----------------------------------------------------------+
    ```

    With no catalog yet the second line is `(no disc catalog yet:
    insert your newest data disc)`. The three "Single-drive restore"
    lines show only while the META disc is still in its drive. On
    Windows the box always waits for ENTER. Exit codes:
    - 0: `:restore_done`.
    - 4 (finished, some items not restored): `:restore_partial`, then
      the questions of a finished set and exit 4; with a "pack not
      found" row, `:restore_discs_missing`, and the tools folder stays.
      Both ends point to "ITEMS NOT RESTORED" in `RESTORE_WINDOWS.txt` and
      say where that guide is (#1219).
    - 77 (wrong password): the "could not decrypt the backup set" box,
      then exit 77 from top level (`:wrong_password`; an `exit /b`
      inside a bracketed block does not reach `cmd /c`, #384).
    - 75 (`q` at the disc box), 74 (the disk is full) and any other
      exit for a set with no `data\` (that other exit goes to tier 2
      instead when one place holds all of the set's packs, rc16,
      #1231): `:tier1_stopped` prints `The
      restore stopped before it finished (code N).`, where the files
      are, and how to carry on, then exits with that code (tier 1's 2
      as 1). The tools folder stays. For 74 it also names the pack
      cache as something to delete, when that is on the restore
      folder's drive (#1219).
    - any other exit for a set with its own `data\`: tier 2.
15. **Another set** (section "The restore has finished"). After
    `Restore complete.  Files restored to: <folder>`, an archive with
    more than one set asks `Restore another backup set from these
    discs? [y/N]:` (unless `LCSAS_ANOTHER_SET=0`). `y` goes back to the
    menu (step 7) with the tools folder, the pack cache and the catalog
    copy as they are; the next folder defaults to the first set's
    folder with `-<name>` (`Documents\restored-<name>` after the default,
    #1008). `Q` at the menu or the folder question
    in that pass ends the run with 0.
16. **The end** (`:all_done`). The pack cache goes if this run chose
    it, and the Desktop launcher goes. Relocated, the copy writes `.done`
    and the relaunch line (step 5) or the launcher deletes `TOOLS` once
    the copy has returned. Exit 0, or 4 after a restore that finished
    without some items (`:restore_partial`).

**Expected outcome:** Files materialise under
`%USERPROFILE%\Documents\restored` (or the chosen folder), byte-equal
to the original snapshot. The `%TEMP%` password file is deleted on
every exit path. The tools folder is gone after exit 0. After exit 4 it
stays only when a data disc was not there ("pack not found" in
`RESTORE_FAILURES.txt`). After any other exit it stays.

## Carrying on a restore that stopped

**Purpose:** Finish a restore that stopped (`q` at a disc box, a window
closed, the computer restarted) without the META disc and without
copying anything again (#609). Up to rc5 the copy went into a random
`%TEMP%` folder that every run deleted, so carrying on meant the META
disc and the whole copy again.

**Steps:**

1. Double-click `Resume LCSAS restore.bat` on the Desktop (or in the
   tools folder). It exists once the folder question (step 8) was
   answered on a relocated run.
2. The launcher sets the code page of the stopped run, ends its own
   batch with `(goto)`, `cd`s to `%SystemDrive%\` and runs
   `TOOLS\recovery\scripts\restore.bat --resume`.
3. `--resume` reads `resume.cfg` (`:read_resume`): the set, the target
   folder, the META letter (as `LCSAS_RELOCATED`) and the saved drive
   letters, which are searched even when empty now. It skips the
   newest-disc step (the same snapshot as before the stop), keeps
   `TOOLS\catalog.db`, and asks only for the password, or for the
   share cards again when the set's password is split.
4. Tier 1 skips every file that is already complete (#92), and the
   pack cache keeps the discs already read.
5. After exit 0, or 4 with no "pack not found" row, the launcher deletes
   itself and `TOOLS` (when `.done`
   and `.lcsas-tools` are there).

Running `restore.bat` from the META disc again works too: it asks the
questions again and reuses the tools folder (step 5).

## A run that does not relocate (`in-place\`)

A run that does not relocate (`LCSAS_NO_RELOCATE=1`, a writable copy of
the META disc such as a USB stick, or the script staying on the disc
after a failed copy) still needs a pack cache, a catalog copy and,
after the newest-disc step, a merged `metadata\`. It keeps them in
`TOOLS\in-place\` (section "A run that does not relocate"), never in
`TOOLS` itself, so a stopped restore waiting in `TOOLS` for its
launcher is left as it is. `in-place\` is removed after exit 0 (or 4,
as above), and `TOOLS` too if nothing else remains (`:all_done_in_place`). Such runs
write no `resume.cfg` and no launcher; to carry on, run `restore.bat`
again and choose the same folder.

## More than one optical drive

With data discs in other drives at launch, step 6 asks nothing and
merges the newest of them; step 11 passes every such letter to tier 1,
so the restore may need no swap at all. The META disc's letter is
passed too, and searched once the META disc is out.

## Exit codes

| Code | Meaning |
|------|---------|
| 0  | The restore finished: every backup set the reader chose. |
| 1  | A failure: unsupported processor, a tools folder that is not the restore's own, no backup set found, `LCSAS_BACKUP_SET` matches nothing, a data disc that lists no backup of the set with no other disc put in, the target cannot be made, or no tier works. The message says which. |
| 2  | `--snapshot` without an ID, or with something that is not one; `--backup-set` or `--restore-folder` without a value; a flag or environment variable that was renamed (the message names the new one). |
| 3  | `--check-disc` only: no image, no `lcsas-ecc.exe`, or a read error. |
| 4  | The restore finished, but some items could not be restored: they are listed in `RESTORE_FAILURES.txt` in the restore folder. |
| 5  | `--check-disc` only: no ECC data `lcsas-ecc` can use (no RS03 layer, or one too damaged to trust); the image is unchanged. |
| 64 | `lcsas-restore.exe` is missing, or does not start, so a set with no `data\` cannot be read from the discs. |
| 65 | The reader typed Q at a question `restore.bat` asked (the newest data disc, the backup set, another data disc for one that lists no backup of the set, the folder), or did not type YES at the non-empty-folder warning. |
| 74 | The disk is full. Free some space, then carry on with the launcher. |
| 75 | The reader typed q at tier 1's disc box. Carry on with the launcher. |
| 77 | Wrong password, or Q (or three empty answers) at the password or a share card. |
| other | The code tier 1 stopped with, for a set read from the discs. |

`restore.bat --check-disc IMAGE` has its own codes: 0 (no damage, or
repaired), 1 (damage left, by request, or past what the parity can
repair or the CRCs can check; every position `lcsas-ecc.exe` could
repair and check is written into the image, perhaps none, #1188), 3 (no
image, a drive or folder named instead of one, no `lcsas-ecc.exe`, a
read error, or a repair `lcsas-ecc.exe` refused to write) and 5 (no
RS03 layer: `lcsas-ecc.exe verify` exits 2 for that, which `restore.bat`
reports as 5, #887).

## Manual Python fallback (not orchestrated by `restore.bat`)

**Purpose:** Restore when both `lcsas-restore.exe` (Tier 1) and the
vendored `rustic-static.exe` (Tier 2) are unavailable on the host —
e.g. older Windows missing UCRT, antivirus quarantine, or broken
.exe bits. The META disc carries a Python for Windows, so nothing needs
installing, unless that Python does not start either.

The Python reader (`python_reader.py`) still ships on every META
disc, but `restore.bat` does not launch it. The heir invokes the
Python path explicitly when they need it.

**Prerequisites:**

- Any Windows that runs Python 3.10 or newer, which rules out
  Windows 7 and older (`recovery/docs/RESTORE_WINDOWS.txt`).
- The Python on the META disc,
  `recovery\bin\x86_64-pc-windows-gnu\python\python.exe` (CPython
  3.12). It needs the UCRT (the `api-ms-win-crt-*.dll` files) and is not
  signed. On a Windows without the UCRT, or with Smart App Control on,
  install Python 3 from python.org instead, ticking "Add Python to
  PATH" in the installer.
- `python_reader.py` on the META disc (it is bundled by the
  META disc builder; see `meta/`).

**Steps:**

1. Open a Command Prompt. With the META disc in D:, copy its Python and
   the reader to this computer, so that both stay when the discs are
   swapped:

   ```
   mkdir C:\lcsas-python
   xcopy /e /i D:\recovery\bin\x86_64-pc-windows-gnu\python C:\lcsas-python
   copy D:\python_reader.py C:\lcsas-python
   ```

2. See that it starts: `C:\lcsas-python\python.exe --version`. If not,
   install Python from python.org and type `python` for that path below.

3. Put the password in a file (the script only reads it via
   `--password-file`; it never asks for it interactively), then
   invoke the Python reader directly. `--repo`,
   `--password-file` and `--restore-folder` are all required flags; there
   are no positional arguments:

   ```
   C:\lcsas-python\python.exe C:\lcsas-python\python_reader.py ^
       --repo C:\lcsas-set\<id> ^
       --password-file C:\path\to\pw.txt ^
       --restore-folder C:\Users\me\restored ^
       --mount-point E:\
   ```

   `C:\lcsas-set\<id>` is a copy of the set's `metadata\<id>\` folder
   (the directory containing `keys\` and `index\`), taken from the
   newest data disc, which has the newest snapshots:
   `xcopy /e /i E:\metadata\<id> C:\lcsas-set\<id>`. The `name=` line of
   each folder's `LCSAS_BACKUP_SET.txt` says which set it is:
   `findstr /s /b /c:"name=" E:\metadata\LCSAS_BACKUP_SET.txt`. A copy on
   C: stays readable while the discs are swapped (RESTORE_WINDOWS.txt,
   "MANUAL PYTHON RESTORE", STEP 4). Pack data lives on the
   data discs: add one `--mount-point <letter>:\` per inserted data
   disc — the disc-swap pause re-scans the mount points after a swap.
   Use `--snapshot <id>` to pick a specific snapshot (default:
   latest), or `--list-snapshots` to enumerate them.  See
   `C:\lcsas-python\python.exe C:\lcsas-python\python_reader.py --help`
   for the full flag surface.

4. The `restore.bat` orchestrator is **not** involved in this path.
   If you have already double-clicked `restore.bat` and watched it
   exit with "no working recovery method on this system", the
   manual Python invocation above is the documented next step.

**Expected outcome:** Files restored via the Python reader (pure-Python
AES/zstd, with none of the recovery programs). Symlink and ACL caveats from
[Path / drive-letter handling](#path--drive-letter-handling-differences-from-linux)
still apply.

**Variant axes that apply:**

- **OS:** any Windows that runs Python 3.10 or newer (Windows 8.1, 10
  and 11). This **is** the path for a Windows 8.1 host that never
  received KB2999226 (UCRT), with Python from python.org; Windows 7 and older cannot install
  Python 3.10.
- **Optical drive count:** Manual; the heir is responsible for
  pointing the Python reader at whichever drive has the
  repository. The tools folder and disc swaps of
  [the restore](#the-restore-step-by-step) apply only to the
  .bat-orchestrated tiers and do not run here.
- **Recovery tier:** This is the manual escape hatch for cases
  where both Tier 1 and Tier 2 are unusable.

**Test coverage:** The Python reader is exercised by the
Linux-side pytest suite (`src/lcsas/restore/restic_fallback.py`).
`Invoke-Tier3PythonLeg` in `windows-e2e.yml` runs these steps as written
on real Windows, with the pinned Python the META disc carries, and
`combine_shares.py` with it (#1100, #1224). The
`Phase W5 — legacy msvcrt build` in
`docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository (a native binary for XP/Vista)
is not planned: it was decided against in #491. This path does not
replace it, because Python 3.10 does not install on Windows 7 or older.
Heirs on those systems move the discs to a newer machine, or on
Windows 7 install KB2999226.

**Source refs:** `python_reader.py` (root of the META disc),
`recovery/docs/RESTORE_WINDOWS.txt` ("MANUAL PYTHON RESTORE"),
`src/lcsas/restore/restic_fallback.py` (the underlying pure-Python
AES/zstd code).

## Path / drive-letter handling differences from Linux

These are not workflow steps in themselves but constraints every
Windows workflow inherits. Source refs in parentheses.

- **Drive letters vs mount points:** the Linux `restore.sh` walks
  `LCSAS_MOUNT_DIRS` (`/Volumes`, `/media`, `/mnt`, `/run/media` ...);
  `restore.bat` looks at drive letters `D` through `Z` (step 11).
  Letters below `D` are skipped to avoid the OS drive and any system
  reserved drives. `lcsas-restore.exe` itself also searches the root of
  every optical drive (`GetDriveTypeA == DRIVE_CDROM`) each time it
  looks for a disc, and splits `LCSAS_MOUNT_DIRS` on `;` (not `:`).
- **Drive names:** File Explorer shows a disc's Joliet volume name, cut
  to 16 characters: the prefix, the media and the year, the same for
  every CD of a year. The
  scripts and tier 1 read the full label from the disc's
  `VOLUME_INFO.txt` / `volume_info.json` instead.
- **Path separators:** the C source always passes forward slashes; the
  Win32 runtime accepts them transparently, so no path translation is
  needed (`recovery/src/lcsas-restore/posix_compat.h`;
  `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository).
- **Backslash quoting in CMD:** the .bat quotes every path passed to
  binaries (`"%REPO%"`, `"%TARGET%"`, `"%PWFILE%"`) so spaces and
  embedded `&`/`(`/`)` survive. A path that ends in `\` must not be
  quoted: `"E:\"` ends in `\"`, which the program reads as a quote. So
  the drive-letter arguments go unquoted, and trailing backslashes are
  stripped from the target (step 8).
- **Long paths (> 260 chars):** Windows historically caps paths at
  `MAX_PATH=260`. Tier 1 (`lcsas-restore.exe`) restores longer paths
  itself since #619: it gives a path of 248 UTF-16 units or more
  the `\\?\` prefix, so nothing needs to be turned on. Tier 2
  (`rustic-static.exe`) does not: there, paths > 260 chars may fail to
  write on default installs, and the workaround is to restore to a short
  root like `C:\r` or to set the registry key `LongPathsEnabled=1`
  (`recovery/docs/RESTORE_WINDOWS.txt`, "RESTORE FOLDER NOTES"). Tier 1
  refuses a name Windows cannot store (one holding a reserved character
  such as `:` or `\`, so `..\` too; one that ends in a dot or a space; a
  device name): the item is listed in
  `RESTORE_FAILURES.txt` and never written under another name
  (`lcsas_name_windows_refusal()` in `recovery/src/lcsas-restore/path.c`).
- **Symlinks:** `posix_compat.h` stubs `symlink()` to return `-1` with
  `EPERM` because Windows symlink creation requires
  `SeCreateSymbolicLinkPrivilege`, which the binary deliberately does
  not request. Affected paths are reported on stderr.
- **chmod / fsync / lseek:** `chmod` is a no-op; `fsync` maps to
  `_commit`; `lseek` maps to `_lseeki64` so 64-bit pack offsets
  survive — without this remap, pack files > 4 GiB would silently
  truncate (`recovery/src/lcsas-restore/posix_compat.h`).
- **Filename case:** Windows is case-insensitive; an archive that
  contains both `foo.txt` and `FOO.TXT` will lose one on restore.
- **Owner/group/UID/GID/xattrs:** Windows has no equivalent and the
  binary silently skips them; hardlinks across drives silently
  degrade to copies (`docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository).
- **UTF-8 / code page:** the binary has no application manifest (no
  `<activeCodePage>UTF8</activeCodePage>`; the exes carry no resources
  at all). Tier 1 does not need one: since #619 it creates files through
  the wide (UTF-16) API, so names in any language or script restore as
  they are (`recovery/docs/FORMAT.txt`). `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository describes
  the manifest as a plan only. The menu shows only a set's `name_cmd`
  (plain letters), because cmd reads marker files in the console's code
  page. The password file must be UTF-8: tiers 1 and 3 also open a file
  with a byte-order mark, UTF-8 or UTF-16 (#1219), when its own bytes are
  refused, but rustic does not. `:write_pw` writes
  it from a `cmd` started after `chcp 65001` (#1062), and a file of the
  reader's own is copied byte for byte, so the guide says to save it as
  UTF-8, and to send the output of `lcsas-shares.exe` to a file rather
  than retype it from the screen. windows-e2e's env-password leg proves
  the write with a password outside ASCII given in `LCSAS_PASSWORD`; one
  typed on a real keyboard is left to the manual drill.
- **`O_BINARY`:** open flags include `O_BINARY` on Windows (to suppress
  CRLF translation); on POSIX the shim defines `O_BINARY` to `0` so
  call sites use the same constants.

## Where restore.bat and restore.sh differ

Both scripts agree on the exit codes 0/4/5/64/65/74/75/77, the newest-disc
merge rule (also from a writable META copy), the catalog copy passed as
`--catalog`, the marker names and the "carry on with the same snapshot"
rule. Since rc10 (#627) they also agree on a wrong `LCSAS_PASSWORD` /
`LCSAS_PASSWORD_FILE` (asked again when a person is there, 77 when scripted),
a bad card file in `LCSAS_SHARES_DIR` (left out), a `LCSAS_TOOLS_DIR`
that holds other files (refused, exit 1), a name two sets share in
`LCSAS_BACKUP_SET` (refused, exit 1), a card check that is not the card's
fault (the password is asked for), and two discs with the same label
(the newer catalog.db wins). These differences remain, by design (the
owner's #627 decisions):

| Topic | restore.bat | restore.sh |
|---|---|---|
| Set menu | `[1] name`, a number only, ENTER means the first set not restored yet | `  1) name`, "Choose a backup set (number or name):", number, name, `name_cmd` or id; no default |
| `LCSAS_PASSWORD` / `LCSAS_PASSWORD_FILE` / `LCSAS_SHARES_DIR` for the next set | reused (each is checked first) | dropped: the next set's password is asked |
| `LCSAS_INTERACTIVE` | passed to tier 1 only; the script's own questions are always asked (cmd cannot test for a console) | also decides whether the script's own questions are asked |
| Newest-disc step, end of input | five ENTERs go on with the META copies | quits 65 |
| Another set: the folder's default | `<first folder>-<name>` (both ask the set, then the folder, #984; the same since #1008) | `<first folder>-<name>` |
| `LCSAS_BACKUP_SET` match | case-blind | exact |
| Catalog copy with no labelled data disc | the last `catalog.db` by drive letter | the freshest file by mtime (tier 1 takes a newer one either way) |
| Tools folder reuse | the same `restore.bat` from the same META disc (`created_at`) | the same build from any META disc of the archive (a set id in common) |
| Tools folder marker | `.lcsas-tools` | `.lcsas-tools` |
| Tier cascade | after a tier-1 failure, tier 2 for a set with its own `data\` or with all its packs in one place (a junction, no copies, no disc prompts); with no `lcsas-restore.exe`, any other set read from the discs stops with 64; no tier 3 | `LCSAS_TIER_FALLBACK=1` walks tiers 2, 2b and 3 |

## Test coverage and gaps

**Existing automated coverage:**

- `.github/workflows/windows-e2e.yml` (run weekly through
  `weekly.yml`, by hand with `gh workflow run windows-e2e.yml
  --ref <branch>`, and on any PR touching `recovery/scripts/**`,
  `src/lcsas/meta/**`, `src/lcsas/staging/metadata.py`,
  `recovery/bin/x86_64-windows/**`, `tests/e2e/fixture_lib.py`,
  `tests/e2e/windows_e2e_lib.ps1` or the workflow itself; it is
  path-filtered and not a required check) is the real-Windows gate. A
  Linux job builds a fixture (real rustic repository, data ISOs and a
  meta ISO, via `tests/e2e/fixture_lib.py::build_windows_fixture`, sized
  so the burn spans several TEST_TINY data discs; the job fails if it
  yields fewer than two); a `windows-latest` job runs `restore.bat`
  through a real `cmd`, in order:
  - *Mount ISOs and run restore.bat (happy path)* and *Verify restored
    tree matches manifest (byte-exact)*: every ISO mounted at its own
    letter, `LCSAS_NO_RELOCATE=1`, answers fed on stdin, the tree
    compared byte for byte against a SHA-256 manifest.
  - *Multi-disc — the restore swept more than one data disc*: more than
    one mounted disc holds packs and none holds them all.
  - *Relocation leg — restore.bat at the disc root (the heir's
    double-click)* and *Relocation leg — `recovery\scripts\restore.bat`
    layout*: the copy into `%LOCALAPPDATA%\lcsas-tools`, tier 1 run
    from it, exit 0, a byte-exact tree, no password file and no tools
    folder left, and no "Access is denied." (#611).
  - *Negative case — wrong password fails cleanly* and *Relocated wrong
    password — exit 77 survives the cleanup*: exit 77, no tier-2
    fall-through, the "That password is wrong" line and the stop's
    "none of its files were restored this time" (#1029), no partial tree.
  - *Hand-over leg — --password-file from another folder, decoy
    programs beside it* (#1219, #1226): run from a folder of the
    reader's own with `--password-file "my pw.txt"` and an
    `LCSAS_PASSWORD_FILE` that is wrong; exit 0, and none of the
    `findstr.bat`, `attrib.bat` and the like in that folder ran.
  - *Eject leg — relocated restore survives a meta-disc eject*: the
    meta ISO is dismounted once the relocated copy is up; exit 0, no
    "The system cannot find the path specified." (#532).
  - *Single-drive leg — every data disc swapped into one drive letter*
    (#604, #617): only the meta ISO is mounted; the newest-disc step is
    answered by putting the newest data ISO into the META disc's letter,
    and at each disc box the named data ISO is moved into that SAME
    letter (`Dismount-DiskImage`, `Mount-DiskImage -NoDriveLetter`,
    `mountvol`) with `LCSAS_INTERACTIVE=on`. It asserts exit 0, a
    byte-exact tree, swaps at most one more than the data discs, and no
    "Access is denied.".
  - *Stop-and-resume leg — q at a disc box, then the Desktop launcher*
    (#609, #615): `q` at the second box exits 75 and keeps the tools
    folder, `resume.cfg` (no password) and the Desktop launcher (run
    with code page 850, carried on with 437, into a folder with a letter
    outside ASCII, #1062); the
    launcher then finishes the restore with no META disc, exit 0, and
    the tools folder and launcher are gone.
  - *Tier-2 junction leg — rustic-static.exe reads the pack cache through
    a junction* (#1231) and *Tier-2 wrong-password leg —
    rustic-static.exe refuses the password, exit 77*: a copy of the META
    disc with no `lcsas-restore.exe`; the restore, then the same run with
    a wrong password.
- The wine suites run the real `restore.bat` through wine's `cmd`. They
  are local pre-filters, not gates: wine's `cmd` is an approximation of
  Windows', and it does not end a batch at `(goto) 2>nul`, so it cannot
  run the relaunch line or the launcher. The relocated tests lay out the
  tools folder as the copy does and start that copy with
  `LCSAS_RELOCATED` set.
  - `tests/recovery_hardening/test_restore_bat_wine_smoke.py`: discovery,
    tier 1, wrong password (77, no tier 2), missing repository.
  - `tests/recovery_hardening/test_restore_bat_tools_folder_wine.py`:
    the copy into the tools folder (#609, #611, #612, #613), stop and
    carry on, `LCSAS_TOOLS_DIR` refusing a busy folder.
  - `tests/recovery_hardening/test_restore_bat_single_drive_wine.py`: a
    one-drive, two-disc restore swapped in the same letter by
    re-pointing `dosdevices/d:`; `q` at the box with no tier 2; the
    catalog passed as a local copy.
  - `tests/recovery_hardening/test_restore_bat_journey_wine.py`: the
    newest-disc step, names in the menu (UUID ids), the password asked
    again, 2-of-3 share cards, `LCSAS_SHARES_DIR`, another set, the
    folder question, disc text that is never run.
  - `tests/recovery_hardening/test_restore_bat_ecc_dispatch_wine.py`
    (`--check-disc` on a clean and a damaged image).
  - `tests/recovery_hardening/test_tier1_windows_wine.py`,
    `test_tier1_windows_drive_swap_wine.py` (tier 1 alone: drive-root
    discovery, drain on first sight, exit 75, `;` in
    `LCSAS_MOUNT_DIRS`) and `test_keyshare_windows_wine.py`.
- Static checks: `tests/recovery_hardening/test_restore_bat_password_lifetime.py`
  (the `%TEMP%` password file is deleted on every terminal path) and
  `tests/unit/test_restore_bat_dispatcher.py` (target naming, the triple
  on ARM64, `LCSAS_PLATFORM`, the non-empty-target warning).
- `recovery/tests/test_e2e_windows.sh` runs
  `bin/x86_64-windows/lcsas-restore.exe` under wine against a synthetic
  v2 (zstd) repository (tier 1 only).

**Gaps:**

- **A real optical drive.** Every Windows leg mounts ISO images.
  `Dismount-DiskImage` detaches an image without asking whether anything
  holds a handle on it, so the legs show the restore survives the loss
  of the META disc, not that Explorer's own Eject would be allowed. The
  manual drill (#476, a Windows 10 VM on the lab host with one optical
  drive) covers that.
- **`%TEMP%` / `%LOCALAPPDATA%` exhaustion** has no test.
- **A root target** (`E:\`) is refused; lifting that needs a
  windows-e2e leg that proves it (for example with a `subst` drive).
- **Older Windows / msvcrt (intentional: Windows 10 1709+ is the stated
  support floor).** Windows XP/Vista/unpatched 7 are listed as REJECTED
  platforms in `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository; Phase W5 there
  (an msvcrt-linked binary and a Wine-with-UCRT-disabled harness) was
  decided against (#491). Heirs on those systems move the discs to a
  newer host. The
  [manual Python fallback](#manual-python-fallback-not-orchestrated-by-restorebat)
  is no way round it on Windows 7 or older: Python 3.10 does not install
  there.
- **SmartScreen / antivirus (intentional: heir-driven, cannot be
  CI-tested).** The "Run anyway" / quarantine-restore steps in
  `recovery/docs/RESTORE_WINDOWS.txt` are manual, and Authenticode
  signing is a documented NON-GOAL in
  `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository. The manual double-click
  drill is a release gate in #476.
- **UAC (intentional: manual gate #476).** The restore path is designed
  to need no elevation; no test runs `restore.bat` from an elevated CMD.
- **ARM64 Windows (gap: never run).** The x86-64 programs are used there
  (#1219), pinned by
  `tests/unit/test_restore_bat_dispatcher.py::test_restore_bat_runs_the_x86_64_programs_on_windows_arm64`;
  no test runs on an ARM computer, and no ARM binary ships.

## Consolidated source refs

- `recovery/scripts/restore.bat` (full file) — orchestrator; see its
  `REM -----` sections and `:labels` named above.
- `recovery/docs/RESTORE_WINDOWS.txt` — heir-facing walkthrough,
  QuickEdit, the tools folder, the newest data disc, swaps, stopping
  and carrying on, the password, share cards, SmartScreen / antivirus,
  command-line reference, exit codes, older Windows options, physical
  disc problems.
- `recovery/docs/ENV_VARS.txt` — every `LCSAS_*` variable, with what
  `restore.bat` does with it.
- `recovery/docs/MULTI_DISC_DESIGN.txt` — how the disc swaps, the newest
  data disc, the tools folder and carrying on, for both scripts.
- `docs/development/recovery/history/WINDOWS_RECOVERY_PLAN.txt` in the source repository — design rationale, target
  platforms, source portability plan, cross-compile (zig cc), testing
  strategy, Phase W5 msvcrt plan, out-of-scope/non-goals.
- `recovery/src/lcsas-restore/posix_compat.h` — POSIX/Win32 shim
  (`mkdir`, `lseek`/`_lseeki64`, `symlink` stub, `chmod` no-op,
  `fsync`/`_commit`, `O_BINARY`).
- `recovery/src/lcsas-restore/main.c` (`usage()`) — the `--meta-disc` /
  `--pack-search` / `--mount-parent` / `--catalog` / `--interactive`
  flag surface and exit codes used by `restore.bat`.
- `recovery/bin/x86_64-windows/lcsas-restore.exe` — prebuilt static
  Windows binary (UCRT, MinGW-w64 via `zig cc`) in the source tree;
  bundled onto the disc at `recovery\bin\x86_64-pc-windows-gnu\`,
  which is the path Tier 1 invokes.
- `.github/workflows/windows-e2e.yml` and `tests/e2e/windows_e2e_lib.ps1`
  — the real-Windows legs.
