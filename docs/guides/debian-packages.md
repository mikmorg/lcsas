# Install LCSAS from Debian packages

This page is for an owner with Ubuntu 24.04 or a later Debian or Ubuntu who
would rather install packages than keep a source folder and a Python
environment. The other ways to install are
[getting-started.md](getting-started.md), step 1 (from the source), and
[docker-install.md](docker-install.md) (the Docker image, for a server that
cannot run LCSAS itself).

- [The three packages](#the-three-packages)
- [Build them](#build-them)
- [Install](#install)
- [Set up the computer with the disc writer](#set-up-the-computer-with-the-disc-writer)
- [Use it](#use-it)
- [The META disc needs the source folder](#the-meta-disc-needs-the-source-folder)
- [Upgrade and remove](#upgrade-and-remove)

## The three packages

| Package | What it brings | Install it on |
|---|---|---|
| `lcsas-core` | the `lcsas` command | every computer: the other two need it |
| `lcsas-burner` | `lcsas-fetch`, `lcsas-burn`, `lcsas-send-receipts` | a computer that only burns discs another computer made |
| `lcsas` | `lcsas-rustic`, `lcsas-receipts`, and what staging needs | the computer with the backups and the catalog |

If one computer does everything, install `lcsas-core` and `lcsas`.

Which systems they are for:

| System | `lcsas-core`, `lcsas-burner` | `lcsas` |
|---|---|---|
| Ubuntu 24.04 | yes, tested | yes, tested |
| Debian 13 | should work, not tested | should work, not tested |
| Debian 12 | yes, tested | **no** |

Debian 12 has dvdisaster 0.79.5, and LCSAS needs 0.79.6 or newer to put
error correction on 100 GB discs. `apt` therefore refuses `lcsas` there, and
names `dvdisaster (>= 0.79.6)` as the reason. Use the
[Docker image](docker-install.md) to make the discs on such a computer; it
can still burn them with the other two packages.

`lcsas` is for 64-bit Intel and AMD computers (`amd64`), and can be built for
64-bit ARM (`arm64`, not tested). The other two are for any computer.

## Build them

The packages are not in Debian or Ubuntu, and there is no download of them
yet: build them, on Debian or Ubuntu, from a copy of the release you want.
`git tag --list 'v*'` lists the releases; the newest one without `rc` in its
name is the one to use.

```bash
sudo apt-get install -y git python3
git clone https://github.com/mikmorg/lcsas.git ~/lcsas-src
cd ~/lcsas-src
git checkout v1.0.0
python3 packaging/build_deb.py
ls dist/deb
```

It downloads rustic, checks it against the hash that LCSAS pins, and writes
three files to `dist/deb`, in place of those of an earlier build. Copy them to
the other computers that need them, each time to an empty folder.
They hold no config, no password and nothing of your archive.

A release from before the packages has no `packaging` folder: then use one of
the other two ways to install.

## Install

In the folder with the three files. On the computer with the backups and the
catalog:

```bash
sudo apt install ./lcsas-core_*.deb ./lcsas_*.deb
lcsas --version
lcsas-rustic --version
```

On a computer that only burns:

```bash
sudo apt install ./lcsas-core_*.deb ./lcsas-burner_*.deb
lcsas --version
```

The `./` matters: with it `apt` takes the file, and gets the other programs
LCSAS needs from Debian or Ubuntu.

**rustic is called `lcsas-rustic` here.** The package brings the one release
of rustic that LCSAS is tested with, and keeps it out of the way of a
`rustic` you may have installed yourself. Where another page has you type
`rustic`, type `lcsas-rustic`. LCSAS itself always runs the one it brought.

Then go on with [getting-started.md](getting-started.md), step 2. Instead of
typing the config of step 5 you can copy the example, and replace every `YOU`
and `EDIT ME` in it:

```bash
mkdir -p ~/.config/lcsas
cp /usr/share/lcsas/examples/lcsas.toml ~/.config/lcsas/lcsas.toml
```

The word list of step 3 is the package `wamerican`.

## Set up the computer with the disc writer

Do this once, on the computer with `lcsas-burner`. It must reach the other
one, the server, with `ssh`, and the server needs `rsync` too.

1. On the server, make a folder for the burn receipts:

   ```bash
   mkdir -p ~/lcsas/incoming
   ```

   Do not use the folder `receipts` beside the master catalog: LCSAS keeps
   its own copies there.

2. On this computer, copy the example settings and fill in the three
   `EDIT ME`: the server's name, its staging area, and the folder you just
   made. Write full paths, without `~`.

   ```bash
   mkdir -p ~/.config
   cp /usr/share/lcsas/examples/lcsas-burner.conf ~/.config/lcsas-burner.conf
   nano ~/.config/lcsas-burner.conf
   ```

3. Try it:

   ```bash
   lcsas-fetch
   ```

   It lists the ISO images that wait on the server, or says that none does.

The settings hold no password, and none of the three commands asks for one of
your archive or reads one. They copy ISO images here and send burn receipts
back; nothing else.

If the server runs LCSAS from the Docker image, it has no `lcsas-receipts`.
Copy `packaging/lcsas/lcsas-receipts` from the source folder to the `~/bin` of
the server, beside the `lcsas` wrapper. The receipts folder must be inside
`LCSAS_ROOT`, and commands that run over `ssh` may not have `~/bin` on their
`PATH`, so name both programs in the settings:

```bash
SERVER_IMPORT="LCSAS_CMD=\$HOME/bin/lcsas \$HOME/bin/lcsas-receipts --from '$SERVER_RECEIPTS'"
```

A command over `ssh` does not read your `~/.profile` either. If you set
`LCSAS_ROOT`, `LCSAS_CONFIG` or `LCSAS_IMAGE` for the wrapper there, put the
same values in this line too, before `LCSAS_CMD`:

```bash
SERVER_IMPORT="LCSAS_ROOT=/path/to/lcsas LCSAS_CMD=\$HOME/bin/lcsas \$HOME/bin/lcsas-receipts --from '$SERVER_RECEIPTS'"
```

## Use it

The cycle is that of [two-media-routine.md](two-media-routine.md). With
`lcsas-burner`, its steps 4 to 6 (copy, burn, record) are:

```bash
lcsas-fetch all
lcsas-burn
```

`lcsas-fetch` copies every ISO image that has no disc yet, each with its
`.iso.staged` file. `lcsas-burn` asks for a blank for each one, burns it,
reads the disc back, and at the end sends the receipts to the server, which
records the discs. Write the label and the location it prints on each disc.

- `lcsas-burn --media-batch "Verbatim 2309-17"` also records the lot the
  blanks came from.
- `lcsas-burn --check LABEL` burns nothing. It checks the disc in the drive,
  for example after `Verify: NOT DONE`.
- If the server could not be reached, the receipts wait here. Send them later
  with `lcsas-send-receipts`.
- `lcsas-fetch clean` offers to delete each ISO image whose disc the server
  has recorded. Free the space this way, not by deleting the whole burn
  folder: your receipts are in it.
- `lcsas-fetch LABEL` copies one ISO image again after that, for one more disc
  of it, as long as the server still has it.
- Keep the folder `receipts-kept` in your burn folder
  (`~/burn/receipts-kept` with the example settings): it records your discs if
  the server is lost. Where [two-media-routine.md](two-media-routine.md) says
  `~/receipts-kept`, as in its yearly read-back, use this folder.

Each command explains itself with `--help`.

## The META disc needs the source folder

The packages cannot build a META disc: it carries the restore tools and the
source of LCSAS, which are in the source folder only. Keep `~/lcsas-src`, at
the same release as the packages, and in step 12 of
[getting-started.md](getting-started.md) run LCSAS from there:

```bash
sudo apt-get install -y make curl python3-zstandard
cd ~/lcsas-src
make fetch-recovery
PYTHONPATH=~/lcsas-src/src python3 -m lcsas meta build --output ~/lcsas/meta --iso ~/lcsas/meta.iso
```

The installed `lcsas meta build` stops and says that the `recovery/` tree is
missing. `lcsas recovery` needs the source folder as well. Burn and record the
META disc with the installed `lcsas` as that step says.

## Upgrade and remove

To upgrade, build the packages of the new release and install them the same
way, on every computer. Delete the old `.deb` files from the folder you copy
them to first, or `apt` is given two versions at once. `apt` keeps the
packages of one computer at one release, but only you can keep the computers
alike. Read
[what changed in each release](docker-install.md#what-changed-in-each-release)
first.

To remove them:

```bash
sudo apt remove lcsas-core lcsas-burner lcsas
```

Your config, your settings, the catalog, the mirrors and the receipts stay.
