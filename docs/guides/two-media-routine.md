# The routine: two collections, burned on another computer

This page is for an owner whose archive has this shape:

- a **server** keeps the mirrors, the master catalog and the staging area. It
  has no disc drive. LCSAS runs there from the Docker image
  ([docker-install.md](docker-install.md)), or installed.
- a **writer computer** has the disc writer. LCSAS is installed there
  ([getting-started.md](getting-started.md), step 1), the same release as on
  the server. It needs no config, no catalog and no password. The package
  `lcsas-burner` does steps 4 to 6 below with two commands
  ([debian-packages.md](debian-packages.md#use-it)).
- two **collections** hold the same backup sets at two locations, on two media
  types: here `home` (`home-shelf`, 25 GB BD-R) and `offsite` (`offsite`,
  100 GB M-DISC, at least half full). Each one restores on its own.

Do it every month, or whenever enough has changed. Each step says where to
type it.

- [The cycle](#the-cycle)
- [The next cycle](#the-next-cycle)
- [Read the discs back](#read-the-discs-back)
- [The monthly test restore](#the-monthly-test-restore)
- [The META disc](#the-meta-disc)

## The cycle

### 1. Back up, on the server

When a job of your own backs up and scans every night
([your-own-backup-job.md](your-own-backup-job.md)), there is nothing to type
here: see in `lcsas status` that the newest backup of each repository is as
new as it should be, and go on with step 3. Else:

```bash
lcsas-backup
```

It makes **one snapshot of each repository**, with every folder that
`sources` lists for it in `lcsas.toml`, and then runs `lcsas scan`. One
snapshot, because an heir's restore takes the newest one only: with one
backup per folder, that would be the last folder alone. A folder that is
missing or empty stops it before anything is backed up: most often its disk
is not mounted. To back up some of the repositories only, name them:
`lcsas-backup photos`.

Each repository must end as `backed up`, and the command with exit code 0.
**`backed up WITHOUT these files` is not a good backup.** Under it stand
rustic's lines that start with `[WARN] ignoring error`, each with a file it
could not read, most often with `Permission denied`: rustic saved the
snapshot without that file. Make the file readable for the user who runs the
backup, and back up again. (The wrappers run as you, with every group you
are in.)

By hand, or for another option of rustic, the same is one command for each
repository, with every folder of that repository in it:

```bash
export LCSAS_SRC="/srv/documents /srv/photos"
rustic-c backup --repo /srv/lcsas/mirror/documents --password-file /srv/lcsas/passwords/documents.txt /srv/documents
rustic-c backup --repo /srv/lcsas/mirror/photos --password-file /srv/lcsas/passwords/photos.txt /srv/photos
```

There you look for a `[WARN] ignoring error` line yourself: rustic still
ends as if all went well.

### 2. Scan, on the server

```bash
lcsas scan
lcsas status
```

`lcsas-backup`, or your own job, has scanned already; after a backup by hand, this is the
scan. It must exit without an error. Exit code 75 means that part of a
mirror could not be read: mount it and scan again.

### 3. Stage each collection, on the server

**The order matters: stage last the collection whose location takes
everything.** Labels are numbered in the order the volumes are staged,
across all collections, and an heir starts a restore with the data disc
that has the highest number. Here `home` takes everything each time: every
repository, no minimum fill, no `max_volumes`. Staged last, its newest
disc has the highest number of the whole archive and lists every backup.
`offsite` waits for half a disc, so its newest disc can be behind: it must
not be the highest number.

Set the order once, on the server, in `~/.profile` (and in the crontab,
when cron stages):

```bash
export LCSAS_STAGE_ORDER="offsite home"
```

Then look at the plans (they show the discs and the space each needs),
and stage:

```bash
lcsas-stage-all --dry-run
lcsas-stage-all
```

`lcsas-stage-all` runs `lcsas stage --collection NAME` for each name in
`LCSAS_STAGE_ORDER`, in that order. A collection with nothing new does
not stop it; any other failure stops it before the collections after it,
so that none of them gets its numbers ahead of the one that failed. Do
what the stage says, then run `lcsas-stage-all` again. Its last lines name
each collection: `done`, `nothing to stage` (its location has everything),
or `NOT up to date` with the reason: volumes staged earlier still wait for
their discs (burn those, or import their receipts, as that stage said
above), or the stage left its last volume out for the minimum fill (the
line names the `--partial` stage that takes it now; see below for when).
(It was installed
with the wrappers; with LCSAS installed without Docker, it is
`docker/lcsas-stage-all` in the source folder. By hand, the same is
`lcsas stage --collection offsite`, then `lcsas stage --collection home`.)

What the stages print:

- `Nothing staged: ...` is normal for `offsite`: its last disc would be less
  than half full, so its packs wait for a later cycle. So is `Not staging
  the last volume: ...` after the full discs. Either way the stage says that
  the discs at `offsite` do not restore the newest backup until that disc is
  staged, and names the command that stages it now
  (`lcsas stage --collection offsite --partial`). `home` has no minimum
  fill: its last disc is made however full it is.
- **When to answer that with `--partial`.** Let it wait when nothing
  presses: a part-empty 100 GB disc is the price. Stage it now with
  `--partial` when you are about to visit `offsite` anyway; when the
  `offsite is behind` line of `lcsas status` is a `WARNING` (its oldest
  pack has waited more than 180 days; the stage says so too); after a
  password change; and when it replaces a disc that failed or is lost.
  After a `--partial` stage of `offsite`, stage `home` again too if it has
  anything new, so that it stays the last one staged.
- `No packs need staging.` means the location already has everything.
  `No packs need staging for offsite now, but offsite is not up to date:
  ...` means that volumes staged for it earlier still have no disc
  recorded: the lines after it name them and the step for each (burn the
  session, or import its receipts). Finish that first.
- When you have blanks of several sizes for a location, list them in its
  collection: `media_types = ["MDISC100", "MDISC50", "MDISC25"]` in place of
  `media_type`. The discs are planned on the largest, and the last disc of a
  stage goes on the smallest size that holds what is left. "Half full" is
  then half of that smaller disc, so `offsite` waits less often; without
  `min_fill_pct` it never waits
  ([collections.md](../workflows/collections.md#several-disc-sizes-media_types)).
- `Extra copies on ...`: the room left on the last disc is filled with
  second copies of packs that the location already has, those with the
  fewest copies first. When one disc there fails, the files with a second
  copy still come back from the other discs at that place. The error
  correction and the burn then take as long as for a full disc, up to
  several hours for a 100 GB one. To leave the rest of the disc blank,
  add `--no-fill` to the stage, or `fill_last_volume = false` to the
  collection
  ([collections.md](../workflows/collections.md#extra-copies-on-the-last-disc)).

Each stage makes a burn session and prints its ID. `lcsas status` lists the
new volumes, each with the location it is for: `(for offsite)`. The label
shows it too: `..._MD100_...` goes offsite, `..._BD25_...` stays home. The
label also shows the size of blank each volume needs: `..._MD25_...` is a
25 GB M-DISC.

**Rounds, when the staging area is small.** With `max_volumes = 2` in a
collection (or `--max-volumes 2` on one stage), a stage makes two volumes
at most and says `Staging 2 of the 5 planned volumes`. That location then
needs several rounds: steps 3 to 7, again and again, until the stage no
longer prints that line and `lcsas location list` shows the location as
`all current` (for `offsite`, until only the part-full last disc waits).
**Until the last round is burned, that location's discs do not restore
the newest backup**; `lcsas status` says so in a line that starts `Next:
offsite is behind`. Do the rounds one after the other, not a month apart.

**Finish the rounds of `offsite` first, then stage `home`.** A later round
gets higher numbers than the discs staged before it. With `home` staged in
between, it has nothing new after the last round, and the highest number
of the archive is then a disc of `offsite`, which can be behind. So while
`offsite` needs more than one round, do not use `lcsas-stage-all`: repeat

```bash
lcsas stage --collection offsite
```

with steps 4 to 7 for each round, until it no longer says `Staging ... of
the ... planned volumes`. Then `lcsas stage --collection home`. When that
would leave `home` without the new backups for too long, stage `home` first
as well; when it then has nothing new after the last round, the estate card
still names the location to start with (print it again when `lcsas status`
asks for it), and a disc that lacks newer backups says so on the screen.

### 4. Copy the ISO images to the writer computer

On the server, write down the hash of every ISO image:

```bash
cd /srv/lcsas/staging
sha256sum */*.iso > /srv/lcsas/transfer/SHA256SUMS
```

On the writer computer (`server` is the server's name):

```bash
mkdir -p ~/burn
rsync -av --prune-empty-dirs --include='*/' --include='*.iso' --include='*.iso.staged' --exclude='*' server:/srv/lcsas/staging/ ~/burn/
rsync -av server:/srv/lcsas/transfer/SHA256SUMS ~/burn/
cd ~/burn
sha256sum -c SHA256SUMS
```

**Every line must say `OK`.** Copy a file that fails again.

Beside each ISO image the stage wrote a small file with the same name and
`.staged` at the end: `ARCHIVE_BD25_2026_0002.iso.staged`. It holds the
hash of the ISO image, the location the volume is for and its media type.
The copy takes it along, and `lcsas burn-iso` needs it: it refuses a data
ISO image with no `.iso.staged` file beside it, and one whose hash differs
from the file's, before anything is burned. An ISO image whose stage was
killed has none, on the server either: `lcsas status` there says what to do
with that burn session.

Copy the files, do not move them: without them on the server, `lcsas status`
takes the volumes for ones that will never be burned. Never run `lcsas
catalog reconcile --fix` or `lcsas session abort` while discs may have been
burned whose receipts are not imported. Both refuse to delete a volume
while another volume of its burn session has a disc at the same location:
those discs name it for some of their packs. The refusal says what to do
first (burn it, or import its receipt); `--allow-incomplete-location` is
only for a volume that can never be burned.

### 5. Burn, on the writer computer

One command for each ISO image:

```bash
lcsas burn-iso ~/burn/SESSION/ARCHIVE_MD100_2026_0001.iso --emit-receipt ~/burn/receipts/
lcsas burn-iso ~/burn/SESSION/ARCHIVE_BD25_2026_0002.iso --emit-receipt ~/burn/receipts/
```

It takes the location from the `.iso.staged` file, so there is none to
type, and none to get wrong. It first says `This ISO was staged for the
media type ...`: put in a blank of that kind. Then it burns the disc, reads
all of the disc back and ends with `Verify: PASS`, `Receipt written:` and
the words to write on the disc: the label and the location. (Some drives do
not show a new disc until the tray was opened and closed. Only then it
opens the tray and reads once more; when the tray does not close by itself
it says so: push it closed, with the disc in it.) Write them on it with a soft felt-tip marker. An heir starts
from the disc with the highest number, so the label must be readable. Put
the disc with the others of its location, not with the other location's.

When it does not end like that:

- `Verify: FAIL`: do not label or keep that disc. Run the same command with
  a new blank.
- `The burn to /dev/sr0 failed`: the same. If the drive wrote anything, the
  disc is spoiled. No receipt was written.
- `Verify: NOT DONE`, after `The drive /dev/sr0 did not show the disc it has
  just burned`: the drive still did not show the disc when its tray had been
  opened and closed, or the tray did not open. The disc may be good. Do not
  throw it away and do not label it yet. Open and close the tray, wait until
  the drive is quiet, and run the same command again with `--verify-only`
  added: it burns nothing and checks that disc.

### 6. Record the discs, on the server

Send the receipts from the writer computer:

```bash
rsync -av ~/burn/receipts/ server:/srv/lcsas/incoming/
```

Then on the server:

```bash
lcsas catalog import-receipts /srv/lcsas/incoming/*.json
mkdir -p /srv/lcsas/incoming/imported
mv /srv/lcsas/incoming/*.json /srv/lcsas/incoming/imported/
```

Read what it prints before you move the files: it says `Imported N
receipt(s).` and names each receipt it refused, with the reason. A receipt
imported twice does no harm. To record the lot the blanks came from, import
the receipts of one lot at a time and add `--media-batch "Verbatim 2309-17"`.

Keep the receipts on the writer computer too, in a folder of their own: they
record your discs if the server is lost.

```bash
mkdir -p ~/receipts-kept
mv ~/burn/receipts/*.json ~/receipts-kept/
```

### 7. Check and tidy up, on the server

```bash
lcsas status
```

Every new volume must be `VERIFIED`, with its location beside it, and nothing
may be waiting to be burned. Then remove the ISO images of each session, by
the ID the stage printed (`lcsas session list` shows it), and make the estate
card again:

```bash
lcsas stage --clean --session SESSION
lcsas location list
lcsas estate card --output /srv/lcsas/cards/estate-card.txt
```

`stage --clean` refuses a session with a volume that has no disc recorded,
and says what to do: burn it, or import its receipt.
`location list` shows `home-shelf` as `all current`. `offsite` may be
behind by the packs that wait for its next disc; `lcsas status` then has a
line that starts `Next: offsite is behind`, with the number of packs and the
date of the oldest. Under each location a line says how many of its packs are
on one disc, on two, and on three or more. With `max_volumes`, a location that is behind by more
than that needs the next round now ([step 3](#3-stage-each-collection-on-the-server)).

Print the estate card, one for each location, and keep it with the discs.
Delete the ISO images in `~/burn`: the yearly read
([below](#read-the-discs-back)) needs only the receipts in `~/receipts-kept`.

### 8. Keep a copy off the server

```bash
lcsas catalog backup /srv/lcsas/backup/catalog-backup.db --overwrite
```

Copy that file, `lcsas.toml` and the receipts to a stick or to the writer
computer. [occasional-tasks.md](occasional-tasks.md#back-up-the-master-catalog)
lists everything the discs do not carry.

### 9. Take the offsite discs there

The cycle is not finished at the desk. From the import in step 6 on, the
catalog, `lcsas location list` and the estate card all say that the new
`offsite` discs are at `offsite`. **They are there only when you have
taken them.** Until then `offsite` really holds what you took on your
last visit, and the new discs lie in the same house as the `home-shelf`
discs, where one fire takes both.

So take them soon, and keep them apart from the home discs until you do.
Take along:

- the new `offsite` discs;
- the estate card printed in step 7, to replace the one that is there;
- a META disc, when you made new ones since the last visit
  ([below](#the-meta-disc));
- when it is time, what you need to [read the discs back](#read-the-discs-back).

When you are back, write down the date and the highest label you took,
where you will find it again, for example on the estate card kept at home:
`offsite: up to ARCHIVE_MD100_2026_0007, taken 2027-01-15`. That line is
the only record of what `offsite` really holds: the catalog does not know
whether a disc has travelled yet.

## The next cycle

The same steps, from 1. What is different:

- Start it only when the last one is finished: every receipt imported and
  every session cleaned. `lcsas status` must not show a volume waiting to be
  burned.
- The new discs hold only what is new. They go beside the older discs; they
  replace none of them. A restore needs them all.
- `offsite` gets no disc until half a disc is new: half of the 100 GB disc,
  or, with `media_types`, half of the smallest size listed. The full discs
  of a stage are always made; only a part-full last disc waits, and its
  packs are planned again by the next stage. **Twice a year**, on fixed
  dates, stage it whatever its fill, so that it is never far behind, and
  then `home`, so that `home` stays the last one staged:

  ```bash
  lcsas stage --collection offsite --partial
  lcsas stage --collection home
  ```

  (`lcsas-stage-all --partial` does both.) `lcsas status` says how far
  behind `offsite` is in the meantime: the number of packs and the date of
  the oldest.
- With `max_volumes`, one cycle can be several rounds
  ([step 3](#3-stage-each-collection-on-the-server)): go on until `lcsas
  location list` shows the location as `all current`, and stage `home`
  after the last one.
- After a password change ([how](occasional-tasks.md#change-a-password)), stage
  each collection once with `--partial`, as soon as a backup has added
  something: until a location has a disc staged after the change, every disc
  there opens only with the old password.
- To replace a damaged or lost disc, first record what happened to it
  ([how](occasional-tasks.md#a-disc-is-damaged-destroyed-or-lost)). Then stage
  the collection it belonged to, not `--for-location`, which would use the
  media type of `[defaults]`:

  ```bash
  lcsas stage --collection home --partial
  ```

## Read the discs back

How often is in the
[owner schedule](occasional-tasks.md#when-the-server-has-no-drive):
every disc at home once a year, the offsite discs on each visit and at least
every three years. How long a disc takes is in
[verify-and-audit.md](../workflows/verify-and-audit.md#how-long-reading-takes).

`lcsas status` warns of a disc that was not read for 365 days. So that it
does not name the offsite discs each year, add one line to the offsite
collection's table in `lcsas.toml`, on the server:

```toml
verify_days = 1095
```

1. On the server, list the discs, the ones never read or read longest ago
   first:

   ```bash
   lcsas status --stale-discs --older-than-days 0
   ```

2. On the writer computer, you need the disc's burn receipt, from
   `~/receipts-kept`. It says the checksum and the size the disc must have, so
   the ISO image is not needed. When it is gone, copy it from the server: the
   `receipts` folder beside the catalog keeps one of every disc that was
   imported. The ISO's `.iso.staged` file does as well.

3. Put the disc in, compare it with that checksum, and write a new receipt:

   ```bash
   lcsas burn-iso ~/receipts-kept/ARCHIVE_BD25_2026_0002_home-shelf.json --verify-only --emit-receipt ~/burn/receipts/
   ```

   It burns nothing, and must end with `Verify: PASS`. The new receipt has
   `CHECKED` and the date in its name; the one you gave stays as it is.

   **A disc that was moved since its burn, or whose location has a new
   name:** the old receipt still names the old location. The list of step 1
   shows where the disc is now. Say it with `--location`, and confirm it:

   ```bash
   lcsas burn-iso ~/receipts-kept/ARCHIVE_BD25_2026_0002_home-shelf.json --verify-only --location offsite --allow-other-location --emit-receipt ~/burn/receipts/
   ```

   Without that, the import refuses the new receipt and says where the disc
   is recorded.

   `Verify: NOT DONE`, after `The drive /dev/sr0 shows no disc`, is no
   result: the tray was empty, or the drive has not noticed the disc.
   Nothing was checked and no receipt was written. Check that the disc is
   in, open and close the tray, wait until the drive is quiet, and run the
   same command again. Do not discard the disc for it.

4. Send the new receipt to the server and import it, as in
   [step 6](#6-record-the-discs-on-the-server).

   The import records the check on the disc in service at that location:
   its disc number, burn date and media batch stay as they are.

5. **A disc that failed.** When step 3 ended with `Verify: FAIL`, it still
   wrote a receipt: send it and import it like the others. The import
   records the failed check against the disc in service at that location,
   says so, and prints the two commands that follow: `lcsas disc deprecate`
   for the disc, then the stage that makes its replacement. The volume
   keeps its other discs.

   A receipt does not say which disc was in the drive. When the disc you
   checked was not the one kept at that location (a spoiled disc of an
   earlier attempt that you still had), throw that disc away and do steps 3
   and 4 with the disc that is kept there: a check that passes clears the
   failed one.

   When there is no receipt (no drive shows the disc at all with the disc in
   it), record the failure by hand on the server:

   ```bash
   lcsas verify ARCHIVE_BD25_2026_0002 --mark-failed --location home-shelf --detail "read error on the writer computer"
   ```

   Then, in both cases:

   ```bash
   lcsas disc deprecate ARCHIVE_BD25_2026_0002 home-shelf
   lcsas stage --collection home --partial
   ```

   Go on from [step 4](#4-copy-the-iso-images-to-the-writer-computer).
   Read the other discs of that lot soon: they may be failing together.

## The monthly test restore

Do it on the writer computer the way an heir would, with the META disc and
the discs of one location. It needs nothing from the server. Put the META
disc in and run:

```bash
sh /media/$USER/LCSAS_META/restore.sh --restore-folder ~/restore-test
```

It asks for the newest data disc (the highest number at that location), the
backup set, the password and then each disc it needs. When it says it is
finished, compare a few files with the originals and delete
`~/restore-test`. Use the discs of `offsite` for it when you visit them.

## The META disc

Each location needs one META disc of the release you run, the same for both.
Burn it on the writer computer, check it, and record it on the server:
[meta-disc.md](../workflows/meta-disc.md#the-owners-meta-disc) has the
commands. Make new ones after each upgrade, and record each one after the
upgrade, not before: the catalog notes the release that records it. `lcsas
status` prints a `WARNING` for a location that keeps data discs and has no
META disc recorded, and for a location whose newest META disc was recorded
with another release than the one you run; that one also says what to do
when the disc there already is the new release's.
