# LCSAS Restore — Troubleshooting

What to do when a restore stops with an error, or does something you did not
expect.  The steps of a restore are in `recovery/docs/RESTORE.txt` (Linux and
macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc; this
page is for when they do not work.

For the owner's own commands (`lcsas scan`, `lcsas stage` and so on), see
[When a command stops](guides/occasional-tasks.md#when-a-command-stops).

---

## `umount: /mnt: target is busy`

**Cause**: a program still uses the disc.  Most often it is your own
terminal, standing in a folder of the disc; or a restore that is still
running from it.

**Fix**: leave the folder, then try again:

```sh
cd / && sudo umount /mnt
```

If it still says so, `lsof /mnt` lists the programs that use the disc.

**Last resort**: `sudo umount -l /mnt`.  The disc is let go as soon as the
last program closes it.  Nothing on it can be harmed: it is read-only.

---

## `no restic repository found.`

**Cause**: the script found no disc with a backup set's files on it.

**Fix**: start again from the META disc with the command you used first.  When
it asks for your newest data disc, put a data disc in, and see that the
computer opened it (or type `sudo mount /dev/sr0 /mnt` in a second terminal)
before you press ENTER.  Every data disc holds the files of the backup sets
known when it was burned, under `metadata/<id>/`, and the script finds them
there.

---

## The disc box says `(no disc catalog yet: insert your newest data disc)`

**Cause**: the restore has no list yet of which disc holds what, so it cannot
name the disc it needs.  This happens when no data disc was in at the start
(you typed S at "put in your NEWEST data disc", or the script did not ask).
The META disc carries no such list.

**Fix**: put in your newest data disc (the latest year in its label, then the
highest number) and mount it if it does not open by itself.  Each data disc
carries the list, `catalog.db`:

```sh
sudo mount /dev/sr0 /mnt
# Now press ENTER at the prompt.
```

From then on the box names the disc.  A META disc made by a very old LCSAS
says `(no --catalog supplied; cannot suggest a disc)` instead; do the same.

---

## `WARNING: the cache at X has N MB free, too little to copy disc L`

**Cause**: the restore copies each disc to this computer, so that you put it
in only once.  The place it copies to (`pack-cache/` in the tools folder,
`~/lcsas-tools/`) has too little room for this disc and some to spare.  It
goes on without the copy.  The restore still finishes, but may ask for that
disc again.

**Fix**: to be asked less often, stop (`q` then ENTER at a disc prompt) and
start again from the META disc, with the cache on a drive with more room:

```sh
mkdir -p /home/me/big-disk/lcsas-cache
LCSAS_PACK_CACHE_DIR=/home/me/big-disk/lcsas-cache sh /mnt/restore.sh
```

Or keep no copies at all, and change discs as often as it asks:

```sh
LCSAS_PACK_CACHE_DIR= sh /mnt/restore.sh
```

(`resume.sh` keeps the cache of the run that stopped, so it does not do here.)

---

## You typed the wrong backup set

**Fix**: on a terminal the script says
`no backup set named albha; choose from: ...` and asks again: type
the number, the name or the id (Q then ENTER quits, exit code 65).
Without a terminal (a script, a pipe) it exits 1 with that list.
The question only comes when the discs hold more than one backup set.
On Windows, `restore.bat` takes only the number.

---

## The restore stopped before the end

**Fix**: carry on; nothing is lost.  A restore that stopped keeps its tools
folder, with the discs it already copied.  Run the command the script printed.
It needs no META disc:

```sh
sh ~/lcsas-tools/resume.sh
```

Running the first command from the META disc again works too.  Files that are
already complete are skipped.  Once a restore succeeds, the tools folder is
deleted.

If it stops at the same place twice, let it try the other ways to restore
(rustic, then the Python reader):

```sh
LCSAS_TIER_FALLBACK=1 sh ~/lcsas-tools/resume.sh
```

---

## "Where did my restored files go?"

They are in the folder you chose, under their full old path.  If a file was at
`/var/lib/foo/bar.bin` on the old computer and you restored to `~/restored/`,
it is now at `~/restored/var/lib/foo/bar.bin`.

Move them where you want them:

```sh
mv ~/restored/var/lib/foo/* /var/lib/foo/
```

---

## Are the restored files right?

The restore program checks the data it reads from the discs, and says so when
something could not be restored.  To look for yourself, before you move
anything, count the files and open a few that you know:

```sh
find ~/restored -type f | wc -l
```

If the owner left a list of checksums of the files (often named
`manifest.sha256`), go to the restored copy of the folder the list was made
in, and compare.  For a list made in `/var/lib/foo`:

```sh
cd ~/restored/var/lib/foo
sha256sum -c /path/to/manifest.sha256
```

Each file that is the same says `OK`.  On a Mac without `sha256sum`, type
`shasum -a 256 -c` in its place.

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

## When everything fails

First try `recovery/docs/RESTORE_STANDARD_TOOLS.txt`: a restore with the
ordinary `rustic` or `restic` program and no LCSAS code.

If that fails too: the format of the data on the discs is written down in
[RESTIC_FORMAT_SPEC.md](RESTIC_FORMAT_SPEC.md), beside this page.  A programmer
with that document, your password and the data discs can write a program, in any
language, that brings the files back.  No LCSAS program is needed for it.
