/*
 * disc_locator.h -- find pack files across multiple mounted discs.
 *
 * Replaces the single-path pack lookup inside repo.c with a search
 * across an arbitrary list of mount points, with an optional
 * interactive prompt + retry loop when a pack is missing.
 *
 * See recovery/docs/MULTI_DISC_DESIGN.txt for the full design.
 */
#ifndef LCSAS_DISC_LOCATOR_H
#define LCSAS_DISC_LOCATOR_H

#include "catalog.h"
#include "repo.h"

#include <stddef.h>
#include <stdio.h>

/* #949: how many skipped disc labels a run remembers.  #1354: 64 was
 * too few for a large archive kept at two locations: each answer names
 * the discs of both. */
#define LCSAS_SKIPPED_MAX 1024

/* #1072: how many copies of one pack a blob read may set aside. */
#define LCSAS_REJECTED_MAX 8

/* Tagged so that `struct lcsas_disc_locator`, which repo.h and tree.h
 * forward-declare, names this same type (#467). */
typedef struct lcsas_disc_locator {
    /* Caller-provided list of paths (each is a directory expected to
     * contain a `data/` subdir with pack files, two-level or flat).
     * The locator BORROWS these pointers -- the caller owns the
     * underlying strings and must keep them alive. */
    const char **search_paths;
    size_t       n_paths;

    /* Optional: catalog for volume-label hints in prompts.  May be
     * NULL.  This is the CALLER's catalog handle and is borrowed --
     * the locator uses any catalog it takes itself (see
     * `owned_catalog` below) instead.  main() passes NULL and hands
     * its --catalog to lcsas_disc_locator_consider_catalog. */
    lcsas_catalog *catalog;

    /* Interactive behaviour.
     *   0 = fail-fast on missing pack (current behaviour)
     *   1 = print a prompt to prompt_out, read response from
     *       prompt_in, re-scan after Enter, abort on 'q'. */
    int interactive;

    /* Streams used for interactive prompts.  Default to stdin/stderr. */
    FILE *prompt_in;
    FILE *prompt_out;

    /* Optional: the mount point of the meta disc.  When set,
     * the locator never opens files under this path or returns paths
     * inside it, so the heir can eject the meta disc with a single
     * optical drive and re-use the same drive for data discs.  May be
     * NULL when a single-drive restore is not a concern. */
    const char *meta_disc;

    /* Misses counter for diagnostics. */
    unsigned long misses;

    /* Mount-parent directories (e.g. "/Volumes", "/media/$USER",
     * "/mnt") scanned on every retry to discover newly-inserted discs.
     * Borrowed pointers; caller owns the underlying strings. */
    const char **mount_parents;
    size_t       n_mount_parents;

    /* Discovered subdirectories of mount_parents.  Refreshed on every
     * retry from `refresh_discovered()`.  The locator OWNS these
     * strings and frees them in `lcsas_disc_locator_free()`. */
    char       **discovered_paths;
    size_t       n_discovered;
    size_t       cap_discovered;

    /* #950: the best catalog the locator has found (NULL: none yet),
     * and what it ranks by.  Tier 1 is the one owner of the choice: a
     * catalog is usable when it opens, passes lcsas_catalog_check and
     * knows the backup set being restored (`repo_id`); among usable
     * ones the highest label mark wins, then the one listing more
     * volumes, then the newer file.  The --catalog argument is one
     * candidate among the others.  `owned_catalog_path` (the file it
     * came from) points into `owned_path_buf`.  Locator-owned; closed
     * on free. */
    lcsas_catalog *owned_catalog;
    char          *owned_catalog_path;
    char           owned_path_buf[4096];
    long long      owned_mark;
    long long      owned_volumes;
    long long      owned_mtime;

    /* #950: the backup set being restored: the --repo folder's name
     * (metadata/<id>), or (#993) the set a catalog records this
     * repository's own packs under.  A catalog with no pack of it is
     * another archive's: never used, and its disc never copied into the
     * pack cache.  Without lcsas_disc_locator_set_repo (`has_repo_id` 0,
     * unit tests only) every catalog counts as knowing the set. */
    char repo_id[256];
    int  has_repo_id;

    /* #993: this repository's index (borrowed; NULL until
     * lcsas_disc_locator_set_index) and its pack ids, each once (owned),
     * listed the first time they are needed: when a catalog that does
     * not know `repo_id` is judged by them, or (#1219) a disc is copied
     * into the pack cache.  `index_bytes` is what those packs weigh. */
    const lcsas_blob_index *index;
    unsigned char (*index_packs)[LCSAS_BLOB_ID_LEN];
    size_t n_index_packs;
    unsigned long long index_bytes;

    /* Optional opt-in opportunistic pack cache.  When set (e.g. via
     * the LCSAS_PACK_CACHE_DIR env var, plumbed from main.c), every
     * successful pack hit on a mounted disc triggers a "drain":
     * that disc's other packs of the backup set are copied into the
     * cache so future packs from the same disc don't require another
     * swap; so are its packs of other backup sets, when after them the
     * drive still has room for twice the set (#1219).
     * A data disc newly found by a rescan (one with a volume_info.json)
     * is drained at once, before any of its packs is needed ("drain on
     * first sight"), so the reader never has to put it back.
     * Trades disk space for reduced disc thrashing.
     *
     * NULL = feature off (default), no draining, no extra disk use. */
    char *cache_dir;

    /* Maximum number of pack files to copy per drain_disc() call.
     * 0 = unlimited (drain the full disc in one call; the default).
     * When > 0, drain_disc returns after copying this many packs and
     * the next call resumes where it left off (already-cached packs
     * are skipped via stat).  #791: no longer read from the
     * LCSAS_DRAIN_CHUNK_PACKS environment variable, a test hook that
     * shipped in every binary; only a test sets it. */
    int drain_chunk_packs;

    /* #1303: 1 once the reader has been told what the copying is for. */
    int cache_said;

    /* Walks of a disc's data/ tree by the drain, for diagnostics and
     * tests (#786: it must not grow with the number of blobs). */
    unsigned long drain_walks;

    /* 1 once a pack copied into the cache was found not to match its
     * name (SHA-256) and the one warning for that was printed. */
    int pack_mismatch_warned;

    /* Discs the drain gave up on (#786): for this run one that did not
     * fit in the cache or (#950) another archive's; until it is put in
     * again or ENTER is pressed, one whose copy stopped partway (#1354).
     * Their packs are read from the disc, if ever.  Every
     * catalog considered (#788, #950), with what was found (taken,
     * ranked below, damaged or empty, another archive's), so the same
     * file is not copied, checked or warned about again on each
     * rescan; `catalog_evaluations` counts the ones looked into, for
     * tests.  Locator-owned; freed in lcsas_disc_locator_free(). */
    struct lcsas_disc_memo *drain_skips;
    size_t n_drain_skips;
    /* #1354: the copies in the pack cache that did not serve a blob (a
     * power cut can damage them): each is copied again, once, when a
     * disc that has the pack is in a drive. */
    struct lcsas_disc_memo *bad_copies;
    size_t n_bad_copies;
    struct lcsas_disc_memo *seen_catalogs;
    size_t n_seen_catalogs;
    unsigned long catalog_evaluations;

    /* Auto-detect (#455).  While the interactive prompt waits, re-scan
     * the search paths and mount parents every `poll_ms` milliseconds,
     * so a disc the OS mounts on its own resumes the restore with no
     * ENTER.  ENTER and 'q' keep working throughout.
     *   1 = on (default), 0 = wait for ENTER only (pre-#455 behaviour).
     * POSIX only: a Windows console handle can't be select()ed, so
     * there the prompt always waits for ENTER.  Nor does it help the
     * bare-metal initramfs path, where nothing mounts a disc unasked. */
    int  auto_mount;
    long poll_ms;

    /* Discs whose volume_info.json label has been printed (#456): one
     * entry per disc root found by the last refresh_discovered(), so a
     * disc is named once per insertion, not on every poll tick.
     * Locator-owned; freed in lcsas_disc_locator_free(). */
    struct lcsas_seen_volume *seen_volumes;
    size_t n_seen_volumes;
    size_t cap_seen_volumes;

    /* 1 while the cursor sits after the prompt's "> " (#456), so a line
     * printed mid-wait starts on a fresh line and restores the "> ". */
    int mid_prompt_line;

    /* Set to 1 when the reader typed 'q' at the disc prompt (or its
     * input ended), so main() can tell "paused by the reader" (exit
     * 75) from a real failure (exit 1). */
    int reader_quit;

    /* #949: labels the reader answered 's' for at the disc prompt ("I
     * do not have this disc").  A pack is asked for only while some
     * disc that holds it is not here; one whose discs were all skipped
     * is "pack not found" at once, as in a run with no terminal, so
     * the reader is asked at most once per disc.  Fixed size, no
     * allocation: LCSAS_SKIPPED_MAX labels, more than an archive has
     * discs (past it a disc may be asked for again). */
    char   skipped_labels[LCSAS_SKIPPED_MAX][64];
    size_t n_skipped;
    /* #949: 's' at a prompt that named no disc (no usable catalog):
     * ask for no more discs; the rest of the run is as non-interactive. */
    int    stop_asking;
    /* #949: packs answered "not found" because of an 's' answer, the
     * one at the prompt included (each fails the item that needed it). */
    unsigned long skipped_misses;
    /* #1008: 1 when the last lcsas_disc_locate_pack call failed because
     * of an 's' answer (that one, or one before): the item is listed in
     * RESTORE_FAILURES.txt, and its "pack not found" lines are not
     * printed (the end of the restore counts them). */
    int    last_miss_skipped;

    /* #1072: the copies of a pack set aside while one blob is read
     * (they failed authentication), and the labels of the discs they
     * are on.  lcsas_disc_locate_pack never returns a copy set aside;
     * while any is, a pack not found in a drive is asked for only
     * when the catalog lists another disc for it.  Fixed size, no
     * allocation; lcsas_repo_read_blob empties them for each blob. */
    char   rejected[LCSAS_REJECTED_MAX][4096];
    size_t n_rejected;
    char   rejected_labels[LCSAS_REJECTED_MAX][64];
    size_t n_rejected_labels;
    /* #1134: rejected[i] could not be opened or read (1), or failed
     * authentication (0); and how many failed authentication.  Only
     * those hold their disc back from the prompt and stop it when the
     * catalog names no other disc; ENTER at the prompt forgets the
     * others, so a disc reseated is read again. */
    unsigned char rejected_unreadable[LCSAS_REJECTED_MAX];
    size_t n_damaged;
} lcsas_disc_locator;

/*
 * Initialise a locator with sensible defaults.
 *   search_paths/n_paths: caller-provided arrays (not copied; must
 *                        outlive the locator).
 *   catalog:             optional; may be NULL.
 *   interactive:         see above.
 */
void lcsas_disc_locator_init(lcsas_disc_locator *l,
                             const char **search_paths,
                             size_t n_paths,
                             lcsas_catalog *catalog,
                             int interactive);

/*
 * #949, #1008: the closing lines of a restore that finished without
 * some items, on `o`: how many files were restored, of how many, and
 * what the others need, as "finished with errors: 13 of 73 files were
 * restored; 60 need disc LABEL."  `files_done` counts the items made
 * that are not folders; `files_total` is the snapshot's count of them,
 * or -1 (no summary: the line then has no total).  `need_disc` is 1 when every item not
 * restored is data on a disc that was not in a drive; the discs are
 * named when the reader answered 's' for each of them.  Then, when an
 * 's' did not name them, the skipped discs.
 */
void lcsas_disc_locator_report_skips(const lcsas_disc_locator *l, FILE *o,
                                     unsigned long long files_done,
                                     long long files_total,
                                     int need_disc);

/*
 * Mark `meta_disc` as the meta disc so the locator (a) never
 * lists it as a candidate pack source and (b) cd()'s out of it before
 * prompting, so a one-drive heir can eject and swap discs.  `meta_disc`
 * is borrowed; the caller must keep it alive for the locator's
 * lifetime.  Pass NULL to clear.
 */
void lcsas_disc_locator_set_meta(lcsas_disc_locator *l,
                                 const char *meta_disc);

/*
 * Attach a list of mount-parent directories to scan on every retry.
 * Each parent is a directory whose immediate children may be newly-
 * inserted optical discs (e.g. "/Volumes", "/media/$USER", "/mnt").
 * On each retry the locator opendir()s every parent, adds new
 * children to its discovered-paths list, and also looks for a
 * fresher catalog.db at each child's root.  A parent that is not an
 * existing directory is skipped.  On Windows the root of every
 * optical drive ("D:\") is searched on each retry as well.
 *
 * `mount_parents` and the strings it points to are BORROWED -- caller
 * keeps ownership.  Pass NULL/0 to clear.
 */
void lcsas_disc_locator_set_mount_parents(lcsas_disc_locator *l,
                                          const char **mount_parents,
                                          size_t n_mount_parents);

/*
 * Release any resources owned by the locator (discovered paths,
 * locator-opened catalog).  Safe to call on a locator initialised
 * with lcsas_disc_locator_init().  Borrowed fields (search_paths,
 * caller's catalog, meta_disc, mount_parents) are NOT touched.
 */
void lcsas_disc_locator_free(lcsas_disc_locator *l);

/*
 * #950: the backup set being restored, from the --repo folder (its
 * last path component, as on a data disc: metadata/<id>).  Catalogs
 * that do not know it are not used, nor their discs copied.
 */
void lcsas_disc_locator_set_repo(lcsas_disc_locator *l,
                                 const char *repo_path);

/*
 * #993: this repository's index (borrowed; it must outlive the
 * locator).  A catalog that does not know the backup set by the --repo
 * folder's name is then judged by the repository's own packs: when the
 * ones it records all belong to one set, it is used, and that set's id
 * is the backup set from then on.  None recorded, or more than one
 * set: another archive's catalog.  Call it before any catalog is
 * considered.
 */
void lcsas_disc_locator_set_index(lcsas_disc_locator *l,
                                  const lcsas_blob_index *ix);

/*
 * #950: consider the catalog at `catalog_path` (the --catalog
 * argument) as one candidate among the catalogs on the discs: it is
 * taken when usable and better ranked than the one in use (see
 * `owned_catalog`), and sets no floor when it is not.  Call it after
 * lcsas_disc_locator_set_repo and lcsas_disc_locator_set_cache_dir.
 */
void lcsas_disc_locator_consider_catalog(lcsas_disc_locator *l,
                                         const char *catalog_path);

/*
 * Enable the opt-in opportunistic pack cache.  Set `cache_dir` to a
 * writable directory; the locator will mkdir-p it and, on every
 * successful pack hit found on a non-cache path, copy the rest of
 * that disc's packs into the cache so subsequent packs from
 * the same disc resolve from local storage (other backup sets' packs
 * only with room to spare, #1219).  A disc whose catalog does
 * not know the backup set (another archive's, #950) is not copied.
 * Without this, restoring
 * a tree whose blob references interleave packs from N discs causes
 * O(blobs) disc swaps in the worst case; with this, O(N) swaps.
 *
 * Pass NULL to clear (default).  The locator owns the duplicated
 * string and frees it in `lcsas_disc_locator_free`.
 */
void lcsas_disc_locator_set_cache_dir(lcsas_disc_locator *l,
                                      const char *cache_dir);

/*
 * The pack-cache space rule (#634): a disc whose uncopied packs (of the
 * backup set, #1219) total `need_bytes` is copied into the cache only when the cache's drive
 * keeps, after the copy, at least 5 % of `total_bytes` free, capped
 * at LCSAS_DRAIN_MARGIN_MAX.  Returns non-zero when it fits.
 */
#define LCSAS_DRAIN_MARGIN_MAX  (1024ULL * 1024ULL * 1024ULL)  /* 1 GiB */
int lcsas_drain_fits(unsigned long long free_bytes,
                     unsigned long long total_bytes,
                     unsigned long long need_bytes);

/*
 * Turn auto-detect (see `auto_mount` above) on (non-zero, the default)
 * or off.  Only matters when the locator is interactive.
 */
void lcsas_disc_locator_set_auto_mount(lcsas_disc_locator *l, int on);

/*
 * Locate the pack file containing the given 32-byte pack_id (the
 * SHA-256 of the pack's contents, used as its filename).
 *
 * The function tries each search_path in order, looking for both
 * the two-level layout `data/<XX>/<hex>` and the flat layout
 * `data/<hex>`.  If `<search_path>` itself looks like a restic data
 * dir (i.e. contains pack files directly), it's also probed.
 *
 * On success returns 0 and fills `out_path` with the absolute path.
 * On miss + interactive=0, returns -1.
 * On miss + interactive=1, prompts the heir, re-scans, retries.
 *   - Returns 0 once found: after an ENTER, or with auto-detect on,
 *     as soon as a re-scan while waiting turns the pack up.
 *   - Each re-scan of the mount parents names every disc not yet named
 *     for its current insertion, by the label in its volume_info.json
 *     (#456), on prompt_out.
 *   - Returns -1 if the heir types 'q' to abort (or stdin hits EOF),
 *     and sets `reader_quit`.
 */
int lcsas_disc_locate_pack(lcsas_disc_locator *l,
                           const unsigned char pack_id[32],
                           char *out_path, size_t out_path_cap);

/*
 * #1072: set aside the copy of a pack at `path` (as
 * lcsas_disc_locate_pack or the --repo folder gave it), because a blob
 * read from it failed authentication.  The locator does not return it
 * again until lcsas_disc_locator_clear_rejected.  While a copy is set
 * aside, a pack found in no drive is not asked for when the catalog
 * names no disc for it but the ones holding the copies set aside, or
 * skipped ones (lcsas_disc_locate_pack returns -1 at once, and counts
 * no skip); otherwise the prompt names the other discs only.  Returns
 * 0, or -1 when it cannot be remembered (too many, a path too long):
 * the caller then stops looking.
 */
int lcsas_disc_locator_reject_copy(lcsas_disc_locator *l, const char *path);

/*
 * #1134: set aside the copy at `path` because it could not be opened or
 * read: it is not returned again for this blob, but its disc is still
 * asked for (reseating it may cure a read error), and ENTER at the
 * prompt forgets it.  Returns 0, or -1 as lcsas_disc_locator_reject_copy.
 */
int lcsas_disc_locator_reject_unreadable(lcsas_disc_locator *l,
                                         const char *path);

/* #1072: forget the copies set aside (before and after each blob). */
void lcsas_disc_locator_clear_rejected(lcsas_disc_locator *l);

/* #1241: 1 when the catalog in use places the pack on a disc (whether
 * or not that disc was skipped), so a prompt for it names a disc. */
int lcsas_disc_locator_names_disc(lcsas_disc_locator *l,
                                  const unsigned char pack_id[32]);

#endif  /* LCSAS_DISC_LOCATOR_H */
