# Your own backup job

LCSAS does not run your backups. It starts where rustic stops: `lcsas scan`
finds what rustic wrote to the mirror, and `stage` and `burn` put it on discs.
So a **backup job** of your own may run rustic, for example every night from
cron or a systemd timer, with every option rustic has, and copy the same
repositories to another place. This page is what that job must do for the
discs to be right.

You do not need one. By hand, `rustic backup` and `lcsas scan` are two
commands ([getting-started.md](getting-started.md#11-the-cycle-back-up-stage-burn)).
With the Docker image, `lcsas-backup` is a ready job with no options. Write
your own when you want to leave files out, read files of other users, or copy
the repositories elsewhere.

- [The rules](#the-rules)
- [A job to start from](#a-job-to-start-from)
- [Files to leave out](#files-to-leave-out)
- [Files the job cannot read](#files-the-job-cannot-read)
- [Forget and prune](#forget-and-prune)
- [A remote copy of the mirror](#a-remote-copy-of-the-mirror)
- [See that the job still runs](#see-that-the-job-still-runs)

The examples use the folder `/srv/lcsas` and the repository `documents`, as
[docker-install.md](docker-install.md) does.

## The rules

1. **Use the rustic that LCSAS brings**, release 0.11.2: it is the one the
   restore programs on your discs are tested with. From the Docker image,
   run it with `rustic-c`, or take the program itself out of the image (it
   needs nothing else):

   ```bash
   docker run --rm --entrypoint cat lcsas:host-a /usr/local/bin/rustic > rustic-0.11.2
   sudo install -m 0755 rustic-0.11.2 /usr/local/bin/rustic
   ```

   With the Debian packages it is called `lcsas-rustic`.
2. **The mirror is one complete repository in a local folder**, on the same
   filesystem as the staging area. Make it once with `rustic init` and no
   other options, and register it once with `lcsas repo add`. A repository
   split into a hot and a cold part (`--repo-hot`) cannot be burned.
3. **The files in the mirror belong to the user who runs LCSAS.** Else
   every pack is copied into the staging area and not linked, and `stage`
   warns of it, or cannot be read at all.
4. **One `rustic backup` command for each repository, with every folder of
   it, and the same paths every time.** An heir gets the newest backup only
   ([why](../workflows/backup-and-scan.md#one-snapshot-per-backup)). If the
   job backs up from a filesystem snapshot, mount that at the same path each
   night.
5. **Hold the mirrors lock while rustic writes**, a backup and a prune both.
   It is the file named like the catalog with `.mirrors.lock` after it, here
   `/srv/lcsas/catalog.db.mirrors.lock`, and the command is `flock`. `lcsas
   scan`, `stage` and `consolidate --execute` hold it while they read, so
   the job waits for a stage, and a stage for the job. rustic itself takes
   no lock.
6. **Let the lock go, then run `lcsas scan`.** The scan takes the lock
   itself: started inside the job's `flock`, it waits for ever.
7. **Look for `[WARN] ignoring error` in what rustic prints.** Such a line
   names a file that rustic could not read and left out. rustic saves the
   backup without it, and ends with exit code 0.

A release up to v1.0.0-rc18 takes no mirrors lock. With one of those, see
to it yourself that the job never runs while `lcsas stage` does.

**The computer's name goes on every disc, readable without the password**,
with the date of each backup. rustic takes the name of the computer it runs
on; `--host NAME` gives another
([DISC_CONFIDENTIALITY.md](../DISC_CONFIDENTIALITY.md)). Use the same name
every time.

## A job to start from

Save it, for example as `/usr/local/bin/nightly-backup`, and change the names:

```bash
#!/bin/bash
set -euo pipefail

LOCK=/srv/lcsas/catalog.db.mirrors.lock
MIRROR=/srv/lcsas/mirror/documents
PASSWORD_FILE=/srv/lcsas/passwords/documents.txt
LOG=$(mktemp)
trap 'rm -f "$LOG"' EXIT

# 1. Back up. Wait at most two hours for a stage; then exit with 75.
flock --timeout 7200 --conflict-exit-code 75 "$LOCK" \
    rustic backup --repo "$MIRROR" --password-file "$PASSWORD_FILE" \
    --host server --glob-file /srv/lcsas/documents.globs \
    /srv/documents /srv/letters 2>&1 | tee "$LOG"

# 2. Tell LCSAS what is new. The lock is free again here.
lcsas --lock-timeout 7200 scan

# 3. Was a file left out? Then this is not a good backup.
if grep -a "WARN.*ignoring error" "$LOG" >&2; then
    echo "The files above are not in the backup." >&2
    exit 1
fi

# 4. The remote copy goes here: only after a good backup.
```

- With more than one repository, do step 1 for each, then step 2 once.
- `lcsas scan` exits with 75 when it should be run again later, and with 1
  when you must look at it now
  ([occasional-tasks.md](occasional-tasks.md#lcsas-scan-exits-75)). The job
  then stops before the remote copy.
- cron and systemd do not read your profile: set `PATH`, and the `LCSAS_`
  variables you use, in the crontab or the unit.
- You may leave `sources` out of the `[repos.NAME]` table. It is a note, and
  the list `lcsas-backup` reads.

## Files to leave out

rustic does this; LCSAS has no setting for it. Do it **before the first
backup**: a cache that was backed up once stays in the mirror until a prune,
and goes on a disc. Write one pattern on each line of a file; `!` at the start
leaves the match out:

```
!**/.cache
!**/node_modules
!/srv/documents/scratch
```

and give the file with `--glob-file`, as above. A pattern that starts with a
folder's full path, like the last one, only works when the backup command
names its folders by their full paths too: with `rustic backup documents` it
leaves nothing out, and says nothing. See what a backup would take with
`rustic backup --dry-run`, and look at the first one with `rustic ls latest`. rustic has more options of this kind, among them
`--exclude-if-present` and `--one-file-system`: `rustic backup --help`.

## Files the job cannot read

A job that runs as you cannot read every file of another user. Do not run it
as root for that: the files it writes to the mirror would belong to root (rule
3). systemd can give a program the right to read every file while it still runs
as you. In the unit:

```
[Service]
Type=oneshot
User=YOU
AmbientCapabilities=CAP_DAC_READ_SEARCH
ExecStart=/usr/local/bin/nightly-backup
```

This is for rustic run as a program. It does not reach into a container, so it
does nothing for `rustic-c` and `lcsas-backup`.

## Forget and prune

- `rustic forget` **without** `--prune` only takes backups off the list. It
  changes no pack, so nothing is burned again. It frees no space either.
- A **prune** deletes the packs that no backup needs, and may pack the rest
  of half-used ones anew. To LCSAS those are new packs: the next stage burns
  the same data once more. For a repository that goes on discs, the simplest
  rule is not to prune it.
- If you must, `rustic prune --max-repack 0` deletes what is wholly unused
  and packs nothing anew.
- Hold the mirrors lock for it, as for a backup. Afterwards run `lcsas scan`.
  When more than a fifth of a repository's packs are gone, it exits with 75
  and changes nothing until you confirm with `lcsas scan --yes-prune`: a job
  would say so every night.

Data that changes all the time (databases, containers, system files) is a bad
fit for discs: each version is burned. Give it a repository of its own, back
that up only to the remote place, and leave it out of `lcsas.toml`.

## A remote copy of the mirror

The job can copy the mirror to a cloud bucket or another computer. Copy
**the folder as it is, file by file**, with a program such as `rclone` or
`rsync`. Then a lost mirror, or one damaged file of it, is put back by copying
it to the same path, and `lcsas scan` finds everything as before
([the mirror is lost](occasional-tasks.md#the-mirror-of-a-repository-is-lost)).
`rustic copy` does not make such a copy: it writes another repository, with
other packs.

- Copy after a good backup only, and do not let the copy delete anything at
  the remote place: an empty mirror after a disk fault would empty it too.
- Never register the remote copy with `lcsas repo add`.
- Your family can restore from it with the META disc and a printed card:
  [restore-from-the-remote-copy.md](restore-from-the-remote-copy.md). That
  needs a storage class that opens at once, so read it before you choose one.
- The master catalog, `lcsas.toml` and the password files are not in the
  mirror. Keep copies of them too: `lcsas catalog backup` makes the one of
  the catalog
  ([how](occasional-tasks.md#back-up-the-master-catalog)).

## See that the job still runs

LCSAS cannot know that a job failed: nothing new arrives, and no scan is
wrong. `lcsas status` says when the newest backup of each repository was
taken:

```
Newest backup at the last scan: documents 2027-01-14 (1 day ago)
```

A script reads the same in `lcsas status --json`: `age_days`, under
`newest_backups`
([collections.md](../workflows/collections.md#status---json)).
