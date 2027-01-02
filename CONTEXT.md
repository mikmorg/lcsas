# LCSAS

LCSAS turns backups into self-describing optical disc archives, so that an
heir can restore the data decades later with nothing but the discs and the
printed cards.

## Language

### Discs and volumes

**Volume**:
The logical unit of the archive: a set of packs mastered together under one
label. A volume exists as one ISO image and as zero or more discs.
_Avoid_: media volume, physical volume

**Disc**:
One physical burned instance of a volume. "Copy" appears only as a count, as
in "two copies of every volume".
_Avoid_: disk, volume copy

**Disc number**:
The catalog's own number for one disc, given when the disc is recorded and
never reused or changed. Two discs of one volume at one location are told
apart by it; a disc keeps its number when it is lost, found again or moved.
It is not written on the disc, and it is not a label.
_Avoid_: copy number, copy id

**In-service disc**:
A disc that is kept and relied on to hold its volume. Reinstating a disc
puts a deprecated, destroyed or lost disc back in service: one found again,
or one recorded by mistake.

**Deprecated disc**:
A disc taken out of service that still exists, because it is damaged or its
volume has been deprecated.

**Destroyed disc**:
A disc deliberately destroyed by the owner.

**Lost disc**:
A disc whose whereabouts are unknown. Unlike a destroyed disc, it may be in a
stranger's hands.

**Verified volume**:
A volume at least one of whose discs has been read back in full and matched
against its ISO image. "Verify", unqualified, means reading a disc back. A
check of the ISO image alone does not make a volume verified.

**ISO image**:
The file a volume is mastered into before it is burned onto discs.

**Error correction** (ECC):
The extra data written with an ISO image, from which damaged parts of its
disc can be read again. More of it repairs more damage. It is part of each
disc, and says nothing of how many discs there are.
_Avoid_: redundancy (that is the count of discs that hold a pack)

**Label**:
The unique name of a volume, also written on each of its discs. It ends in
the year the volume was made and a number that grows with each new volume,
so the labels show which volume is newest.

**Media type**:
The kind and capacity of blank disc a volume is sized for, such as 25 GB
BD-R or 100 GB M-DISC.
_Avoid_: media tier

**Data disc**:
A disc of a volume: any disc that is not a meta disc. Heir-facing text says
"data disc" wherever it could be confused with the meta disc.

**Meta disc**:
The disc that carries the recovery tools, instructions and source code needed
to read the archive on a computer with nothing installed. It is not a volume
and holds no catalog. Every generation of meta disc can read every disc; an
heir uses the newest one. The catalog still records each meta disc (when it
was burned, by which LCSAS, and where it is kept), the way it records each
data disc, so the owner can see where the meta discs are.
_Avoid_: meta-volume, rescue disc, recovery disc, recovery medium

**Deprecated volume**:
A volume that has been superseded: another volume holds every pack on it, so
its discs are no longer needed. A volume whose discs are gone is a lost
volume, not a deprecated one.

**Lost volume**:
A burned volume with no disc left in service. Its packs must be burned again
unless another volume already holds them. A surviving ISO image does not make
it less lost; it only makes burning it again cheap.

**Consolidation**:
Moving the packs of several volumes onto a new volume, so that the old ones
can be deprecated.

**Pack**:
One pack file from a repository: the unit that LCSAS places on volumes.
_Avoid_: chunk

**Pack ID**:
A pack's name: the hex SHA-256 of its contents. A catalog row number is not a
pack ID.
_Avoid_: pack hash, pack SHA

**Extra copy**:
A pack put on the last volume of a stage although another disc at the
location already holds it, to use the space left on the disc.
_Avoid_: filler, padding, duplicate

**Location**:
A named place where discs are kept, such as an offsite safe or a home shelf.
Only discs have a location; where a card or a password is kept is not one.
_Avoid_: site, vault, storage location

**Collection**:
A named staging plan in `lcsas.toml`: which repositories are staged for
which location, on which media types, and how full a disc must be. The
discs it makes are "the collection's discs".
_Avoid_: disc set, backup set

**Media batch**:
Blank discs from one manufacturing lot, which may age and fail together.
_Avoid_: batch, for a burn session

**Burn receipt**:
The record of one disc's burn: its volume, where the disc went, when, and the
ISO image's hash. It is a small file and holds no secret. LCSAS keeps a copy
of each beside the master catalog; the owner keeps the files on another
computer too, because they record the discs if the catalog is lost. It is not
printed and not kept with the disc.

### Backups and burning

**Repository**:
One backup repository, with its own password. Several repositories share the
same discs. Text an heir reads calls it a backup set.
_Avoid_: tenant

**Backup set**:
The heir-facing name for a repository, used in everything an heir reads: the
restore scripts, the recovery documents and the cards. The owner's tools, the
catalog and the code say repository.
_Avoid_: repository (in heir-facing text), set (alone, where a disc set could
be meant)

**Retired repository**:
A repository that is no longer backed up but whose discs are kept. "Retire"
is used only for repositories. A retired repository is never joined to a
repository table by its name alone; only by its mirror path, its catalog ID
or a key file. A table named after a retired repository and joined by none
of them is refused, and so is its name after `--repo`: the retired
repository is reached by its catalog ID.

**Repository table**:
A `[repos.<name>]` table in lcsas.toml: one repository's mirror path,
password file and split settings on this computer.
_Avoid_: config block, repo config

**Table name**:
The `<name>` of a repository table, what `--repo` usually takes. It may
differ from the catalog name. The discs and the cards name a backup set by
it, except a table named by the catalog ID: that set is named by its catalog
name there, unless another set has that name.
_Avoid_: config key, table key ("key" means a key file)

**Catalog name**, **catalog ID**:
The name `repo add` registered a repository under, and its repo_id. The
catalog ID is the one name that never collides.

**Config join**:
Which catalog repository each repository table is. One ordered rule decides
it: the mirror path first; then the catalog name of an active repository,
then the catalog ID, then the catalog name of an active repository ignoring
case; then, for `scan`, the key files in the mirror. Each step looks only at
the tables the steps before it left open. A table joined by its name whose
mirror holds another repository's key file, and not its own, is refused where
the key files are read: a name never outweighs them. A table the join cannot
place without guessing is refused, naming every candidate, and `stage` and
`meta build` then refuse to run. One repository has at most one table.
_Avoid_: resolve, match (for this decision)

**Mirror**:
The owner's live on-disk copy of a repository: backups write to it, and discs
are burned from it.
_Avoid_: hot tier, Tier 0

**Backup job**:
The owner's program that runs rustic on the mirrors, by hand or on a schedule,
with rustic's own options. It is not part of LCSAS, which starts at `lcsas
scan`; `docker/lcsas-backup` is a ready one.
_Avoid_: backup wrapper, LCSAS backup

**Remote copy**:
A file-by-file copy of a mirror at another place, such as a cloud bucket, made
by the backup job. A lost or damaged mirror is put back from it, and an heir
can restore from it with restic and the remote copy card. LCSAS never reads
it, and it is not registered.
_Avoid_: second mirror, offsite (an offsite location holds discs)

**Remote copy card**:
The printed card an heir restores one backup set with from its remote copy: the
address, a key that can only read, and the commands. It never holds the
password, and is never kept with it.
_Avoid_: cloud card, S3 card

**Mirrors lock**:
The file `<catalog>.mirrors.lock`. A backup job holds it alone while rustic
writes; `scan` and `stage` hold it together while they read the mirrors. Not
the catalog lock, which keeps two LCSAS commands apart.

**Snapshot**:
One backup's point-in-time record of a repository's files. An heir restores a
snapshot, usually the latest.

**Repository metadata**:
A repository's index, snapshot and key files, copied onto every disc so that
any one disc describes its repository. The index maps each blob to the pack,
and the place in that pack, that holds it. Every reader finds a blob's pack
through the index; the burn's format check and the mirror damage scan read the
mirror's index too. "Meta" alone means only the meta disc.
_Avoid_: meta, rustic metadata

**Prune**:
Rustic deleting packs from a mirror that no snapshot needs any more. A pruned
pack may still exist on discs.

**Staging area**:
The temporary working space where volumes are assembled into ISO images
before burning.
_Avoid_: Tier 1, warm tier

**Burn session**:
The volumes staged and burned together in one run.
_Avoid_: batch, disc set, session (in heir-facing text)

**Waiting burn session**:
A burn session with a volume never burned whose stage finished and whose ISO
image is still in the staging area. A plain `lcsas burn` takes it. A session
whose stage was killed is not one.
_Avoid_: pending session, queued session

**Kept ISO image**:
An ISO image left in the staging area after its volume was burned, so the
same volume can be burned for another location. `lcsas stage --clean`
removes it.
_Avoid_: cached ISO, leftover ISO

**Staged-for location**:
The location a volume was staged for. Its first disc is recorded there;
where its discs really are is in the discs' locations.
_Avoid_: target location, home location

**Incomplete stage**:
A volume whose ISO image has no recorded hash. It was never burned.

**Unfinished stage**:
A burn session whose staging folder has no session.json: a stage killed
hard. Its volumes were never burned.

**Burn plan**:
What `lcsas burn` would do with one burn session at one location: for each
volume, burn, skip or stop; whether the burn is refused and why; and the one
next step the owner types. The burn, its dry run, status and the hints all
read it (`burn/next_step.py`).
_Avoid_: burn preflight (for the whole), burn mode

**Staged before a split**:
A burn session created before a repository's password was split. Its discs'
texts do not show that split, so burn refuses it.
_Avoid_: stale session, split-stale

**Re-burn**:
A new disc that replaces the disc recorded at a location (`--reburn`).
Another disc of a burned volume, for a location that has none, is not a
re-burn.

**Catalog**:
The database that records every repository, pack, volume, disc and location
in the archive.
_Avoid_: database, db

**Master catalog**:
The owner's live catalog.
_Avoid_: hot db, archive db

**Disc catalog**:
The copy of the catalog burned onto a disc, current as of that disc's burn.
The newest volume's discs carry the fullest disc catalog, so a restore starts
from one of them. A disc burned later to replace a disc of an old volume
carries that old volume's catalog.
_Avoid_: holographic catalog, on-disc catalog

**Catalog rebuild**:
Making a catalog from disc catalogs (`lcsas catalog rebuild`), when the
master catalog is lost or stale. The result does not depend on the order the
discs are given in. It is always a new catalog, read from its discs in one
run: a catalog that holds records is refused, so discs read in one run or in
several give the same catalog. With one drive, that run reads the disc with
the highest number alone, and the discs it lists are recorded with `lcsas
verify`. The discs must be of one archive: discs that
share no repository and no volume are refused. One module owns the merge
(`_merge_disc_catalogs` in `db/rebuild.py`).

**Freshness**:
How recent a catalog is: the newest timestamp in its rows. The file's
modification time only breaks a tie. In a catalog rebuild the freshest
catalog that lists a volume decides its status, and the freshest catalog that
knows a repository decides its split record.

**Label mark**:
The highest label number any disc that was read knows. `stage` numbers new
volumes after it, so a catalog rebuild never lets a label number be issued
twice.

### Recovery

**Restore**:
The act of getting files back from the archive.
_Avoid_: recover, recovery (as the act)

**Recovery tier**:
One step in the ordered fallback list of ways to read the archive. "Tier"
means only this: a storage stage is called by its name, and a disc size is a
media type. "Recovery" otherwise only names the kit that makes a restore
possible, as in recovery tools. The tiers are the C reader (tier 1), rustic
(tier 2), stock restic (tier 2b) and the Python reader (tier 3).
_Avoid_: storage tier, media tier, pure-Python restorer, standalone restorer

**Python reader**:
Recovery tier 3: one generated file, python_reader.py, that runs on Python
3.10 or newer with the standard library only. It is built from the restore
package's inlined modules, concatenated in order into that one file.
_Avoid_: standalone restorer, standalone script, tier-3 CLI block

**Usage error**:
Exit 2: a command line a reader cannot take, such as an unknown or missing
flag, a renamed flag (ADR 0005), or a --repo or --password-file path that is
not there. It is never a restore outcome; "finished, some items not restored"
is exit 4.

**Restore folder**:
The folder an heir chooses to receive the restored files.
_Avoid_: target, destination folder, output dir

**Tools folder**:
The folder on the heir's computer where a restore keeps its copy of the
recovery tools and what it has read from the discs so far, so that a stopped
restore can carry on. It is deleted once the restore has finished.
_Avoid_: work dir, work folder, RAM copy

**Disc of this archive**:
A data disc that holds the repository metadata of at least one of this
archive's repositories, a retired one included, or whose own RETIRED_SETS.txt
names one of them (an old meta disc may know only repositories retired since,
#1218). A disc carries no archive id,
so the restore scripts (restore.sh, restore.bat) decide it by the scripts'
set-id rule: they compare the repository folders on the disc that have keys
with those on the meta disc (or, when it has none, on the first data disc
taken) and with the retired ones named in RETIRED_SETS.txt, and then the ids
in the disc's own RETIRED_SETS.txt with those on the meta disc (restore.sh:
disc_foreign, in_archive, disc_all_retired, disc_retires_ours; restore.bat:
:disc_foreign, :df_one, :retired_line, :df_retires). When the newest data
disc's list names a repository the meta disc holds, its lines count beside the
meta disc's own (restore.sh: take_retired; restore.bat: :take_retired). They read only those files, and decide for the discs
in reach before they choose a recovery tier, so the answer does not depend on
any tier running. With no labelled data disc in, each script asks for the
newest data disc only when one of its own recovery tiers could read one
(restore.bat: tier 1 or tier 2). For --list-snapshots only a tier that lists
counts (restore.bat: tier 1; restore.sh: tier 1 or tier 3; #631, #1171,
#1274, #1276). With a labelled data disc in (or, for restore.bat, any data
disc in when it runs from the META disc itself because the copy to the
computer failed), restore.sh asks whether it is the highest when any tier is
here (for --list-snapshots, one that lists), and restore.bat only with tier
1: restore.bat's tier 2 reads the set from one place and asks for no disc, so
it keeps the disc in (#1274). Where no
question is asked, the script judges only the discs already in a drive. A disc
that is not one is refused: its backup sets are not listed, its metadata is
not copied and its catalog is not taken. Whether a catalog serves the backup
set being restored is a separate question, the readers'.
_Avoid_: archive id (a disc has none), catalog for this backup set (the
readers' question)

**Catalog for this backup set**:
A disc catalog that a reader may use to name discs while it restores one
backup set. The catalog records packs of that backup set or, failing that,
every pack of the backup set's index that it records belongs to one backup
set, which is then taken as the one being restored. Tier 1's disc locator and
the Python reader's disc search decide it with SQLite, catalog by catalog,
during the restore (disc_locator.c: adopt_set, CAT_OLDER, CAT_FOREIGN;
_disc_search.py: _adopt_set, _older_disc). A disc of this archive may carry a
catalog that is not one: a disc burned before the backup set was added, which
the readers call an older disc of this archive. When the readers say a catalog
is another archive's, that is this rule's answer, not the scripts' set-id
rule.
_Avoid_: disc of this archive (the scripts' question), archive membership

### Secrets and cards

**Password**:
The secret that unlocks one repository's data. It is what an heir types to
restore.
_Avoid_: encryption key, key, key file

**Password file**:
A file containing a password.
_Avoid_: key file

**Split**:
Dividing a password into N shares, any K of which rebuild it. The catalog
records only that a split happened, with its K and N; it holds no share. The
catalog's record of a split (its K, N and date) is the split record. A catalog
from before schema v9 cannot hold one.
_Avoid_: key escrow, escrow

**Split date**:
When a split was made, to the precision known: to the second for `password
split`; for `password split --record-existing`, the day printed on the share
card, or unknown when the card prints no date. On the card's day, a stage or
burn counts as after the split.

**Split ID**:
The identifier SLIP-39 gives one split. It is printed on each of its share
cards and kept with the split record.

**Split drift**:
lcsas.toml and the split record disagree about a repository's password:
whether it is split, or its K and N. Stage refuses while any active
repository has split drift, unless `--allow-split-drift` is given. Retired
repositories are not checked.
_Avoid_: escrow drift

**Stated split**:
What discs and cards say about one repository's password: split K-of-N, or
not split. It is the split record on a catalog that can hold one, else the
config's. The backup set marker, PASSWORD_INFO.txt, START_HERE and the
estate card all state it.

**Password change**:
The key the password opened when it was registered or split is no longer in
the mirror. Stage refuses while the password is split, and warns otherwise.
Discs burned before the change open only with the old password.

**Share**:
One of the N pieces a password is split into; any K of them rebuild it.
_Avoid_: key share

**Key**:
One of a repository's internal locked key files, which the password opens.
Heirs never handle keys, and "key" never means the password. A repository's
key files also identify its mirror to the catalog (the config join's key-file
step).

**Estate card**:
The printed overview of the whole archive. It holds no secret and is kept
with the discs.
_Avoid_: recovery card, archive card

**Password card**:
The printed card on which the owner writes one repository's password. It is
never kept with the discs.
_Avoid_: recovery card, key card

**Share card**:
The printed card carrying one share. It is never kept with the discs.
_Avoid_: key share card

**Owner text**:
What the owner writes in `[survivability]` for LCSAS to print on discs and
cards: `archive_owner`, `archive_description`, `technical_contact` and the
password hint. It is printed exactly as written (on a share card and a
password card the owner and the description are cut to one line), or left out;
it is never printed as a placeholder. One module decides what each page may print and
which owner text refuses it (`config/owner_text.py`).
_Avoid_: survivability fields, survivability text

**Password hint**:
The owner's note, `password_hints` in lcsas.toml, of where a password is
kept. It is printed on every data disc, the meta disc, the estate card and the
password card, and it is how an heir finds the password. It is never the
password itself.
_Avoid_: key storage hints, key hint

**Placeholder**:
Owner text that still holds the template's `EDIT ME` (any case). For the
password hint, the config docs' example text also counts. LCSAS never prints a
placeholder, and refuses to make a disc or card that would carry one.

### People

**Owner**:
The one person who builds and maintains an archive and holds every
repository's password. People who need privacy from each other keep separate
archives.
_Avoid_: operator, user

**Heir**:
Anyone restoring from the archive without the owner's help. An executor, in
the legal sense, is a separate role.
_Avoid_: inheritor, recipient, operator

**Share holder**:
A person who keeps one share card. A share holder need not be an heir.
