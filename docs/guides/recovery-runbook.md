# LCSAS — Linux End-to-End Restore Runbook

> **Single source for the steps:** the heir's step-by-step procedure is `recovery/docs/RESTORE.txt` (Linux and macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc. In the repository: [RESTORE.txt](../../recovery/docs/RESTORE.txt), [RESTORE_WINDOWS.txt](../../recovery/docs/RESTORE_WINDOWS.txt). This file is a longer owner-side walkthrough for Linux with the META disc, with extra context and troubleshooting. If it differs from RESTORE.txt, RESTORE.txt wins.

> **New here?** Start at [RECOVERY_GUIDE.md](../RECOVERY_GUIDE.md) — the
> short entry-point that routes you to the right walkthrough for your OS
> and situation. This runbook is the **detailed Linux + META disc**
> walkthrough it points to. For macOS, Windows, live-USB, or disc-only
> (no META disc) restores, follow the per-OS workflow linked from that
> guide instead.

> **Scenario**: a fire, flood, or ransomware event has destroyed
> the original storage.  You have a box of optical discs labelled
> `LCSAS_META` + `LCSAS_TEST_TINY_2026_XXXX` (or `LCSAS_BD25_…` /
> `LCSAS_CD_…` for production media), a working Linux laptop with
> an optical drive, and the encryption password for at least one
> repository.  This document walks you through restoring, command
> by command.

If anything below behaves differently from what's described, jump
to [troubleshooting.md](../TROUBLESHOOTING.md).

---

## Prerequisites (5 minutes)

You need:

1. **A laptop or desktop** with:
   - Linux x86_64, aarch64, or armv7 (Intel/AMD or ARM); macOS
     Intel or Apple Silicon; or Windows x86_64 with WSL or MinGW.
     (The META disc ships a per-arch `lcsas-restore` tier-1
     binary for each of these.)
   - An optical drive — internal or USB.  Any reader that can
     mount the disc filesystem is fine; you don't need a writer.
   - Enough free space for the restored data PLUS roughly the
     same again for the opportunistic pack cache (with room to
     spare it also keeps the discs' other backup sets).  Pessimistic
     rule of thumb: budget 2.5× the source size.
2. **The discs.**  At minimum the `LCSAS_META` disc plus one
   data disc.  In practice you'll need every data disc; the
   restore script will tell you which ones.  For the first data
   disc, pick the one with the newest label: the latest year in
   the label, then the highest number.  Its disc catalog is the
   fullest, so you swap discs less often.  Any data disc still
   works.
3. **The encryption password** for the repository you're restoring.
   The META disc itself does NOT contain the password (intentionally
   — that would defeat the encryption).  You're expected to have
   it stored separately: paper, password manager, etc.

---

## Step 1 — Insert the LCSAS_META disc

```sh
# Put LCSAS_META in the drive.  Once it spins up:
sudo mount /dev/sr0 /mnt
ls /mnt
```

You should see, among other things, `restore.sh` and
`START_HERE.txt`.  If the disc is labelled `LCSAS_TEST_TINY_…`
or similar, eject it and find the one labelled `LCSAS_META` first —
that's the recovery toolchain.  If you have more than one
`LCSAS_META` disc, use the newest one that was kept
with these data discs; if its tools fail, use the one
burned closest in date to your data discs.

> The META disc is the smallest one in your stack (~50–200 MB).
> Don't confuse it with the data discs (each one ~25 GB on BD25
> production media).

---

## Step 2 — Run the restore script

```sh
sh /mnt/restore.sh --restore-folder ~/restored
```

That's it.  Two flags, both optional:

| Flag | Meaning | Default |
|---|---|---|
| `--restore-folder DIR` | where restored files land | asked; ENTER (or no terminal) gives `~/restored` |
| `--snapshot ID` | a snapshot ID, or the word `latest` | `latest` |

The script will:

- Copy itself, this computer's recovery programs and the backup sets'
  metadata into its tools folder, `~/lcsas-tools`, and run
  from there, so the META disc can come out of the drive.  It prints
  how much it copies first; on a slow drive this takes a few minutes.
- Auto-discover repository metadata (per-repository `keys/` +
  `index/` pairs) on the META disc and on any currently-mounted data
  disc.

---

## Step 3 — Answer the prompts

You'll see these, in this order:

### `Take the META disc out and put in your NEWEST data disc`

When no data disc is in yet, the script asks for your newest data
disc: the latest year in its label, then the highest number (for
example `LCSAS_TEST_TINY_2026_0003` is newer than
`LCSAS_TEST_TINY_2026_0002`).  Its list of snapshots is the newest, so
`latest` really is the latest.

1. Eject the META disc (`sudo eject /dev/sr0`, or the drive's button).
2. Insert the newest data disc.  If it does not open by itself, mount
   it: `sudo mount /dev/sr0 /mnt`.
3. Press Enter.  The script prints the full label it found.

`S` then Enter skips this and uses the copies on the META disc (they
may lack the latest backups).  `Q` then Enter stops (exit code 65).

With discs kept at two locations, the highest-numbered disc of all can
be one of a location whose discs are behind: it then lists an older
backup than the other location's highest-numbered disc, or none.  The
question says so in one sentence; "WHICH DISC DO I START WITH?" in
`RESTORE.txt` says how to tell and what to do.

### `The disc in the drive is LCSAS_...`

When a data disc is already in, the script names it and asks whether
it is the highest-numbered disc you have:

```
The disc in the drive is LCSAS_TEST_TINY_2026_0002.
Use the highest-numbered disc you have: it knows every backup set.
If LCSAS_TEST_TINY_2026_0002 is the highest, press ENTER.
Otherwise put in the higher one, then press ENTER.
```

Press Enter to keep it, or put in a higher one first.  A lower-numbered
disc put in is said, and the question is asked again about it; after the
third Enter the script goes on with the disc that is in.  `Q` then Enter
stops (exit code 65).

### `Choose a backup set (number or name):` (only on archives with several repositories)

If your archive has more than one repository (e.g. `alpha` and `bravo`),
the script lists them by name and asks you to choose:

```
Several backup sets on this archive:
  1) alpha
  2) bravo (password split: any 2 of 3 share cards)
Choose a backup set (number or name):
```

Type the number (`1`), the name (`alpha`) or the id (its folder name
under `metadata/`) and press Enter.

To pre-select non-interactively, set `LCSAS_BACKUP_SET=alpha` in your
environment before launching the script.

### `The data disc labelled LCSAS_... lists no backup of ...`

Asked only when the data disc in use lists no backup of the set you
chose: the discs kept at its location were behind when it was made, or
it was made before the set's first backup.

```
The data disc labelled LCSAS_TEST_TINY_2026_0007 lists no backup of 'alpha'.
When it was made, the discs kept at its location did not hold a
whole backup of this backup set.  Another data disc may list one.

Take it out and put in another data disc: the highest-numbered one
kept at another location or, failing that, a lower-numbered one.
ENTER: another disc is in: look at it.
Q then ENTER: quit.
ENTER or Q:
```

Put the other disc in, then press Enter.  A disc that lists a backup of
the set is used and the restore goes on.  `Q` then Enter stops (exit
code 65).  After the third Enter with the same disc still in, or the
fifth with no data disc in, the run ends with nothing restored (exit
code 1); a run with nobody to answer ends so at once.  When a data disc
that lists a backup of the set is mounted already (two drives, or the
discs copied to folders), the script names it and uses it, and asks
nothing.

### `Password:`

Type the encryption password for the chosen repository.  What you
type is not shown.  The script checks it before the restore starts:
an empty or wrong password is asked for again, and `Q` then Enter
stops (exit code 77).  If you'd rather not type it, put it in a file
and set `LCSAS_PASSWORD_FILE=/path/to/file` (or pass `--password-file FILE`).

When the repository's password is split into share cards, the script
asks for the cards instead: type the words of each card on one line.
`P` then Enter there lets you type the password itself.

### The disc box

The recovery binary prints a box whenever it needs a pack that
isn't on the disc currently in your drive:

```
+----------------------------------------------------------+
| A disc is required for the next file.                    |
| It is on any disc labelled:                              |
|   LCSAS_TEST_TINY_2026_0003                              |
| ...                                                      |
| Insert the right disc and press ENTER to retry.          |
| If you do not have it: type 's' then ENTER.  The files   |
| that need it are skipped and listed at the end.          |
| Type 'q' then ENTER to stop for now.                     |
+----------------------------------------------------------+
```

At that prompt:

1. **Eject the current disc** from your drive (button, eject
   key, or `eject /dev/sr0` from another terminal).
2. **Insert the disc named in the prompt.**
3. **Press Enter** at the prompt (on Linux a disc that mounts by
   itself is found without Enter).  The binary will rescan
   `/mnt` and any other mount points in `LCSAS_MOUNT_DIRS`,
   find the pack, copy that whole disc into the cache,
   and continue.

If you accidentally insert the wrong disc, the binary prints
`(still not found -- the disc in the drive is LABEL; check the disc
label and try again)`, naming the disc it read, and waits.  Eject and
try again.

Type `q` at any disc prompt to stop the restore cleanly (exit code
75); see [Aborting / re-running](#aborting--re-running).

---

## Step 4 — Wait for "The restore is finished"

The binary prints periodic progress on stderr:

```
[lcsas-restore] Restoring the backup of 2026-11-21 14:02, the newest on this disc.
[lcsas-restore] Restoring to /home/you/restored
[lcsas-restore] progress: 0 of 73 files, 0 of 228 MB
[lcsas-restore] progress: 16 of 73 files, 41 of 228 MB
[lcsas-restore] The backup of 2026-11-21 14:02 is restored.
[lcsas-restore] restore complete
```

The first line names the backup by its date (the backup computer's
own clock).  The progress lines count what is done so far, of what is
in the backup.  After the first there is one after 5 seconds, then one
every 30 seconds, and one at the end.

`[lcsas-restore] restore complete` is tier 1's own line; the other
tiers print other lines.  `restore.sh` then frames the result, with the
number of files and the folder they are in (the one you chose, e.g.
`~/restored/`):

```
 Restore complete.  4 files restored to:
     /home/you/restored
```

If the archive holds more than one backup set, the script then asks
`Restore another backup set from these discs? [y/N]` (see
[Restoring several repositories](#restoring-several-repositories)).
`N` ends the run (ENTER alone asks again).  The run is over when it says,
last of all:

```
The restore is finished.  You may take the disc out of the drive.
The tools folder (/home/you/lcsas-tools) was removed.
```

Check the files with `ls -laR ~/restored/`.

---

## Step 5 — Check the restore

Two cheap sanity checks anyone can do without rustic / lcsas
expertise:

```sh
# 1. File count looks reasonable
find ~/restored -type f | wc -l

# 2. Spot-check that a file you expect is there and non-empty
ls -la ~/restored/path/to/known/file
```

If the owner kept a `manifest.sha256` of the original data
(highly recommended; see "Production-readiness checklist" in the
README), compare:

```sh
(cd ~/restored && sha256sum -c /path/to/manifest.sha256)
```

---

## Restoring several repositories

After a restore that succeeds, the script asks:

```
Restore another backup set from these discs? [y/N]
```

Type `y`.  It asks for a folder (Enter takes a new folder beside
the first, named after the set, e.g. `~/restored-photos`: two
repositories restored into one folder would be mixed together), then shows the list of repositories
again and asks for the next one's password.  The META disc is not
needed again, and the discs already copied into the pack cache are
not asked for again.  `N` or Enter ends the run; only then is the
tools folder, with its pack cache, deleted.

To restore the repositories in separate runs instead, run the script
once per repository.  Each run's pack cache is deleted when it
succeeds, so the second run asks for the discs again unless both
runs share a cache folder you name, which is never removed for you:

```sh
mkdir -p ~/shared-pack-cache
LCSAS_PACK_CACHE_DIR=~/shared-pack-cache \
    sh /mnt/restore.sh --restore-folder ~/restored-alpha
LCSAS_PACK_CACHE_DIR=~/shared-pack-cache \
    sh /mnt/restore.sh --restore-folder ~/restored-bravo
```

The second run finds most packs already cached from the first run.

---

## One optical drive (most common case)

If you have only one optical drive, you'll be doing the eject /
insert / press-Enter dance for each unique disc.  The pack cache
defaults ON (`LCSAS_PACK_CACHE_DIR=auto`) so you only swap to each
data disc **once** — the first time the binary sees a data disc it
copies the whole disc into `~/lcsas-tools/pack-cache/` (RAM
on a live USB stick), and later packs from the same disc resolve
from the cache.  The cache needs about as much free space as the
discs it copies.

If your home folder is constrained, see the cache-size warnings in
[troubleshooting.md](../TROUBLESHOOTING.md#warning-the-cache-at-x-has-n-mb-free-too-little-to-copy-disc-l).

---

## Several optical drives (faster)

If you have multiple optical drives or are restoring from pre-ripped
ISO files on disk:

```sh
# Loop-mount every ISO under /mnt, one folder each, and run restore
# from the META image: it auto-discovers all of them
n=0
for iso in /path/to/iso-collection/*.iso; do
    n=$((n + 1))
    sudo mkdir -p "/mnt/iso$n"
    sudo mount -o ro,loop "$iso" "/mnt/iso$n"
done
ls /mnt/iso*/restore.sh              # the META image is the one listed
sh /mnt/isoN/restore.sh --restore-folder ~/restored   # N from the line above
```

The script's auto-discovery walks `LCSAS_MOUNT_DIRS` (default
`/Volumes:/media/<user>:/media:/mnt:/run/media/<user>:/run/media`)
and each folder's direct children, and adds every mount it finds with
a `data/` subdirectory as a pack source.  A mount anywhere else (say a
`mktemp -d` folder under `/tmp`) is not found: mount under one of those
folders, or set `LCSAS_MOUNT_DIRS` to the folder that holds the
mounts.  With a data disc already mounted it does not ask for the
newest one: it uses the newest it finds.  No swap prompts needed.

---

## Aborting / re-running

Type `q` at any disc prompt to stop (exit code 75), or press Ctrl-C.
Your restore folder is left as-is (no cleanup), and the tools folder
stays, with the discs already copied into its pack cache.  The
script prints the command that carries on:

```sh
sh ~/lcsas-tools/resume.sh
```

It needs no META disc, asks only for the password (or the share
cards) again (it never stores the password), skips the files that are
already complete and does not ask again for the discs it already
copied.  Re-running the first command from the META disc works too.
To give up, delete `~/lcsas-tools` yourself.

---

## When `restore.sh` won't work — fallbacks

If `restore.sh` produces an error you can't resolve via
[troubleshooting.md](../TROUBLESHOOTING.md), the META disc also
ships fallback paths:

- **`recovery/scripts/restore_auto.sh`** — POSIX-sh wrapper intended
  for CI pipelines, the META disc's one automation script.  It asks no
  question while the password file opens every set.  On a terminal,
  `restore.sh` asks for the password or the share cards of a set the
  file does not open; without one, that set fails with exit 77.  For an
  unattended run take the terminal away (`</dev/null`), which also turns
  the disc prompt off.  Takes two positional arguments
  (`restore_auto.sh RECOVERY_ROOT TARGET_ROOT`; on the META disc
  `RECOVERY_ROOT` is `/mnt/recovery`) and reads the password from the
  `LCSAS_PASSWORD_FILE` environment variable (which must be set).  It runs
  `restore.sh` once for every backup set it finds (in the META disc's
  `metadata/` and on every mounted disc in `LCSAS_MOUNT_DIRS`, so a set
  added after the META disc was made is restored too), restoring its
  latest snapshot into `TARGET_ROOT/<id>`, and exits 1 when it finds
  none.  It turns off the newest-disc and "another set?" questions, so
  mount your newest data disc first (it says so when no data disc is
  mounted).  Run from the disc it keeps the META disc busy to the end:
  with one drive, copy the whole META disc to the computer and run the
  copy (`restore_auto.sh --help`).  Each set gets its own tools
  folder, `<tools folder>-<id>`, so a stopped set keeps its `resume.sh`
  while later sets run.  `q` at a disc prompt (exit 75), Ctrl-C (130)
  or a full disk (exit 1) ends the whole run, naming the set; run the
  same command again to carry on.  A wrong password (77) or another
  failure only fails that set (#801).  The legacy Bash drivers
  (`restore_legacy.sh`, `restore-auto.sh`) were retired in #689.
- **Direct invocation of the upstream rustic binary** at
  `recovery/bin/<arch>/rustic-static`.  Requires you to manually assemble
  the pack tree (see [troubleshooting.md](../TROUBLESHOOTING.md#manual-pack-assembly-last-resort-tier-3-fallback)).
- **Tier 3, the Python reader (`python_reader.py`)** (slowest:
  about 8 MB/s for photos and 1 MB/s for text with an OpenSSL on the
  computer, else about 2 hours per GB; see `recovery/docs/TIERS.txt`,
  "TIER 3: SPEED").  Requires only Python 3.10+ + standard library.  Run with
  `--repo /path/to/assembled/repo --password-file <file>
  --restore-folder <dir>`.  As in tier 1, `q` (or the end of input) at its
  disc box stops the whole restore with exit code 75.  A full disk
  stops it with exit code 74 and names the full folder.  A damaged file
  is skipped and listed in `RESTORE_FAILURES.txt` (exit code 4, as
  tier 1; exit code 2 before rc10).
  Special files this computer cannot create, and links on a file
  system without links, are listed there too but do not change the
  exit code (see `recovery/docs/RESTORE.txt`, "ITEMS NOT RESTORED").

All four are documented in `recovery/docs/` on the META disc.

---

## When even tier 3 won't work — the manual escape hatch

If every recovery tier on the META disc fails, the disc layout is
documented in `docs/RESTIC_FORMAT_SPEC.md` (also bundled on the
META disc).  A programmer with that document, the password, and
the data discs can decrypt and reassemble the original files
from scratch in any language.

This is the "50-year survivability" guarantee: the format is
fully specified and the bytes on the disc are forever decryptable
given the password.
