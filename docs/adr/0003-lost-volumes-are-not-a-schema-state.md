# ADR 0003 — Lost volumes are not a schema state

- Status: Accepted, amended on 2026-12-28: the reason is stored in columns
  (see [Amendment](#amendment-2026-12-28-the-reason-is-stored-in-columns)).
  LOST is still not a stored status.
- Date: 2026-10-30
- Issue: none (owner decisions Q33 and Q38 of the 2026-10-30 review;
  glossary in `CONTEXT.md`, in the source repository; not on the meta disc)

## Context

The glossary separates two kinds of volume that the catalog records the
same way:

- A **deprecated volume** has been superseded: another volume holds every
  pack on it, so its discs are no longer needed. `lcsas consolidate
  --deprecate` makes one through the lifecycle event
  `VolumeLifecycle.consolidation_finished()`, which writes the `NOTE`
  event `Status changed: <prev> → DEPRECATED`.
- A **lost volume** is a burned volume with no disc left in service. Its
  packs must be burned again unless another volume already holds them.
  Since BURN-10, `lcsas disc deprecate` / `lcsas disc destroy` on a
  volume's last in-service disc sends the lifecycle event
  `VolumeLifecycle.last_disc_lost()` (`src/lcsas/db/lifecycle.py`, #892),
  which writes `DEPRECATED` straight
  into `volumes.status` and adds a `NOTE` event starting
  `auto-deprecated: last in-service disc …`.

The *behaviour* for a lost volume is already right. `DEPRECATED` is not
in `DURABLE_VOLUME_STATUSES`, so `get_unarchived_packs()` (through
`ON_DURABLE_VOLUME`, `src/lcsas/db/pack_copies.py`) puts its packs back into
the next `lcsas stage`; the redundancy report and the deprecation guard
stop counting it; restore pick lists never choose it. What was wrong is the
*word*: every owner display said `DEPRECATED`, which reads as
"superseded, nothing to do" for a volume whose discs are gone.

A related gap (Q38): `lcsas disc destroy` meant "destroyed or lost", and
the catalog could not tell the two apart. A destroyed disc is gone; a lost
disc may be in a stranger's hands, carrying the disc catalog in plain text
and every repository's locked key files for an offline password-guessing
attack (`docs/DISC_CONFIDENTIALITY.md`).

## Options considered

1. **A `LOST` volume status (schema v11).** `volumes.status` has a
   `CHECK (status IN (…))` constraint (`src/lcsas/db/schema.py`), and
   SQLite cannot alter a CHECK in place, so v11 would rebuild the
   `volumes` table: rename it, recreate it with the wider CHECK, copy the
   rows, recreate the indexes, and keep the foreign keys from
   `volume_packs`, `volume_copies`, `volume_events` and `session_volumes`
   intact. Every query that enumerates statuses would then need `LOST`
   added: the ten `IN` / `NOT IN ('DEPRECATED', 'DESTROYED')` filters
   in `src/lcsas/db/queries.py` alone, plus the status graph, the
   status rank that `catalog rebuild` uses to merge disc catalogs, and
   the verify filters. Every disc burned afterwards would carry a v11
   disc catalog.

   The C reader (tier 1) would **not** need a change:
   `LCSAS_TIER1_SCHEMA_MAX` is 5 (`recovery/src/lcsas-restore/catalog.c`),
   a newer schema only prints a warning, and only when a lookup fails the
   way schema skew does (`warn_schema_skew_once()`); tier 1 reads only
   the frozen v5 surface (`TIER1_FROZEN_SURFACE`) and filters volumes
   on `status != 'DESTROYED'`, which a `LOST` value would pass through
   exactly as `DEPRECATED` does today.

   Rejected: it changes the burned catalog format, and touches every
   status-enumerating query, to fix a display word for behaviour that is
   already correct.

2. **Keep `DEPRECATED` plus the event, and display `LOST`.** Chosen.

## Decision

1. **No schema change.** A lost volume stays recorded as `DEPRECATED`
   plus the `auto-deprecated:` `NOTE` event. Stored status values, the
   CHECK constraints and the tier-1 frozen surface are untouched.
2. **One predicate decides "lost"**: `_LOST_VOLUME_SQL` behind
   `get_lost_volume_ids()` in `src/lcsas/db/queries.py`. A volume is lost
   when it has disc records, none of them `ACTIVE`, and either
   - its recorded status still claims a disc (`BURNED`, `VERIFIED`,
     `CONSOLIDATING`: a catalog from before BURN-10, or status/disc drift),
     or
   - it is `DEPRECATED` and the newest `NOTE` that deprecated it starts
     with `auto-deprecated:` (`AUTO_DEPRECATED_NOTE_PREFIX` in
     `src/lcsas/constants.py`; only the prefix is matched, because older
     catalogs say "last physical copy"), not `Status changed: … →
     DEPRECATED` (`_DEPRECATED_BY_LOSS_SQL`, `deprecated_by_loss()`).

   A volume deprecated by consolidation carries `Status changed: … →
   DEPRECATED` instead, so it stays a deprecated volume even after its
   discs are recorded deprecated or destroyed. A volume with no disc
   records at all counts by its status alone (legacy) and is never lost;
   nor is a `DESTROYED` or never-burned `STAGING`/`BURNING` volume.
3. **Owner displays show `LOST`** through `volume_display_status()`:
   `lcsas status` (with `N total (M lost)`), `volume impact`, the
   `catalog reconcile` drift list (`status=LOST (recorded as …)`), the
   `burn --dry-run` volume list and the `verify --mark-verified` refusal.
   `status --redundancy` uses the same
   helper, but a lost volume is never a live holder there, so it never
   appears in that report. The estate
   card's disc count leaves lost volumes out, because the heir will not
   hold their discs. In `lcsas status` a lost volume's packs count as
   unarchived, not as staged on a never-burned volume.
4. **Recording the last in-service disc gone warns the owner.**
   `lcsas disc deprecate` / `disc destroy` say the volume is now lost and
   list, by repository, the packs now on no disc in service, only in the
   mirror (`get_lost_volume_packs()`, the same rule as the stage pool), and
   say the next `lcsas stage` burns them again. Separately, under `DATA
   LOSS`, they list any such pack that was also pruned from the mirror:
   nothing in service holds it, so an older snapshot that still needs it
   can no longer be fully restored. `lcsas volume impact` on a lost volume
   prints the same lists in full.
5. **A lost disc is recorded with `lcsas disc destroy --lost` (Q38).** The
   disc status is `DESTROYED`, as for a destroyed disc. Every `copy
   deprecate` / `disc destroy` now writes a per-disc `NOTE` (`disc at
   <location> recorded as deprecated (out of service)` / `… as destroyed`
   / `… as lost (whereabouts unknown)`), and the auto-deprecation note
   says `lost` too, so the volume's events tell the two apart. `--lost`
   also warns that the disc may be in a stranger's hands and that only a
   strong password protects it. Schema v11 (#969) gave each disc its own
   row and a `lost` column beside the `DESTROYED` status (the v10 → v11
   migration sets it from this note), so a lost disc is told apart without
   reading the events; the disc status is still `DESTROYED`, and the
   volume's status is unchanged by this: a lost volume is still not a
   schema state.

6. **A lost volume that gets a disc back is back in service (#726).**
   When a disc of a lost volume is recorded again (`lcsas burn` of its
   burn session, an imported burn receipt, or `lcsas verify <label> --disc
   --location <where>`), `add_volume_copy()` sends the lifecycle event
   `VolumeLifecycle.disc_back_in_service()` (`src/lcsas/db/lifecycle.py`,
   #892). It sets the volume `VERIFIED` when
   the disc was verified, else `BURNED`, as a first disc would, and writes
   the `NOTE` `Status changed: DEPRECATED → <status>; this lost volume has
   a disc in service again at <location>`. The redundancy report, the
   stage pool and the deprecation guard then count it again. This is a
   direct update, like the auto-deprecation: the status graph still has
   no way out of `DEPRECATED` (#907), so a volume deprecated by
   consolidation never comes back by accident. Because the newest
   deprecating note decides, a lost volume that came back and was later
   consolidated is a deprecated volume, not a lost one.
   `lcsas disc reinstate <label> <location>` (#1097) is the fourth way
   a disc comes back: it puts a deprecated, destroyed or lost disc back
   in service (a disc found again, or a mistyped `disc deprecate` /
   `disc destroy`), writes the `NOTE` `disc at <location> put back in
   service (it was <deprecated|destroyed|lost>)`, and sends the same
   event with `verified=False`, so a lost volume comes back `BURNED`
   until its disc is read back. A disc that was lost also loses its
   `last_verified_at`: it was out of the owner's hands.
   A catalog from before #726 can hold a lost volume that got its disc
   recorded and stayed `DEPRECATED` with an `ACTIVE` disc. Reading that
   disc with `lcsas verify <label> --disc` revives it the same way:
   `touch_last_verified()` sends `disc_back_in_service()` when the check
   passes (#752).

## Amendment (2026-12-28): the reason is stored in columns

Owner decision, for schema v13 (#1334). The text above is kept as it was
decided. This replaces in it every part that says a reader looks at the text
of a note: in decision 2, the second case of "lost" (the newest `NOTE` that
deprecated the volume) with `_LOST_VOLUME_SQL` and `_DEPRECATED_BY_LOSS_SQL`;
in decision 1, "No schema change"; and in the consequences, `"Lost" depends
on the text of a NOTE event`.

**Why.** The text of a note was one of several facts the catalog kept only in
words: why a volume was deprecated, that nobody knows whether it was burned,
which burn session a consolidation staged into, when a disc went out of
service. A note names a location by the name it had that day. So a location
renamed later could change the answer about an old disc (#1216), and a change
of a note's words could change what a volume is.

**What is true now.**

1. The reason a volume or a disc was retired is stored in columns, and the
   code reads only those:
   - `volumes.deprecated_cause`: `last-disc-lost` or `consolidated`, on a
     `DEPRECATED` volume only. A volume is lost when it has disc records,
     none of them `ACTIVE`, and either its status still claims a disc or its
     cause is `last-disc-lost` (`get_lost_volume_ids()`, still the one place
     that decides).
   - `volume_copies.lost` and `meta_discs.lost` (since v11), and
     `volume_copies.retired_at` and `reinstated_at`.
   - `volumes.burn_unknown` and `volumes.consolidation_session`, for the two
     other facts.
   `src/lcsas/db/lifecycle.py` writes the ones about a volume, in the same
   write as the status (ADR 0004).
2. **`LOST` is still not a stored status.** A lost volume is `DEPRECATED`.
   The statuses, and the CHECK on `volumes.status`, are what they were, and
   so is what the restore tiers read. Decisions 3 to 6 stand; where decision
   6 says the newest deprecating note decides, the cause does: it is cleared
   when the volume comes back, and written again when it is deprecated again.
3. The notes are still written, in the same words. They are the history a
   person reads. No code takes one of the facts above from their text, but
   for item 4 (`tests/unit/test_volume_status_writers.py`). Other parts of
   an event's detail are still read, and this ADR does not change that: the
   JSON of an imported burn receipt, the date of the check in a receipt's
   failure, and the words that marked an ISO image check before schema v12.
4. The catalog of a disc burned before v13 has only the notes, and is never
   changed. One module, `src/lcsas/db/old_catalogs.py`, reads them there, by
   the rules of decision 2. The upgrade fills the columns with the same
   reader, so a volume that was lost before it is lost after it.

   Since #1356 LCSAS opens no catalog older than v13 (v1.0.0-rc18), so this
   module, the upgrade to v13 and the reading of the words that marked an
   old ISO image check are gone. No code reads a fact from a note now.
5. When a note and the catalog's rows disagree, the upgrade keeps the answer
   that calls no disc in service and no pack archived on doubt, and says
   which row it was.

The last consequence below asked to look at a stored `LOST` again if the
`volumes` table is ever rebuilt. v13 adds columns to that table and does not
rebuild it, and the owner decided against the status again.

## Consequences

(As decided on 2026-10-30. The second one ended with the amendment.)

- Disc catalogs, the restore path and tier 1 see no change: they still
  read `DEPRECATED`. An heir browsing a disc catalog with sqlite sees
  `DEPRECATED`, not `LOST`.
- "Lost" depends on the text of a `NOTE` event. The prefix is a named
  constant shared by the writer and the predicate, and
  `tests/unit/test_lost_volumes.py` pins both the old and the new wording.
  `catalog rebuild` merges `volume_events` from the disc catalogs, so the
  marker survives a rebuild from discs burned after the volume was lost;
  a rebuild from older discs only cannot know the volume was lost.
- A drifted volume (durable status, no disc in service) shows `LOST`, but
  its packs still count as archived, so `lcsas stage` does not burn them
  again until the drift is fixed. `catalog reconcile` reports it; it is
  not auto-fixed.
- If the `volumes` table is ever rebuilt for another reason, folding
  `LOST` into the stored statuses becomes cheap and this decision should
  be revisited.
