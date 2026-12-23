# The routine: two collections, burned on another computer

This page is for an owner whose archive has this shape:

- a **server** keeps the mirrors, the master catalog and the staging area. It
  has no disc drive. LCSAS runs there from the Docker image
  ([docker-install.md](docker-install.md)), or installed.
- a **writer computer** has the disc writer. LCSAS is installed there
  ([getting-started.md](getting-started.md), step 1), the same release as on
  the server. It needs no config, no catalog and no password.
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

One command for each repository, with every folder of that repository in it:

```bash
export LCSAS_SRC="/srv/documents /srv/photos"
rustic-c backup --repo /srv/lcsas/mirror/documents --password-file /srv/lcsas/passwords/documents.txt /srv/documents
rustic-c backup --repo /srv/lcsas/mirror/photos --password-file /srv/lcsas/passwords/photos.txt /srv/photos
```

Each must end by saying that a snapshot was saved.

### 2. Scan, on the server

```bash
lcsas scan
lcsas status
```

`scan` must exit without an error. Exit code 75 means that part of a mirror
could not be read: mount it and scan again.

### 3. Stage each collection, on the server

Look at the plan first: it shows the discs and the space it needs.

```bash
lcsas stage --collection offsite --dry-run
lcsas stage --collection offsite
lcsas stage --collection home --dry-run
lcsas stage --collection home
```

- **`offsite` goes first**, because it is the one with a minimum fill. A stage
  can be refused when packs it holds back are already waiting on another
  burn session's volumes. `home` stages everything, so it can go last. When
  one collection holds fewer repositories than the other, stage that one
  first.
- `Nothing staged: ...` is normal for `offsite`: its last disc would be less
  than half full, so its packs wait for a later cycle. So is `Not staging
  the last volume: ...` after the full discs. Either way the stage says that
  the discs at `offsite` do not restore the newest backup until that disc is
  staged, and names the command that stages it now
  (`lcsas stage --collection offsite --partial`). `home` has no minimum
  fill: its last disc is made however full it is.
- When you have blanks of several sizes for a location, list them in its
  collection: `media_types = ["MDISC100", "MDISC50", "MDISC25"]` in place of
  `media_type`. The discs are planned on the largest, and the last disc of a
  stage goes on the smallest size that holds what is left. "Half full" is
  then half of that smaller disc, so `offsite` waits less often; without
  `min_fill_pct` it never waits
  ([collections.md](../workflows/collections.md#several-disc-sizes-media_types)).
- `No packs need staging.` means the location already has everything.
- When the space is short, add `--max-volumes 1`, finish the cycle, and stage
  again.

Each stage makes a burn session and prints its ID. `lcsas status` lists the
new volumes, each with the location it is for: `(for offsite)`. The label
shows it too: `..._MD100_...` goes offsite, `..._BD25_...` stays home. The
label also shows the size of blank each volume needs: `..._MD25_...` is a
25 GB M-DISC.

### 4. Copy the ISO images to the writer computer

On the server, write down the hash of every ISO image:

```bash
cd /srv/lcsas/staging
sha256sum */*.iso > /srv/lcsas/transfer/SHA256SUMS
```

On the writer computer (`server` is the server's name):

```bash
mkdir -p ~/burn
rsync -av --prune-empty-dirs --include='*/' --include='*.iso' --exclude='*' server:/srv/lcsas/staging/ ~/burn/
rsync -av server:/srv/lcsas/transfer/SHA256SUMS ~/burn/
cd ~/burn
sha256sum -c SHA256SUMS
```

**Every line must say `OK`.** Copy a file that fails again. A disc burned
from a damaged copy passes the check after the burn and is refused only when
its receipt is imported, and the disc is wasted.

Copy the files, do not move them: without them on the server, `lcsas status`
takes the volumes for ones that will never be burned. Never run `lcsas
catalog reconcile --fix` while discs may have been burned whose receipts are
not imported.

### 5. Burn, on the writer computer

One command for each ISO image, with the location that volume is for:

```bash
lcsas burn-iso ~/burn/SESSION/ARCHIVE_MD100_2026_0001.iso --location offsite --emit-receipt ~/burn/receipts/
lcsas burn-iso ~/burn/SESSION/ARCHIVE_BD25_2026_0002.iso --location home-shelf --emit-receipt ~/burn/receipts/
```

It burns the disc, reads all of it back and ends with `Verify: PASS` and
`Receipt written:`. Then write the label and the location on the disc, with a
soft felt-tip marker. An heir starts from the disc with the highest number, so
the label must be readable.

`Verify: FAIL`: do not label or keep that disc. Run the same command with a
new blank.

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

`stage --clean` refuses a session with a volume that has no disc recorded.
`location list` shows `home-shelf` with nothing behind. `offsite` may be
behind by the packs that wait for its next disc.

Print the estate card, one for each location, and keep it with the discs.
Delete the ISO images in `~/burn`, or keep them for the yearly read
([below](#read-the-discs-back)) when you have the room.

### 8. Keep a copy off the server

```bash
lcsas catalog backup /srv/lcsas/backup/catalog-backup.db --force
```

Copy that file, `lcsas.toml` and the receipts to a stick or to the writer
computer. [occasional-tasks.md](occasional-tasks.md#back-up-the-master-catalog)
lists everything the discs do not carry.

## The next cycle

The same steps, from 1. What is different:

- Start it only when the last one is finished: every receipt imported and
  every session cleaned. `lcsas status` must not show a volume waiting to be
  burned.
- The new discs hold only what is new. They go beside the older discs; they
  replace none of them. A restore needs them all.
- `offsite` gets no disc until half a disc is new. **Twice a year**, on fixed
  dates, stage it whatever its fill, so that it is never far behind:

  ```bash
  lcsas stage --collection offsite --partial
  ```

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
[owner schedule](../workflows/verify-and-audit.md#when-the-server-has-no-drive):
every disc at home once a year, the offsite discs on each visit and at least
every three years. That page also says how long a disc takes.

1. On the server, list the discs, the ones never read or read longest ago
   first:

   ```bash
   lcsas status --stale-discs --older-than-days 0
   ```

2. On the writer computer, you need the disc's ISO image. When you did not
   keep it, make it from the disc. Take the size from the disc's burn receipt
   (`iso_size_bytes`):

   ```bash
   SIZE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["iso_size_bytes"])' ~/receipts-kept/ARCHIVE_BD25_2026_0002_home-shelf.json)
   dd if=/dev/sr0 of=$HOME/burn/ARCHIVE_BD25_2026_0002.iso bs=1M count=$SIZE iflag=count_bytes,fullblock status=progress
   ```

   When `dd` reports a read error, the disc has failed: go to step 5.

3. Compare the disc with it, and write a receipt:

   ```bash
   lcsas burn-iso ~/burn/ARCHIVE_BD25_2026_0002.iso --verify-only --location home-shelf --emit-receipt ~/burn/receipts/
   ```

   It burns nothing, and must end with `Verify: PASS`.

4. Send the receipt to the server and import it, as in
   [step 6](#6-record-the-discs-on-the-server). The import compares the hash
   with the one recorded when the volume was staged, so an image made from a
   disc that has changed is refused: `does not match the ISO staged`. That
   disc has failed too.

   The import records the disc under a new disc number, burned on the day of
   the check, and shows the old number as `deprecated`. It is the same disc:
   keep it. Give its `--media-batch` again if it had one.

5. **A disc that failed:** do not import its receipt. Delete it from
   `~/burn/receipts/`, if there is one, or the next copy to the server takes
   it along. On the server:

   ```bash
   lcsas verify ARCHIVE_BD25_2026_0002 --mark-failed --location home-shelf --detail "read error on the writer computer"
   lcsas disc deprecate ARCHIVE_BD25_2026_0002 home-shelf
   lcsas stage --collection home --partial
   ```

   Then go on from [step 4](#4-copy-the-iso-images-to-the-writer-computer).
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
commands. Make new ones after each upgrade. `lcsas status` prints a
`WARNING` for a location that keeps data discs and has no META disc
recorded, and for a location whose newest META disc was made by another
release than the one you run.
