# LCSAS Restore — Troubleshooting

Common errors people hit during a restore after a disaster, with the
shortest known fix.  If your error isn't here, file an issue
quoting the exact command and message.

---

## `umount: /mnt: target is busy`

**Cause**: tier-1 binary or your shell has the mount open (chdir
inside, open file handle, SQLite catalog).  Used to happen
constantly before commit `c6f89a0` — the catalog SQLite handle
pinned the mount.  Since rc6 the script gives tier 1 a copy of the
catalog in its tools folder (`~/lcsas-tools/catalog.db`),
and tier 1 copies a catalog it finds on a disc later into its pack
cache before opening it, so this is rare.

**Fix (most cases)**: `lsof /mnt` to find the holder.  If it's
your own shell:

```sh
cd / && sudo umount /mnt
```

**Last resort**: `sudo umount -l /mnt` (lazy umount).  The kernel
hides `/mnt` from new lookups and frees it once the last handle
closes.  Safe; the agent in the blind tests reaches for this when
all else fails.

---

## `no restic repository found.`

**Cause**: the script looked for `keys/` + `index/` in the legacy
path only.  Means either (a) the META disc you have is a
pre-Phase-22 build, OR (b) you're invoking the wrong recovery
script.

**Fix**: insert any data disc into the drive and mount it at
`/mnt`.  The script's `metadata/<repo>/` auto-discovery (added
in PR #83) finds each repository's metadata on any data disc:

```sh
sudo mount /dev/sr0 /mnt
sh restore.sh --restore-folder ~/restored
```

If you have NO data disc yet and only the META disc, the META
disc itself carries repository metadata under `metadata/<repo>/`
— the script will find it there too.

---

## `Password: [tier 3] falling back to Python (...)` (loops forever)

**Cause**: tier 3 was invoked but couldn't actually decrypt.  The
historical version of this bug was a positional-vs-flag arg
mismatch (fixed in commit `36a836d`).  If you still see this loop
on a current build, something is wrong with the bundled
`python_reader.py`.

**Fix**: opt into tier-fallback explicitly so the script tries
all three tiers in order instead of failing fast on tier 1:

```sh
LCSAS_TIER_FALLBACK=1 sh restore.sh --restore-folder ~/restored
```

If tier 3 itself is broken, drop to a manual rustic run.  rustic
needs every pack in one folder, so first assemble the repository
as [Manual pack assembly](#manual-pack-assembly-last-resort-tier-3-fallback)
below says, then run rustic-static against that folder.

---

## `ERROR: zstd frame at X reports invalid size -1`

**Cause**: the lcsas-restore C binary's zstd wrapper was hitting
`ZSTD_CONTENTSIZE_UNKNOWN` and treating it as fatal.  Fixed in
commit `5b045bd` (falls back to `ZSTD_decompressBound`).

**Fix**: you have an old `lcsas-restore`.  Rebuild for your arch
with:

```sh
lcsas recovery build
```

or use a fresher META disc.  The fix has been in master since
2026-05-18.

---

## `(no disc catalog yet: insert your newest data disc)` (the disc box names no disc)

**Cause**: tier 1 has no catalog, so it cannot turn the pack ID into
a disc label.  This happens when no data disc was in at the start
(you typed S at "put in your NEWEST data disc", or the script did not
ask).  The META disc carries no catalog.

**Fix**: put in your newest data disc (the latest year in its
label, then the highest number) and mount it if it does not open by
itself.  Each data disc carries a disc catalog at
`<disc-root>/catalog.db`; tier 1 picks it up when it looks again.

```sh
sudo mount /dev/sr0 /mnt
# Now press Enter at the prompt; the rescan will find both the
# pack and the catalog.
```

Older recovery binaries said `(no --catalog supplied; cannot
suggest a disc)` here.  META discs made before #689 also carried a
legacy `restore_legacy.sh` that printed `INSERT DISC: <label>` instead
(blank for the first disc); there, insert the disc it names, or your
newest data disc when it names none.

---

## `WARNING: the cache at X has N MB free, too little to copy disc L`

**Cause**: the pack cache (default `pack-cache/` in the tools folder,
`~/lcsas-tools/`, since rc6; before that
`${TMPDIR:-/tmp}/lcsas-pack-cache.<pid>/`) is on a drive without room
for the disc's packs of the backup set plus some to spare (5 % of the
drive, at most 1 GB).  The binary does not copy discs that do not fit, rather than
risk filling the drive mid-restore; the restore still finishes, but
may ask for those discs again.  (Before rc7 the rule was "under 10 %
free", and the warning read `cache filesystem at X is <10% free;
disabling further drains`.)

**Fix**: point the cache somewhere with more room:

```sh
mkdir -p /home/me/big-disk/lcsas-cache
LCSAS_PACK_CACHE_DIR=/home/me/big-disk/lcsas-cache \
    sh restore.sh --restore-folder ~/restored
```

Or disable the cache entirely if you have enough RAM/optical
patience to swap discs many times:

```sh
LCSAS_PACK_CACHE_DIR= sh restore.sh --restore-folder ~/restored
```

---

## Several repositories: typed the wrong repository name

**Cause**: typed `albha` instead of `alpha` at the
`Choose a backup set (number or name):` prompt.

**Fix**: on a terminal the script says
`no backup set named albha; choose from: ...` and asks again: type
the number, the name or the id (Q then Enter quits, exit code 65).
Without a terminal (a script, a pipe) it exits 1 with that list.
The prompt only appears on archives with more than one repository.
On Windows, `restore.bat` takes only the number.

---

## The agent / script gives up before completing

**Cause**: hit max-turns (test fixture) or exhausted patience
(real heir).

**Fix**: the restore is idempotent over rustic-format repositories —
just carry on.  A restore that stopped keeps its tools folder, with
the discs already copied into its pack cache, until a restore
succeeds.  Run the command the script printed (no META disc needed):

```sh
sh ~/lcsas-tools/resume.sh
```

Re-running the first command from the META disc works too.  Once a
restore succeeds the tools folder and its pack cache are deleted.

For the test fixture: bump `MAX_TURNS` in `tests/e2e/cdemu_blind_restore/run.sh`.

---

## "Where did my restored files go?"

**Cause**: by default the binary preserves the original absolute
path under the target dir.  If your source files were at
`/var/lib/foo/bar.bin`, after restoring to `~/restored/` you'll
find them at `~/restored/var/lib/foo/bar.bin`.

**Fix**: that's intentional.  Move them where you actually want
with `mv`:

```sh
mv ~/restored/var/lib/foo/* /var/lib/foo/
```

---

## The discs are ISO image files on this computer

If you have the discs as `.iso` files (copied from the discs, or kept by
the owner), open them all at once.  Then no disc has to be changed.  On
Linux:

```sh
n=0
for iso in /path/to/the/iso/files/*.iso; do
    n=$((n + 1))
    sudo mkdir -p "/mnt/iso$n"
    sudo mount -o ro,loop "$iso" "/mnt/iso$n"
done
ls /mnt/iso*/restore.sh              # the META disc is the one listed
sh /mnt/isoN/restore.sh              # N from the line above
```

The script finds every disc under `/mnt`, `/media` and `/run/media`, and
in the folders directly inside them.  A disc opened anywhere else (a
folder under `/tmp`, say) is not found: use one of those places, or set
`LCSAS_MOUNT_DIRS` to the folder that holds them.

---

## Manual pack assembly (last-resort tier-3 fallback)

If `restore.sh` is broken in some way you can't fix and you have
to manually assemble a rustic-format repository by hand:

1. Pick a writable directory `$R` (call it `/tmp/manual-repo`).
2. Copy `config`, `keys/`, `index/` and `snapshots/` from your
   NEWEST data disc's `metadata/<id>/` into `$R/` (the newest disc
   knows the newest snapshots; `grep -H '^name=' /mnt/metadata/*/LCSAS_BACKUP_SET.txt`
   says which `<id>` is which backup set).
3. For every data disc, mount it and merge its `data/` into `$R/data/`
   (both trees are content-addressed: a pack on two discs is the same
   file, and the copy from the disc merged last is the one kept).  A
   disc's folders are read-only and `cp` copies that, so make the copy
   writable again before the next disc adds to it:

   ```sh
   mkdir -p /tmp/manual-repo/data
   cp -R /mnt/data/. /tmp/manual-repo/data/
   chmod -R u+w /tmp/manual-repo/data
   ```

   If `cp` reports an error reading a disc, a pack it cut short may
   have replaced the good copy from a disc merged before it (#1197).
   Repair the disc's image first if you can (step 1 of
   `recovery/docs/RESTORE_STANDARD_TOOLS.txt`); if it still fails,
   merge every disc that reports errors FIRST, then every other disc
   again: their good copies then replace what it cut short.  Leave a
   disc out only if another disc with the same label holds the same
   data: a pack only it holds is lost otherwise.  If two discs with the
   same data are damaged in different packs, no order works: repair one
   of them, or restore with the Python reader (`python_reader.py` at
   the root of the META disc and of every data disc) with both discs
   mounted at once, each named with its own `--mount-point`: when a
   copy of a pack is damaged, it reads the other disc's copy. (It does
   not ask for a disc whose copy failed again, so with one drive it
   cannot reach the second copy of the same label.)
4. Run rustic-static from the META disc (`recovery/bin/<arch>/rustic-static`)
   directly against `$R`:

```sh
/mnt/recovery/bin/<arch>/rustic-static -r /tmp/manual-repo \
    --password-file ~/password.txt restore latest ~/restored/
```

The end result is identical to a successful `restore.sh` run — just
slower and more manual.

---

## `Waiting for the catalog lock: held by '...' (pid N, ...)`

Another `lcsas` command holds the catalog lock — commonly a
`lcsas burn` that runs for hours.  Your command is queued and will
proceed automatically when the holder finishes.

- **Ctrl-C is safe for the *waiting* command** — it cancels only the
  command you just started, never the one holding the lock.
- **Do NOT kill the holding process.** The named pid may be mid-burn;
  killing it can abort a burn.  Let it finish, or wait at another time.
- For scripts that must not block forever, pass `--lock-timeout <seconds>`
  (or set `LCSAS_LOCK_TIMEOUT`).  On expiry the command exits with code
  **75** (`EX_TEMPFAIL`) so the caller can retry later, instead of hanging.
  (`lcsas scan` also exits 75 when part of a mirror could not be read, or
  when it refused to record a mass prune: see "`lcsas scan` exits 75"
  below.)

The lock lives in `<catalog>.lock`.  **Never delete it manually.**  The
kernel releases the underlying `flock` automatically the instant the
holding process exits (even on a crash or `kill -9`); the file itself is
inert and removing it does not unstick anything — it only discards the
holder-identity stamp the next waiter would have read.

---

## The owner's `lcsas` exit codes

| Code | Means |
|---|---|
| 0 | Done, or nothing to do: `lcsas stage` with nothing new to stage says `No packs need staging.` and exits 0. |
| 1 | A problem to fix. The messages say which. So does a stage that finds nothing to take because volumes staged earlier still wait for their discs: that location is not up to date. |
| 2 | The command line is wrong, whatever the archive holds, and nothing was done: an unknown or renamed option or command, a command that needs a subcommand, a missing option, options that do not go together, or a value out of range. Also `lcsas restore from-disc` refusing an older disc when a newer one is there. |
| 75 | Try again later: the catalog lock was not free in time (`--lock-timeout`), or `lcsas scan` must run again. |
| 130 | You stopped it with Ctrl-C. |
| 141 | The program reading its output went away (`lcsas ... \| head`). |

`lcsas --help` ends with the same list. `lcsas recovery verify` exits with `make`'s code.

`lcsas restore from-disc` exits as the Python reader on the discs does: 4 when it finished but could not restore some items (`RESTORE_FAILURES.txt` in the restore folder lists them), 74 when the disk is full, 75 when you stopped it at a disc prompt, and 77 for a wrong password. Its 75 also means "run the same command again".

---

## `lcsas scan` exits 75

Exit code 75 (`EX_TEMPFAIL`) means "try again", not "broken" (#1089).
The last lines of the scan say which of two things happened:

- `The scan of <set> was incomplete`: part of the mirror could not be
  read (a permission error, or a mirror that is not mounted and shows no
  pack at all).  Packs under the unreadable path were not registered,
  and none was recorded as pruned.  Mount the mirror (or fix its
  permissions) and run `lcsas scan` again.
- `Packs of <set> are gone from the mirror and were NOT recorded as
  pruned`: more packs vanished than one scan may record as pruned
  (more than 10, and more than 20% of the set's packs).  That is usually
  a half-mounted mirror: mount it and scan again.  If you really ran
  `rustic prune` and it removed that many, confirm with
  `lcsas scan --yes-prune`.

A cron job that runs `lcsas scan` after each backup can treat 75 as
"retry later" and 1 as "look at this now".

## `Mirror of '<set>' is damaged: N pack file(s) are missing but its index still needs ...`

(Owner side: `lcsas scan`, `lcsas stage`, consolidation.)  A pack file
went missing from a mirror's `data/` folder while the mirror's index
still lists it: a disk fault, an fsck, a stray delete.  It is not a
prune, so LCSAS does not record it as pruned (#947): `scan` exits 1,
and `stage` refuses when the lost file holds a tree of a snapshot, or
when it would have to stage the lost file.

The message lists each lost pack with its path and the discs that hold
it.  To repair, mount one of those discs and copy each file back:

    cp /mnt/disc/data/98/98f010e8...  <mirror>/data/98/98f010e8...
    rustic -r <mirror> --password-file <password file> check
    lcsas scan

`rustic check` must report no missing pack, and `lcsas scan` then runs
clean.  A pack that is on no disc cannot be copied back; repair the
mirror from its own backup, or let rustic rebuild what it can
(`rustic repair index`, then a new backup) and expect the snapshots
that needed the pack to be incomplete.

---

## `Mirror of '<set>' is damaged: N pack file(s) are CORRUPT ...`

(Owner side: `lcsas stage`, consolidation.)  A pack file is in the
mirror, but its content no longer matches its name: a disk fault, or a
copy cut short.  `stage` reads every pack before it burns it, so the
damage does not reach a disc; a pack that is on discs already is not read
again until something stages it.  The message lists each pack with the
discs that hold a good copy.

- **On a disc:** mount that disc and copy the file back over the bad one,
  as for a missing pack above.
- **On no disc:** take the file from the mirror's own backup.  Without
  one, move it out of the mirror (keep it: part of it may be readable),
  run `rustic repair index`, then back up again with `rustic backup
  --force` (it reads every file again); what your files still hold is
  stored again, and older snapshots that needed the pack stay
  incomplete.

Then run `rustic check --read-data`, `lcsas scan` and `lcsas stage`.  To
find such damage while discs and files can still repair it, read a part
of the mirror each month, for example
`rustic check --read-data-subset 1/12` in January, `2/12` in February.

---

## When everything fails — the bare-metal escape hatch

The on-disc data format is documented in
`docs/RESTIC_FORMAT_SPEC.md`.  A programmer with that document,
your password, and the data discs can decrypt and rebuild
the original files from scratch in any language — Python, Go,
Rust, C, anything.  No LCSAS binaries required.

This is the "50-year survivability" guarantee.  The format won't
rot; the bytes on the disc are forever decryptable given the
password + the spec.

If you've reached this point, file an issue describing what you
tried.  We want to make sure the next heir doesn't.
