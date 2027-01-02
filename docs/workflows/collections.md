# Collections

A **collection** is a staging plan for one location: which
repositories go there, on which media type, and how full a disc must be
before it is worth burning. You describe each collection once, in
`lcsas.toml`, and `lcsas stage --collection <name>` applies it (#701).

Without collections, an archive that sends different repositories to
different places on different media needs a wrapper script and side
files that must agree with `lcsas.toml`. Nothing checks that they do.
With collections, `lcsas config check` checks them.

Two collections that hold the same repositories make two full copies of
the archive, at two locations, possibly on two media types. Each copy
restores on its own: a collection's discs name only the snapshots whose
packs are all on discs at its location (or in the burn session being
staged), and their pack lists name only that location's discs (#1292).
A snapshot that needs a pack held back by the minimum fill or
`max_volumes` is left off the new discs until a later stage for that
location carries the pack, even when another collection's discs hold
it. For a repository the collection does not hold (its discs carry
every repository's metadata), a disc at any location still counts, as
before: those discs could not restore it alone anyway. `lcsas
consolidate --collection NAME --execute` follows the rule too (#1302).
`lcsas consolidate --execute` without `--collection` does not: the discs
it makes may name snapshots, and pack-list labels, that need another
location's discs, even when its `--location` is a collection's.

A collection chooses which repositories' **packs** go to a location. It
does not choose what each disc describes: like every LCSAS disc, a
collection's disc also carries the whole disc catalog and the
repository metadata (encrypted index, key and snapshot files) of every
repository in the archive, as `HolographicInjector` copies them. Each
repository stays encrypted under its own password, but anyone holding
the disc can see the names of all the archive's repositories and their
snapshots' times and hostnames. The snapshots' source folders, tags and
descriptions are blank in the disc catalog (#733); only the password
shows them. The owner accepted this on 2026-11-13. See
[DISC_CONFIDENTIALITY.md](../DISC_CONFIDENTIALITY.md).

## Table of contents

1. [The config](#the-config)
2. [Several disc sizes: `media_types`](#several-disc-sizes-media_types)
3. [`lcsas config check`](#lcsas-config-check)
4. [`lcsas stage --collection`](#lcsas-stage---collection)
5. [Minimum fill: `--min-fill` and `--partial`](#minimum-fill---min-fill-and---partial)
6. [Extra copies on the last disc](#extra-copies-on-the-last-disc)
7. [`status --json`](#status---json)
8. [A routine](#a-routine)
9. [Test coverage](#test-coverage)
10. [Source refs](#source-refs)

---

## The config

```toml
[repos.family]
mirror_path   = "/mnt/mirror/family"
password_file = "/root/passwords/family.txt"
sources       = ["/srv/photos", "/srv/letters"]

[repos.work]
mirror_path   = "/mnt/mirror/work"
password_file = "/root/passwords/work.txt"

[collections.home]
location     = "Home_Shelf"
media_type   = "BD25"
min_fill_pct = 90
repos        = ["family", "work"]

[collections.bank]
location     = "Bank_Box"
media_type   = "MDISC100"
min_fill_pct = 90
repos        = ["family"]
```

`[collections.<name>]` keys:

| Key | Required | Meaning |
|-----|----------|---------|
| `location` | yes | The location the discs are kept at. It must be registered with `lcsas location add`. |
| `repos` | yes | A non-empty list of `[repos.<name>]` names. |
| `media_type` | no | The media type of the volumes. Default: `[defaults] media_type`. |
| `media_types` | no | In place of `media_type`: a list of the disc types you have blanks for, such as `["MDISC100", "MDISC50", "MDISC25"]`. Volumes are planned on the largest; the last volume of a stage goes on the smallest listed type that holds it ([below](#several-disc-sizes-media_types)). |
| `min_fill_pct` | no | 0 to 100. A last volume filled less than this is not staged; its packs wait. Default: 0 (no minimum: the last volume is staged however full). |
| `max_volumes` | no | 1 or more. Stage at most this many volumes per run; the rest of the packs wait for the next run ([stage-and-burn.md](stage-and-burn.md#staging-space-and---max-volumes)). `--max-volumes` overrides it. Default: no limit. |
| `fill_last_volume` | no | `true` or `false`. Fill the space left on the last volume with extra copies of packs the location already has ([below](#extra-copies-on-the-last-disc)). `--fill` and `--no-fill` override it. Default: `[defaults] fill_last_volume`, which is `true` when it is not set. |
| `verify_days` | no | 1 to 36500. `lcsas status` warns of a disc kept at the location that was not read for this many days. Default: 365. For discs offsite, `1095` is the three years of the [owner schedule](../guides/occasional-tasks.md#when-the-server-has-no-drive). Of two collections at one location the shorter time counts, and one without the key counts as 365. |

The location's name is printed on the estate card and on the discs, so
register an offsite location under a neutral name (`offsite`, not the
name or address of the place).

`sources` in a `[repos.<name>]` table is optional: the folders backed up
into that repository, as a list of strings. **To LCSAS it is a note.**
No `lcsas` command runs backups; you run `rustic backup` yourself (see
[backup-and-scan.md](backup-and-scan.md)). With the Docker image,
`docker/lcsas-backup` reads the list and backs up every folder in it, in
one snapshot; with a
[backup job of your own](../guides/your-own-backup-job.md) nothing reads it.
LCSAS shows the list in `lcsas repo list`, so one file
describes each repository fully. It is never written to a disc.

Every command loads the config, so every command refuses one in which a
collection has no location or no repositories, names a repository with
no `[repos.<name>]` table, has an unknown media type, both `media_type`
and `media_types`, a `media_types` list that is empty, names a type
twice or names a test type (`TEST_TINY`, `TEST_SMALL`) beside real
ones, a minimum fill outside 0 to 100, a `max_volumes` below 1, a
`verify_days` outside 1 to 36500, or a `fill_last_volume` that is not
`true` or `false`. The error names the collection and the key.

To change to another disc type, change `media_type` here. Only discs staged
from then on are of the new type; the discs already burned stay valid and
are still counted. What to do when blanks or drives of a type are no longer
sold: [ESTATE_PLANNING.md](../ESTATE_PLANNING.md#6-when-blanks-or-drives-are-no-longer-sold).

**Source refs:** `load_config`, `_load_collections`,
`_collection_media_types`, `CollectionConfig`
(`src/lcsas/config/settings.py`).

---

### Which repository goes on which disc

A stage keeps the packs of one repository together, the smallest
repository first, so that restoring one of them needs few discs. It does
so only where that takes no more discs. A disc can still hold packs of two
or more repositories, and each later stage puts the new packs of every
repository in the collection on the same few discs. So a repository that
grows for years is on many discs all the same.

For one repository on discs of its own, give it a collection of its own.

## Several disc sizes: `media_types`

A stage fills every volume but the last. The last one holds what is
left over, and on a single media type a few gigabytes can take a whole
100 GB disc. With a list, that last volume goes on a smaller disc
(#1312):

```toml
[collections.bank]
location     = "Bank_Box"
media_types  = ["MDISC100", "MDISC50", "MDISC25"]
repos        = ["family"]
```

- List the disc types you have blanks for. Each type has its fixed size
  (`BD25`, `MDISC100` and so on, as for `media_type`). A size cannot be
  set here: every capacity is a rung of the error-correction layout.
- The volumes of a stage are planned on the **largest** listed type.
- The **last** volume of the stage then goes on the **smallest** listed
  type that holds it: its packs, with the room that type keeps for the
  disc metadata. When it fits no smaller type, it stays on the largest.
  Of two listed types of one size (`MDISC25` and `BD25`), the one
  written first is taken.
- Only the last volume changes type: the volumes before it are full.
- `media_type = "X"` is still valid and means a list of one. A table
  with both keys is refused.
- `[defaults]` takes no list, and neither does `--media-type`: a stage
  without `--collection` uses one media type.

Each volume then follows its own type everywhere: its label
(`LCSAS_MD25_2026_0008` after `LCSAS_MD100_2026_0007`; the numbers still
run across the archive, so the highest number is still the newest
disc), its catalog row, its error-correction layout, the pages on the
disc, the plan `stage --dry-run` prints, the `.iso.staged` file beside
the ISO, the blanks `burn --dry-run` counts and the blank each burn
prompt names, `status`, and the estate card's media of each location.
A burn session records one media type: the largest, the one its
volumes were planned on (`lcsas session list`, `session.json`). In
`session.json` each volume has its own beside it.

The minimum fill (below) is measured on the type the last volume would
go on. 16 GB is 19% of a 100 GB disc's pack space and 76% of a 25 GB
disc's: with `min_fill_pct = 70` and the list above it is staged, on an
`MDISC25`.

**Source refs:** `plan_volumes`, `tail_media`, `MediaSpace`
(`src/lcsas/burn/planning.py`); `largest_media_type`
(`src/lcsas/config/media.py`); `BurnOrchestrator.stage`
(`src/lcsas/burn/orchestrator.py`).

---

## `lcsas config check`

```bash
lcsas --config lcsas.toml config check
```

Besides the usual checks ([init-and-config.md](init-and-config.md)), for
every collection it checks that:

- each repository has a readable `password_file`;
- the location is registered in the catalog;
- each repository is registered in the catalog and active (not retired).

The catalog checks need a catalog. Before `lcsas init` the check says
they were not done, and still passes. Run it again after `lcsas init`,
`lcsas repo add` and `lcsas location add`.

An unknown location or repository fails the check (exit 1). An unknown
location gets a "did you mean" suggestion.

A `[repos.<name>]` table that no collection lists in `repos` gets a
warning, and the check still passes (#1318): "repository 'NAME' is in no
collection: no [collections.<name>] table lists it in repos, so 'lcsas
stage --collection' never puts its backups on a disc. ...". This is what
happens when a repository is added later and the `repos` lists are not
changed. `lcsas status` prints the same warning. A retired repository's
table is not warned of: a collection must not list one.

### What `status` and `scan` say when a location is behind

With collections, `lcsas status` and `lcsas scan` name each collection
whose location lacks packs a stage of it would take now (#1314,
`locations_behind` in `src/lcsas/cli/commands/status.py`):

```
Next: Bank_Box is behind: 40 pack(s) (1.2 GB) of collection 'bank' are on
no disc there, the oldest recorded 2026-11-20, 33 days ago. Until they
are, the discs at Bank_Box do not restore the newest backup. Stage them
with 'lcsas stage --collection bank', then burn.
```

When the oldest of those packs was recorded more than 180 days ago, the
line is a `WARNING:` in place of `Next:` and says not to wait for more data
(#1302, `PACK_WAIT_DAYS` in `src/lcsas/constants.py`; it is not a config
key). For a collection with a minimum fill the command it names then has
`--partial`.

A collection with a minimum fill also gets "add --partial to stage it
now". The packs are counted by the stage's own rule, so packs on a volume
staged for the location that waits for its disc are not counted: `status`
names the burn for those. One location can be behind while another holds
everything; "Nothing waits to be staged or burned" is not printed then.
The warning for packs on only one disc does not say to burn the same
volumes at the other location when the config has collections: each
collection has its own volumes, media type and backup sets.

`lcsas burn --location` does not refuse a disc of another collection's
volumes: a volume may have discs anywhere. It warns once, before the first
blank and in `--dry-run`, when a collection is kept at that location and
the volumes were staged for the location of another one, and names the
stage of the location's own volumes. `lcsas catalog import-receipts` says
the same of a disc it recorded there. Neither warns for a location no
collection keeps, or for a volume that has or had another disc recorded
there, in service or not (#1302, `other_collection_text` in
`src/lcsas/burn/next_step.py`). With collections, a good burn does not end
with the command that burns the same session for another location: it names
the stage of the other collections.

A pack can also have two discs at one location and none at the other: the
extra copies on a stage's last disc do that. `status` warns of those apart
(`have two or more discs, but all at one location`), for a repository that
collections of two or more locations list.

**Source refs:** `cmd_config_check`, `_config_check_collections`,
`_collection_catalog_check` (`src/lcsas/cli/commands/config.py` and `src/lcsas/cli/commands/stage.py`);
`collection_password_errors` (`src/lcsas/config/settings.py`).

---

## `lcsas stage --collection`

```bash
lcsas --config lcsas.toml stage --collection bank --dry-run
lcsas --config lcsas.toml stage --collection bank
```

This is `stage --for-location Bank_Box --repo family --media-type MDISC100
--min-fill 90`, with the values read from the config:

- Only the collection's repositories are staged.
- It stages the packs that are not on a disc at the collection's
  location, as `--for-location` does
  ([location-management.md](location-management.md)). The new volumes
  are recorded as staged for that location. Packs already on a volume
  waiting to be burned for that location are not staged again.
- The volumes use the collection's media type. With `media_types`, they
  are planned on the largest listed type and the last one goes on the
  smallest that holds it
  ([above](#several-disc-sizes-media_types)).
- The collection's minimum fill applies (see the next section).
  `--min-fill` overrides it; `--partial` turns it off for one run.
- The collection's `max_volumes`, if set, caps the volumes staged;
  `--max-volumes` overrides it.
- The last volume is filled with extra copies
  ([below](#extra-copies-on-the-last-disc)), unless the collection has
  `fill_last_volume = false`. `--fill` and `--no-fill` override it.

`--collection` cannot be combined with `--repo`, `--for-location` or
`--media-type`: the collection sets them. Stage stops, before it does
anything, when:

- the config has no such collection (the message lists the collections
  it has);
- the location is not registered;
- a repository is not registered, or is retired. Plain `--repo` only
  warns about a name it cannot find; a collection does not, so a
  repository is never left off the collection's discs without a word.

A stage without `--collection` while the config has collections uses the
`[defaults]` media type, every repository and no minimum fill; it says so
and names the command that applies the collection (#1299). A stage with
`--for-location` for a location no collection names says nothing, and
neither does one whose `--repo` names only repositories that location's
collection does not list.

The same holds after a disc fails, is lost or is destroyed: `lcsas
status`, `lcsas disc`, `lcsas burn` and `lcsas catalog import-receipts`
name `lcsas stage --collection bank` to replace the discs of `Bank_Box`,
and `--for-location` only for a location with no collection. For a
collection with a minimum fill the command they name ends in `--partial`:
a replacement is often below that fill, and without the flag the stage
would stage nothing. It also stages new packs that were waiting for a
fuller disc.

A disc at `Bank_Box` may hold a repository that no collection of that
location lists: it was staged without `--collection`, or the `repos` list
was made shorter since. The collection's stage never takes that
repository's packs, so these commands name the collection only for the
repositories it lists (#1302, `src/lcsas/config/restage.py`). For the
others they name

```bash
lcsas stage --for-location Bank_Box --repo work --media-type <media type>
```

with the media type for you to fill in. When a disc held both kinds, both
commands are named, one after the other. If that repository is no longer
meant to be at `Bank_Box`, leave its stage out.

Then burn the session for the same location:

```bash
lcsas --config lcsas.toml burn --session latest --location Bank_Box
```

**Source refs:** `cmd_stage`, `_stage_collection_and_fill`,
`_collection_catalog_check` (`src/lcsas/cli/commands/stage.py`).

---

## Minimum fill: `--min-fill` and `--partial`

```bash
lcsas --config lcsas.toml stage --min-fill 90
lcsas --config lcsas.toml stage --min-fill 90 --partial
```

These work with or without a collection.

Stage packs the packs into volumes, one after another. Every volume but
the last is as full as the packs allow. The last one holds what is left
over, and can be nearly empty. **By default it is staged all the same**,
however full: every backup then reaches the discs at once. (With
`media_types` it goes on the smallest listed disc that holds it.)

You may choose to skip that last disc and wait for more data. With
`--min-fill PCT` (or `min_fill_pct` in the collection), the last volume
is not staged when its packs fill less than PCT percent of its **pack
space**. The volumes before it are staged. Its packs wait for a later
stage, when more data has come in. With `media_types`, the fill is
measured on the type the last volume would go on: the smallest listed
type that holds it.

Until that volume is staged and burned, the location's discs do not
restore the newest backup: the snapshots that need its packs are left
off the new discs (#1292). After a first backup that can be every
backup set, because the last volume holds the small packs of each.

The pack space is what one volume can hold: the medium's usable bytes,
after its 15 % error-correction share, less the disc metadata reserve
(`metadata_reserve_mb`, or the measured disc metadata when larger). A
volume packed as full as it can be is at 100 %. (`--dry-run` shows both
numbers per volume: the share of the disc's capacity, and the share of
its pack space.)

Stage says what it held back and why, for example:

```text
Not staging the last volume: it would hold 3 pack(s), 2,100,000,000 bytes: 9.9% of a BD25 volume's pack space (21,166,659,993 bytes), below the minimum fill of 90%. Its packs wait for a later stage; pass --partial to stage it now.
```

A stage for a location (`--collection`, `--for-location`) also says what
that means for the location's discs, with both ways on, and then names
the backup sets that have no backup at all on that location's discs, if
any (#1312). `--dry-run` prints the same, so you can decide before
anything is staged:

```text
Not staging the last volume: it would hold 3 pack(s), 2,100,000,000 bytes: 9.9% of a MDISC25 volume's pack space (21,166,659,993 bytes), below the minimum fill of 90%. Its packs wait for a later stage. Until it is staged and burned, the discs at Bank_Box do not restore the newest backup. Either wait for more data and run 'lcsas stage --collection bank' again, or pass --partial to stage it now: lcsas stage --collection bank --partial
WARNING: until those packs are staged and burned too, the discs at Bank_Box hold no backup at all of backup set 'family'.
```

When the oldest pack of the held-back volume was recorded more than 180 days
ago, the stage does not offer to wait (#1302). It is a warning, not a
refusal: the volume is held back all the same, and this stages it:

```text
... Until it is staged and burned, the discs at Bank_Box do not restore the newest backup. Its oldest pack was recorded 200 days ago, more than the 180 days a pack should wait for a disc: do not wait for more data. Stage it now: lcsas stage --collection bank --partial
```

To name those backup sets, a dry run and a stage that stages nothing
read each repository's snapshots, as a real stage does; that can take a
while on a large repository.

When the held-back volume is the only one, nothing is staged: no burn
session, no volume. Stage prints `Nothing staged: ...` and exits 0, since
waiting for more data is the normal case for a scheduled run.

A `max_volumes` round says the same about the location's discs, and
names the command for the next round
([stage-and-burn.md](stage-and-burn.md#staging-space-and---max-volumes)).

`--partial` stages the last volume whatever its fill. Use it for the
final disc before a drill, or when a backup must reach a location now.

**Source refs:** `BurnOrchestrator.stage`,
`_warn_sets_without_backup`, `_tail_left_out_text`
(`src/lcsas/burn/orchestrator.py`); `trim_underfilled`, `tail_media`,
`pack_space_bytes`, `UnderfilledVolume` in `src/lcsas/burn/planning.py`.

---

## Extra copies on the last disc

The last disc of a stage is usually part full. The rest of it is filled
with extra copies of packs that other discs at the same location already
hold (#1322). When a disc there fails, a pack with a second copy there is
not lost, and nobody has to fetch the discs of the other location.

```bash
lcsas --config lcsas.toml stage --collection bank            # fills it
lcsas --config lcsas.toml stage --collection bank --no-fill  # does not
```

It is on by default. `fill_last_volume = false` in a collection turns it
off for that collection, and in `[defaults]` for every stage whose
collection does not say. `--fill` or `--no-fill` decides for one stage.

What is filled:

- Only the last volume that is staged. It is chosen first, with its media
  type: a stage never takes a larger disc, or one disc more, to make
  extra copies.
- Extra copies are not new data. A stage with nothing new still stages
  nothing, and `min_fill_pct` looks at the new packs only. So does the
  fill that a dry run prints.
- A filled disc is a full disc. The ISO image, the error correction and
  the burn take as long as for a full disc of that size, and so does the
  space in the staging area. When the staging area has room for the stage
  only without the extra copies, it goes on without them and says so.

Which packs are copied:

- Packs of the stage's repositories, not pruned, whose repository is not
  retired, and whose file is in the mirror. Each is on a disc in service
  at the location, or on another volume of the same stage.
- First those with the fewest copies at the location. A volume that waits
  to be burned for the location counts as a copy; a disc whose last check
  failed does not, so a pack that only such discs hold comes first. Then
  those whose disc was read back, or burned, longest ago. Then the larger
  ones.
- Never a pack twice on one volume, and none that is on 6 volumes
  already: a restore names at most 8 discs for a pack.
- A stage with no location counts the copies on all discs in service.

Each pack file is read and checked before it goes on a disc. An extra copy
whose file in the mirror is damaged is left out, and a warning names the
file and the discs that hold a good copy. The stage goes on: its new packs
are not affected. A repository that does not pass the check stage makes on
each mirror before it burns new packs of it gets no extra copies, and a
warning says why.

The stage says what it added, and so does a dry run:

```
Extra copies on ARCHIVE_MD100_2026_0007: 210 pack(s), 41.3 GB, that
another disc for Bank_Box also holds. Once these discs are burned, 95
pack(s) are on only one disc there, instead of 305. '--no-fill' stages
without them.
```

To see how many copies a location has:

```bash
lcsas location list                                 # packs on 1, 2, 3 or more discs
lcsas location copies Bank_Box                      # and for the newest backup
lcsas location copies Bank_Box --packs --max 1      # each pack on one disc only
```

([location-management.md](location-management.md#lcsas-location-copies))

`lcsas consolidate --execute` makes no extra copies: the discs it replaces
are about to be deprecated.

**Source refs:** `ExtraCopyChooser` (`src/lcsas/burn/extra_copies.py`);
`extra_copies` (`src/lcsas/burn/planning.py`); `pack_copies`
(`src/lcsas/db/pack_copies.py`); `_stage_extra_copies`
(`src/lcsas/burn/orchestrator.py`); `_stage_fill`
(`src/lcsas/cli/commands/stage.py`).

---

## `status --json`

```bash
lcsas --config lcsas.toml status --json
```

The status summary as one JSON document on stdout. Messages and
warnings go to stderr, so a script can read stdout as it is. The text
output of plain `lcsas status` is unchanged.

```json
{
  "format": 1,
  "locations": {
    "Bank_Box": {
      "discs": 4,
      "needs_reburn": [],
      "waiting": [
        {
          "data_bytes": 84200000000,
          "label": "LCSAS_MD100_2026_0007",
          "media_type": "MDISC100",
          "session_id": "2026-11-11T14:02:51.123456+00:00-3f9c2a1b"
        }
      ]
    },
    "Home_Shelf": {"discs": 6, "needs_reburn": [], "waiting": []}
  },
  "packs": {"archived": 120, "pruned": 0, "staged": 4, "total": 130, "unarchived": 6},
  "volumes": [
    {"discs_at": [], "label": "LCSAS_MD100_2026_0007", "media_type": "MDISC100", "staged_for": "Bank_Box", "status": "STAGING"}
  ],
  "waiting": ["LCSAS_MD100_2026_0007"],
  "incomplete": {"labels": [], "sessions": []},
  "ghosts": [],
  "burned_unrecorded": [],
  "burn_unknown": [],
  "partial_sessions": [],
  "needs_reburn": [],
  "single_disc_packs": 0,
  "stale_discs": {"count": 0, "older_than_days": 365, "older_than_days_at": {"Bank_Box": 1095, "Home_Shelf": 365}},
  "stage_running": null,
  "password_changed": [],
  "old_password_only": [],
  "lost_discs": [],
  "meta_discs": [{"burn_date": "2026-11-12T09:30:00+00:00", "disc_number": 1, "location": "Home_Shelf", "lcsas_version": "1.0.0"}],
  "staged_before_split": [],
  "split_drift": [],
  "unregistered_tables": [],
  "unchecked_tables": [],
  "packs_to_stage": 6,
  "retired_packs_on_no_disc": [],
  "estate_card_out_of_date": null,
  "newest_backups": [{"age_days": 1, "repository": "family", "taken_at": "2026-11-11T02:00:04.123456789+01:00"}]
}
```

(Shortened; a real document lists every volume.)

- `locations` has an entry for every registered location: its number of
  discs in service (`discs`), the volumes staged for it and waiting to
  be burned (`waiting`), and the volumes that need a re-burn there.
- `waiting` lists the same volumes as the text "waiting to be burned"
  warning: never burned, staging finished, ISO still in the staging
  area, and no failed verify.
- `partial_sessions` lists the burn sessions `lcsas session list` shows
  as `PARTIAL`: some of their volumes have no good disc yet, and burning
  has started. The text names the volumes instead.
- `incomplete`, `ghosts` and `needs_reburn` match the other warnings of
  the text output. An entry of `needs_reburn`
  with `replacement_failed: true` is a burn whose new disc failed where
  a disc of the volume stays in service: the disc there did not fail,
  and the location's own `needs_reburn` does not list it for that
  entry (#1207). A location can have both: an entry for a disc there
  that failed, which the location lists, and one for a failed
  replacement. `ghosts` lists only volumes
  that were never burned and whose ISO is gone: the ones `lcsas catalog
  reconcile --fix` deletes.
- `burned_unrecorded` lists volumes that were burned but have no disc
  recorded: `BURNED` or `VERIFIED` with no disc (a catalog rebuilt from
  discs records the newest discs like this), or `STAGING` with an event
  that records a good disc (#751). Record each disc with `lcsas verify
  <label> --disc --location <where it is kept>` or by importing its burn
  receipt.
- `burn_unknown` lists volumes a catalog rebuild brought in with no
  record of whether they were burned (#758). Record each disc you hold
  the same way; `lcsas session abort --volume <label> --never-burned`
  deletes one that was never burned.
- `stage_running` is null unless a `stage` (or `consolidate --execute`)
  holds the catalog lock now (#968). Then it gives that command, its
  `pid`, `since` (when it took the lock), the `session_id` it is making
  and the `labels` of its volumes so far. Those volumes are being made:
  they are not listed as `incomplete`, and the text output says "A stage
  is running" instead of advising `session abort`.
- `password_changed` lists each repository whose recorded key file is
  no longer in its mirror (#1003), as `{"repository": NAME, "split_on":
  DATE, "unknown" or null}` ("unknown": a split recorded from cards
  that print no date, #1159): its password changed, and the text output says to keep
  the old password card or share cards. It is listed from the change
  until the next `stage` that stages a volume (not split) or the next
  `password split` (split). An empty list does not say that a disc opens
  with today's password.
- `old_password_only` lists each location that keeps discs of a
  repository whose password was changed, and no disc staged since the
  change was recorded (#1302), as `{"repository": NAME, "location":
  LOCATION, "changed_on": DATE}`: the discs there may open only with the old
  password. (A disc staged while the old and the new key file were both in
  the mirror opens with either; the catalog does not say which discs those
  are.) It ends when a volume
  staged after the change is burned for that location. It is empty for a
  change recorded before schema v13, which has no date.
- `meta_discs` lists the META discs in service that `lcsas meta record`
  recorded (schema v11, #1009), each with its `disc_number`, `location`,
  `burn_date` and the `lcsas_version` that recorded it. It is null on a
  catalog older than v11 (one `status` reads without migrating).
- `lost_discs` lists each disc recorded as lost (`lcsas disc destroy
  --lost`) and not put back in service, as `{"label": LABEL, "location":
  LOCATION, "disc_number": N}` (#1009). Two lost discs of one volume at
  one location are two entries; `lcsas disc reinstate LABEL LOCATION
  --disc-number N` puts one back.
- `staged_before_split` lists each burn session waiting to be burned
  that was staged before a repository's password was split (#1144), as
  `{"session_id": ID, "labels": [LABEL, ...], "repositories": [NAME,
  ...], "split_on": DATE or "unknown"}`: the text output's "was staged before the
  password ... was split" warning. Its discs would not show the split,
  so `lcsas burn` refuses the session; discard it with `lcsas session
  abort ID` and stage again. After those entries come the sessions
  whose burned volumes' ISOs are still in the staging area and were
  staged before a split (#1147), with the burned volumes as `labels`.
  `lcsas burn` refuses to burn those ISOs again, for any location; the
  packs are staged again with `lcsas stage --for-location LOCATION`, and
  `lcsas stage --clean --session ID` removes the old ISOs. There is one
  entry per `session_id` (#1150). A session with volumes of both kinds
  has one entry, with the labels of both (sorted) and the date of the
  newest split; for it, `lcsas session abort ID` comes first, since
  `stage --clean` refuses the session while a volume of it was never
  burned, and the abort removes all its ISOs. The fix names that abort
  with `--allow-incomplete-location` when a burned volume's disc is in
  service at the location the never-burned ones were staged for
  (#1318): without the flag `session abort` refuses.
- `split_drift` lists each active repository whose split in lcsas.toml
  disagrees with the split the catalog records (split drift), as
  `{"repository": NAME, "text": TEXT}` (#1160): `NAME` is its catalog
  name, and `TEXT` is the sentence the next `lcsas stage` refuses with,
  its commands written with the `--config` you typed. The text output
  gives the same sentence on a `WARNING:` line. The discs and the
  estate card state the split the catalog records, so fix lcsas.toml
  (or record or clear the split, as the sentence says) before the next
  stage. A retired repository is never listed, and a catalog older than
  schema v9 (which records no split) lists none.
- `unregistered_tables` lists each `[repos.<name>]` table that no
  catalog repository is joined to by its mirror path, its name or its
  catalog ID, as `{"table": NAME, "mirror_path": PATH, "scan_first":
  BOOL}` (#1184). Usually it was never registered with `lcsas repo add`,
  so no scan or stage takes it and no disc holds it. With `scan_first`
  true, a catalog repository that no table is joined to records a key
  file, and `lcsas scan` may join the table to it by the key files in its
  mirror (a table renamed in a catalog rebuilt from discs): run `lcsas
  scan` first, then `lcsas repo add NAME PATH` only if the table is
  still listed. The text output says the same, and does not say
  "Nothing waits to be staged or burned" while one is listed. A table
  whose mirror is a symlink of a registered mirror is not listed: the
  mirror paths are resolved first, within one time bound, and a retired
  repository's mirror is not touched.
- `unchecked_tables` lists each table that could not be told apart from
  those because a mirror did not answer in time, as `{"table": NAME,
  "mirror_path": PATH, "did_not_answer": [PATH, ...], "checked": BOOL,
  "reason": TEXT}`. `did_not_answer` lists only mirrors that were probed
  and did not answer: its own mirror, or the mirror of an active catalog
  repository it may be. `checked` is false when the one time bound for
  all the probes ran out before the table's mirror was probed (after
  the mirrors listed did not answer). `reason` is what the text output
  says after "could not tell whether [repos.NAME] is registered:"; it
  does not say "Nothing waits" either.
- `staged_for_unknown` lists the volumes waiting for their first disc
  that LCSAS v1.0.0-rc7 or older staged (#1204). Those releases
  recorded the `[defaults]` location on every volume they staged, even
  with `--for-location`, so the location such a volume is for is not
  known: its `staged_for` is null, no location's `waiting` lists it,
  and the text output says "(for a location not known)". Name the
  location when you burn it:
  `lcsas burn --session ID --location <location>`.
- `stale_discs` counts the discs that were not read for too long:
  `older_than_days` days, or for a location in `older_than_days_at` the
  days given there: the `verify_days` of its collection, else 365
  (#1302). With `--older-than-days N` that number holds for every
  location and `older_than_days_at` is empty.
- `packs_to_stage` is how many packs are on no disc and on no staged
  volume, less those of a retired repository, which no stage takes
  (#1227). The text output's last lines name the stage for them.
- `retired_packs_on_no_disc` lists each retired repository with packs on
  no disc in service and on no staged volume, as `{"repository": NAME,
  "packs": N, "bytes": N}` (#1217): a backup was made after `lcsas repo
  retire`, or every disc with those packs is gone. No stage takes them;
  the text output's warning says how to burn them.
- `estate_card_out_of_date` is null, or the sentence the text output
  prints when the printed estate card no longer matches the archive, or
  when none was printed since the first burn (#1044). Print the card
  again with `lcsas estate card`. It is null too when `status` reads no
  config: half of the card comes from it.
- `newest_backups` has an entry for each active repository: when its newest
  backup was taken (`taken_at`) and how many whole days ago (`age_days`), as
  the last `lcsas scan` recorded it. Both are null when the catalog has no
  snapshot of it. A script that watches a
  [backup job](../guides/your-own-backup-job.md#see-that-the-job-still-runs)
  reads it: LCSAS runs no backup, so nothing else shows that one stopped.
- `format` is 1. It changes only when a field changes meaning or is
  removed. New fields can appear without a change.

`--json` gives the summary only; it cannot be combined with
`--stale-discs` or `--redundancy`.

**Source refs:** `cmd_status`, `_status_json`, `STATUS_JSON_FORMAT`
(`src/lcsas/cli/commands/status.py`).

---

## A routine

After each backup and `lcsas scan`, for each collection:

```bash
lcsas --config lcsas.toml stage --collection bank
lcsas --config lcsas.toml status --json
```

If the document shows a volume waiting at `Bank_Box`, burn its session
with `lcsas burn --session <id> --location Bank_Box`, or burn the ISOs
elsewhere with `lcsas burn-iso --emit-receipt` and import the receipts
([burn-iso-portable.md](burn-iso-portable.md)). Until a volume is burned
and its disc recorded, the next stage for that location leaves its
packs out.

With two collections, stage the one with a minimum fill first, and the one
with fewer repositories before the one with more: a stage can be refused
while packs it leaves out wait on another burn session's volumes. The owner's
page for two collections burned on another computer, with every command in
order, is [two-media-routine.md](../guides/two-media-routine.md).

Exit codes of `stage --collection`, for a script:

- 0: volumes were staged, or there was nothing to stage: `No packs need
  staging.` (every pack of the collection's repositories is already on a
  disc at the location, or the only ones that are not belong to a retired
  repository), or the only volume was below the minimum fill (`Nothing
  staged: ...`);
- 2: the command line is wrong, for example `--collection` with
  `--for-location`;
- 1: a problem to fix. Also when packs the location lacks are on a volume
  staged for it that has no disc recorded yet (it waits to be burned, its
  receipt is not imported or was refused, its stage was killed, its ISO
  is gone): the message is then `No packs need staging for <location> now, but <location>
  is not up to date: N pack(s) it lacks are on volume(s) staged for it
  that have no disc recorded yet (<label> in session <id>).`, and the
  `Hint:` line names the step for each burn session (#1318,
  `_refuse_while_on_their_way`, `on_their_way_steps` in
  `src/lcsas/burn/next_step.py`).

---

## Test coverage

- `[covered]` Config loading, value types, unknown keys and the
  collection checks: `tests/unit/test_collections.py::TestConfig`.
- `[covered]` The 180 days a pack may wait (#1302):
  `tests/unit/test_pack_wait_1302.py`.
- `[covered]` `verify_days` (#1302): `tests/unit/test_verify_days_1302.py`.
- `[covered]` `config check` against the catalog (unknown location,
  unregistered or retired repository, missing password file, no
  catalog): `::TestConfigCheckCatalog`.
- `[covered]` `stage --collection` (repositories, location, media type,
  refused flags, unknown collection/location/repository):
  `::TestStageCollection`.
- `[covered]` Minimum fill, `--partial`, nothing staged, dry run, a full
  volume, fill against pack space: `::TestMinFill`.
- `[covered]` `status --json` shape, stdout only JSON, text unchanged:
  `::TestStatusJson`.
- `[covered]` `media_types` (#1312): the config key and its errors, the
  last volume on the smallest listed type that holds it, the minimum
  fill measured on that type, each volume's own type in the label, the
  catalog, the pages, `session.json`, the `.iso.staged` file, the dry
  run, `status --json` and the burn plan, and the messages of a stage
  that leaves packs out: `tests/unit/test_tail_media_1312.py`. Three
  backup cycles of two collections with the real stage code:
  `tests/unit/test_stage_cycles_1312.py`.
- `[covered]` Each collection a full copy on its own (#1292): a stage
  for one location counts only the packs on discs there, with a
  minimum-fill tail or a `max_volumes` trim, and a volume waiting for
  another location does not refuse it:
  `tests/unit/test_stage_full_copy_1292.py`.
- `[covered]` Extra copies on the last volume (#1322): what fits, the
  counts at each location, the order, the config key and the flags, the
  minimum fill, a damaged file, and `location copies`:
  `tests/unit/test_extra_copies_1322.py`. Two stages on real rustic, the
  first disc lost, and a restore with one drive:
  `tests/integration/test_extra_copies_1322.py`.
- `[gap]` A real burn of a collection's session with production media.

## Source refs

- `src/lcsas/config/settings.py`: `CollectionConfig`,
  `_load_collections`, `collection_password_errors`, `unknown_toml_keys`,
  `_type_errors`.
- `src/lcsas/burn/orchestrator.py`: `BurnOrchestrator.stage`;
  `src/lcsas/burn/planning.py`: `plan_volumes`, `tail_media`,
  `trim_underfilled`, `pack_space_bytes`, `MediaSpace`,
  `UnderfilledVolume`.
- `src/lcsas/cli/commands/stage.py`: `cmd_stage`, `_stage_collection_and_fill`,
  `_collection_catalog_check`; `src/lcsas/cli/commands/config.py`:
  `cmd_config_check`, `_config_check_collections`;
  `src/lcsas/cli/commands/status.py`: `cmd_status`, `_status_json`;
  `src/lcsas/cli/commands/repo.py`: `cmd_repo_list`.
