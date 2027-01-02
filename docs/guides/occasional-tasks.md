# Occasional tasks

This page is for an owner whose archive is already running. It has one
section for each task, with the commands written out. To set an archive up
for the first time, follow [getting-started.md](getting-started.md) first.

- [What state is my archive in?](#what-state-is-my-archive-in)
- [The monthly and yearly checks](#the-monthly-and-yearly-checks)
- [Run it from cron](#run-it-from-cron)
- [Restore files or one folder](#restore-files-or-one-folder)
- [Add a repository](#add-a-repository)
- [Add a location](#add-a-location)
- [A disc is damaged, destroyed or lost](#a-disc-is-damaged-destroyed-or-lost)
- [Change a password](#change-a-password)
- [Retire a repository](#retire-a-repository)
- [Back up the master catalog](#back-up-the-master-catalog)
- [The master catalog is lost](#the-master-catalog-is-lost)
- [The mirror of a repository is lost](#the-mirror-of-a-repository-is-lost)
- [The computer is lost](#the-computer-is-lost)
- [Consolidate old volumes](#consolidate-old-volumes)
- [Re-burn the archive onto fresh discs](#re-burn-the-archive-onto-fresh-discs)
- [Make a new META disc](#make-a-new-meta-disc)
- [When a command stops](#when-a-command-stops)
- [How LCSAS finds the config and the passwords](#how-lcsas-finds-the-config-and-the-passwords)

## How to read this page

The commands use the names of the getting-started page: the repository
`family`, the locations `Home_Shelf` and `Offsite_Safe`, the media type
`BD25`, the folder `~/lcsas/`, and the config at
`~/.config/lcsas/lcsas.toml`, which LCSAS finds by itself.

The labels in the examples (`ARCHIVE_BD25_2026_0001` and so on) are the
ones you would get by doing the tasks on this page in order, starting from
the archive of the getting-started page. Yours will differ: take them from
`lcsas status`.

**A disc in the drive.** Where a command takes the path of a disc, the
disc must be mounted. On most desktop systems a disc you put in the drive
is mounted by itself at `/media/$USER/` followed by its label, and this
page writes that path. If yours is not, mount it with
`sudo mount -o ro /dev/sr0 /mnt/disc` and use `/mnt/disc` instead.
`lcsas verify` takes no path: it reads the disc straight from the
drive.

**When the discs are burned on another computer.** The tasks that read a
disc then run on the computer with the drive, not on the one that holds the
catalog. The cycle, the monthly checks and the test restore for that shape
are in [two-media-routine.md](two-media-routine.md); the install from the
Docker image is in [docker-install.md](docker-install.md).

Two kinds of output lines can be ignored: lines from rustic that start
with `[INFO]`, and lines from LCSAS that start with `[restic-fallback]`,
which are progress messages of its own reader and not errors. A line from
`rustic backup` that starts with `[WARN] ignoring error` cannot: it names
a file that was left out of the backup because rustic could not read it.

**The cycle.** Several tasks end with "run the cycle". That is step 11 of
the getting-started page:

```bash
rustic backup --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt ~/Documents
lcsas scan
lcsas stage
lcsas burn --session latest
lcsas burn --session latest --location Offsite_Safe
lcsas stage --clean --session latest
lcsas status
```

When a job of yours runs rustic ([your-own-backup-job.md](your-own-backup-job.md)),
the cycle starts at `lcsas scan`.

Name every folder of a repository in one `rustic backup` command. An heir
gets the newest backup by default, so with one command for each folder they
would get only the last folder
([why](../workflows/backup-and-scan.md#one-snapshot-per-backup)).

`lcsas stage` says `No packs need staging.` when the backup added nothing
new; then there is nothing to burn.

## What state is my archive in?

```bash
lcsas status
```

The first line counts the packs (a pack is one backup file in a mirror):

| Word | Meaning |
|---|---|
| `archived` | On a burned disc. |
| `staged` | In an ISO image that is not burned yet. Not on any disc. |
| `unarchived` | In the mirror only. The next `lcsas stage` takes them. |
| `pruned` | Deleted from the mirror by rustic. They may still be on discs. |

Then a `Volumes:` line with the count, and one line for each volume, with
its status and the locations that hold a disc of it:

| Status | Meaning |
|---|---|
| `STAGING` | The ISO image is made; no disc is burned yet. |
| `BURNED` | Burned, but no disc of it was read back and compared. |
| `VERIFIED` | At least one disc was read back in full and matched. |
| `CONSOLIDATING` | Its packs are being moved to a new volume. |
| `DEPRECATED` | Another volume holds everything on it. Its discs are no longer needed. |
| `LOST` | No disc of it is left in service. |

Below that come warnings, each with the command to run next. An archive in
good order shows no warning.

More detail, when you want it:

```bash
lcsas location list
lcsas location status Offsite_Safe
lcsas location discs Offsite_Safe
lcsas location copies Offsite_Safe
lcsas status --redundancy
lcsas status --stale-discs
lcsas volume show ARCHIVE_BD25_2026_0001
lcsas session list
lcsas repo list
lcsas config check
```

- `location list` shows, for each location, how many volumes it holds and
  whether it is `all current` or some packs `behind`, and how many of its
  packs are on one disc there, on two, and on three or more.
- `location status` shows what one location is missing.
- `location discs` lists the discs kept at one location, with when each
  was burned and last read back and its media batch: the list to check
  against the shelf or the safe.
- `location copies` shows the fewest copies that any pack of each
  repository's newest backup has at one location: with 2 or more, one bad
  disc there loses nothing of it. `--packs --max 1` lists the packs that
  are on only one disc there, with its label.
- `status --redundancy` lists the packs that are on fewer than two discs.
- `status --stale-discs` lists the discs that were not read back within
  the last year, or within the `verify_days` of the collection kept at
  their location.
- `volume show` shows one volume: its status, each of its discs, and what
  was recorded about it, the newest first: every check that passed or
  failed, every move, and each note, such as a stage you let through with
  `--allow-low-ecc`.
- `session list` lists the burn sessions. `STAGED` and `PARTIAL` ones still
  have discs to burn; `COMPLETE` ones have none; `CLEANED` ones have had their ISO images deleted.
- `repo list` lists the repositories and their mirrors.
- `config check` checks the config against the catalog.

## The monthly and yearly checks

A disc that is never read may have gone bad without anyone knowing. These
checks are the **owner's schedule**, for as long as you look after the
archive:

| When | What |
|---|---|
| Every month | [Read back a twelfth of the discs](#every-month-read-some-discs-back), so that each one is read once a year |
| Every month | [A test restore](#every-month-a-test-restore) |
| At once after any read error | [Burn that disc's data again](#a-disc-is-damaged-destroyed-or-lost) |
| Every year | [The cards and the META disc](#every-year-check-the-cards-and-the-meta-disc), and [the drill](#every-year-the-drill) |

Whoever keeps the discs after you has a slower
[long-term schedule](../workflows/verify-and-audit.md#long-term-schedule),
which is on every disc in `DISC_CARE.txt`.

### Every month: read some discs back

List every disc in service, the ones never read first:

```bash
lcsas status --stale-discs --older-than-days 0
```

`--older-than-days 0` lists them all. Plain `lcsas status` names
`lcsas status --stale-discs` when a disc is overdue, and that lists only
the overdue ones: not read for a year, or for the `verify_days` of the
collection kept at their location.

Read back the discs at the top of the list, about a twelfth of them, so
that every disc is read once a year. Put a disc in the drive and run, with
its label and its location:

```bash
lcsas verify ARCHIVE_BD25_2026_0001 --location Home_Shelf
```

It reads the whole disc, compares it with the checksum recorded when the
volume was staged, prints `PASS` or `FAIL` for each check, and records the
date. A disc burned before you recorded media batches gets its batch when
you add `--media-batch "<lot>"` to this command and it passes. To read
every disc of one location in one sitting, run this instead:

```bash
lcsas verify --all --location Home_Shelf
```

For each disc it asks `Insert disc LABEL kept at Home_Shelf and press Enter
(s = skip, q = quit)`, and at the end it lists each disc with its result.
Without `--location` it asks for every disc of every location, one location
after the other. Put in the disc of the place it names: two discs of one
volume have the same label, and the check is recorded for that one.

With no disc in the drive, these commands read nothing and say so.
`lcsas verify LABEL --iso` checks only the ISO image in the staging area
and reads no disc.

If a disc fails, replace it now, not next month: see
[A disc is damaged, destroyed or lost](#a-disc-is-damaged-destroyed-or-lost).
A disc that still reads well stays in service, however old it is.

How long it takes to read a disc is in
[verify-and-audit.md](../workflows/verify-and-audit.md#how-long-reading-takes):
for example, about 25 minutes for a 25 GB disc at 4x.

### Every month: a test restore

First list the discs the newest backup needs. No disc is read for this:

```bash
lcsas restore plan latest --repo family
```

Then restore it into an empty folder. The command names each disc it needs
and asks where it is mounted: put the disc in and type its path, such as
`/media/ann/ARCHIVE_BD25_2026_0001` (`/media/$USER/...` works too).

```bash
lcsas restore exec latest ~/lcsas/restore-test --repo family
```

It reads the password from the `password_file` of `[repos.family]` in
the config; `--password-file FILE` names another file.

It ends with `Restore complete!`. The files are under the restore folder
with their full original path. Compare them with the originals, then
delete the test:

```bash
diff -r ~/Documents ~/lcsas/restore-test$HOME/Documents
rm -rf ~/lcsas/restore-test
```

`diff` prints nothing when the two are the same. Files you changed since
the last backup will show as different.

This test reads the backup files from the discs, but it takes the list of
backups and the password check from the mirror on your computer. The test
that reads everything from the discs, as an heir would, is in step 6 of
[Change a password](#change-a-password). It can be run at any time, with
the password file you have, to see that the newest disc opens.

### Every year: check the cards and the META disc

Check that the password still opens each repository:

```bash
lcsas password verify --repo family --password-file ~/lcsas/passwords/family.txt
```

That checks the password file. To check a password card itself, type the
password from the card, on one line, into `~/lcsas/passwords/typed.txt`,
check that file the same way, and delete it:

```bash
lcsas password verify --repo family --password-file ~/lcsas/passwords/typed.txt
rm ~/lcsas/passwords/typed.txt
```

For share cards, type the words of any two cards into two files (or use
the card files you printed from) and check them:

```bash
lcsas password verify --repo family --share-file ~/lcsas/cards/family-shares/family-share-1-card.txt --share-file ~/lcsas/cards/family-shares/family-share-2-card.txt
```

Each prints a line that starts with `OK:` when the password still opens the
repository. Both check the mirror on your computer. A disc burned before a
password change opens only with the password of its day.

Read each META disc once a year as well. Put it in the drive and run:

```bash
lcsas meta verify /media/$USER/LCSAS_META
```

It reads every file in the disc's two lists of hashes, the `restore.sh`
and `restore.bat` an heir starts with, `keyshare/` and `metadata/` included,
and ends with `Meta disc verify PASSED` when every file matches. Any other
ending means the disc is damaged or incomplete: burn a new META disc. A
META disc built by LCSAS v1.0.0-rc11 to rc13 has no list of hashes at its
root: it still passes, with a warning that the files outside `recovery/`
were not checked. One built by an earlier LCSAS fails with `ABSENT` lines,
because it lacks files a META disc now holds.

### Every year: the drill

Restore as your heirs would have to: on a computer that is not yours or
that holds nothing of the archive, with no network, from the discs, the
printed cards and the letter only. Best is to let somebody do it who has
never done it, and to help only when they are stuck. Start with
`START_HERE.txt` on the META disc, restore one backup set, and open some of
the files. Write down the date, how long it took and what was not clear,
and correct the letter.

Do the drill also after you made a new META disc with a newer LCSAS. The
maintainer's longer list is
`docs/development/recovery/READINESS_CHECKLIST.txt` in the source
repository (not on the discs).

### When the server has no drive

When the discs are burned and read on another computer (the one with the
drive), do the same checks there, and record the result on the server with
burn receipts. The commands are in
[two-media-routine.md](two-media-routine.md#read-the-discs-back).

- **Discs kept at home:** read each one once a year.
- **Discs kept offsite:** read them on each visit, and each one at least
  once in three years. Take a computer with a drive along (for 100 GB
  discs, a BDXL drive), or take some of the discs home and bring them back
  on the next visit. `lcsas status` warns of a disc not read for 365 days,
  offsite or not. Set `verify_days = 1095` in the offsite collection
  ([collections.md](../workflows/collections.md#the-config)), and it warns
  about a disc there only after three years.
- **The monthly test restore:** on the computer with the drive, from the
  META disc, as an heir would.
- **The META disc:** `lcsas meta verify` there, whenever you read the
  other discs of its location.

## Run it from cron

`rustic backup` and `lcsas scan` can run every night without you. A stage
and a burn need someone who puts discs in.
[your-own-backup-job.md](your-own-backup-job.md) has the rules for such a job
and a script to start from: what rustic leaves out without an error, the
lock, pruning, a copy in the cloud.

- `lcsas scan` exits with 0 when all is well, with 75 when it should be
  run again later ([below](#lcsas-scan-exits-75)), and with 1 when you must
  look at it now.
- `--lock-timeout 600`, before `scan`, makes it give up with 75 after ten
  minutes when another `lcsas` command holds the catalog, or a backup holds
  the mirrors lock. Without it, the job waits. `LCSAS_LOCK_TIMEOUT=600` in
  the crontab does the same for every command.
- `lcsas status --json` prints the state of the archive for a script: how
  old the newest backup is, how much waits to be staged or burned, and how
  many discs are overdue. The fields
  are in [collections.md](../workflows/collections.md#status---json).
- Cron does not read your profile. Give the full path of each program, or
  set `PATH` in the crontab, and `LCSAS_CONFIG` if your config is not in the
  usual place.
- Hold the mirrors lock for a backup and for a `rustic forget --prune`, so
  that neither runs while a stage does
  ([the rules](your-own-backup-job.md#the-rules)). `lcsas-backup` does so
  itself.

With the Docker image, [docker-install.md](docker-install.md) has the
scripts for it.

## Restore files or one folder

While the mirror is good, no disc is needed: rustic restores from it. List
the backups, then restore one folder of one of them, written
`BACKUP:FOLDER`:

```bash
rustic snapshots --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt
rustic restore latest:$HOME/Documents ~/lcsas/restored --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt
```

From the discs, with the catalog and the mirror's list of backups still
there, first see which discs an older backup needs, by its ID from the list:

```bash
lcsas restore plan 1a2b3c4d --repo family
lcsas restore exec 1a2b3c4d ~/lcsas/restored --repo family --cache-dir ~/lcsas/restore-cache
```

A disc of any location will do: the plan takes each volume from a disc that
is in service, so once you record a damaged disc
([below](#a-disc-is-damaged-destroyed-or-lost)) it names another one.

`restore exec` restores the whole backup. If you want one folder of it in
another place, take it from the cache that `--cache-dir` kept, then delete
the cache:

```bash
rustic restore 1a2b3c4d:$HOME/Documents ~/lcsas/one-folder --repo ~/lcsas/restore-cache --password-file ~/lcsas/passwords/family.txt
rm -rf ~/lcsas/restore-cache
```

When the mirror is lost too, see
[The mirror of a repository is lost](#the-mirror-of-a-repository-is-lost).

## Add a repository

A second repository has its own password, so someone can be given one
without the other. This adds `photos`, which backs up `~/Pictures`.

Make its password and its mirror:

```bash
grep -E '^[a-z]{3,8}$' /usr/share/dict/words | shuf --random-source=/dev/urandom -n 7 | paste -sd ' ' > ~/lcsas/passwords/photos.txt
chmod 600 ~/lcsas/passwords/photos.txt
wc -w < ~/lcsas/passwords/photos.txt
rustic init --repo ~/lcsas/mirror/photos --password-file ~/lcsas/passwords/photos.txt
```

`wc` must print 7: the password is seven random words, as in step 3 of the
getting-started page. If it prints 0, the word list `/usr/share/dict/words`
is missing (on Debian and Ubuntu, the package `wamerican`); install it and
start again.

Add it to the end of the config, register it, and check the config:

```bash
cat >> ~/.config/lcsas/lcsas.toml <<EOF

[repos.photos]
mirror_path   = "$HOME/lcsas/mirror/photos"
password_file = "$HOME/lcsas/passwords/photos.txt"
sources       = ["$HOME/Pictures"]
EOF
lcsas repo add photos ~/lcsas/mirror/photos
lcsas config check
lcsas repo list
```

`config check` must say `Configuration is valid.` A table that was never
registered with `lcsas repo add` is an error there: `lcsas scan` skips it,
so no disc would hold it. `lcsas scan` then ends with the `repo add` to run
and exits 1, and `lcsas stage` and `lcsas status` print a warning naming
it, until it is registered.

**With collections.** If `lcsas.toml` has `[collections.<name>]` tables,
also add `"photos"` to the `repos` list of each collection whose location
is to hold it: `lcsas stage --collection NAME` stages only the
repositories its list names, so a repository in no list never reaches a
disc. While no list names it, `lcsas config check` and `lcsas status`
print `WARNING: repository 'photos' is in no collection`.

`password_hints` in the config is printed on every disc and card, for all
repositories. If the new password is kept by someone else, change it now,
before the card and the next `lcsas stage`, so that it names both, for
example `password_hints = "family: ask my sister Ann; photos: ask my
brother Ben"`.

Make its card before the next `lcsas stage`, as in step 10 of the
getting-started page. For one password card:

```bash
lcsas password card --repo photos --output ~/lcsas/cards/photos-password-card.txt
lcsas password verify --repo photos --password-file ~/lcsas/passwords/photos.txt
```

Print the card and write the password on it by hand; the card's check code
checks what you wrote, as in step 10 of the getting-started page.

(To split it instead, run `lcsas password split --repo photos --output
~/lcsas/cards/photos-shares` and add `split = true`, `split_threshold = 2`
and `split_shares = 5` under `[repos.photos]` in the config.)

Back it up and run the rest of the cycle:

```bash
rustic backup --repo ~/lcsas/mirror/photos --password-file ~/lcsas/passwords/photos.txt ~/Pictures
lcsas scan
lcsas stage
lcsas burn --session latest
lcsas burn --session latest --location Offsite_Safe
lcsas stage --clean --session latest
```

The estate card lists the repositories, so make it again. (Until you do,
`lcsas status` ends by saying the printed estate card is out of date.)

```bash
lcsas estate card --output ~/lcsas/cards/estate-card.txt
```

From now on the cycle has one more backup line, after the first:

```text
rustic backup --repo ~/lcsas/mirror/photos --password-file ~/lcsas/passwords/photos.txt ~/Pictures
```

**Cards to print again:** the new repository's password card (or share
cards), and the estate card for every location. The cards of the other
repositories do not change. Then make a new META disc
([below](#make-a-new-meta-disc)): it carries the new repository's locked
key files.

## Add a location

This adds a third place for discs, `Bank_Box`, and burns it a full set.

```bash
lcsas location add Bank_Box
lcsas location status Bank_Box
```

`location status` shows every pack as missing there. Stage what the
location is missing, burn it for that location, and clear the staging
area:

```bash
lcsas stage --for-location Bank_Box
lcsas burn --session latest --location Bank_Box
lcsas stage --clean --session latest
lcsas location list
```

`location list` now shows `Bank_Box` as `all current`. The discs made for
it are new volumes with new labels; they hold the same packs as the older
discs elsewhere.

From now on the cycle has one more burn, between the burn for
`Offsite_Safe` and `lcsas stage --clean`:
`lcsas burn --session latest --location Bank_Box`. While the ISO images of
a burn session are still in the staging area, that one command is all a new
location needs for that burn session: nothing has to be staged again.

Print an estate card for the new location, and keep a META disc there:
burn one more from the ISO image of your last META disc if you kept it, or
make a new one ([below](#make-a-new-meta-disc)).

When you carry a disc from one location to another, record it:

```bash
lcsas location move ARCHIVE_BD25_2026_0001 --from Home_Shelf --to Bank_Box
```

## A disc is damaged, destroyed or lost

First record what happened to the disc, with its label and the location it
was kept at. Run the one line that fits.

A disc that failed `lcsas verify`, or that is scratched or cracked,
but that you still have:

```bash
lcsas disc deprecate ARCHIVE_BD25_2026_0001 Home_Shelf
```

A disc that you destroyed yourself:

```bash
lcsas disc destroy ARCHIVE_BD25_2026_0001 Home_Shelf
```

When the disc is the last disc of its volume still in service, `disc
deprecate` and `disc destroy` first say so and ask you to type `yes`:
the volume becomes a lost volume. (A script with no terminal adds
`--yes`.)

A disc that you cannot find. It may be in a stranger's hands, and the
command says what such a person could and could not read from it. It
first asks you to type `yes`. (A script with no terminal adds `--yes`.)

```bash
lcsas disc destroy --lost ARCHIVE_BD25_2026_0001 Home_Shelf
```

If you keep two discs of one volume at the same location, each of these
commands asks which one you mean: `lcsas location discs Home_Shelf` lists
them with their disc numbers, and `--disc-number N` names one. `disc
destroy` also asks when one disc is in service and an older one there is
deprecated, as after a re-burn. The same goes for META discs
(`LCSAS_META`).

Each command says how many packs the location now lacks, and names the
stage to run. If a collection in `lcsas.toml` names the location, that is
`lcsas stage --collection NAME` (with `--partial` when the collection has
a minimum fill, which a replacement is often below), not the
`--for-location` line below. Then burn that location a replacement, and
clear the staging area:

```bash
lcsas stage --for-location Home_Shelf
lcsas burn --session latest --location Home_Shelf
lcsas stage --clean --session latest
lcsas status
lcsas location list
```

The replacement is a new volume with a new label. `location list` shows the
location as `all current` again. A deprecated disc is no longer relied on;
break it before you throw it away, because like every disc it carries the
locked key files.

When the disc was the last one of its volume, `lcsas status` shows the
volume as `LOST`. Any pack that no other volume holds is then burned again
from the mirror by the next plain `lcsas stage`. A pack that was also pruned
from the mirror is gone; the command says so.

**A stage never burns a [retired repository](#retire-a-repository)
again.** If the damaged disc holds packs of a retired repository, the
replacement carries your live repositories only, and the stage says so
and says where the retired repository's discs are. (A stage of a
collection says it too, though no collection lists a retired repository.)
From then on the location lacks those packs for good, and LCSAS counts
them apart instead of calling the location behind:

- `lcsas location list` shows the location as `all current, lacks 2 of a
  retired set`, and names the location to restore that set from;
- `lcsas status` no longer asks for a re-burn of the old volume once the
  replacement is burned, and says the same sentence;
- the estate card says it in WHERE THE DISCS ARE: `Home_Shelf lacks 2
  packs of the retired set family: restore it from Offsite_Safe.` Print
  the card again, as `lcsas status` asks.

To give the location a disc of the retired repository while its mirror
still exists, follow the steps under
[Retire a repository](#retire-a-repository). If the damaged disc was the
last disc in service of some of its packs, a plain `lcsas stage` or
`lcsas stage --for-location` stops while the mirror is still there and
prints the commands that burn them, or the `--repo` command that stages
your other repositories now. A stage of a collection does not stop: it
prints a `WARNING` with the same commands and stages the collection's
repositories.

If the retired repository's mirror is gone, its packs cannot be burned
again; the discs of it that are left are the ones to restore it from.

**A disc found again, or recorded by mistake.** Put it back in service
with its label and the location where it is now kept. It asks you to type
`yes` first:

```bash
lcsas disc reinstate ARCHIVE_BD25_2026_0001 Home_Shelf
```

If it was the volume's last disc, the volume is no longer `LOST`, and the
next `lcsas stage` no longer burns its packs again. Read the disc back
before you rely on it, above all a disc that was lost and so out of your
hands: `lcsas verify ARCHIVE_BD25_2026_0001 --location Home_Shelf`.

After any read error, discs from the same media batch may be failing too.
If you recorded the batch with `--media-batch` when you burned them, list
every disc from it, with its location:

```bash
lcsas status --media-batch "Verbatim 2309-17"
```

Without a recorded batch, read the other discs of that age back soon. The
schedule then asks for all the data to be re-burned onto fresh discs: see
[Re-burn the archive onto fresh discs](#re-burn-the-archive-onto-fresh-discs).

## Change a password

Read this before you start: **after a password change, every disc burned
before it still opens only with the old password.** Keep the old password
card, or the old share cards, until step 6 below has passed.

A password change also does not lock out someone who already has an old
disc and the old password.

1. Make the new password in a new file:

   ```bash
   grep -E '^[a-z]{3,8}$' /usr/share/dict/words | shuf --random-source=/dev/urandom -n 7 | paste -sd ' ' > ~/lcsas/passwords/family-new.txt
   chmod 600 ~/lcsas/passwords/family-new.txt
   wc -w < ~/lcsas/passwords/family-new.txt
   ```

   `wc` must print 7: the password is seven random words.

2. Add the new password to the repository, then list its keys with the new
   password:

   ```bash
   rustic key add --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt --new-password-file ~/lcsas/passwords/family-new.txt
   rustic key list --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family-new.txt
   ```

   The list has two rows. The row marked `*` belongs to the new password.
   The other row belongs to the old one: note its ID.

3. Remove the old password from the repository, before anything is staged:
   a disc staged between steps 2 and 3 opens with both passwords. Replace
   `OLD_ID` with the ID you noted:

   ```bash
   rustic key remove OLD_ID --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family-new.txt
   ```

4. Swap the files, so that `family.txt` holds the new password and
   `family-old.txt` the old one, and check:

   ```bash
   mv ~/lcsas/passwords/family.txt ~/lcsas/passwords/family-old.txt
   mv ~/lcsas/passwords/family-new.txt ~/lcsas/passwords/family.txt
   lcsas config check
   lcsas password verify --repo family --password-file ~/lcsas/passwords/family.txt
   ```

   The last line prints `OK:`. The config, the cycle and the other commands
   on this page keep naming `family.txt`, which now holds the new password.
   Keep `family-old.txt` until step 7: the older discs still need it.

5. Make the new cards. For one password card:

   ```bash
   lcsas password card --repo family --output ~/lcsas/cards/family-password-card-2.txt
   ```

   For share cards, split the new password into a new, empty folder:

   ```bash
   lcsas password split --repo family --output ~/lcsas/cards/family-shares-2
   ```

   The split names the split the catalog records for the old password and
   asks before it replaces it: type `yes`. Then check two of the new cards
   (any K, for a K-of-N split):

   ```bash
   lcsas password verify --repo family --share-file ~/lcsas/cards/family-shares-2/family-share-1-card.txt --share-file ~/lcsas/cards/family-shares-2/family-share-2-card.txt
   ```

   Print the new cards and hand them out. **Do not take the old cards back
   yet.** Each share card shows a split ID, which tells the new cards from
   the old. (For a split password, `lcsas stage` makes no disc until the
   new password has been split, because a new disc must not send an heir
   to the old cards.)

6. Burn a disc that was staged after the change, and restore from it with
   the new password. Run the cycle (back up, `lcsas scan`, `lcsas stage`,
   burn for every location). The disc it makes is the first one that opens
   with the new password. If `lcsas stage` says there is nothing to stage,
   wait until a backup has added something; until then the old cards are
   the only ones that open any disc. `lcsas stage` may say that the
   password changed and that cards made before the change name the old
   one: that is expected, and step 5 has made the new cards. `lcsas
   status` shows a warning that the password changed, and asks for a new
   password card if you have not made one since the change, until a
   `lcsas stage` has staged a volume after the change. From then on it
   names each location whose discs may open only with the old password, with
   the stage command for it, until you have burned a disc staged after the
   change for that location. (A password changed before LCSAS
   v1.0.0-rc18 has no recorded date, so `lcsas status` names no location
   for it.)

   With collections, stage each one with `--partial`
   (`lcsas stage --collection NAME --partial`): a collection held back by
   its minimum fill would otherwise get no disc that opens with the new
   password.

   Then put that newest disc in the drive, mount it at a fixed place, and
   restore from it with the new password file:

   ```bash
   sudo mkdir -p /mnt/disc
   sudo mount -o ro /dev/sr0 /mnt/disc
   lcsas restore from-disc /mnt/disc ~/lcsas/restore-test --repo family --password-file ~/lcsas/passwords/family.txt
   ```

   Give it the newest disc: its list of backups decides what is restored,
   and an older disc knows only older backups. When it asks for another
   disc, run `sudo umount /mnt/disc` in a second terminal, change the disc,
   mount it again, and press Enter. It ends with `Restore complete`.
   Compare and tidy up:

   ```bash
   diff -r ~/Documents ~/lcsas/restore-test$HOME/Documents
   rm -rf ~/lcsas/restore-test
   sudo umount /mnt/disc
   ```

7. Only now: take back and destroy the old password card or the old share
   cards, and delete the old password file:

   ```bash
   rm ~/lcsas/passwords/family-old.txt
   ```

   Delete any other copy of the old password you made. Make the estate card
   again if `password_hints` changed, and make a new META disc
   ([below](#make-a-new-meta-disc)): it carries the repository's key files
   as they are now.

[ESTATE_PLANNING.md](../ESTATE_PLANNING.md) has more on handing out and
taking back cards.

## Retire a repository

Retire a repository when you stop backing it up for good and will delete
its mirror. Its discs are kept and can still be restored; nothing is
deleted from the catalog.

Before you retire it, run `lcsas location list` and see that every
location is `all current`. If a location is behind, stage it and burn
that location's disc first, and run the cycle if a backup is not on a
disc yet. The stage is `lcsas stage --collection NAME` when a collection
in `lcsas.toml` names the location (it uses the collection's media type;
add `--partial` when the collection has a minimum fill), and
`lcsas stage --for-location <location>` when none does.

A stage never burns a retired repository again: a new location, or a
replacement for a lost or damaged disc, gets discs of your live
repositories only. To give a location a disc of a retired repository
while its mirror still exists: put back its table, run
`lcsas repo activate`, stage and burn, then retire it again. With
collections, that stage is `lcsas stage --for-location <location> --repo
photos --media-type <media type>`, with the media type of the location's
discs: a collection's stage takes a repository only while its `repos`
list names it. When its
mirror has moved or the catalog was rebuilt from discs, activate it by
its catalog ID (`lcsas repo activate <ID>`, the ID from `lcsas repo
list`): the name is refused then.

So stop the backups into it too. A backup made after `repo retire` goes on
no disc; `lcsas status` and `lcsas scan` then warn that packs of the retired
repository are on no disc, with these same steps.

```bash
lcsas repo retire photos
lcsas repo list
```

The first command prints the disc an heir starts from to restore the
retired repository; when the locations hold different discs of it, it
names one for each location. If a location still lacks some of its packs,
or some are on no disc, it says so and prints the commands that burn them.
`repo list` shows it as `retired`.

Then open `~/.config/lcsas/lcsas.toml` in an editor and delete the
`[repos.photos]` table: its heading and the lines under it. If
`[collections.<name>]` tables list it, take `"photos"` out of each `repos`
list too: `config check` refuses a list that names a repository with no
table. Check, and make the estate card again, because it names retired
repositories:

```bash
lcsas config check
lcsas estate card --output ~/lcsas/cards/estate-card.txt
```

Print the estate card for every location. Then, if you no longer want it,
delete the mirror:

```bash
rm -rf ~/lcsas/mirror/photos
```

Keep `~/lcsas/passwords/photos.txt` and the retired repository's password
card or share cards: restoring it from its discs needs the password.

To undo a retirement, the mirror must still exist. Put the
`[repos.photos]` table back in `~/.config/lcsas/lcsas.toml`, then run:

```bash
lcsas repo activate photos
lcsas config check
lcsas estate card --output ~/lcsas/cards/estate-card.txt
```

If the mirror has moved since it was retired, or the catalog was rebuilt
from discs, `lcsas repo activate photos` is refused: a retired repository
is never joined to a table by its name alone, so the table is not yet
joined to it. Activate it by its catalog ID instead, as the refusal says:
run `lcsas repo list`, find the ID of `photos`, and run
`lcsas repo activate <ID>`; then run the other two commands.

Print the new estate card for every location. `lcsas repo activate photos`
alone is not enough: without the table, `lcsas repo list` shows the
repository as `active`, but `lcsas scan` leaves it out without a word, and
`lcsas stage` refuses until the table is there.

## Back up the master catalog

Every data disc carries a copy of the catalog, but only as it was when
that disc was made. To keep a newer copy, for example on a USB stick kept
with your cards, run:

```bash
lcsas catalog backup /media/$USER/USBSTICK/catalog-backup.db
```

It is safe while cron runs `lcsas scan` or `lcsas stage`: it waits for a
command that is writing the catalog, and copies it whole. It does not
replace a file that is already there; add `--overwrite` to replace an older
backup. Do not copy `catalog.db` by hand while a command runs: the copy can
miss the latest changes, which are kept in a second file beside it.

The discs do not carry everything you need to go on if the computer is
lost. Keep these on that stick too, and renew them after each cycle:

| What | Why |
|---|---|
| the catalog backup | it knows what happened after the newest disc was made |
| `lcsas.toml` | no disc holds it: the collections, the locations, the texts |
| the burn receipts (`~/lcsas/receipts/`) | they record the discs burned since the catalog backup |
| your backup scripts and cron lines | each backup must name the same folders as before |
| the Docker image (`lcsas-1.0.0.tar.gz`) and the META disc's ISO image, if you use them | the exact tools you ran |

The stick may be kept with the discs. **Never put a password file on it**:
the password cards, or the share cards, bring those back.

## The master catalog is lost

A backup made with `lcsas catalog backup` can take its place if no
volume was staged after the backup. While no `lcsas` command runs, move
the old catalog aside with the two files SQLite keeps beside it, copy the
backup in its place, and record the discs burned since the backup from
their burn receipts:

```bash
mkdir ~/lcsas/catalog-old
mv ~/lcsas/catalog.db ~/lcsas/catalog-old/
mv ~/lcsas/catalog.db-wal ~/lcsas/catalog.db-shm ~/lcsas/catalog-old/
cp /media/$USER/USBSTICK/catalog-backup.db ~/lcsas/catalog.db
lcsas catalog import-receipts ~/lcsas/receipts/*.json
```

The second `mv` says `cannot stat` for a file that is not there; that is
fine. Move those files, do not leave them: SQLite keeps the latest
changes in `catalog.db-wal` beside the catalog, and would apply that file
to the backup. Leave the other files there, such as
`catalog.db.estate-card`. The last line records each disc burned after
the backup; a receipt already recorded is skipped. Then record again
whatever else you did after the backup, as step 3 below says.

If `import-receipts` says that a volume's number is above every label in
the catalog, a volume was staged after the backup, and the newest disc
carries a newer copy of the catalog than the backup: rebuild the catalog
from the discs as below. Do the same when you have no backup.
`lcsas stage` checks the burn receipts in `~/lcsas/receipts` too: it
refuses while one names a disc numbered above every disc the catalog
knows, or a disc the catalog does not know was burned. It cannot see a
volume that was staged after the backup and not burned yet.

The master catalog is the file `~/lcsas/catalog.db`. If it is gone, any
LCSAS command says `No catalog at ~/lcsas/catalog.db`. If it is damaged,
any LCSAS command says that the catalog is damaged or is not a catalog.

**Do not run `lcsas init`.** That makes an empty catalog; the archive would
then get new repository IDs and burn everything again beside the discs you
have. Rebuild the catalog from the discs instead: every data disc carries a
copy of the catalog as it was when that disc was made.

1. If a file is still at `~/lcsas/catalog.db` (a damaged catalog, a
   backup that is out of date, or an empty one made by a mistaken
   `lcsas init`), move it aside first and keep it, with `catalog.db-wal`
   and `catalog.db-shm` when they are there (its latest changes may be in
   `catalog.db-wal`; moved together, the old catalog stays whole):

   ```bash
   mkdir ~/lcsas/catalog-before-rebuild
   mv ~/lcsas/catalog.db ~/lcsas/catalog-before-rebuild/
   mv ~/lcsas/catalog.db-wal ~/lcsas/catalog.db-shm ~/lcsas/catalog-before-rebuild/
   ```

   Then take the data disc with the highest number at any location, not
   only among the discs nearest to you: each location has its own discs,
   and the newest may be kept at the other one. A catalog rebuilt from a
   lower number knows nothing of the discs staged after it, and the next
   stage would give their label numbers to new volumes. Put that disc in
   the drive and rebuild:

   ```bash
   lcsas catalog rebuild /media/$USER/ARCHIVE_BD25_2026_0005 --output ~/lcsas/catalog.db
   ```

   It prints what it found, and then what it could not know. The newest
   disc is the one that matters: its catalog lists every older disc. The
   discs of its burn session that the rebuild lists (no record of where
   they are kept, or of whether they were burned) are recorded in step 2.
   With a drive for each disc, more than one disc may be named in the one
   command, each once; with one drive, read only the newest disc, or copy
   `catalog.db` and `volume_info.json` of each disc into a folder of its
   own and name those folders.

   The rebuild refuses a catalog file that already holds records. To read
   a disc with a higher number found later, move the rebuilt catalog aside
   as above and rebuild from that disc (the rebuild prints those steps).
   It also refuses discs of two archives, naming each disc and its backup
   sets (repositories): leave out the discs of the other archive.

2. Record the discs of the newest burn session. The copy on a disc was made
   just before that disc was burned, so it does not know where the discs
   of its own burn session went. For each location that has one, put the
   disc in the drive and run the line for it (the rebuild's own message
   adds `--catalog`; with the catalog at its usual path that is not
   needed):

   ```bash
   lcsas verify ARCHIVE_BD25_2026_0005 --location Home_Shelf
   lcsas verify ARCHIVE_BD25_2026_0005 --location Offsite_Safe
   lcsas verify ARCHIVE_BD25_2026_0005 --location Bank_Box
   ```

   Do the same, with its own label, for every other disc the rebuild lists:
   a volume of that burn session staged before the newest disc, whose disc
   was not read, comes back with no record of whether it was burned.

3. Record again whatever you did after that newest disc was staged. The
   rebuilt catalog cannot know it: a disc deprecated, destroyed or lost
   ([above](#a-disc-is-damaged-destroyed-or-lost)), a repository retired
   ([above](#retire-a-repository)), old volumes deprecated after a
   consolidation ([below](#consolidate-old-volumes)).

   A password split made after that disc was staged is not in the rebuilt
   catalog either. The rebuild then prints a paragraph that starts
   `The rebuilt catalog records no password split for 'family'`. Do not split
   the password again: that would make the cards you handed out useless.
   Record the split you have from one of its share cards, which makes no
   new cards:

   ```bash
   lcsas password split --repo family --record-existing --share-file ~/lcsas/cards/family-shares/family-share-1-card.txt
   ```

   Run it only when the rebuild named the repository.

4. Scan the mirrors, mark the newest burn session as done (its ISO images
   are long gone), and look at the result:

   ```bash
   lcsas scan
   lcsas stage --clean --session latest
   lcsas status
   lcsas location list
   ```

   `status` must list the volumes you hold. Compare `location list` with
   the discs that are really at each location before you burn anything.

### With no drive on the catalog computer

Rebuild on the computer with the drive, where LCSAS is installed, and copy the
result. Put in the data disc with the highest number at any location (the
newest disc may be kept at the other location) and run:

```bash
mkdir ~/catalog-rebuilt
lcsas catalog rebuild /media/$USER/ARCHIVE_BD25_2026_0005 --output ~/catalog-rebuilt/catalog.db
```

It lists the discs it has no record of. For each one, with that disc in the
drive, and its own label and location:

```bash
lcsas --catalog ~/catalog-rebuilt/catalog.db verify ARCHIVE_BD25_2026_0005 --location Home_Shelf
```

Then copy `~/catalog-rebuilt/catalog.db` to the catalog's place on the other
computer, after you have moved the old files aside as in step 1 above. Import
the burn receipts you kept on this computer, which adds the discs burned
later: `lcsas catalog import-receipts`. Go on with step 3.

## The mirror of a repository is lost

The folder `~/lcsas/mirror/family` is gone or its disk has failed, and the
catalog is still there. If you have another copy of the mirror, such as the
[remote copy](your-own-backup-job.md#a-remote-copy-of-the-mirror) your backup
job makes, put it back at the same path, as the user who runs LCSAS, and run
`lcsas scan`; you are done.

**Never run `rustic init` at that path.** It makes a different repository
with new keys. LCSAS may take it for the old one: new discs would then carry
its key files under the old name, and every file would be burned again.

Without another copy, put the mirror together from the discs. It comes back
as it was at the newest disc of the location you build it from; the next
backup adds what is newer.

1. Choose the location to build it from. The catalog is still there, so
   ask it:

   ```bash
   lcsas location list
   lcsas location discs Home_Shelf
   ```

   Take a location that `location list` shows as `all current` (or as
   `holds every burned pack`), and of its discs the data disc with the
   highest number: the second command lists them. Do not take the highest
   number of all your discs without looking: it can be a disc of a
   location that is behind. A data disc lists only the backups whose packs
   are all on the discs of its own location, and its pack list names only
   those discs, so the newest disc of a location that is behind can list
   few backups, or none. When no location is `all current`, take the one
   that is the fewest packs behind; step 4 gets the rest from the others.

   Put that disc in and find the repository's folder on it. Each
   `metadata/` folder says which repository it is:

   ```bash
   DISC=/media/$USER/ARCHIVE_BD25_2026_0005
   grep -H '^name=' "$DISC"/metadata/*/LCSAS_BACKUP_SET.txt
   ```

2. Copy its key, index and snapshot files, with the name that `grep` printed
   between `metadata/` and `/LCSAS_BACKUP_SET.txt` in place of `ID`:

   ```bash
   NEW=~/lcsas/rebuilt/family
   mkdir -p "$NEW"
   cp -R "$DISC"/metadata/ID/{config,index,keys,snapshots} "$NEW"/
   cp "$DISC"/metadata/ID/LCSAS_PACKS.txt "$NEW".packs
   chmod -R u+w "$NEW"
   ls "$NEW"/snapshots | wc -l
   ```

   The last line counts the backups the disc lists. **If it prints 0,
   stop.** This disc lists no backup of the repository, so a mirror made
   from it has no history, and the next backup would store every file
   again. Delete `$NEW` and `$NEW.packs` and start again at step 1 with
   the newest disc of another location.

3. Copy its packs. A disc holds packs of every repository, and only those on
   the list may go into this mirror. Save this as `~/gather.sh`:

   ```bash
   # usage: sh gather.sh NEW_MIRROR DISC
   grep -v '^#' "$1.packs" | while IFS='|' read -r id size labels; do
       [ -n "$id" ] || continue
       d=data/$(printf %.2s "$id")
       if [ ! -f "$1/$d/$id" ] && [ -f "$2/$d/$id" ]; then
           mkdir -p "$1/$d"
           cp "$2/$d/$id" "$1/$d/"
       fi
       [ -f "$1/$d/$id" ] || echo "still missing: $id, on $labels"
   done
   ```

   Run it with the newest disc in, then with each disc it still names, until
   it prints nothing. After each swap, set `DISC` again to the folder of the
   disc that is in:

   ```bash
   sh ~/gather.sh "$NEW" "$DISC"
   ```

   When a disc cannot be read, use another disc that holds the pack.

4. Check it. Every pack is read:

   ```bash
   rustic check --read-data --repo "$NEW" --password-file ~/lcsas/passwords/family.txt
   ```

   It must report no `ERROR`. One that says a pack `is referenced by the
   index` but `not present` is a pack that no disc of this location
   holds. **Do not run `rustic repair index` yet.** A disc at another
   location may hold that pack: the list you copied in step 2 names only
   the discs of one location. For each other location, put its newest
   data disc in, set `DISC` to its folder, copy its list over the one you
   have, and gather again, from that disc and from each disc it names:

   ```bash
   cp "$DISC"/metadata/ID/LCSAS_PACKS.txt "$NEW".packs
   sh ~/gather.sh "$NEW" "$DISC"
   ```

   Then run the check again. Only a pack that is still `not present`
   after every location's discs was never on a disc. For those, and only
   then, run `rustic repair index` with the same `--repo` and
   `--password-file`, and check again. It takes those packs out of the
   index: a backup that needed one was not on the discs yet, and the next
   backup stores its files again.

5. Put it in place (copy it to the server first, when you built it on the
   computer with the drive), back up, and look:

   ```bash
   mv "$NEW" ~/lcsas/mirror/family
   lcsas config check
   lcsas scan
   rustic backup --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt ~/Documents
   lcsas scan
   lcsas status
   ```

   Do not run `lcsas repo add`: the catalog still knows the repository. The
   first `scan` records the packs that were on no disc as pruned; when there
   are many it stops with exit code 75 and asks for `lcsas scan --yes-prune`,
   which is right here. `status` must still list every volume; the packs it
   shows as `unarchived` are what the new backup added.

## The computer is lost

Everything on it is gone: your files, the mirrors, the catalog, the config
and the password files. You have the discs, the cards and, if you kept one,
the stick of [Back up the master catalog](#back-up-the-master-catalog). Do
this in order:

1. **Your files first.** Restore each backup set from the discs of one
   location with the META disc, as an heir does (`START_HERE.txt` on it), and
   put the files back at their old paths. A backup made before the files are
   back would record empty folders as the newest state, and an heir's
   restore takes the newest.
2. **LCSAS.** Install the release you had, from
   [getting-started.md](getting-started.md), steps 1 and 2, or from the
   [Docker image](docker-install.md). Use the same paths as before.
3. **The password files.** Type each password from its card into its file, on
   one line, and `chmod 600` it. For share cards, `lcsas password combine`
   makes the file. Check a password card with its code:

   ```bash
   lcsas password card --check ~/lcsas/passwords/family.txt --code 0000
   ```

4. **The config.** Copy `lcsas.toml` from the stick. Without it, write it again
   (getting-started, step 5) with the same repository names and label prefix,
   which are in `CONFIG_SUMMARY.txt` on each data disc, and the same location
   names, which you wrote on the discs.
5. **The catalog.** Copy the backup from the stick, or rebuild it from the
   newest disc: see [The master catalog is lost](#the-master-catalog-is-lost).
   Do not run `lcsas init`.
6. **The mirrors.** Put each one together from the discs: see
   [The mirror of a repository is lost](#the-mirror-of-a-repository-is-lost).
   Do not run `rustic init`.
7. **Check, then start again.** `lcsas config check`, `lcsas scan`,
   `lcsas status` and `lcsas location list` must show the volumes you hold,
   where you hold them. Then run the cycle.

## Consolidate old volumes

Consolidation moves the packs of several old volumes onto one new volume,
so that the old discs are no longer needed. It is worth doing when old
discs hold little that is still in use (after `rustic forget --prune`
removed old backups), or to move to larger discs. The packs must still be
in the mirror.

Show the plan. Name the volumes, and the media type of the new volume when
it is not the `media_type` of your config (`--media-type`). Start with the oldest volumes in `lcsas status`:
the plan shows how many of their packs are still in use (`Active packs`)
and how many new volumes would hold them (`Volumes needed`). When it needs
about as many volumes as you named, consolidating them gains nothing.

```bash
lcsas consolidate ARCHIVE_BD25_2026_0001 ARCHIVE_BD25_2026_0005 --media-type BD25
```

Stage the new volume. It asks you to type `yes`:

```bash
lcsas consolidate ARCHIVE_BD25_2026_0001 ARCHIVE_BD25_2026_0005 --media-type BD25 --execute
```

Burn the new volume for every location. `lcsas burn` reads each new disc
back, which is the verify that the command's own "Next steps" ask for:

```bash
lcsas burn --session latest
lcsas burn --session latest --location Offsite_Safe
lcsas burn --session latest --location Bank_Box
```

Only then mark the old volumes as no longer needed, and clear the staging
area:

```bash
lcsas consolidate --deprecate ARCHIVE_BD25_2026_0001 ARCHIVE_BD25_2026_0005
lcsas stage --clean --session latest
lcsas status
```

`--deprecate` prints the plan again. It then names the old volumes and their discs,
says that this cannot be undone, and asks you to type `yes` (`--yes` skips
the question, for scripts).

It refuses, and changes nothing, while a disc of a new volume that holds
their packs was never read back (a `burn-iso --no-verify` receipt) or
failed its last check: it names each such disc and the
`lcsas verify LABEL --disc --location LOCATION` to run first. A disc
that fails that check again is bad: record it with
`lcsas disc deprecate LABEL LOCATION`, and burn it again as
`lcsas status` says.

It also refuses while a location where an old volume has a disc has no
disc of the new volumes: burn the session there too, as above. To go
ahead without that disc, add `--allow-fewer-locations`; the question then
says how many packs each location will no longer hold on any disc in
service. This can be undone: afterwards `lcsas stage --for-location
LOCATION`, then a burn, puts those packs back on a new disc there. Keep
the old discs at that location until that disc is burned.

`status` shows the old volumes as `DEPRECATED`,
and their discs are recorded as deprecated discs, no longer in service.
They may be kept or destroyed, except at a location the deprecation left
without some of their packs (above): keep those until a new disc there
holds them. Record each one you destroy with `lcsas disc destroy`, as in
[A disc is damaged, destroyed or lost](#a-disc-is-damaged-destroyed-or-lost).

To give up after `--execute` and before burning, run
`lcsas session abort latest`: the old volumes go back to `VERIFIED`. It
names the session and the volumes it deletes, and asks you to type `yes`.

## Re-burn the archive onto fresh discs

After any read error, the schedule says to re-burn all the data onto fresh
discs at once (`DISC_CARE.txt` on every disc says the same). This is a
consolidation of every volume: `--all` takes every `VERIFIED` volume, so
no label has to be typed. Show the plan first:

```bash
lcsas consolidate --all --media-type BD25
```

Then stage it, burn it for every location, and only then mark the old
volumes as no longer needed, as in
[Consolidate old volumes](#consolidate-old-volumes):

```bash
lcsas consolidate --all --media-type BD25 --execute
lcsas burn --session latest
lcsas burn --session latest --location Offsite_Safe
lcsas burn --session latest --location Bank_Box
lcsas consolidate --deprecate --all
lcsas stage --clean --session latest
lcsas status
```

**With collections on different media types**, `--all` would put
everything on one medium at every location. Do it once for each collection
instead, and finish one collection before you start the next. `--collection`
takes its location and its media type from the config, and `--all` then
takes only the volumes whose discs are all at that location:

```bash
lcsas consolidate --all --collection bank --execute
lcsas burn --session latest
lcsas consolidate --deprecate --all --collection bank
```

`--all` leaves out a volume that also has a disc at another location, and
names it. A volume is consolidated once, so do such a volume by its label,
for one location first; then its packs go to the other location with that
collection's own stage. Here `LABEL` has discs at `Bank_Box` (the
collection `bank`) and at `Home_Shelf` (the collection `home`):

```bash
lcsas consolidate LABEL --collection bank --execute
lcsas burn --session latest
lcsas consolidate --deprecate LABEL --allow-fewer-locations
lcsas stage --collection home --partial
lcsas burn --session latest
```

After `--deprecate`, `Home_Shelf` holds those packs on no disc in service.
Keep the old discs there until the last burn is done.

With `--deprecate`, `--all` takes every `CONSOLIDATING` volume: the old
volumes the `--execute` step marked, not the new ones. It refuses, and
changes nothing, while a pack of an old volume is on no new disc yet, or
only on new discs that were not read back or failed their last check, or
while a location where an old volume has a disc has no new disc, as in
[Consolidate old volumes](#consolidate-old-volumes).

What `--all` does not re-burn:

- Packs pruned from the mirror. Consolidation stages from the mirror, so a
  pack that only older snapshots need stays on the old discs alone. The plan
  lists them under `Pruned left behind`. Keep those old discs if you want
  those snapshots.
- The volumes of a [retired repository](#retire-a-repository). A stage
  never burns a retired repository again, so `--all` leaves out every
  volume holding its packs, says which, and they keep their discs.

The whole plan is staged at once. When the staging area cannot hold it,
`--execute` stops before changing anything and says so. Then consolidate
a few volumes at a time instead, naming their labels oldest first (`lcsas
status` lists them), and burn each group before staging the next.

## Make a new META disc

Make a new META disc after every LCSAS upgrade, and when you add a
repository or change a password. (The
[generic META disc](../workflows/meta-disc.md#the-owners-meta-disc), built
without your config, needs a new one only after an upgrade.) Before you
upgrade, read [docker-install.md](docker-install.md#upgrade): what to finish
first, what changed in each release, and how to go back. It holds for an
install without Docker too. Keep the old META discs with the others:
an heir uses the newest, and an older one if the newest will not run.

LCSAS was installed from a source folder, `~/lcsas-src`, into
`~/lcsas-venv` (step 1 of the getting-started page). To move to a new
release, update that folder and install it; `git tag --list 'v*'` lists
the releases, and the newest without `rc` in its name is the one to use
(here `v1.0.1`). Skip this block when LCSAS itself has not changed:

```bash
cd ~/lcsas-src
git fetch --tags
git checkout v1.0.1
~/lcsas-venv/bin/pip install -e ".[zstd]"
lcsas --version
```

When a release changes the catalog's format, the first command that
writes the catalog (a cron `lcsas scan` too) upgrades it, and an older
LCSAS can no longer open it. Before it changes anything it saves the
catalog as it was beside it, for example
`~/lcsas/catalog.db.v10-before-upgrade`, and says so. An older LCSAS can
still open that copy; keep it until the new release has run for a while.

Since v1.0.0-rc16, `lcsas stage`, `lcsas consolidate --execute` and
`lcsas meta build` refuse to run while a `password_file` is inside a
mirror (in its `keys/` folder, say), because they copy from the mirrors
onto every disc; `lcsas config check` names each such file. Move the
file out of the mirror and change `password_file` to its new place.
`lcsas scan` and `lcsas restore` still run (#1200). If a password file
was in a mirror and a session staged by an earlier release still waits
to be burned, its discs may carry that file: abort it with
`lcsas session abort ID` and stage it again before you burn.

If you move up from v1.0.0-rc7 or older while a burn session waits to
be burned, that LCSAS recorded the `[defaults]` location on every volume
it staged, even with `lcsas stage --for-location`, so the location its
discs are for is not known (#1204). If you staged it without
`--for-location`, it is the `[defaults]` location. `lcsas status` shows
those volumes `(for a location not known)`. Name the location when you
burn them:

```bash
lcsas burn --session ID --location <location>
```

A burn receipt names its location itself, so
`lcsas catalog import-receipts` records those discs where the receipt
says. Until then, `lcsas stage --for-location` and
`lcsas stage --collection` refuse to stage the session's packs again,
and `lcsas burn` without `--location` refuses to burn it. Both say what
to do first, as `lcsas status` does for those volumes:

- a disc of it was burned but is not recorded: record each disc with
  `lcsas verify <label> --disc --location <where it is kept>`, or import
  its receipt;
- its stage did not finish: `lcsas session abort ID`;
- the session waits to be burned: burn it as above, import its
  receipts, or, only when no disc of it was burned, discard it with
  `lcsas session abort ID`;
- it was staged before a password was split: discard it with
  `lcsas session abort ID` and stage again, as for any session staged
  before a split (when a volume of it already has a disc at the same
  location, the message names the abort with
  `--allow-incomplete-location`: type the command as it is printed, then
  stage and burn at once);
- its ISO images are gone: import the receipts of discs burned on
  another computer; otherwise `lcsas catalog reconcile --fix` deletes
  the volumes.

Then build, check and make the ISO image, as in step 12 of the
getting-started page. `make fetch-recovery` downloads the pinned tools
that go on the disc the first time (about 600 MB) and only checks them
after that. The `rm` line deletes the image of the last META disc, if you
kept it: `meta build` does not write over it, and it must not be burned as
the new one. `meta build --iso` must say `Meta disc verify PASSED` and end
with the image's SHA-256.

```bash
cd ~/lcsas-src
make fetch-recovery
rm -f ~/lcsas/meta.iso
lcsas meta build --output ~/lcsas/meta --iso ~/lcsas/meta.iso
```

Put in a blank disc and burn it, once for each location (three times
with `Bank_Box`). `burn-iso` uses the drive of the config, reads the disc
back and compares it with the ISO image:

```bash
lcsas burn-iso ~/lcsas/meta.iso
```

Write `LCSAS_META` and the date on each disc, and record each one with
the location it goes to (`lcsas status` then lists them on its
`META discs:` line):

```bash
lcsas meta record --location Home_Shelf
```

When the new disc replaces an older META disc at that location, record the
older one's fate as for any disc, with the label `LCSAS_META`
(`lcsas location discs Home_Shelf` shows the disc numbers):

```bash
lcsas disc deprecate LCSAS_META Home_Shelf --disc-number 1
```

Then delete the folder. Keep `meta.iso` if you may want one more META disc
later (for a new location); otherwise delete it too:

```bash
rm -rf ~/lcsas/meta ~/lcsas/meta.iso
```

## When a command stops

Most messages say themselves what to do. These need more words. For a restore
that stops, see [TROUBLESHOOTING.md](../TROUBLESHOOTING.md).

### `Waiting for the catalog lock: held by '...' (pid N, ...)`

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
  (`lcsas scan` also exits 75 for reasons of its own: see
  [below](#lcsas-scan-exits-75).)

The lock lives in `<catalog>.lock`.  **Never delete it manually.**  The
kernel releases the underlying `flock` automatically the instant the
holding process exits (even on a crash or `kill -9`); the file itself is
inert and removing it does not unstick anything — it only discards the
holder-identity stamp the next waiter would have read.

### The `lcsas` exit codes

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

### `lcsas scan` exits 75

Exit code 75 (`EX_TEMPFAIL`) means "try again", not "broken".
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

### `Mirror of '<set>' is damaged: N pack file(s) are missing but its index still needs ...`

A pack file went missing from a mirror's `data/` folder while the mirror's index
still lists it: a disk fault, an fsck, a stray delete.  It is not a
prune, so LCSAS does not record it as pruned: `scan` exits 1,
and `stage` refuses when the lost file holds a tree of a snapshot, or
when it would have to stage the lost file.

The message lists each lost pack with its path and the discs that hold
it.  If you keep a remote copy of the mirror, copy each file back from there.
Else mount one of those discs and copy each file back:

    cp /mnt/disc/data/98/98f010e8...  <mirror>/data/98/98f010e8...
    rustic -r <mirror> --password-file <password file> check
    lcsas scan

`rustic check` must report no missing pack, and `lcsas scan` then runs
clean.  A pack that is on no disc comes back only from a remote copy of the
mirror. Without one, let rustic rebuild what it can
(`rustic repair index`, then a new backup) and expect the snapshots
that needed the pack to be incomplete.

### `Mirror of '<set>' is damaged: N pack file(s) are CORRUPT ...`

A pack file is in the
mirror, but its content does not match its name: a disk fault, a
copy cut short, or a backup that had not finished writing it.  **If a backup
was running, wait until it has ended, run `lcsas scan`, and stage again.** When
the message comes back, the file is damaged.  (A backup job that holds the
[mirrors lock](your-own-backup-job.md#the-rules) never causes this.)  `stage` reads every pack before it burns it, so the
damage does not reach a disc; a pack that is on discs already is not read
again until something stages it.  The message lists each pack with the
discs that hold a good copy.

- **You keep a remote copy of the mirror:** copy the file back from there.
- **On a disc:** mount that disc and copy the file back over the bad one,
  as for a missing pack above.
- **On no disc, and no remote copy:** move it out of the mirror (keep it: part of it may be readable),
  run `rustic repair index`, then back up again with `rustic backup
  --force` (it reads every file again); what your files still hold is
  stored again, and older snapshots that needed the pack stay
  incomplete.

Then run `rustic check --read-data`, `lcsas scan` and `lcsas stage`.  To
find such damage while discs and files can still repair it, read a part
of the mirror each month, for example
`rustic check --read-data-subset 1/12` in January, `2/12` in February.

## How LCSAS finds the config and the passwords

**The config.** `--config FILE` if you give it, before the command; else the
file named by the environment variable `LCSAS_CONFIG`; else
`~/.config/lcsas/lcsas.toml` (`$XDG_CONFIG_HOME/lcsas/lcsas.toml` when that
variable is set).

**The catalog.** `--catalog FILE`, else `catalog` in the `[paths]` table of the
config. Only `lcsas init` makes a new catalog. Any other command says
`No catalog at ...` when there is none; do not answer that with `lcsas init` on
an archive that has discs, see
[The master catalog is lost](#the-master-catalog-is-lost).

**The passwords.** `password_file` in the `[repos.NAME]` table names the file
that holds the repository's password on its first line. LCSAS gives that file's
name to rustic, with `--password-file`. It takes no password on the command
line, and reads none from `LCSAS_PASSWORD` or `RESTIC_PASSWORD`. (`restore.sh`
on the META disc does read `LCSAS_PASSWORD`.) Password files are never copied
to a disc, so the cards are the only other copy.

**A test archive.** Give it another `label_prefix` than your real one. Two
archives with the same prefix have discs whose labels look alike. The restore
scripts refuse a data disc of another archive, but a person cannot tell them
apart by the label.
