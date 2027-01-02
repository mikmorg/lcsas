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
`/srv/lcsas/catalog.db.v13-before-upgrade`. Keep that file.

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
added or renamed since.

```bash
docker tag lcsas:1.0.0 lcsas:host-a
cp /srv/lcsas/backup/lcsas-before-1.0.1.toml /srv/lcsas/lcsas.toml
```

Put the old scripts back too. What to do next depends on whether the upgrade
left a `-before-upgrade` file of that day in `/srv/lcsas`.

**There is one.** The new release changed the catalog's format, and the old
one refuses it. The saved copy takes its place. Type the name of your saved
copy in the last line:

```bash
mkdir /srv/lcsas/catalog-new-release
mv /srv/lcsas/catalog.db /srv/lcsas/catalog-new-release/
mv /srv/lcsas/catalog.db-wal /srv/lcsas/catalog.db-shm /srv/lcsas/catalog-new-release/
cp /srv/lcsas/catalog.db.v13-before-upgrade /srv/lcsas/catalog.db
```

`mv` says `cannot stat` for a `-wal` or `-shm` file that is not there; that
is fine.

**There is none.** The catalog stays as it is.

In both cases, check:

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
| v1.0.0-rc18 | v13 | The oldest release you can upgrade from. It upgrades the catalog of an older one: install it first. |
| v1.0.0 | v13 | The last release candidate with the version changed |

Every release: make a new META disc. No disc already burned has to be burned
again: every release reads the discs of each older one, from v1.0.0-rc18
on.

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
