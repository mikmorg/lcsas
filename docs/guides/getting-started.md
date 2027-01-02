# Getting started: your first archive

This page takes an owner from nothing to a first set of burned and checked
discs, a printed set of cards, and a META disc. Do the steps in order. Every
step is a command you can paste, with a line or two on what it does and what
you should see.

When you are done, the next page is
[occasional-tasks.md](occasional-tasks.md): the checks to run each month and
each year, and what to do when something changes or goes wrong.

## Before you start

This page is for one computer that has a disc writer. If your server has no
drive or cannot run LCSAS itself, install the Docker image instead
([docker-install.md](docker-install.md)), and burn on another computer
([two-media-routine.md](two-media-routine.md)). Those pages send you back here
for the steps they share.

You need:

- A Linux computer with Python 3.11 or newer, on which you may install
  packages (`sudo`), and an internet connection for step 1 and step 12.
- A Blu-ray writer and blank discs (BD-R or M-DISC): two for every volume,
  and two more for the META discs.
- A printer, for the cards.
- Free space on one filesystem for the mirrors (about the size of your
  backed-up data) and for the staging area (the size of one blank disc for
  each volume you stage in one go).

The words this page uses:

| Word | What it means |
|---|---|
| Repository | One backup, with its own password. You can have several. The cards and the discs, which an heir reads, call it a backup set. |
| Mirror | The repository's folder on your computer. Backups write to it, and discs are burned from it. |
| Pack | One file of a mirror. A backup adds packs. |
| Volume | A set of packs that is burned together. Each volume has a label, such as `ARCHIVE_BD25_2026_0001`. |
| Disc | One burned copy of a volume. Two discs of one volume carry the same label. |
| Location | A named place where you keep discs, such as `Home_Shelf`. |
| Master catalog | The file on your computer that records every repository, volume, disc and location. |
| Staging area | The folder where volumes are made into ISO images before they are burned. |
| Burn session | The volumes that one `lcsas stage` made, which are then burned together. |
| META disc | One extra disc with the restore tools. It holds none of your data. |
| Owner, heir | You are the owner. An heir is anyone who restores without your help. |

The names this page uses, which you may change:

| Name | Used for |
|---|---|
| `family` | the repository |
| `~/Documents` | the folder that is backed up |
| `Home_Shelf`, `Offsite_Safe` | the two locations |
| `ARCHIVE` | the first part of every label |
| `BD25` | the media type: a 25 GB BD-R |
| `~/lcsas/` | the folder that holds the mirrors, the staging area, the master catalog, the password files and the card files. LCSAS also keeps a record of each burn in `~/lcsas/receipts/`. |
| `~/.config/lcsas/lcsas.toml` | the config. LCSAS finds it there by itself, so no command below names it. |

Two kinds of output lines can be ignored: lines from rustic that start
with `[INFO]` (one says that it uses no config file, which is right), and
lines from LCSAS that start with `[restic-fallback]`, which are progress
messages of its own reader and not errors.

## 1. Install the tools

On Ubuntu 24.04 you can install Debian packages instead of what this step
does: see [debian-packages.md](debian-packages.md), then go on with step 2 and
type `lcsas-rustic` where this page says `rustic`.

LCSAS needs three programs: `rustic` (makes the encrypted backups),
`xorriso` (makes and burns ISO images) and `dvdisaster` (adds error
correction).

```bash
python3 --version
sudo apt-get install -y git curl make python3-venv xorriso dvdisaster wamerican
```

The first line must show 3.11 or newer; with an older Python, LCSAS does
not run, and you need a newer system. The second line is for Debian and
Ubuntu; on another system install the same packages with its own package
manager. (`wamerican` is a word list, used in step 3.)

`dvdisaster --version` must show 0.79.6 or newer: `lcsas stage` refuses an
older one. Debian 13 and Ubuntu 24.04 have 0.79.10; Debian 12 and Ubuntu
22.04 have 0.79.5, which is too old: use a newer system, build dvdisaster
from source, or use the Docker image (both are in the
[README](../../README.md#install-dvdisaster)).

Install rustic 0.11.2, the version LCSAS is tested with. The `sha256sum`
line must print `OK`.

```bash
mkdir -p ~/.local/bin
cd /tmp
curl -fsSL -O https://github.com/rustic-rs/rustic/releases/download/v0.11.2/rustic-v0.11.2-x86_64-unknown-linux-gnu.tar.gz
echo "fb7b74a14418b2dd070360c9abb22607f8559bdd344a0adf1b33bc2e31f83f5f  rustic-v0.11.2-x86_64-unknown-linux-gnu.tar.gz" | sha256sum -c -
tar -xzf rustic-v0.11.2-x86_64-unknown-linux-gnu.tar.gz
install -m 0755 rustic ~/.local/bin/rustic
rustic --version
```

It prints `rustic v0.11.2`. If it says `command not found`, `~/.local/bin`
is not on your `PATH`: run `export PATH="$HOME/.local/bin:$PATH"` and add
that line to `~/.profile`. The file above is for a 64-bit Intel or AMD
computer; for another kind, take the matching file of the same release
from the rustic release page.

Install LCSAS from its source. Keep the `~/lcsas-src` folder afterwards:
LCSAS runs from it, and the META disc (step 12) is built from it.

```bash
git clone https://github.com/mikmorg/lcsas.git ~/lcsas-src
cd ~/lcsas-src
git checkout v1.0.0
python3 -m venv ~/lcsas-venv
~/lcsas-venv/bin/pip install -e ".[zstd]"
ln -s ~/lcsas-venv/bin/lcsas ~/.local/bin/lcsas
cd ~
lcsas --version
```

`git checkout v1.0.0` selects the release 1.0.0; `git tag --list 'v*'`
lists the releases there are, and the newest one without `rc` in its name
is the one to use. `[zstd]` adds a faster decompressor, which the META
disc build expects. The last line prints the version you chose, for example
`lcsas 1.0.0`.

## 2. Make the folders

```bash
mkdir -p ~/lcsas/mirror ~/lcsas/staging ~/lcsas/passwords ~/lcsas/cards ~/.config/lcsas
chmod 700 ~/lcsas/passwords ~/lcsas/cards
```

Keep `~/lcsas/mirror` and `~/lcsas/staging` on the same filesystem: staging
then links the backup files instead of copying them.

## 3. Make the password

Each repository has its own password. Anyone who steals one disc can try
passwords against it for as long as they like, so the password must be made
at random, never invented. First count the words there are to pick from:

```bash
grep -Ec '^[a-z]{3,8}$' /usr/share/dict/words
```

It must print a number above 7776. If it prints an error instead, the word
list of step 1 is not installed. Then make a password of seven random words
and save it in a password file:

```bash
grep -E '^[a-z]{3,8}$' /usr/share/dict/words | shuf --random-source=/dev/urandom -n 7 | paste -sd ' ' > ~/lcsas/passwords/family.txt
chmod 600 ~/lcsas/passwords/family.txt
cat ~/lcsas/passwords/family.txt
```

The last line shows the password: seven lower-case words on one line. Seven
words picked at random from more than 7776 are at least as strong as a
seven-word diceware passphrase, which is what
[ESTATE_PLANNING.md](../ESTATE_PLANNING.md) asks for. Seven or more words
from `diceware` or from a password manager do as well. A password file must
hold the password on its first line and nothing else.

Without this password nobody can restore, you included. Step 10 puts it on
paper.

## 4. Create the repository

```bash
rustic init --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt
```

This makes the mirror: an empty, encrypted rustic repository. Two of the
lines say that a key was added and that the repository was created.

## 5. Write the config

Write the config before `lcsas init` (step 7): `init` reads it.

```bash
cat > ~/.config/lcsas/lcsas.toml <<EOF
[paths]
# The staging area: ISO images wait here until they are burned.
staging = "$HOME/lcsas/staging"
# The master catalog.
catalog = "$HOME/lcsas/catalog.db"

[defaults]
# The blank discs you burn (see the list below).
media_type          = "BD25"
# The location a plain "lcsas stage" and "lcsas burn" use.
location            = "Home_Shelf"
# Your disc writer.
optical_device      = "/dev/sr0"
# The first part of every label: capital letters, digits and "_".
label_prefix        = "ARCHIVE"
# Space kept free on every disc for its catalog and restore files, in MB.
metadata_reserve_mb = 100

[survivability]
# Printed on every disc and on the estate card.
archive_owner       = "EDIT ME: your full name"
# Printed on every disc: what the archive holds.
archive_description = "Family documents and photos"
# Printed on every disc: someone an heir can ask for technical help.
technical_contact   = "EDIT ME: a name and how to reach them"
# Printed on every disc and on the cards: WHO holds the password.
# Name a person, never a place a thief could look in. It is free text for
# all repositories: if different people hold the passwords, say who holds
# which ("family: ask Ann; work: ask Bob").
password_hints      = "EDIT ME: for example, Ask my sister Ann"

[repos.family]
# The mirror made in step 4.
mirror_path   = "$HOME/lcsas/mirror/family"
# The password file made in step 3.
password_file = "$HOME/lcsas/passwords/family.txt"
# A note for you: the folders backed up into this repository.
sources       = ["$HOME/Documents"]
# Only if you split the password into share cards (step 10, choice B):
# split           = true
# split_threshold = 2
# split_shares    = 5
EOF
```

Now open `~/.config/lcsas/lcsas.toml` in an editor and replace the three
`EDIT ME` texts with your own. They are printed on every disc and can never
be changed on a disc already burned. Then check that none is left:

```bash
grep -n "EDIT ME" ~/.config/lcsas/lcsas.toml
```

It must print nothing. LCSAS itself refuses an `EDIT ME` left in any of
them: `lcsas config check` reports it, and `lcsas stage` and `lcsas estate
card` stop until it is replaced. To leave `archive_owner` or
`technical_contact` off the discs and the cards, remove the line.

To use other discs, change `media_type`. The media types are:

| `media_type` | Disc |
|---|---|
| `BD25` | 25 GB BD-R |
| `BD50` | 50 GB BD-R DL |
| `BDXL100` | 100 GB BD-R XL |
| `MDISC25` | 25 GB M-DISC |
| `MDISC50` | 50 GB M-DISC DL |
| `MDISC100` | 100 GB M-DISC XL |
| `CD700` | 700 MB CD-R: for small tests only |

The other keys a config may hold, none of which you need now:

| Key | What it is |
|---|---|
| `[defaults] split`, `split_threshold`, `split_shares` | The same three keys as under `[repos.family]`, for every repository at once. |
| `[repos.NAME]` | One table for each repository, with the keys shown above. |
| `[collections.NAME] location`, `repos`, `media_type` or `media_types`, `min_fill_pct`, `max_volumes`, `fill_last_volume`, `verify_days` | A named plan for `lcsas stage --collection NAME`: which repositories go to which location, on which media type, whether a last disc that is not full enough waits for more data (by default it is staged however full), and how many discs to stage at once. `media_types` is a list of the disc sizes you have blanks for, such as `["MDISC100", "MDISC25"]`: the last disc of a stage then goes on the smallest that holds it. `verify_days` is how many days a disc there may go unread before `lcsas status` says so: 365 when left out, `1095` for discs offsite that you read every three years. |
| `[defaults] fill_last_volume` | `true` when left out: the room left on the last disc of a stage is filled with extra copies of packs already on other discs at that location, so that one bad disc costs less. `false` leaves it blank. The same key in a `[collections.NAME]` table decides for that collection. |
| `[defaults] ecc_redundancy_pct` | Ignored. Old configs had it. |
| `[paths] mirror_base` | Not read once there is a `[repos.NAME]` table. Old configs had it. |

## 6. Check the config

```bash
lcsas config check
```

It must say `Configuration is valid.` If it lists errors instead, fix each
one in the config and run it again. A missing folder means step 2 or step 4
was skipped; a complaint about `password_hints`, `archive_owner` or
`technical_contact` means an `EDIT ME` is still there.

## 7. Create the master catalog

```bash
lcsas init
```

It first says that it creates an empty catalog, which is right for a new
archive. Then it says that it registered the location `Home_Shelf` (the
`location` of the config) and where it made the master catalog.

Run `lcsas init` once, for a new archive. Never run it again to "repair" an
archive that already has discs: where the catalog file is gone, it makes an
empty one. If the master
catalog is ever lost, it is rebuilt from the discs; see "The master catalog
is lost" in [occasional-tasks.md](occasional-tasks.md).

## 8. Register the repository

```bash
lcsas repo add family ~/lcsas/mirror/family
lcsas repo list
```

The first command says that it registered `family` and prints its ID.
The second lists `family` as `active`, with its mirror.

## 9. Add the second location

Keep two discs of every volume in two places: one at home and one somewhere
else.

```bash
lcsas location add Offsite_Safe
lcsas location list
```

The list shows `Home_Shelf` and `Offsite_Safe`, each with 0 volumes.

## 10. Make the cards, before the first disc

Do this before step 11. Every disc says how its password is kept (written
on one card, or split over several), and a disc that is already burned
cannot be changed.

There are three kinds of card:

| Card | What is on it | Where it is kept |
|---|---|---|
| Password card | One repository's password, which you write on it by hand | Never with the discs |
| Share card | One piece of a split password | Never with the discs, each with a different person |
| Estate card | What the archive is and how to start a restore. No secret. | With the discs, one at each location |

Choose **A** or **B** for the password.

### A. One password card

```bash
lcsas password card --repo family --output ~/lcsas/cards/family-password-card.txt
```

Print the file. Write the password from step 3 into the box by hand, and
keep the card with the person named in `password_hints`. The card shows a
four-character check code. To check that what you wrote can be typed back
correctly, type the password from the paper, on one line, into the new
file `~/lcsas/passwords/typed.txt`. Then compare that file against the code
printed on your card, and delete it:

```bash
lcsas password card --check ~/lcsas/passwords/typed.txt --code 0000
rm ~/lcsas/passwords/typed.txt
```

Replace `0000` with the code on your card. `MATCH` means the password on
the paper is right; `MISMATCH` means a writing or typing mistake.

### B. Split the password into share cards

A split password is safer against loss and against one card being found:
any 2 of the 5 cards rebuild the password, and one card alone does not
reveal it. (2 and 5 are what `lcsas password split` makes unless told otherwise. For
other numbers add `--threshold K --shares N` to the command, and put the
same numbers in `split_threshold` and `split_shares` in the config.)

```bash
lcsas password split --repo family --output ~/lcsas/cards/family-shares
sed -i 's/^# split/split/' ~/.config/lcsas/lcsas.toml
lcsas config check
```

The first command writes five share cards (`family-share-1-card.txt` to
`family-share-5-card.txt`: the words of one share, with instructions) and
beside each a share file (`family-share-1.txt` and so on: the words
alone). The second turns on the three `split` lines of the config, so that
the discs tell an heir to gather share cards. The third must say
`Configuration is valid.` Print the five cards and give each to a different
person. Any two of these files rebuild the password: once the cards are
printed and checked, delete the folder, or keep it as carefully as the
password file and never where the discs are.

Check that two of the cards rebuild the password:

```bash
lcsas password verify --repo family --share-file ~/lcsas/cards/family-shares/family-share-1-card.txt --share-file ~/lcsas/cards/family-shares/family-share-2-card.txt
```

It must print a line that starts with `OK:`.

### Then, for both choices

Check that the password file opens the repository:

```bash
lcsas password verify --repo family --password-file ~/lcsas/passwords/family.txt
```

It must print a line that starts with `OK:`.

Make the estate card:

```bash
lcsas estate card --output ~/lcsas/cards/estate-card.txt
```

It holds no secret, and a printed copy is kept with the discs at each
location. Read it now to see that the owner, the contact and the password
hint are right. Do not print it yet: it also states how many data discs an
heir must gather (one for each volume), so you make it again and print it
at the end of step 11, and after every later burn session.

[ESTATE_PLANNING.md](../ESTATE_PLANNING.md) has the rest of the paperwork:
how to store discs, and a letter to your heirs.

## 11. The cycle: back up, stage, burn

Do this now, and then every month, or whenever enough has changed.

**Back up.** This copies what is new in `~/Documents` into the mirror:

```bash
rustic backup --repo ~/lcsas/mirror/family --password-file ~/lcsas/passwords/family.txt ~/Documents
```

The last lines say that a snapshot was saved. **No line may start with
`[WARN] ignoring error`**: such a line names a file rustic could not read
(most often `Permission denied`). The snapshot is saved without that file
and the command still ends as if all went well. Make the file readable
for the user who runs the backup, or leave it out of the backup on
purpose, and back up again.

LCSAS has no part in this command: it starts at the scan below. Later you
can let a job of your own run rustic every night, with files left out as you
like: [your-own-backup-job.md](your-own-backup-job.md).

**Scan.** This finds the new backup files in the mirror and records them in
the master catalog:

```bash
lcsas scan
lcsas status
```

`scan` reports the newly registered packs (a pack is one backup file).
`status` shows them as `unarchived`: not on any disc yet.

**Stage.** This sorts the unarchived packs into volumes and makes one ISO
image for each, with error correction, in the staging area. The first
command only shows the plan and the space it needs:

```bash
lcsas stage --dry-run
lcsas stage
```

When it needs more space than is free, stage a few volumes at a time: `lcsas
stage --max-volumes 2`, burn them, clear the staging area, and stage again.

`stage` prints the burn session and the ISO images it made. For a 25 GB
disc this takes a while: every pack is read and checked. An ISO image is
larger than the packs in it, because error-correction data is added up to
a standard size: about 0.7, 4.7, 8.5 or 24 GB on a 25 GB disc. The last disc of a stage is made however full it is. To wait
instead until a disc is nearly full, use `lcsas stage --min-fill 90`: it
leaves a last volume that is less than 90% full for the next time.
rustic takes no lock, so do not back up or prune while `stage` runs. A
job that runs rustic for you can wait for the stage, and the stage for it,
when it holds the mirrors lock
([how](your-own-backup-job.md#the-rules)). Each disc carries the index and
snapshot files the mirror held when `stage` began, so a backup made during a
stage goes on a later disc. What `stage` catches when a job takes no lock:

- a prune that deletes one of those index files before a volume is
  staged: that volume is refused, and the volumes staged before it are
  kept;
- a backup or prune that changes the index while `stage` checks which
  snapshots go on the discs (at the start): the stage is refused. This
  check needs the repository's `password_file`; a repository without one
  is not checked this way.

Then wait for rustic to finish, run `lcsas scan`, then `lcsas stage`.

**Burn the discs for home.**

```bash
lcsas burn --session latest
```

`--session latest` means the burn session just staged; `stage` prints the
same command with the session's id. Without `--session`, `burn` takes the
one session waiting to be burned, and lists the waiting sessions when
there are several. For
each volume LCSAS asks for a blank disc (put it in and press Enter), burns
it, reads the whole disc back and compares it with the ISO image, then
shows the label and the location to write on the disc. Write both, with a
soft felt-tip marker: the two discs of a volume carry the same label, and
only the location tells them apart. These discs are recorded at
`Home_Shelf`. If a disc fails the comparison, LCSAS says so and records no
disc: run the same command again with a new blank.

Blank discs from one manufacturing lot can age and fail together. To be
able to find them later, give the lot printed on the spindle or box to
`--media-batch`, and every disc this burn records carries it:

```bash
lcsas burn --session latest --media-batch "Verbatim 2309-17"
```

**Burn the discs for the second location.** The ISO images are still in the
staging area, so the same burn session is burned again:

```bash
lcsas burn --session latest --location Offsite_Safe
```

**Read a disc back, when you want to be sure.** `lcsas burn` has already
read each disc once. To read a disc again later, for example in another
drive before it leaves the house, put it in and run:

```bash
lcsas verify ARCHIVE_BD25_2026_0001 --location Offsite_Safe
```

Use the label and the location written on the disc. It reads the whole
disc straight from the drive (the disc need not be mounted), compares it
with the checksum that was recorded when the volume was staged, prints
`PASS` or `FAIL` for each check, and records the date. It works at any
time, also after the staging area is cleared. With `--iso`, `lcsas
verify` checks only the ISO image in the staging area and reads no disc.

**Clear the staging area**, once every location has its discs:

```bash
lcsas stage --clean --session latest
```

This deletes the ISO images of that burn session. Until you run it they
stay, and they take a disc's worth of space each.

**Look at the result.**

```bash
lcsas status
lcsas location list
lcsas estate card --output ~/lcsas/cards/estate-card.txt
```

`status` shows every pack as `archived` and each volume as `VERIFIED`, with
both locations beside it. `location list` shows each location with its
volumes and `all current`. Print the estate card, once for each location,
and keep it with the discs.

## 12. Make the META disc

The META disc carries the restore tools for Linux, macOS and Windows, the
restore instructions, and the LCSAS source. An heir starts a restore from
it. It holds no data and no password. Make one for each location, and a new
one after each LCSAS upgrade.

Build it from the source folder of step 1. The first command downloads the
pinned tools that go on the disc (about 600 MB, once):

```bash
cd ~/lcsas-src
make fetch-recovery
lcsas meta build --output ~/lcsas/meta --iso ~/lcsas/meta.iso
```

`meta build` stops and lists what is missing if the disc would be
incomplete. Then it checks the folder, which must say
`Meta disc verify PASSED`, and makes the ISO image, with the label
`LCSAS_META` that the cards and the discs tell an heir to look for, and
with error correction like the data discs. It ends with the image's
SHA-256.

Burn it, once for each location. The image is about 4.7 GB: the tools are a
little under 1 GB, and the rest is error correction, which can repair the
disc if it decays. Use the same kind of blank disc as for the data. Put one
in and run:

```bash
lcsas burn-iso ~/lcsas/meta.iso
```

It burns the disc and reads it back, and says what to do next. Write `LCSAS_META` and the date on
each disc, and keep one with the discs at each location. Record each one
in the catalog with the location it goes to, so `lcsas status` can tell
you where your META discs are:

```bash
lcsas meta record --location Home_Shelf
lcsas meta record --location Offsite_Safe
```

Then the folder and the ISO image can go:

```bash
rm -rf ~/lcsas/meta ~/lcsas/meta.iso
```

## What you have now

| Thing | Where it is |
|---|---|
| Two discs of every volume | One at home, one at the second location |
| A META disc and an estate card | With the discs, at each location |
| The password card, or the share cards | With the people you chose, never with the discs |
| The mirror, the master catalog and the password file | On your computer, under `~/lcsas/` |

From here on, repeat step 11 whenever there is something new to burn, and
follow [occasional-tasks.md](occasional-tasks.md) for the monthly and
yearly checks.
