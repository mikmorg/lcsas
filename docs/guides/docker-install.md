# Run LCSAS from the Docker image

This page is for an owner whose server cannot run LCSAS itself: its Python
is older than 3.11, or you do not want to install the tools on it. The
image holds LCSAS, rustic, xorriso and dvdisaster. It keeps the mirrors,
the master catalog and the staging area on the server. It has no disc
drive, so the discs are burned and read on another computer, the
**writer computer**.

- [What runs where](#what-runs-where)
- [Install](#install)
- [Upgrade](#upgrade)
- [Go back to the old release](#go-back-to-the-old-release)
- [What changed in each release](#what-changed-in-each-release)

After the install, the page you use is
[two-media-routine.md](two-media-routine.md): back up, stage, burn on the
writer computer, record.

The examples use the folder `/srv/lcsas`, the repositories `documents` and
`photos`, the locations `home-shelf` and `offsite`, and the release
`1.0.0`. Change them to yours.

## What runs where

| On the server, from the image | On the writer computer, LCSAS installed as in [getting-started.md](getting-started.md), step 1 |
|---|---|
| `rustic-c` (backups), `lcsas scan`, `stage`, `status`, `session`, `location`, `disc`, `catalog import-receipts`, `catalog backup`, `password`, `estate card`, `meta record`, `verify LABEL --iso` | `lcsas burn-iso`, `restore from-disc`, `catalog rebuild` from discs, `meta verify` of a disc, `meta build` |

`lcsas burn`, and `lcsas verify` without `--iso`, need a drive: they do not
work from the image.

**Every path you type to `lcsas` on the server must be inside
`/srv/lcsas`.** The container sees only that folder (`LCSAS_ROOT`) and the
folders you name in `LCSAS_EXTRA`. A file written anywhere else is written
inside the container and is gone when the command ends.

## Install

### 1. Build the image

On any 64-bit Intel or AMD computer with Docker, from a clean copy of the
release. `git tag --list 'v*'` lists the releases; the newest one without
`rc` in its name is the one to use.

```bash
git clone https://github.com/mikmorg/lcsas.git ~/lcsas-image
cd ~/lcsas-image
git checkout v1.0.0
docker build -t lcsas:1.0.0 -f docker/Dockerfile.host-a .
docker/smoke-test lcsas:1.0.0
```

The smoke test must end with `PASSED: lcsas:1.0.0`. It needs about 3 GB
under `$TMPDIR` (default `/tmp`); do not run it as root.

Give every image its release as its tag, and never build a second time
under the same tag: the Debian packages in the image are those of the day
it was built.

### 2. Save it and copy it to the server

```bash
docker save lcsas:1.0.0 | gzip > lcsas-1.0.0.tar.gz
sha256sum lcsas-1.0.0.tar.gz > lcsas-1.0.0.tar.gz.sha256
```

Copy to the server these two files and the four scripts `docker/lcsas`,
`docker/rustic-c` (the two wrappers), `docker/lcsas-backup` and
`docker/lcsas-stage-all`. **Keep the `.tar.gz` of every release you have
used**, also somewhere off the server: it is the only exact copy of that
image, and going back needs it.

On the server:

```bash
sha256sum -c lcsas-1.0.0.tar.gz.sha256
docker load -i lcsas-1.0.0.tar.gz
docker tag lcsas:1.0.0 lcsas:host-a
mkdir -p ~/bin
install -m 0755 ./lcsas ./rustic-c ./lcsas-backup ./lcsas-stage-all ~/bin/
```

The wrappers run the image called `lcsas:host-a`; that name always points
at the release in use. They do not run until the folder of step 3 exists.
`lcsas-backup` backs up every repository and scans
([the routine, step 1](two-media-routine.md#1-back-up-on-the-server)). It has
no options. To leave files out, to read other users' files or to copy the
mirrors elsewhere, run rustic from a job of your own instead
([your-own-backup-job.md](your-own-backup-job.md)).
`lcsas-stage-all` stages your collections in the order you set once
([the routine, step 3](two-media-routine.md#3-stage-each-collection-on-the-server)).

### 3. Make the folders

Do this, and everything after it, as the user who will always run LCSAS:

```bash
sudo mkdir -p /srv/lcsas
sudo chown "$(id -un)": /srv/lcsas
mkdir -p /srv/lcsas/mirror /srv/lcsas/staging /srv/lcsas/passwords /srv/lcsas/cards /srv/lcsas/incoming /srv/lcsas/transfer /srv/lcsas/backup
chmod 700 /srv/lcsas/passwords /srv/lcsas/cards
lcsas --version
```

The last line must print the release, `lcsas 1.0.0`. If it says
`command not found`, put `~/bin` on your `PATH`.

- The wrappers run the container as the user who types the command, with
  every group that user is in, so the files stay yours. Use the same user
  for backups, for `lcsas` and for cron. It must be allowed to run Docker,
  and to read what you back up: a file it cannot read is left out of the
  backup with a `[WARN] ignoring error` line, and the backup still ends
  well ([the routine, step 1](two-media-routine.md#1-back-up-on-the-server)).
- Keep the mirrors and the staging area both under `/srv/lcsas`, on one
  filesystem. Mounted apart, every volume is copied instead of linked.
  Keep the password files there too: `rustic-c` sees no other folder than
  this one and the folders it backs up.
- The config and the catalog may be in another folder, for example one that
  your server's own backup covers. Name that folder in `LCSAS_EXTRA` and the
  config in `LCSAS_CONFIG`, in `~/.profile` and in the crontab:

  ```bash
  export LCSAS_EXTRA=/srv/config/lcsas
  export LCSAS_CONFIG=/srv/config/lcsas/lcsas.toml
  ```

  and give the catalog's path there under `[paths]` in the config:
  `catalog = "/srv/config/lcsas/catalog.db"`. Read `/srv/config/lcsas/`
  for `/srv/lcsas/` wherever these pages name the config or the catalog.

The wrappers read these variables, when they are set:

| Variable | What it is | Default |
|---|---|---|
| `LCSAS_ROOT` | the folder both wrappers mount | `/srv/lcsas` |
| `LCSAS_CONFIG` | the config | `lcsas.toml` in `LCSAS_ROOT` |
| `LCSAS_IMAGE` | the image | `lcsas:host-a` |
| `LCSAS_EXTRA` | more folders `lcsas` may read and write, separated by spaces | none |
| `LCSAS_SRC` | the folders `rustic-c` may back up (read only), separated by spaces | `/srv/data` |
| `LCSAS_HOSTNAME` | the computer name in each backup | the server's name |
| `LCSAS_LOCK_TIMEOUT` | how many seconds a command waits for a lock before it stops with exit code 75 | no limit |
| `LCSAS_STAGE_ORDER` | the collections `lcsas-stage-all` stages, in this order, separated by spaces: the one whose location takes everything last | none: it must be set |

`lcsas-backup` takes the folders to back up from `sources` in the config
and needs no `LCSAS_SRC`. Set it before a `rustic-c backup` that you type
yourself, for example `export LCSAS_SRC="/srv/documents /srv/photos"`; the
folders must exist. A cron job does not read your profile: set the variables
in the crontab too, and `PATH`, so that it finds the scripts in `~/bin`.

`rustic-c` runs rustic without its cache: the container has no home folder
to keep one in. To use one, pass `--cache-dir` with a folder under
`/srv/lcsas`.

### 4. Set up the archive

The steps are those of [getting-started.md](getting-started.md), with
`/srv/lcsas/` instead of `~/lcsas/` in every path, and `rustic-c` instead of
`rustic`. First its step 3 (make a password) and step 4 (`rustic-c init`),
once for each repository. For `documents`:

```bash
rustic-c init --repo /srv/lcsas/mirror/documents --password-file /srv/lcsas/passwords/documents.txt
```

Then write the config, `/srv/lcsas/lcsas.toml`; the wrapper finds it there.
This config has two collections: every set at home on 25 GB BD-R, and every
set offsite on 100 GB M-DISC. [collections.md](../workflows/collections.md)
explains each key.

```toml
[paths]
staging = "/srv/lcsas/staging"
catalog = "/srv/lcsas/catalog.db"

[defaults]
media_type          = "BD25"
location            = "home-shelf"
label_prefix        = "ARCHIVE"
metadata_reserve_mb = 100

[survivability]
archive_owner       = "EDIT ME: your full name"
archive_description = "Family documents and photos"
technical_contact   = "EDIT ME: a name and how to reach them"
# WHO keeps the password: a person, never a place a thief could look in.
password_hints      = "EDIT ME: for example, Ask my sister Ann"

[repos.documents]
mirror_path   = "/srv/lcsas/mirror/documents"
password_file = "/srv/lcsas/passwords/documents.txt"
sources       = ["/srv/documents"]

[repos.photos]
mirror_path   = "/srv/lcsas/mirror/photos"
password_file = "/srv/lcsas/passwords/photos.txt"
sources       = ["/srv/photos"]

[collections.home]
location   = "home-shelf"
media_type = "BD25"
repos      = ["documents", "photos"]

[collections.offsite]
location     = "offsite"
media_type   = "MDISC100"
min_fill_pct = 50
verify_days  = 1095
repos        = ["documents", "photos"]
```

`sources` names every folder that belongs to a repository. `lcsas-backup`
backs up what it says, in one snapshot. With a backup job of your own it is a
note.

Replace each `EDIT ME` text, then:

```bash
lcsas init
lcsas location add offsite
lcsas repo add documents /srv/lcsas/mirror/documents
lcsas repo add photos /srv/lcsas/mirror/photos
lcsas config check
```

It must end with `Configuration is valid.` A location's name can be read by
anyone who finds a disc: call the offsite one `offsite`, not by the name of
the place.

`lcsas status` warns of a disc nobody read for a year; `verify_days` makes
that three years for the discs at `offsite`.

`home` takes everything each time; `offsite` waits until half a disc is
new. So `home` is staged last, every time: put this in `~/.profile`, and
read why in
[the routine, step 3](two-media-routine.md#3-stage-each-collection-on-the-server):

```bash
export LCSAS_STAGE_ORDER="offsite home"
```

Two more keys a collection may have: `media_types`, a list of blank sizes
in place of `media_type` (the last disc of a stage goes on the smallest
that holds it), and `max_volumes`, when the staging area holds only a few
ISO images (a location then needs several rounds of stage and burn; do
them all before you stage `home`).
[collections.md](../workflows/collections.md) has both.

Last, make the cards (step 10 of the getting-started page) before you stage
anything. Then go on with [two-media-routine.md](two-media-routine.md).

## Upgrade

### Before

1. **Finish what waits.** Burn every waiting burn session, import its
   receipts and clean it, with the release that staged it. Nothing may wait:

   ```bash
   lcsas status
   lcsas session list --status STAGED
   lcsas session list --status PARTIAL
   ```

2. Read [What changed in each release](#what-changed-in-each-release), every
   entry between your release and the new one.

3. Stop the cron jobs that run `lcsas` or `rustic-c`.

4. Copy the catalog and the config:

   ```bash
   lcsas catalog backup /srv/lcsas/backup/catalog-before-1.0.1.db
   cp /srv/lcsas/lcsas.toml /srv/lcsas/backup/lcsas-before-1.0.1.toml
   ```

   A release older than v1.0.0-rc15 has no `catalog backup`. There, while no
   `lcsas` command runs, copy the catalog file, and the files beside it that
   end in `-wal` and `-shm` when they are there.

### The upgrade

Build, check, save, copy and load the new image as in
[Install](#install), steps 1 and 2, with the new release (here `1.0.1`)
everywhere. The step that switches the server over is:

```bash
docker tag lcsas:1.0.1 lcsas:host-a
lcsas --version
```

Copy the four scripts of the new release as well. Then make the
changes the release notes ask for, and check:

```bash
lcsas config check
lcsas scan
lcsas status
```

`config check` must say `Configuration is valid.` It names every key still
under an old name.

**The catalog is upgraded by the first command that writes it**, when the
release changes its format. That command says so, and first saves the
catalog as it was beside it, for example
`/srv/lcsas/catalog.db.v12-before-upgrade`. Keep that file.

### After

1. Start the cron jobs again.
2. Install the same release on the writer computer
   ([occasional-tasks.md](occasional-tasks.md#make-a-new-meta-disc) has the
   commands).
3. Burn the META disc of the new release, one for each location, and record
   each ([meta-disc.md](../workflows/meta-disc.md#the-owners-meta-disc)).
4. Print the estate card again when `lcsas status` asks for it.
5. Keep the old image (`docker images lcsas`) and its `.tar.gz`.

## Go back to the old release

Go back only when **nothing was staged since the upgrade**. The old catalog
does not know the new volumes: it would give their labels out a second time.
When something was staged, stay on the new release and report the problem.

If the old image is no longer on the server, load it from its `.tar.gz`
first. Then, while no `lcsas` command runs, go back to the old image **and
the old config**, always both: the old release does not know a key that was
renamed since, and would look for the catalog somewhere else.

```bash
docker tag lcsas:1.0.0 lcsas:host-a
cp /srv/lcsas/backup/lcsas-before-1.0.1.toml /srv/lcsas/lcsas.toml
grep -E '^ *(catalog|database) *=' /srv/lcsas/lcsas.toml
```

Put the old scripts back too. The `grep` prints the file in which
the old release looks for its catalog: `catalog.db`, or `archive.db` for a
release before v1.0.0-rc11. The catalog must be there under that name. What
to do depends on whether the upgrade left a `-before-upgrade` file of that
day in `/srv/lcsas`.

**There is one.** The new release changed the catalog's format, and the old
one refuses it. The saved copy takes its place. Type the file that `grep`
printed after `OLD=`, and the name of your saved copy in the last line:

```bash
OLD=/srv/lcsas/catalog.db
mkdir /srv/lcsas/catalog-new-release
mv /srv/lcsas/catalog.db /srv/lcsas/catalog-new-release/
mv /srv/lcsas/catalog.db-wal /srv/lcsas/catalog.db-shm /srv/lcsas/catalog-new-release/
cp /srv/lcsas/catalog.db.v12-before-upgrade "$OLD"
```

**There is none.** The catalog stays as it is. Only when `grep` printed
`archive.db` and you renamed that file for the upgrade, give it its old name
again:

```bash
mv /srv/lcsas/catalog.db /srv/lcsas/archive.db
mv /srv/lcsas/catalog.db-wal /srv/lcsas/archive.db-wal
mv /srv/lcsas/catalog.db-shm /srv/lcsas/archive.db-shm
```

In both cases, `mv` says `cannot stat` for a `-wal` or `-shm` file that is
not there; that is fine. Then check:

```bash
lcsas --version
lcsas status
```

`status` must list your volumes. If it says `No catalog at ...`, the catalog
is not under the name in the config: put that right. **Never run `lcsas init`
here**, whatever the message suggests: it makes an empty catalog.

## What changed in each release

Read from your release down to the new one. The steps are the same for an
install without Docker. An old name is never read: the command stops with
`... was renamed: use ...`, or `... was removed: ...`, and does nothing.

"Catalog" is the format (schema) the release writes. An older release cannot
open a newer one.

| Release | Catalog | What you do |
|---|---|---|
| up to v1.0.0-rc10 | v10 | |
| v1.0.0-rc11 | v10 | Names, [below](#v100-rc11-names) |
| v1.0.0-rc12 | v10 | Give a real `password_hints`. Split again a password that was changed after its split. `repo remove` refuses a repository with packs on burned discs: use `repo retire`. |
| v1.0.0-rc13 | v10 | Nothing |
| v1.0.0-rc15 (there was no rc14) | **v11** | Commands and flags, [below](#v100-rc15-commands-and-flags) |
| v1.0.0-rc16 | **v12** | Flags and new refusals, [below](#v100-rc16-flags-and-refusals) |
| v1.0.0-rc17 | v12 | No name and no format changes. A dvdisaster older than 0.79.6 is refused; the image has 0.79.10. An image built from an earlier release cannot stage 100 GB discs. New refusals and a changed copy command, [below](#v100-rc17-refusals-and-the-copy-to-the-writer-computer) |
| v1.0.0-rc18 | **v13** | Back up the catalog before the first command, [below](#v100-rc18-the-catalog). Config keys, flags, exit codes and where messages go, [below](#v100-rc18-config-keys-flags-and-exit-codes): scripts and cron jobs may need a change. Copy `lcsas` and `lcsas-stage-all` too, and the new `lcsas-backup`. Run `lcsas config check` after the upgrade. |
| v1.0.0 | v13 | The last release candidate with the version changed |

Every release: make a new META disc. No disc already burned has to be burned
again: every release reads every older disc.

### v1.0.0-rc11: names

In `lcsas.toml`:

| Old key | New key |
|---|---|
| `[paths] database` | `[paths] catalog` |
| `key_split`, `key_threshold`, `key_shares` | `split`, `split_threshold`, `split_shares` |
| `key_storage_hints` | `password_hints` |

Rename the catalog file `archive.db` to `catalog.db`, with the files beside
it that end in `-wal` and `-shm`, in the same go as the key. Until then
every command stops and says so.

In scripts: `lcsas key` was renamed to `lcsas password`, `--db` to `--catalog`,
`lcsas restore standalone` was renamed to `lcsas restore from-disc`,
`--target-media` to `--media-type`, and `--allow-escrow-drift` to
`--allow-split-drift`.

### v1.0.0-rc15: commands and flags

- `lcsas copy` was renamed to `lcsas disc`; `--stale-copies` to
  `--stale-discs`; `--out` to `--output`; `init --catalog-path` to
  `--catalog`.
- `verify` reads the disc unless told otherwise. On a server without a drive,
  a cron `verify --all` becomes `verify --all --iso`.
- `consolidate` asks before it acts; a script passes `--yes`.
- An `EDIT ME` left in `[survivability]` stops `stage` and the cards.
- Record the META discs you have, once per disc:
  `lcsas meta record --location home-shelf --burn-date 2026-12-01`.

### v1.0.0-rc16: flags and refusals

- Every flag must be typed in full. `scan --yes`, for one, no longer means
  `scan --yes-prune`.
- Removed: `stage --force` (use `lcsas session abort ID`), `burn --media`,
  `burn --repo`, `restore from-disc --skip-verify`.
- `stage` refuses a `password_file` that lies inside a mirror. Move the file
  and change the config. A session staged before that may carry the file onto
  its discs: abort it and stage again.
- `scan` exits 1 for a `[repos.NAME]` table that was never registered: run
  `lcsas repo add NAME MIRROR`.
- `verify --mark-failed` needs `--location` when the volume has discs at more
  than one.
- A waiting burn session staged by v1.0.0-rc7 or older does not say which
  location it is for:
  [occasional-tasks.md](occasional-tasks.md#make-a-new-meta-disc) says what
  to do.
- Do not let `rustic forget --prune` run while `lcsas stage` runs.

### v1.0.0-rc17: refusals and the copy to the writer computer

- **Change the copy command** of
  [the routine, step 4](two-media-routine.md#4-copy-the-iso-images-to-the-writer-computer):
  it now takes each `.iso.staged` file with its ISO image
  (`--include='*.iso.staged'`). `lcsas burn-iso` refuses a data ISO image
  with no such file beside it. An ISO image staged by an older release has
  none: burn it with that release before you upgrade, as "Before" says, or
  add `--allow-no-staged-file`.
- With that file `burn-iso` knows the location: leave `--location` out of
  the burns.
- Copy the wrapper scripts of this release, and the new `lcsas-stage-all`;
  set `LCSAS_STAGE_ORDER`
  ([the routine, step 3](two-media-routine.md#3-stage-each-collection-on-the-server)).
  The wrappers now give the container every group of the user, and
  `rustic-c` runs rustic without its cache.
- `lcsas session abort` and `lcsas catalog reconcile --fix` refuse to
  delete a never-burned volume while another volume of its burn session has
  a disc at the same location. The refusal says what to do;
  `--allow-incomplete-location` overrides it.
- `lcsas catalog import-receipts` refuses the receipt of a disc whose stage
  was killed, and records a failed `burn-iso --verify-only` against the
  disc in service at that location instead of refusing the receipt.
- `lcsas status` names each location that is behind, a location that keeps
  data discs and has no META disc recorded, and a META disc recorded with
  another release (record the new META discs after the upgrade, not
  before); `lcsas config check` names a repository that is in no
  collection.
- `lcsas stage --repo` with several names stops when one of them is wrong,
  instead of leaving that one out. Two `verify` modes at once, and
  `status --json` with a report flag, exit 2 where they exited 1.
- New, optional: `media_types` in a collection.

### v1.0.0-rc18: the catalog

The catalog's format changes from v12 to v13. What you do:

1. Back up the catalog with the old release, before any command of the new
   one: `lcsas catalog backup`, as in [Before](#before), step 4.
2. Run `lcsas scan`. The first command that writes the catalog upgrades it,
   and first saves the old one beside it as `catalog.db.v12-before-upgrade`.
   Read what it prints, and keep both copies.
3. From then on every older LCSAS refuses this catalog, and the disc catalog
   of every disc staged since. Install this release on the writer computer
   too, and make its META disc.

What the upgrade may say:

- `Table ..., row ...: ...`: it corrected that row, or an old note and the
  catalog disagreed. The line says what it kept and what to check. Nothing
  else is needed.
- `The view ...`, `The trigger ...` or `The index ..., which LCSAS did not
  make, ...`: only when you added one to the catalog yourself. The upgrade
  keeps what you added; this one uses a column that moved, and the line
  gives its statement, so that you can make it again another way.
- `The catalog cannot be upgraded to schema v13: ...`: a row holds something
  no LCSAS writes. Nothing was changed, no copy was made, and the old
  release still works with the catalog. The message names the table and the
  row, and how to look at it.

Discs burned before need nothing: `lcsas catalog rebuild` and every restore
read the catalog of each older release's discs.

Then look at `lcsas status` once. A password changed **before** this upgrade
has no date in the catalog, so `status` cannot say which location's discs
still open only with the old one: keep the old password as
[Change a password](occasional-tasks.md#change-a-password) says.

### v1.0.0-rc18: config keys, flags and exit codes

In `lcsas.toml`:

- `encryption_key_id` in a `[repos.NAME]` table was removed: delete the
  line. No command read it. The discs no longer print a "Key ID" from it.
- `[defaults] allow_unverified_repo_format` was removed: delete the line,
  and give every `[repos.NAME]` table a `password_file`. A stage that must
  run without the check takes `--allow-unverified-repo-format`, that one
  time; so does `lcsas consolidate --execute`. `lcsas config check` now
  always reports a repository with no table or no `password_file`.
- `[paths] mirror_base` is not read once there is a `[repos.NAME]` table.
  You may delete the line.
- A `[repos.""]` or `[collections.""]` table, with no name, is refused.

In scripts and cron jobs, these flags have a new name. The old one fails with
exit code 2 and names the new one:

| Command | Old flag | New flag |
|---|---|---|
| `lcsas catalog backup` | `--force` | `--overwrite` |
| `lcsas staging clean` | `--force` | `--yes` |
| `lcsas repo add` | `--force` | `--allow-no-repository` |
| `lcsas repo remove` | `--force` | `--with-packs` (it still asks; `--yes` answers) |
| `lcsas password split`, `card` | `--no-verify-repo` | `--allow-unchecked-password` |
| `lcsas stage` | `--media` | `--media-type` |
| `lcsas stage` | `--allow-low-redundancy` | `--allow-low-ecc` |

`lcsas consolidate` and `lcsas catalog reconcile` take `--dry-run` (`-n`), like
`stage` and `burn`: it shows the plan, which they also do without it.

Exit codes, for scripts and cron jobs (`lcsas --help` ends with the list):

- `lcsas stage` with nothing new (`No packs need staging.`) exits 0 where it
  exited 1. It still exits 1 when the packs wait on volumes staged earlier.
  Copy the `lcsas-stage-all` of this release together with its image: the
  old one calls such a collection `done`, and the new one calls it `NOT up
  to date` when it runs an older image.
- New: `lcsas-backup` makes one snapshot of each repository, from the
  `sources` in the config, and scans
  ([the routine, step 1](two-media-routine.md#1-back-up-on-the-server)). You
  need not change to it: a backup script of your own does as well, by
  [these rules](your-own-backup-job.md#the-rules).
- A wrong command line exits 2 where some exited 1: a command with no
  subcommand (`lcsas repo`), options that do not go together, a missing
  option or label, and a value out of range.
- `lcsas verify LABEL --all` is refused: give one of the two. It used to
  check every disc and ignore the label.
- The `--status` option of `lcsas session list` takes only `STAGED`, `PARTIAL`, `COMPLETE`
  and `CLEANED`, in capitals or not. Any other word found nothing.
- `lcsas meta build` stops when its config does not load or its catalog is
  not there.

Where the messages go: every `lcsas` command now prints its warnings and
errors on stderr, and the rest on stdout. They were all on stdout. A check
that fails (`Verify: FAIL`, `Verify: NOT DONE`) is an error too. For your own
scripts and cron jobs:

- A script that searches the output for an error or a warning, or that keeps
  the output in a file, needs both: write `lcsas scan >> scan.log 2>&1`, or
  `lcsas scan 2>&1 | grep WARNING`.
- `2>/dev/null` now hides the errors: take it out.
- `lcsas verify --all --iso > /dev/null` in a crontab now does what you may
  want: cron mails you only when there is a warning or an error.
- Copy the `docker/lcsas` of this release too: with the old one,
  `lcsas scan 2> errors.log` typed at a terminal leaves `errors.log` empty
  and shows the errors on the screen.
- `lcsas status --json` is as before: stdout is the JSON document alone.
- `lcsas-stage-all` still prints what each stage says, its errors too, on
  stdout.

### After v1.0.0-rc18: a backup job of your own

- New page: [your-own-backup-job.md](your-own-backup-job.md). LCSAS starts at
  `lcsas scan`; a job of yours may run rustic with every option it has.
- `lcsas scan`, `stage` and `consolidate --execute` now hold the **mirrors
  lock**, `catalog.db.mirrors.lock` beside the catalog, while they read the
  mirrors, and `lcsas-backup` while it backs up. Put `flock` with that file
  before rustic in your own script, **but not around `lcsas scan`**: the scan
  would wait for ever. A script that takes no lock works as before.
- `LCSAS_LOCK_TIMEOUT` now reaches the container. Copy `docker/lcsas`,
  `lcsas-backup` and `lcsas-stage-all` of this release together with its
  image.
- `stage` warns when packs are copied into the staging area and not linked,
  with the reason. It copied without a word before.
- `lcsas status` says when the newest backup of each repository was taken;
  `status --json` has it as `newest_backups`.
