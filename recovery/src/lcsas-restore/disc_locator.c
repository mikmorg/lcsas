/*
 * disc_locator.c -- multi-disc pack search + interactive prompt.
 *
 * See disc_locator.h and recovery/docs/MULTI_DISC_DESIGN.txt.
 */
#ifdef _WIN32
/* A system header: it goes before posix_compat.h's shim macros. */
#  define WIN32_LEAN_AND_MEAN
#  include <windows.h>
#endif
#include "disc_locator.h"
#include "hex.h"
#include "json_q.h"
#include "lcsas_io.h"
#include "posix_compat.h"
#include "sha256.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#ifndef _WIN32
#  include <unistd.h>      /* chdir, read */
#  include <dirent.h>
#  include <errno.h>
#  include <sys/select.h>  /* auto-detect poll (#455) */
#  include <sys/statvfs.h>
#  include <sys/time.h>
#endif

/* Windows has no mount parents: every optical drive's root is searched
 * instead (refresh_drive_roots). */
#ifdef _WIN32
#  define DRIVE_ROOTS 1
#else
#  define DRIVE_ROOTS 0
#endif

/* Forward declarations for helpers defined further below. */
static int copy_file(const char *src, const char *dst, const char *want_hex);
static void drain_disc(lcsas_disc_locator *l, const char *root);
static void disc_name(const char *root, char *out, size_t cap);
static int folder_of_a_disc(const lcsas_disc_locator *l, const char *path);
static int offered_discs(lcsas_disc_locator *l, const char *hex,
                         lcsas_catalog_volume vols[8], int *all_skipped);

/*
 * A disc root whose volume_info.json has been announced (#456).  The
 * file's stat identity tells a different disc mounted at the same path
 * apart.  Windows reports st_ino 0, and two discs burned in one session
 * can share the file's size and mtime, so there the label is part of
 * the identity too (it stays empty elsewhere).
 */
struct lcsas_seen_volume {
    char              *root;
    unsigned long long dev;
    unsigned long long ino;
    long long          size;
    long long          mtime;
    char               label[128];
    int                seen;    /* found again by the refresh in progress */
};

/*
 * A disc the drain has given up on (#786), a disc's catalog the locator
 * has looked into (#788, #950), or a bad copy in the pack cache
 * (#1354).  `path` is the disc root or the file; the numbers identify
 * what was there, so another disc mounted at the same path is looked at
 * afresh.  `verdict` is what was found in a catalog (CAT_*), or why the
 * disc is not copied (SKIP_*).
 */
struct lcsas_disc_memo {
    char              *path;
    unsigned long long dev;
    unsigned long long ino;
    long long          mtime;
    long long          size;
    long long          info_mtime;   /* volume_info.json, or -1 */
    long long          info_size;
    int                verdict;
};

/* What consider_catalog() found in a catalog (#950). */
#define CAT_UNSEEN   (-1)  /* not there, or not looked into this time */
#define CAT_TAKEN    0     /* usable, and taken for the hints */
#define CAT_PASSED   1     /* usable, but ranked below the one in use */
#define CAT_BAD      2     /* empty, damaged, cut short or unqueryable */
#define CAT_FOREIGN  3     /* it does not know the backup set */
#define CAT_OLDER    4     /* nor does it, but it is this archive's (#1043) */

/*
 * volume_info.json is a few hundred bytes plus ~70 per pack in its
 * sha256_manifest: ~7 MB for a BDXL100 of 1 MiB packs.  A bigger file
 * is not one LCSAS wrote, so it is skipped rather than read.
 */
#define VOLUME_INFO_MAX_BYTES (16L * 1024L * 1024L)

void
lcsas_disc_locator_init(lcsas_disc_locator *l,
                        const char **search_paths,
                        size_t n_paths,
                        lcsas_catalog *catalog,
                        int interactive)
{
    l->search_paths        = search_paths;
    l->n_paths             = n_paths;
    l->catalog             = catalog;
    l->interactive         = interactive;
    l->prompt_in           = stdin;
    l->prompt_out          = stderr;
    l->meta_disc           = NULL;
    l->misses              = 0;
    l->mount_parents       = NULL;
    l->n_mount_parents     = 0;
    l->discovered_paths    = NULL;
    l->n_discovered        = 0;
    l->cap_discovered      = 0;
    l->owned_catalog       = NULL;
    l->owned_catalog_path  = NULL;
    l->owned_path_buf[0]   = '\0';
    l->owned_mark          = 0;
    l->owned_volumes       = 0;
    l->owned_mtime         = 0;
    l->repo_id[0]          = '\0';
    l->has_repo_id         = 0;
    l->index               = NULL;
    l->index_packs         = NULL;
    l->n_index_packs       = 0;
    l->index_bytes         = 0;
    l->cache_dir           = NULL;
    /* #791: no longer read from LCSAS_DRAIN_CHUNK_PACKS, a test hook
     * that shipped in every binary; a test sets the field directly. */
    l->drain_chunk_packs   = 0;
    l->cache_said          = 0;
    l->drain_walks         = 0;
    l->pack_mismatch_warned = 0;
    l->drain_skips         = NULL;
    l->n_drain_skips       = 0;
    l->bad_copies          = NULL;
    l->n_bad_copies        = 0;
    l->seen_catalogs       = NULL;
    l->n_seen_catalogs     = 0;
    l->catalog_evaluations = 0;
    l->seen_volumes        = NULL;
    l->n_seen_volumes      = 0;
    l->cap_seen_volumes    = 0;
    l->mid_prompt_line     = 0;
    l->reader_quit         = 0;
    l->n_skipped           = 0;
    l->stop_asking         = 0;
    l->skipped_misses      = 0;
    l->last_miss_skipped   = 0;
    l->n_rejected          = 0;
    l->n_rejected_labels   = 0;
    l->n_damaged           = 0;
    l->auto_mount          = 1;
    /* 2 s: a desktop auto-mount takes a second or two, so a faster
     * poll gains nothing, and each tick costs one readdir per mount
     * parent plus a few stat()s per candidate disc. */
    l->poll_ms             = 2000;
}

/* #1008: the discs the reader answered 's' for, as "A, B" on `o`. */
static void
print_skipped_labels(const lcsas_disc_locator *l, FILE *o)
{
    size_t i;
    for (i = 0; i < l->n_skipped; i++) {
        fprintf(o, "%s%s", i ? ", " : "", l->skipped_labels[i]);
    }
}

void
lcsas_disc_locator_report_skips(const lcsas_disc_locator *l, FILE *o,
                                unsigned long long files_done,
                                long long files_total,
                                int need_disc)
{
    /* The discs are named when an 's' was answered for each of them;
     * after an 's' at a box that named none, they are not known. */
    int named = need_disc && l->n_skipped > 0 && !l->stop_asking;
    int known = files_total > 0
                && (unsigned long long)files_total >= files_done;
    unsigned long long rest = known
        ? (unsigned long long)files_total - files_done : 0;

    if (known) {
        fprintf(o, "[lcsas-restore] finished with errors: %llu of %lld "
                   "files were restored; ", files_done, files_total);
        if (need_disc)
            fprintf(o, "%llu %s ", rest, rest == 1 ? "needs" : "need");
        else
            fprintf(o, "%llu %s not.\n", rest, rest == 1 ? "was" : "were");
    } else {
        fprintf(o, "[lcsas-restore] finished with errors: %llu %s "
                   "restored; ", files_done,
                files_done == 1 ? "file was" : "files were");
        if (need_disc)
            fputs("the others need ", o);
        else
            fputs("some were not.\n", o);
    }
    if (named) {
        fputs(l->n_skipped == 1 ? "disc " : "discs ", o);
        print_skipped_labels(l, o);
        fputs(".\n", o);
    } else if (need_disc) {
        fputs("a disc that was not in a drive.\n", o);
    }
    if (l->skipped_misses == 0 || named) return;
    if (l->n_skipped > 0) {
        fputs("[lcsas-restore] Skipped discs: ", o);
        print_skipped_labels(l, o);
        fputs(".\n", o);
    }
    if (l->stop_asking) {
        fputs("[lcsas-restore] No disc was asked for after the answer "
              "'s'.\n", o);
    }
}

void
lcsas_disc_locator_set_auto_mount(lcsas_disc_locator *l, int on)
{
    l->auto_mount = on ? 1 : 0;
}

void
lcsas_disc_locator_set_meta(lcsas_disc_locator *l, const char *meta_disc)
{
    l->meta_disc = meta_disc;
}

void
lcsas_disc_locator_set_mount_parents(lcsas_disc_locator *l,
                                     const char **mount_parents,
                                     size_t n_mount_parents)
{
    l->mount_parents   = mount_parents;
    l->n_mount_parents = n_mount_parents;
}

void
lcsas_disc_locator_set_repo(lcsas_disc_locator *l, const char *repo_path)
{
    size_t end = strlen(repo_path);
    size_t start;

    while (end > 1 && LCSAS_IS_SEP(repo_path[end - 1])) end--;
    start = end;
    while (start > 0 && !LCSAS_IS_SEP(repo_path[start - 1])) start--;
    if (end - start >= sizeof l->repo_id) end = start + sizeof l->repo_id - 1;
    memcpy(l->repo_id, repo_path + start, end - start);
    l->repo_id[end - start] = '\0';
    l->has_repo_id = 1;
}

void
lcsas_disc_locator_set_index(lcsas_disc_locator *l,
                             const lcsas_blob_index *ix)
{
    l->index = ix;
}

/*
 * Free discovered-paths storage (locator-owned strings).
 */
static void
free_discovered(lcsas_disc_locator *l)
{
    size_t i;
    if (!l->discovered_paths) return;
    for (i = 0; i < l->n_discovered; i++) {
        free(l->discovered_paths[i]);
    }
    free(l->discovered_paths);
    l->discovered_paths = NULL;
    l->n_discovered     = 0;
    l->cap_discovered   = 0;
}

void
lcsas_disc_locator_free(lcsas_disc_locator *l)
{
    size_t i;
    free_discovered(l);
    for (i = 0; i < l->n_seen_volumes; i++) {
        free(l->seen_volumes[i].root);
    }
    free(l->seen_volumes);
    l->seen_volumes     = NULL;
    l->n_seen_volumes   = 0;
    l->cap_seen_volumes = 0;
    if (l->owned_catalog) {
        lcsas_catalog_close(l->owned_catalog);
        l->owned_catalog = NULL;
    }
    l->owned_catalog_path = NULL;
    free(l->cache_dir);
    l->cache_dir = NULL;
    for (i = 0; i < l->n_drain_skips; i++) free(l->drain_skips[i].path);
    free(l->drain_skips);
    l->drain_skips   = NULL;
    l->n_drain_skips = 0;
    for (i = 0; i < l->n_bad_copies; i++) free(l->bad_copies[i].path);
    free(l->bad_copies);
    l->bad_copies   = NULL;
    l->n_bad_copies = 0;
    for (i = 0; i < l->n_seen_catalogs; i++) free(l->seen_catalogs[i].path);
    free(l->seen_catalogs);
    l->seen_catalogs   = NULL;
    l->n_seen_catalogs = 0;
    free(l->index_packs);
    l->index_packs   = NULL;
    l->n_index_packs = 0;
}

/*
 * Fill `m` with the identity of what is at `path` now: its stat (for a
 * disc root, of its data/ folder, whose time is the burn's) and, when
 * `info_root` is given, that of its volume_info.json.  Windows reports
 * st_ino 0, so the times and sizes carry most of the weight there.
 * Returns -1 when `path` cannot be stat()ed.  `m->path` is untouched.
 */
static int
memo_identity(const char *path, const char *info_root,
              struct lcsas_disc_memo *m)
{
    struct stat st;
    char info[4096];
    int rc;

    if (stat(path, &st) != 0) return -1;
    m->dev   = (unsigned long long)st.st_dev;
    m->ino   = (unsigned long long)st.st_ino;
    m->mtime = (long long)st.st_mtime;
    m->size  = (long long)st.st_size;
    m->info_mtime = -1;
    m->info_size  = -1;
    if (info_root) {
        rc = snprintf(info, sizeof info, "%s/volume_info.json", info_root);
        if (rc > 0 && (size_t)rc < sizeof info && stat(info, &st) == 0) {
            m->info_mtime = (long long)st.st_mtime;
            m->info_size  = (long long)st.st_size;
        }
    }
    return 0;
}

/* The entry of the list for `m` (path and identity), or NULL. */
static const struct lcsas_disc_memo *
memo_find(const struct lcsas_disc_memo *list, size_t n,
          const char *path, const struct lcsas_disc_memo *m)
{
    size_t i;
    for (i = 0; i < n; i++) {
        if (strcmp(list[i].path, path) == 0
                && list[i].dev == m->dev && list[i].ino == m->ino
                && list[i].mtime == m->mtime && list[i].size == m->size
                && list[i].info_mtime == m->info_mtime
                && list[i].info_size == m->info_size)
            return &list[i];
    }
    return NULL;
}

/* Add `m` for `path` to the list (grown by one).  Out of memory: not
 * remembered, which costs only the work it would have saved. */
static void
memo_add(struct lcsas_disc_memo **list, size_t *n, const char *path,
         const struct lcsas_disc_memo *m)
{
    struct lcsas_disc_memo *grown;
    char *dup = (char *)malloc(strlen(path) + 1);
    if (!dup) return;
    grown = (struct lcsas_disc_memo *)realloc(*list, (*n + 1) * sizeof **list);
    if (!grown) { free(dup); return; }
    memcpy(dup, path, strlen(path) + 1);
    *list = grown;
    grown[*n] = *m;
    grown[*n].path = dup;
    (*n)++;
}

/* #1354: 1 when `path` is a copy in the pack cache that did not serve a
 * blob (set_aside), and is still that copy: one copied again has
 * another date. */
static int
is_bad_copy(const lcsas_disc_locator *l, const char *path)
{
    struct lcsas_disc_memo now;
    return l->n_bad_copies > 0 && memo_identity(path, NULL, &now) == 0
        && memo_find(l->bad_copies, l->n_bad_copies, path, &now) != NULL;
}

/* `verdict` of a drain_skips entry: why the disc is not copied. */
#define SKIP_FOR_GOOD  0   /* no room, or another archive's */
#define SKIP_PARTIAL   1   /* #1354: its copy stopped partway */

/* #1354: copy the disc at `root` (NULL: any disc) again although its
 * copy stopped partway: it was put in again, or the reader pressed
 * ENTER.  It may have been taken out too early, or been cleaned. */
static void
forget_partial(lcsas_disc_locator *l, const char *root)
{
    size_t i = l->n_drain_skips;
    while (i-- > 0) {
        struct lcsas_disc_memo *m = &l->drain_skips[i];
        if (m->verdict != SKIP_PARTIAL
                || (root != NULL && strcmp(m->path, root) != 0)) continue;
        free(m->path);
        /* The last entry, which was looked at already, takes its place. */
        *m = l->drain_skips[--l->n_drain_skips];
    }
}

void
lcsas_disc_locator_set_cache_dir(lcsas_disc_locator *l,
                                 const char *cache_dir)
{
    free(l->cache_dir);
    l->cache_dir = NULL;
    if (!cache_dir || !*cache_dir) return;
    if (lcsas_mkdir_p(cache_dir) != 0) {
        fprintf(stderr,
                "[lcsas-restore] cannot create cache dir %s; "
                "auto-cache disabled\n", cache_dir);
        return;
    }
    l->cache_dir = strdup(cache_dir);
}

/*
 * Return non-zero iff `path` is identical to, or a child of, `meta`.
 * Trailing separators are ignored.  On Windows '\' is a separator too
 * and the match ignores case, so "d:\" names the same disc as "D:\".
 */
static int
path_under(const char *path, const char *meta)
{
    size_t pl, ml;
    if (!path || !meta || !*meta) return 0;
    pl = strlen(path);
    ml = strlen(meta);
    while (ml > 1 && LCSAS_IS_SEP(meta[ml - 1])) ml--;
    if (pl < ml) return 0;
    if (LCSAS_PATH_NCMP(path, meta, ml) != 0) return 0;
    if (pl == ml) return 1;
    return LCSAS_IS_SEP(path[ml]) || path[ml] == '\0';
}

/*
 * Return non-zero iff the meta disc is *still mounted* at `meta`.
 *
 * The meta disc exclusion (`path_under(p, meta)` at three call sites
 * below) must NOT persist after the heir ejects the meta disc and
 * mounts a data disc at the same mount point.  Otherwise the binary
 * blacklists `/mnt` for the rest of the run and the swap prompt loops
 * forever (issue #143).
 *
 * Cheap liveness test: probe a sentinel file that exists on the meta
 * disc but never on a data disc.  `recovery/scripts/restore.sh` is
 * written by `_bundle_recovery_toolchain_artifacts` (meta builder) and
 * `HolographicInjector` (which fills data discs) does NOT
 * write a `recovery/` directory.  `access(F_OK)` is the minimum-cost
 * stat-like check (no fd, no open).
 *
 * NULL / empty `meta` => not live (defensive).
 */
static int
meta_disc_is_live(const char *meta)
{
    char sentinel[4096];
    int rc;

    if (!meta || !*meta) return 0;
    rc = snprintf(sentinel, sizeof sentinel,
                  "%s/recovery/scripts/restore.sh", meta);
    if (rc <= 0 || (size_t)rc >= sizeof sentinel) return 0;
    return access(sentinel, F_OK) == 0;
}

/*
 * Append `path` to the discovered list if it isn't already in either
 * the caller-provided search paths or the discovered list.  Returns
 * 1 if appended, 0 if duplicate or on allocation failure.
 */
static int
push_discovered(lcsas_disc_locator *l, const char *path)
{
    size_t i;
    char *dup;
    char **grown;
    size_t newcap;

    if (!path || !*path) return 0;

    for (i = 0; i < l->n_paths; i++) {
        if (l->search_paths[i] && strcmp(l->search_paths[i], path) == 0)
            return 0;
    }
    for (i = 0; i < l->n_discovered; i++) {
        if (strcmp(l->discovered_paths[i], path) == 0) return 0;
    }

    if (l->n_discovered == l->cap_discovered) {
        newcap = l->cap_discovered ? l->cap_discovered * 2 : 8;
        grown  = (char **)realloc(l->discovered_paths,
                                  newcap * sizeof(char *));
        if (!grown) return 0;
        l->discovered_paths = grown;
        l->cap_discovered   = newcap;
    }
    dup = (char *)malloc(strlen(path) + 1);
    if (!dup) return 0;
    memcpy(dup, path, strlen(path) + 1);
    l->discovered_paths[l->n_discovered++] = dup;
    return 1;
}

static int
pack_id_cmp(const void *a, const void *b)
{
    return memcmp(a, b, LCSAS_BLOB_ID_LEN);
}

/*
 * The index's pack ids, each once and in order, and what they weigh
 * (index_packs, index_bytes): listed the first time they are asked for.
 * Returns how many there are; 0 with no index (unit tests), an empty
 * one, or no memory for the list.
 */
static size_t
list_index_packs(lcsas_disc_locator *l)
{
    const lcsas_blob_index *ix = l->index;
    size_t i, n;

    if (!l->index_packs && ix && ix->count
            && (l->index_packs = malloc(ix->count * sizeof *l->index_packs))
               != NULL) {
        for (i = 0; i < ix->count; i++) {
            memcpy(l->index_packs[i], ix->entries[i].pack_id,
                   LCSAS_BLOB_ID_LEN);
            if (ix->entries[i].length > 0)
                l->index_bytes += (unsigned long long)ix->entries[i].length;
        }
        qsort(l->index_packs, ix->count, sizeof *l->index_packs, pack_id_cmp);
        for (i = n = 0; i < ix->count; i++)
            if (n == 0 || pack_id_cmp(l->index_packs[n - 1],
                                      l->index_packs[i]) != 0)
                memmove(l->index_packs[n++], l->index_packs[i],
                        LCSAS_BLOB_ID_LEN);
        l->n_index_packs = n;
    }
    return l->n_index_packs;
}

/*
 * #993: the catalog `cat` (from `path`) does not know the backup set
 * by the --repo folder's name.  Judge it by this repository's own packs
 * (a pack id is unique across a catalog): when the ones it records all
 * belong to one set, that set is the backup set from now on, and 1 is
 * returned.  None recorded, or more than one set: 0, another archive's
 * catalog.
 */
static int
adopt_set(lcsas_disc_locator *l, lcsas_catalog *cat, const char *path)
{
    lcsas_catalog_pack p;
    char hex[LCSAS_HEX_BLOB_ID_LEN + 1];
    char set[sizeof p.repo_id];
    size_t i, n = list_index_packs(l);

    set[0] = '\0';
    hex[LCSAS_HEX_BLOB_ID_LEN] = '\0';
    for (i = 0; i < n; i++) {
        lcsas_hex_encode(l->index_packs[i], LCSAS_BLOB_ID_LEN, hex);
        if (lcsas_catalog_find_pack(cat, hex, &p) != 0 || !p.repo_id[0])
            continue;
        if (set[0] && strcmp(set, p.repo_id) != 0) return 0;
        strcpy(set, p.repo_id);
    }
    if (!set[0]) return 0;
    fprintf(stderr,
            "[lcsas-restore] the catalog %s does not know backup set %s, "
            "but it knows the packs restored here as backup set %s (the "
            "--repo folder is not named by the backup set's id), so it is "
            "used.\n", path, l->repo_id, set);
    strcpy(l->repo_id, set);
    return 1;
}

/*
 * #950: look into the catalog at `path` (`mtime`: its file time) and
 * take it when it is usable and ranks above the one in use.  Returns
 * what was found (CAT_*).
 *
 * To avoid pinning the underlying mount via SQLite's persistent file
 * handle (which would block `umount /mnt` between disc swaps), we
 * **copy the catalog into the cache dir** and open the copy.  The
 * original is touched only during the copy.  Fallback when no cache
 * dir is configured, or the copy fails: open the original in place
 * (the heir gets the mount-busy friction).  On Windows a catalog is
 * never opened in place: it would hold the drive, and Windows would
 * not eject the disc.
 *
 * Issue #788: the candidate is checked (lcsas_catalog_check) BEFORE
 * the catalog in use is touched.  The new copy is made beside the one
 * in use (".new"), checked, and takes its place only when it is taken.
 * A catalog that is not taken leaves the one in use open.  Windows can
 * neither delete nor rename over an open file, so the checked copy is
 * closed, and the one in use closed, just before the rename.
 */
static int
evaluate_catalog(lcsas_disc_locator *l, const char *path, long long mtime)
{
    lcsas_catalog *cat;
    char open_path[4096];
    char new_path[4096];
    const char *cand = path;     /* the file opened: a copy, or the disc's */
    long long mark;
    long long vols;
    int knows;
    int rc;

    if (l->cache_dir) {
        rc = snprintf(new_path, sizeof new_path,
                      "%s/.locator-catalog.db.new", l->cache_dir);
        if (rc <= 0 || (size_t)rc >= sizeof new_path) return CAT_UNSEEN;
        sprintf(open_path, "%s/.locator-catalog.db", l->cache_dir);
        if (copy_file(path, new_path, NULL) == 0) cand = new_path;
#ifdef _WIN32
        else return CAT_UNSEEN;
#endif
    }
    cat = lcsas_catalog_open(cand);
    knows = -2;
    if (cat && lcsas_catalog_check(cat) == 0)
        knows = l->has_repo_id ? lcsas_catalog_knows_repo(cat, l->repo_id)
                               : 1;
    if (knows == 0)
        knows = adopt_set(l, cat, path);       /* #993 */
    if (knows == 0) {
        /* #1043: an older disc of this archive, from before the set was
         * added, does not know it either: it shares its packs with the
         * catalog in use (or the one given), and another archive's
         * shares none.  With neither to compare with, it is called
         * another archive's, as before. */
        lcsas_catalog *ref = l->owned_catalog ? l->owned_catalog
                                              : l->catalog;
        if (ref && lcsas_catalog_shares_packs(cat, ref) == 1) {
            fprintf(stderr,
                    "[lcsas-restore] the catalog %s is from an older disc "
                    "of this archive, from before backup set %s was added, "
                    "so it is not used.\n", path, l->repo_id);
            rc = CAT_OLDER;
            goto reject;
        }
        fprintf(stderr,
                "[lcsas-restore] the catalog %s does not know backup set "
                "%s: it is another archive's catalog, so it is not used.\n",
                path, l->repo_id);
        rc = CAT_FOREIGN;
        goto reject;
    }
    if (knows != 1) {
        fprintf(stderr,
                "[lcsas-restore] WARNING: the catalog %s is damaged or cut "
                "short, or this program cannot read it; not using it.\n",
                path);
        rc = CAT_BAD;
        goto reject;
    }
    mark = lcsas_catalog_label_mark(cat);
    vols = lcsas_catalog_volume_count(cat);
    if (l->owned_catalog
            && !(mark > l->owned_mark
                 || (mark == l->owned_mark
                     && (vols > l->owned_volumes
                         || (vols == l->owned_volumes
                             && mtime > l->owned_mtime))))) {
        rc = CAT_PASSED;
        goto reject;
    }

    /* Taken. */
    if (l->owned_catalog) lcsas_catalog_close(l->owned_catalog);
    l->owned_catalog = cat;
    if (cand == new_path) {
        lcsas_catalog_close(cat);
#ifdef _WIN32
        (void)remove(open_path);
#endif
        l->owned_catalog = lcsas_catalog_open(
            rename(new_path, open_path) == 0 ? open_path : new_path);
    }
    sprintf(l->owned_path_buf, "%.*s", (int)sizeof l->owned_path_buf - 1,
            path);
    l->owned_catalog_path = l->owned_path_buf;
    l->owned_mark    = mark;
    l->owned_volumes = vols;
    l->owned_mtime   = mtime;
    return CAT_TAKEN;

reject:
    if (cat) lcsas_catalog_close(cat);
    if (cand == new_path) (void)remove(new_path);
    return rc;
}

/*
 * #950: consider the catalog at `path` (on the disc at `root`, NULL
 * for a catalog not on a disc).  Each one (path and identity, the
 * disc's volume_info.json included) is looked into once per run: its
 * verdict is remembered, so a rescan every poll tick copies and checks
 * nothing it has seen.  An empty file is called empty.  Returns the
 * verdict (CAT_*), CAT_UNSEEN when there is no file.
 */
static int
consider_catalog(lcsas_disc_locator *l, const char *root, const char *path)
{
    struct lcsas_disc_memo id;
    const struct lcsas_disc_memo *seen;

    if (memo_identity(path, root, &id) != 0) return CAT_UNSEEN;
    seen = memo_find(l->seen_catalogs, l->n_seen_catalogs, path, &id);
    if (seen) return seen->verdict;
    l->catalog_evaluations++;
    if (id.size == 0) {
        fprintf(stderr,
                "[lcsas-restore] WARNING: the catalog %s is empty; not "
                "using it.\n", path);
        id.verdict = CAT_BAD;
    } else {
        id.verdict = evaluate_catalog(l, path, id.mtime);
    }
    if (id.verdict != CAT_UNSEEN)
        memo_add(&l->seen_catalogs, &l->n_seen_catalogs, path, &id);
    return id.verdict;
}

void
lcsas_disc_locator_consider_catalog(lcsas_disc_locator *l,
                                    const char *catalog_path)
{
    (void)consider_catalog(l, NULL, catalog_path);
}

/*
 * Pick whichever catalog (caller's vs locator-owned) to use for hints.
 */
static lcsas_catalog *
effective_catalog(lcsas_disc_locator *l)
{
    if (l->owned_catalog) return l->owned_catalog;
    return l->catalog;
}

/*
 * Start a line of output on the prompt stream.  While the prompt
 * waits, the cursor sits after its "> ", so a line printed then (a poll
 * tick's find) needs a newline first.
 */
static void
begin_line(lcsas_disc_locator *l)
{
    if (l->mid_prompt_line) {
        fputc('\n', l->prompt_out);
        l->mid_prompt_line = 0;
    }
}

/*
 * Decode the top-level string field `key` of the object at toks[0]
 * into `out`.  Returns 1 for a non-empty string that fits, else 0.
 */
static int
json_string_field(const char *src, const lcsas_json_tok *toks,
                  const char *key, char *out, size_t cap)
{
    long idx = lcsas_json_obj_get(src, toks, 0, key);
    return idx >= 0
        && toks[idx].type == LCSAS_JSON_STRING
        && lcsas_json_decode_string(src, &toks[idx], out, cap) > 0;
}

/*
 * Read the volume_info.json at `info_path` (`size` bytes).  Returns 1
 * with the disc's label in `label`, 2 for the META disc (whose file
 * has no label), or 0 with `*why` saying what is wrong with the file.
 * The label is read off the disc: only printable ASCII is kept, so a
 * stray byte can't drive the terminal.
 */
static int
read_volume_info(const char *info_path, long long size,
                 char *label, size_t cap, const char **why)
{
    unsigned char *buf = NULL;
    size_t len = 0;
    lcsas_json_tok *toks = NULL;
    char kind[8];
    int found = 0;

    *why = NULL;
    if (size > VOLUME_INFO_MAX_BYTES) {
        *why = "is too large";
    } else if (lcsas_read_file(info_path, &buf, &len) != 0) {
        *why = "could not be read";
    } else if (lcsas_json_parse_alloc((const char *)buf, len, &toks, 64) < 1
               || toks[0].type != LCSAS_JSON_OBJECT) {
        *why = "is not valid JSON";
    } else if (json_string_field((const char *)buf, toks, "label",
                                 label, cap)) {
        char *c;
        for (c = label; *c; c++) {
            if ((unsigned char)*c < 0x20 || (unsigned char)*c > 0x7e)
                *c = '?';
        }
        found = 1;
    } else if (json_string_field((const char *)buf, toks, "type",
                                 kind, sizeof kind)
               && strcmp(kind, "meta") == 0) {
        found = 2;
    } else {
        *why = "has no usable label";
    }
    free(toks);
    free(buf);
    return found;
}

/*
 * Print the one line that names the disc at `root` from its
 * volume_info.json: the label LCSAS gave it, the meta disc,
 * or why the file could not be used.  A bad file only costs the label;
 * the disc is searched for packs either way.
 */
static void
describe_volume(lcsas_disc_locator *l, const char *root,
                const char *info_path, long long size)
{
    FILE *o = l->prompt_out;
    const char *why;
    char label[128];
    int found = read_volume_info(info_path, size, label, sizeof label, &why);

    begin_line(l);
    if (found == 1) {
        fprintf(o, "[lcsas-restore] mounted the disc labelled %s at %s\n",
                label, root);
    } else if (found == 2) {
        fprintf(o, "[lcsas-restore] mounted the META disc "
                   "at %s\n", root);
    } else {
        fprintf(o, "[lcsas-restore] disc at %s: its volume_info.json %s; "
                   "searching it anyway.\n", root, why);
    }
    fflush(o);
}

/*
 * Write a name for the disc at `root` into `out`: its label, or the
 * path when it has none.  Used by the drain's progress lines.
 */
static void
disc_name(const char *root, char *out, size_t cap)
{
    char info_path[4096];
    struct stat st;
    const char *why;
    int rc = snprintf(info_path, sizeof info_path, "%s/volume_info.json",
                      root);
    if (rc > 0 && (size_t)rc < sizeof info_path
            && stat(info_path, &st) == 0
            && read_volume_info(info_path, (long long)st.st_size,
                                out, cap, &why) == 1)
        return;
    snprintf(out, cap, "%s", root);
}

/*
 * #1008: the label in the volume_info.json at `root`, in `out`.
 * Returns 1 with it, 0 when there is none (no file, the META disc, a
 * file that cannot be used).
 */
static int
root_label(const char *root, char *out, size_t cap)
{
    char info_path[4096];
    struct stat st;
    const char *why;
    int rc = snprintf(info_path, sizeof info_path, "%s/volume_info.json",
                      root);
    return rc > 0 && (size_t)rc < sizeof info_path
        && stat(info_path, &st) == 0
        && read_volume_info(info_path, (long long)st.st_size,
                            out, cap, &why) == 1;
}

/*
 * Name the disc at `root` if it carries a volume_info.json not already
 * named for this insertion (#456).  Absent file: silent, as for older
 * discs and plain directories.  Returns 1 if it printed a line.
 */
static int
announce_volume(lcsas_disc_locator *l, const char *root)
{
    char info_path[4096];
    char label[128];
    struct stat st;
    struct lcsas_seen_volume *sv = NULL;
    size_t i;
    int rc;

    rc = snprintf(info_path, sizeof info_path, "%s/volume_info.json", root);
    if (rc <= 0 || (size_t)rc >= sizeof info_path) return 0;
    if (stat(info_path, &st) != 0) return 0;
    label[0] = '\0';
#ifdef _WIN32
    {
        const char *why;
        if (read_volume_info(info_path, (long long)st.st_size,
                             label, sizeof label, &why) != 1)
            label[0] = '\0';
    }
#endif

    for (i = 0; i < l->n_seen_volumes; i++) {
        if (strcmp(l->seen_volumes[i].root, root) == 0) {
            sv = &l->seen_volumes[i];
            break;
        }
    }
    if (sv) {
        sv->seen = 1;
        if (sv->dev == (unsigned long long)st.st_dev
                && sv->ino == (unsigned long long)st.st_ino
                && sv->size == (long long)st.st_size
                && sv->mtime == (long long)st.st_mtime
                && strcmp(sv->label, label) == 0)
            return 0;
    } else {
        if (l->n_seen_volumes == l->cap_seen_volumes) {
            size_t newcap = l->cap_seen_volumes
                              ? l->cap_seen_volumes * 2 : 8;
            struct lcsas_seen_volume *grown =
                (struct lcsas_seen_volume *)realloc(
                    l->seen_volumes, newcap * sizeof *grown);
            /* Out of memory: stay quiet rather than repeat the line on
             * every poll tick. */
            if (!grown) return 0;
            l->seen_volumes     = grown;
            l->cap_seen_volumes = newcap;
        }
        sv = &l->seen_volumes[l->n_seen_volumes];
        sv->root = (char *)malloc(strlen(root) + 1);
        if (!sv->root) return 0;
        memcpy(sv->root, root, strlen(root) + 1);
        sv->seen = 1;
        l->n_seen_volumes++;
    }
    sv->dev   = (unsigned long long)st.st_dev;
    sv->ino   = (unsigned long long)st.st_ino;
    sv->size  = (long long)st.st_size;
    sv->mtime = (long long)st.st_mtime;
    memcpy(sv->label, label, strlen(label) + 1);
    describe_volume(l, root, info_path, (long long)st.st_size);
    return 1;
}

/*
 * A disc root found by refresh_discovered(): search it, and name it
 * if it is newly inserted.  With the pack cache on, a newly inserted
 * data disc is also copied into the cache right away ("drain on first
 * sight"), so the reader never has to put it back in for a later pack.
 * drain_disc() skips the META disc (it has no data/) and anything
 * without a cache.  Returns 1 if the disc was named.
 */
static int
visit_root(lcsas_disc_locator *l, const char *root)
{
    push_discovered(l, root);
    if (!announce_volume(l, root)) return 0;
    forget_partial(l, root);
    drain_disc(l, root);
    return 1;
}

#ifdef _WIN32
/*
 * Every optical drive's root ("D:\"), found afresh on each refresh,
 * so a disc in any drive is searched with no --mount-parent at all
 * and a drive emptied at launch is still watched.  A drive root is one
 * disc: its folders are not listed.  Its catalog.db is used only with
 * the pack cache on, as a copy: opened in place it would hold the
 * drive, and Windows would not eject the disc.
 */
static int
refresh_drive_roots(lcsas_disc_locator *l, int meta_live)
{
    DWORD mask = GetLogicalDrives();
    int d;
    int announced = 0;

    for (d = 0; d < 26; d++) {
        char root[4];
        char cat[16];
        if (!(mask & ((DWORD)1 << d))) continue;
        root[0] = (char)('A' + d);
        root[1] = ':';
        root[2] = '\\';
        root[3] = '\0';
        if (GetDriveTypeA(root) != DRIVE_CDROM) continue;
        if (meta_live && path_under(root, l->meta_disc)) continue;
        if (l->cache_dir) {
            sprintf(cat, "%scatalog.db", root);
            (void)consider_catalog(l, root, cat);
        }
        announced += visit_root(l, root);
    }
    return announced;
}
#endif

/*
 * Walk each mount_parent directory, append every direct subdirectory
 * to discovered_paths, and check each for a fresher catalog.db.
 * A parent that is not an existing directory is skipped, so it is
 * not listed as searched.  On Windows every optical drive's root is
 * added too.  Discards prior discoveries first so the list is always
 * current.
 */
static int
refresh_discovered(lcsas_disc_locator *l)
{
    size_t i;
    int meta_live;
    int announced = 0;

    free_discovered(l);
    for (i = 0; i < l->n_seen_volumes; i++) {
        l->seen_volumes[i].seen = 0;
    }

    /* Liveness check once per refresh -- if the heir ejects the
     * meta disc partway through, the worst case is a single stale
     * decision; the next refresh re-evaluates. */
    meta_live = l->meta_disc && meta_disc_is_live(l->meta_disc);

    /* Also try the parent itself as a candidate source (some setups
     * mount a single disc directly at /mnt rather than /mnt/<label>).
     * That's handled by also stat-ing the parent itself. */
    for (i = 0; i < l->n_mount_parents; i++) {
        const char *parent = l->mount_parents[i];
        DIR *d;
        struct dirent *e;
        struct stat pst;
        char child[4096];
        int rc;

        if (!parent || !*parent) continue;
        if (meta_live && path_under(parent, l->meta_disc)) continue;
        if (stat(parent, &pst) != 0 || !S_ISDIR(pst.st_mode)) continue;

        /* The parent itself may be the mount point of a single
         * inserted disc -- probe its catalog and add it as a search
         * path so two-level / flat layout discovery picks up packs
         * directly under it. */
        rc = snprintf(child, sizeof child, "%s/catalog.db", parent);
        if (rc > 0 && (size_t)rc < sizeof child) {
            (void)consider_catalog(l, parent, child);
        }
        announced += visit_root(l, parent);

        d = opendir(parent);
        if (!d) continue;
        while ((e = readdir(d)) != NULL) {
            struct stat st;
            const char *name = e->d_name;
            if (name[0] == '.' &&
                (name[1] == '\0' || (name[1] == '.' && name[2] == '\0')))
                continue;
            rc = snprintf(child, sizeof child, "%s/%s", parent, name);
            if (rc <= 0 || (size_t)rc >= sizeof child) {
                fprintf(stderr, "[lcsas-restore] path too long (>%lu bytes), skipping\n",
                        (unsigned long)sizeof child);
                continue;
            }
            if (stat(child, &st) != 0) continue;
            if (!S_ISDIR(st.st_mode)) continue;
            if (meta_live && path_under(child, l->meta_disc))
                continue;

            /* Look for a catalog.db (an LCSAS disc catalog) at the disc
             * root, before the disc is drained (#950): rank it. */
            {
                char cat[4096 + sizeof "/catalog.db"];
                sprintf(cat, "%s/catalog.db", child);
                (void)consider_catalog(l, child, cat);
            }
            announced += visit_root(l, child);
        }
        closedir(d);
    }
#ifdef _WIN32
    announced += refresh_drive_roots(l, meta_live);
#endif

    /* Forget discs that are gone, so one put back is named again. */
    i = 0;
    while (i < l->n_seen_volumes) {
        if (l->seen_volumes[i].seen) {
            i++;
            continue;
        }
        free(l->seen_volumes[i].root);
        l->seen_volumes[i] = l->seen_volumes[--l->n_seen_volumes];
    }
    return announced;
}

/*
 * Probe one candidate path.  Tries (in order):
 *   <root>/data/<XX>/<hex>     two-level layout
 *   <root>/data/<hex>          flat layout
 *   <root>/<XX>/<hex>          two-level relative to data dir directly
 *   <root>/<hex>               flat relative to data dir directly
 *
 * Returns 1 if found (and writes path to out_path), 0 if not found.
 */
static int
try_one_path(const char *root, const char *hex,
             char *out_path, size_t cap)
{
    struct stat st;
    int rc;

    rc = snprintf(out_path, cap, "%s/data/%c%c/%s", root, hex[0], hex[1], hex);
    if (rc > 0 && (size_t)rc < cap && stat(out_path, &st) == 0) return 1;

    rc = snprintf(out_path, cap, "%s/data/%s", root, hex);
    if (rc > 0 && (size_t)rc < cap && stat(out_path, &st) == 0) return 1;

    rc = snprintf(out_path, cap, "%s/%c%c/%s", root, hex[0], hex[1], hex);
    if (rc > 0 && (size_t)rc < cap && stat(out_path, &st) == 0) return 1;

    rc = snprintf(out_path, cap, "%s/%s", root, hex);
    if (rc > 0 && (size_t)rc < cap && stat(out_path, &st) == 0) return 1;

    return 0;
}

/* #1072: 1 when the copy at `path` is set aside for this blob. */
static int
copy_rejected(const lcsas_disc_locator *l, const char *path)
{
    size_t i;
    for (i = 0; i < l->n_rejected; i++) {
        if (strcmp(l->rejected[i], path) == 0) return 1;
    }
    return 0;
}

/* #1072: 1 when disc `label` holds a copy set aside for this blob. */
static int
label_rejected(const lcsas_disc_locator *l, const char *label)
{
    size_t i;
    for (i = 0; i < l->n_rejected_labels; i++) {
        if (strcmp(l->rejected_labels[i], label) == 0) return 1;
    }
    return 0;
}

/* #1072: 1 when `path` is inside the folder `root`. */
static int
inside_root(const char *path, const char *root)
{
    size_t n = root ? strlen(root) : 0;
    return n > 0 && strncmp(path, root, n) == 0 && path[n] == '/';
}

/* #1072, #1134: set aside the copy at `path` for this blob; a damaged
 * one also holds its disc back from the prompt. */
static int
set_aside(lcsas_disc_locator *l, const char *path, int unreadable)
{
    size_t i;
    size_t n = l->n_paths + l->n_discovered;
    const char *disc = NULL;
    char label[64];
    struct lcsas_disc_memo id;

    if (l->n_rejected >= LCSAS_REJECTED_MAX
            || strlen(path) >= sizeof l->rejected[0])
        return -1;
    l->rejected_unreadable[l->n_rejected] = (unsigned char)unreadable;
    strcpy(l->rejected[l->n_rejected++], path);
    /* #1354: a bad copy in the cache is replaced when its disc is seen,
     * once.  It is not deleted now: the rest of it may be good, and its
     * disc may be gone. */
    if (l->cache_dir && inside_root(path, l->cache_dir)) {
        for (i = 0; i < l->n_bad_copies; i++) {
            if (strcmp(l->bad_copies[i].path, path) == 0) break;
        }
        if (i == l->n_bad_copies && memo_identity(path, NULL, &id) == 0) {
            id.verdict = 0;
            memo_add(&l->bad_copies, &l->n_bad_copies, path, &id);
        }
    }
    if (unreadable) return 0;
    l->n_damaged++;
    /* The disc it is on (the innermost folder searched that holds it),
     * by the label in its volume_info.json: the prompt does not ask
     * for that disc for this blob. */
    for (i = 0; i < n; i++) {
        const char *root = i < l->n_paths
            ? l->search_paths[i] : l->discovered_paths[i - l->n_paths];
        if (inside_root(path, root)
                && (disc == NULL || strlen(root) > strlen(disc)))
            disc = root;
    }
    if (disc != NULL && root_label(disc, label, sizeof label)
            && !label_rejected(l, label)) {
        /* Never full: one label per copy, at most. */
        strcpy(l->rejected_labels[l->n_rejected_labels++], label);
    }
    return 0;
}

int
lcsas_disc_locator_reject_copy(lcsas_disc_locator *l, const char *path)
{
    return set_aside(l, path, 0);
}

int
lcsas_disc_locator_reject_unreadable(lcsas_disc_locator *l, const char *path)
{
    return set_aside(l, path, 1);
}

void
lcsas_disc_locator_clear_rejected(lcsas_disc_locator *l)
{
    l->n_rejected = 0;
    l->n_rejected_labels = 0;
    l->n_damaged = 0;
}

/* #1134: ENTER at the prompt: the copies that could not be read are
 * tried again (the disc may have been reseated). */
static void
forget_unreadable(lcsas_disc_locator *l)
{
    size_t i, kept = 0;
    for (i = 0; i < l->n_rejected; i++) {
        if (l->rejected_unreadable[i]) continue;
        if (kept != i) strcpy(l->rejected[kept], l->rejected[i]);
        l->rejected_unreadable[kept++] = 0;
    }
    l->n_rejected = kept;
}

/*
 * Try a single search candidate, skipping anything on the meta disc.
 * Returns 1 on hit (with out_path populated), 0 otherwise.
 */
static int
try_with_meta(lcsas_disc_locator *l, const char *p, const char *hex,
              char *out_path, size_t cap)
{
    int meta_live;
    if (!p) return 0;
    meta_live = l->meta_disc && meta_disc_is_live(l->meta_disc);
    if (meta_live && path_under(p, l->meta_disc)) return 0;
    if (!try_one_path(p, hex, out_path, cap)) return 0;
    if (meta_live && path_under(out_path, l->meta_disc)) return 0;
    if (copy_rejected(l, out_path)) return 0;    /* #1072 */
    return 1;
}

/*
 * Copy one file (src → dst) using buffered I/O.  Returns 0 on
 * success, -1 on any error.  Best-effort: callers ignore the rc
 * because draining is opportunistic.
 *
 * The copy is written to "<dst>.part" and renamed to dst only once
 * every byte is read and written, and is on the disk.  A scratched
 * disc, a full drive or a killed run therefore never leaves a short
 * dst behind, which the cache would trust from then on (it is
 * searched first, and drains skip a dst that exists).  Nothing looks
 * for a ".part" name, and the next copy overwrites a stale one.
 *
 * With `want_hex` (a pack's 64-hex id, its file name), the bytes
 * copied must hash (SHA-256) to it: a pack read wrong off a scratched
 * disc is not kept, so it is read from the disc (or another copy of
 * it) instead of being served damaged from the cache for the rest of
 * the run.  Returns -2 then (the caller warns), -1 on other errors.
 *
 * FD LIFETIME: all file handles opened in this function are closed
 * before it returns.  Do not hold fds across a disc unmount.
 */
static int
copy_file(const char *src, const char *dst, const char *want_hex)
{
    FILE *in;
    FILE *out;
    char buf[64 * 1024];
    char part[4096 + sizeof ".part"];
    size_t n;
    int failed = 0;
    lcsas_sha256_ctx hash;
    int mismatch = 0;

    if (strlen(dst) >= 4096) return -1;
    sprintf(part, "%s.part", dst);
    in = fopen(src, "rb");
    if (!in) return -1;
    out = fopen(part, "wb");
    if (!out) { fclose(in); return -1; }
    lcsas_sha256_init(&hash);
    while ((n = fread(buf, 1, sizeof buf, in)) > 0) {
        if (want_hex) lcsas_sha256_update(&hash, buf, n);
        if (fwrite(buf, 1, n, out) != n) { failed = 1; break; }
    }
    if (ferror(in)) failed = 1;
    fclose(in);
    /* #1354: on the disk before it gets its name, or a power cut could
     * leave an empty or damaged pack under it. */
    if (fflush(out) != 0 || lcsas_flush_fd(fileno(out)) != 0) failed = 1;
    if (fclose(out) != 0) failed = 1;
    if (!failed && want_hex) {
        unsigned char got[32];
        char got_hex[65];
        lcsas_sha256_final(&hash, got);
        lcsas_hex_encode(got, 32, got_hex);
        got_hex[64] = '\0';
        if (strcmp(got_hex, want_hex) != 0) {
            failed = 1;
            mismatch = 1;
        }
    }
    if (failed) {
        unlink(part);
        return mismatch ? -2 : -1;
    }
#ifdef _WIN32
    /* Windows rename() does not replace an existing file. */
    (void)remove(dst);
#endif
    if (rename(part, dst) != 0) {
        unlink(part);
        return -1;
    }
    return 0;
}

/*
 * Fill *free_bytes and *total_bytes for the filesystem hosting `path`.
 * Returns 0 on success, -1 when the sizes cannot be read.
 */
static int
fs_space(const char *path, unsigned long long *free_bytes,
         unsigned long long *total_bytes)
{
#ifndef _WIN32
    struct statvfs vfs;
    if (!path || statvfs(path, &vfs) != 0) return -1;
    *free_bytes  = (unsigned long long)vfs.f_bavail * vfs.f_frsize;
    *total_bytes = (unsigned long long)vfs.f_blocks * vfs.f_frsize;
#else
    ULARGE_INTEGER avail, total;
    wchar_t *w = path ? lcsas_w_path(path) : NULL;   /* #619 */
    BOOL ok = w && GetDiskFreeSpaceExW(w, &avail, &total, NULL);
    free(w);
    if (!ok) return -1;
    *free_bytes  = (unsigned long long)avail.QuadPart;
    *total_bytes = (unsigned long long)total.QuadPart;
#endif
    return 0;
}

int
lcsas_drain_fits(unsigned long long free_bytes,
                 unsigned long long total_bytes,
                 unsigned long long need_bytes)
{
    unsigned long long margin = total_bytes / 20;          /* 5 % */
    if (margin > LCSAS_DRAIN_MARGIN_MAX) margin = LCSAS_DRAIN_MARGIN_MAX;
    if (need_bytes > free_bytes) return 0;
    return free_bytes - need_bytes >= margin;
}

/*
 * Progress of one drain.  Copying a whole disc can take many minutes,
 * so the reader is shown how far it has got: a run that prints nothing
 * for that long looks hung.
 */
struct drain_progress {
    const char        *name;   /* the disc's label, or its path */
    unsigned long long total;  /* bytes to copy: the cache lacks them */
    unsigned long long other;  /* the same, of other sets' packs (#1219) */
    unsigned long long done;   /* bytes copied so far */
    unsigned long long next;   /* print a line when done reaches this */
    unsigned long long step;
};

#define DRAIN_MIB             (1024ULL * 1024ULL)
/* Sizes said to a person: MB of 1000000 bytes, as on a disc's box and in
 * the scripts (#1227). */
#define DRAIN_MB              1000000ULL
#define DRAIN_MB_CEIL(bytes)  (((bytes) + DRAIN_MB - 1) / DRAIN_MB)
/* A line every 1/20 of the copy, but no more often than every 16 MiB
 * (about 5 s from a CD) and no less often than every 256 MiB (about
 * 30 s from a BD). */
#define DRAIN_STEP_MIN        (16ULL * DRAIN_MIB)
#define DRAIN_STEP_MAX        (256ULL * DRAIN_MIB)

static void
drain_tick(struct drain_progress *pg, unsigned long long bytes)
{
    pg->done += bytes;
    if (pg->done < pg->next || pg->done >= pg->total) return;
    fprintf(stderr,
            "[lcsas-restore] copying disc %s to the cache: "
            "%llu of %llu MB\n",
            pg->name, pg->done / DRAIN_MB, DRAIN_MB_CEIL(pg->total));
    while (pg->next <= pg->done) pg->next += pg->step;
}

/* A restic pack file's name: 64 lowercase hex digits, the SHA-256 of
 * its contents. */
static int
is_pack_name(const char *name)
{
    size_t i;
    for (i = 0; i < 64; i++) {
        char c = name[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return 0;
    }
    return name[64] == '\0';
}

/* #1219: is the pack file `name` one the backup set being restored
 * needs?  With no index (unit tests) every pack is. */
static int
is_set_pack(lcsas_disc_locator *l, const char *name)
{
    unsigned char id[LCSAS_BLOB_ID_LEN];
    size_t n = list_index_packs(l);
    if (n == 0) return 1;
    return is_pack_name(name)
        && lcsas_hex_decode(name, LCSAS_BLOB_ID_LEN, id) == 0
        && bsearch(id, l->index_packs, n, sizeof *l->index_packs,
                   pack_id_cmp) != NULL;
}

/* What drain_walk does with the packs it finds. */
#define DRAIN_COUNT  0   /* add up their sizes */
#define DRAIN_ALL    1   /* copy them */
#define DRAIN_SET    2   /* copy the packs of the backup set only */

/*
 * Walk every pack file under `data_dir` (<root>/data/<XX>/<hex>) that
 * the cache does not have yet.  DRAIN_COUNT: only add up their sizes,
 * into pg->total (the backup set's) and pg->other (other sets');
 * DRAIN_ALL and DRAIN_SET: copy them into the cache, mirroring
 * the two-level layout.  Returns the number of packs copied.
 *
 * FD LIFETIME: all file handles opened in this function are closed
 * before it returns.  Do not hold fds across a disc unmount.
 */
static int
drain_walk(lcsas_disc_locator *l, const char *data_dir,
           struct drain_progress *pg, int copy)
{
    char prefix_dir[4096];
    char src[4096], dst[4096], cache_prefix[4096];
    DIR *d_root, *d_pref;
    struct dirent *e_root, *e_pref;
    struct stat st;
    int rc;
    int packs_copied = 0;
    int chunk_limit = l->drain_chunk_packs;
    int limit_reached = 0;

    l->drain_walks++;
    d_root = opendir(data_dir);
    if (!d_root) return 0;
    while (!limit_reached && (e_root = readdir(d_root)) != NULL) {
        if (e_root->d_name[0] == '.') continue;
        rc = snprintf(prefix_dir, sizeof prefix_dir,
                      "%s/%s", data_dir, e_root->d_name);
        if (rc <= 0 || (size_t)rc >= sizeof prefix_dir) {
            fprintf(stderr, "[lcsas-restore] path too long (>%lu bytes), skipping\n",
                    (unsigned long)sizeof prefix_dir);
            continue;
        }
        if (stat(prefix_dir, &st) != 0 || !S_ISDIR(st.st_mode)) continue;

        rc = snprintf(cache_prefix, sizeof cache_prefix,
                      "%s/data/%s", l->cache_dir, e_root->d_name);
        if (rc <= 0 || (size_t)rc >= sizeof cache_prefix) {
            fprintf(stderr, "[lcsas-restore] path too long (>%lu bytes), skipping\n",
                    (unsigned long)sizeof cache_prefix);
            continue;
        }
        if (copy != DRAIN_COUNT && lcsas_mkdir_p(cache_prefix) != 0) continue;

        d_pref = opendir(prefix_dir);
        if (!d_pref) continue;
        while ((e_pref = readdir(d_pref)) != NULL) {
            if (e_pref->d_name[0] == '.') continue;
            rc = snprintf(src, sizeof src, "%s/%s",
                          prefix_dir, e_pref->d_name);
            if (rc <= 0 || (size_t)rc >= sizeof src) {
                fprintf(stderr, "[lcsas-restore] path too long (>%lu bytes), skipping\n",
                        (unsigned long)sizeof src);
                continue;
            }
            rc = snprintf(dst, sizeof dst, "%s/%s",
                          cache_prefix, e_pref->d_name);
            if (rc <= 0 || (size_t)rc >= sizeof dst) {
                fprintf(stderr, "[lcsas-restore] path too long (>%lu bytes), skipping\n",
                        (unsigned long)sizeof dst);
                continue;
            }
            /* Skip if already cached (#1354: and not a bad copy). */
            if (stat(dst, &st) == 0 && !is_bad_copy(l, dst)) continue;
            if (stat(src, &st) != 0 || !S_ISREG(st.st_mode)) continue;
            if (copy == DRAIN_COUNT) {
                if (is_set_pack(l, e_pref->d_name))
                    pg->total += (unsigned long long)st.st_size;
                else
                    pg->other += (unsigned long long)st.st_size;
                continue;
            }
            if (copy == DRAIN_SET && !is_set_pack(l, e_pref->d_name))
                continue;
            rc = copy_file(src, dst,
                           is_pack_name(e_pref->d_name)
                               ? e_pref->d_name : NULL);
            if (rc == -2 && !l->pack_mismatch_warned) {
                fprintf(stderr,
                        "[lcsas-restore] WARNING: pack %.16s... was not "
                        "read correctly from %s (its contents do not match "
                        "its name); it is not kept in the cache and is "
                        "read from a disc when it is needed.\n",
                        e_pref->d_name, src);
                l->pack_mismatch_warned = 1;
            }
            if (rc == 0) {
                packs_copied++;
                drain_tick(pg, (unsigned long long)st.st_size);
                if (chunk_limit > 0 && packs_copied >= chunk_limit) {
                    limit_reached = 1;
                    break;
                }
            }
        }
        closedir(d_pref);
    }
    closedir(d_root);
    return packs_copied;
}

/*
 * Drain (a copy of) the pack files under `<root>/data/` into the
 * locator's cache_dir, mirroring the two-level layout
 * `data/<XX>/<hex>`: the ones the backup set needs, and the disc's
 * other packs too when there is room to spare (#1219).  Skips files that already exist in the cache
 * (so re-drains are cheap), and prints nothing when the cache already
 * has them all.
 *
 * This is opportunistic: errors mid-drain stop the drain for that
 * disc but don't fail the locate.  Returns at once without a cache.
 *
 * Issue #786: a disc that does not fit in the cache, or whose copy
 * stopped partway (a pack that would not read), is remembered and not
 * walked again: its packs are read from the disc itself.
 * Without that, every blob looked up on such a disc walked the whole
 * disc again, one directory walk per blob on an optical drive.  A disc
 * whose copy stopped partway gets one more try each time it is put in,
 * or ENTER is pressed (#1354: it was taken out too early, or cleaned).
 */
static void
drain_disc(lcsas_disc_locator *l, const char *root)
{
    char data_dir[4096];
    char name[128];
    struct drain_progress pg;
    struct lcsas_disc_memo id;
    int copied;
    int rc;
    int mode;

    if (!l->cache_dir || !root) return;
    /* If `root` IS the cache (or under it), nothing to drain. */
    if (path_under(root, l->cache_dir)) return;

    rc = snprintf(data_dir, sizeof data_dir, "%s/data", root);
    if (rc <= 0 || (size_t)rc >= sizeof data_dir) return;
    if (memo_identity(data_dir, root, &id) != 0) return;
    id.verdict = SKIP_FOR_GOOD;
    if (memo_find(l->drain_skips, l->n_drain_skips, root, &id)) return;

    /* #950: a disc whose catalog does not know the backup set is
     * another archive's: none of its packs belong in the cache.  #1043:
     * nor do an older disc's of this archive, from before the set was
     * added.  A disc with no catalog, or one that cannot be read, is
     * copied as ever. */
    {
        char cat[4096 + sizeof "/catalog.db"];
        int v;
        sprintf(cat, "%s/catalog.db", root);
        v = consider_catalog(l, root, cat);
        if (v == CAT_FOREIGN || v == CAT_OLDER) {
            disc_name(root, name, sizeof name);
            if (v == CAT_OLDER)
                fprintf(stderr,
                        "[lcsas-restore] disc %s is an older disc of this "
                        "archive (from before backup set %s was added); "
                        "not copying it to the cache.\n", name, l->repo_id);
            else
                fprintf(stderr,
                        "[lcsas-restore] disc %s belongs to another archive "
                        "(its catalog does not know backup set %s); not "
                        "copying it to the cache.\n", name, l->repo_id);
            memo_add(&l->drain_skips, &l->n_drain_skips, root, &id);
            return;
        }
    }

    /* First add up what is left to copy, so the progress lines can
     * say how much there is. */
    memset(&pg, 0, sizeof pg);
    (void)drain_walk(l, data_dir, &pg, DRAIN_COUNT);
    if (pg.total == 0 && pg.other == 0) return;
    disc_name(root, name, sizeof name);

    /* Copy the disc only when the cache's drive has room for it plus
     * a margin (5 % of the drive, at most 1 GiB), so the copy can
     * never fill the drive and abort the restore mid-flight.  The
     * test is in bytes, not a percentage: a large drive that is 92 %
     * full still has room for many discs (#634).  Unknown sizes:
     * assume there is room.  One-line warning.
     *
     * #1219: the scripts' space check counts the backup set twice, for
     * the cache and for the restored files.  The disc's other packs (of
     * other backup sets, for "Restore another backup set?") are copied
     * only when as much stays free after them; they filled the drive
     * and ended the restore.  The disc is not given up for the run when
     * they are left out: the set's own packs are all copied. */
    {
        unsigned long long free_b, total_b;
        int known = fs_space(l->cache_dir, &free_b, &total_b) == 0;
        mode = DRAIN_ALL;
        if (pg.other > 0 && known
                && !lcsas_drain_fits(free_b, total_b,
                                     pg.total + pg.other
                                     + 2 * l->index_bytes)) {
            static int told = 0;
            mode = DRAIN_SET;
            if (!told) {
                fprintf(stderr,
                        "[lcsas-restore] the cache at %s has no room to "
                        "spare for the other backup sets on the discs, so "
                        "their data is not copied.  Restoring one of them "
                        "later asks for its discs again.\n",
                        l->cache_dir);
                told = 1;
            }
            if (pg.total == 0) return;
        }
        if (mode == DRAIN_ALL) pg.total += pg.other;
        if (known && !lcsas_drain_fits(free_b, total_b, pg.total)) {
            static int warned = 0;
            if (!warned) {
                fprintf(stderr,
                        "[lcsas-restore] WARNING: the cache at %s has "
                        "%llu MB free, too little to copy disc %s "
                        "(%llu MB) and keep some to spare; not copying "
                        "discs that do not fit, so they may be asked "
                        "for again.  Set LCSAS_PACK_CACHE_DIR to a "
                        "folder on a roomier drive.\n",
                        l->cache_dir, free_b / DRAIN_MB, name,
                        DRAIN_MB_CEIL(pg.total));
                warned = 1;
            }
            memo_add(&l->drain_skips, &l->n_drain_skips, root, &id);
            return;
        }
    }
    pg.name = name;
    pg.step = pg.total / 20;
    if (pg.step < DRAIN_STEP_MIN) pg.step = DRAIN_STEP_MIN;
    if (pg.step > DRAIN_STEP_MAX) pg.step = DRAIN_STEP_MAX;
    pg.next = pg.step;

    if (!l->cache_said) {
        /* The Python reader's words too. */
        fprintf(stderr,
                "[lcsas-restore] the data on each disc is copied to a folder "
                "on this computer first, so that no disc has to go back in: "
                "%s\n", l->cache_dir);
        l->cache_said = 1;
    }
    fprintf(stderr,
            "[lcsas-restore] copying disc %s to the cache: %llu MB.  "
            "From a disc this can take several minutes.\n",
            name, DRAIN_MB_CEIL(pg.total));
    copied = drain_walk(l, data_dir, &pg, mode);
    fprintf(stderr,
            "[lcsas-restore] copied %llu of %llu MB from disc %s to "
            "the cache.\n",
            DRAIN_MB_CEIL(pg.done), DRAIN_MB_CEIL(pg.total), name);
    /* Stopped partway, and not because of the chunk limit: do not try
     * again (#786) before the disc is put in again or the reader presses
     * ENTER (#1354). */
    if (pg.done < pg.total
            && !(l->drain_chunk_packs > 0 && copied >= l->drain_chunk_packs)) {
        id.verdict = SKIP_PARTIAL;
        memo_add(&l->drain_skips, &l->n_drain_skips, root, &id);
    }
}

static int
scan_paths(lcsas_disc_locator *l, const char *hex,
           char *out_path, size_t cap)
{
    size_t i;
    /* Try the local cache first (fast path; never triggers a drain). */
    if (l->cache_dir
            && try_with_meta(l, l->cache_dir, hex, out_path, cap)) {
        return 1;
    }
    for (i = 0; i < l->n_paths; i++) {
        if (try_with_meta(l, l->search_paths[i], hex, out_path, cap)) {
            drain_disc(l, l->search_paths[i]);
            return 1;
        }
    }
    for (i = 0; i < l->n_discovered; i++) {
        if (try_with_meta(l, l->discovered_paths[i], hex, out_path, cap)) {
            drain_disc(l, l->discovered_paths[i]);
            return 1;
        }
    }
    return 0;
}

/*
 * Is the prompt polling for new discs while it waits (#455)?  Needs
 * auto-detect on, a positive interval, and a prompt stream backed by a
 * descriptor select() can take.  Never on Windows (see disc_locator.h).
 */
static int
auto_detect_active(const lcsas_disc_locator *l)
{
#ifndef _WIN32
    int fd;
    if (!l->auto_mount || l->poll_ms <= 0 || l->prompt_in == NULL)
        return 0;
    fd = fileno(l->prompt_in);
    return fd >= 0 && fd < FD_SETSIZE;
#else
    (void)l;
    return 0;
#endif
}

/* #1008: 1 when `path` is a folder now (a disc taken out is not). */
static int
is_dir(const char *path)
{
    struct stat st;
    return stat(path, &st) == 0 && S_ISDIR(st.st_mode);
}

/*
 * #1008: the line after a wrong disc: "(still not found -- the disc in
 * the drive is LABEL; check ...)", naming each disc the box lists
 * under "Currently searching" by the label in its volume_info.json
 * (the META disc has none).  With none, the line names no disc.
 * #1354: a disc the box asks for is the right one, but the pack `hex`
 * cannot be read from it (a damaged folder, say): the line says that,
 * not to check the label.  The Python reader prints the same
 * (_still_not_found).
 */
static void
print_still_not_found(lcsas_disc_locator *l, const char *hex)
{
    FILE *o = l->prompt_out;
    lcsas_catalog_volume vols[8];
    int all_skipped;
    int n_vols = offered_discs(l, hex, vols, &all_skipped);
    int j;
    size_t i;
    size_t n = l->n_paths + l->n_discovered;
    int named = 0;
    int pass;

    /* Pass 0 counts, pass 1 prints. */
    for (pass = 0; pass < 2; pass++) {
        int k = 0;
        if (pass == 1) {
            if (named == 0) {
                fputs("(still not found -- check the disc label and try "
                      "again)\n", o);
                return;
            }
            fputs(named == 1 ? "(still not found -- the disc in the drive is "
                             : "(still not found -- the discs in the drives "
                               "are ", o);
        }
        for (i = 0; i < n; i++) {
            const char *root = i < l->n_paths
                ? l->search_paths[i] : l->discovered_paths[i - l->n_paths];
            char label[128];
            if (i >= l->n_paths && folder_of_a_disc(l, root)) continue;
            if (!is_dir(root) || !root_label(root, label, sizeof label))
                continue;
            for (j = 0; j < n_vols; j++) {
                if (strcmp(vols[j].label, label) != 0) continue;
                fprintf(o, "(still not found -- disc %s is in the drive, "
                        "but the data of this file cannot be read from it: "
                        "clean the disc and press ENTER, try another disc "
                        "that has it, or type 's')\n", label);
                return;
            }
            if (pass == 0) {
                named++;
            } else {
                fprintf(o, "%s%s", k ? ", " : "", label);
                k++;
            }
        }
    }
    fputs(named == 1 ? "; check the disc label and try again)\n"
                     : "; check the disc labels and try again)\n", o);
}

/*
 * Render one search-path candidate into the prompt's "Currently
 * searching:" block, truncating with a "..." prefix when too long.
 */
static void
print_search_path(FILE *o, const char *p)
{
    char buf[64];
    size_t len = strlen(p);
    if (len > 54) {
        snprintf(buf, sizeof buf, "...%s", p + len - 51);
    } else {
        snprintf(buf, sizeof buf, "%s", p);
    }
    fprintf(o, "|   %-54s |\n", buf);
}

/*
 * The prompt's lines for a catalog lookup that failed.  Blame a newer
 * LCSAS only for schema skew (#543).  A WAL catalog on read-only media,
 * or a damaged copy, used to get that wording too, sending the heir
 * after a newer meta disc when theirs was the right one.
 */
static void
print_catalog_error(FILE *o, lcsas_catalog *cat)
{
    if (lcsas_catalog_error_is_skew(cat)) {
        fputs("| (catalog could not be queried -- likely written by a     |\n", o);
        fputs("|  newer LCSAS; disc-swap hints unavailable. Insert discs  |\n", o);
        fputs("|  one at a time when prompted, or use the restore tools   |\n", o);
        fputs("|  from the NEWEST META disc you have.)                    |\n", o);
    } else {
        fputs("| (catalog could not be read, so no disc-swap hints.       |\n", o);
        fprintf(o, "|  Reason: %-47.47s |\n", lcsas_catalog_errmsg(cat));
        fputs("|  Insert discs one at a time when prompted.)              |\n", o);
    }
}

/*
 * Print an interactive prompt naming the missing pack, using the
 * catalog (if any) to suggest a volume label.
 */
/* #949: 1 when the reader answered 's' for disc `label` this run. */
static int
label_skipped(const lcsas_disc_locator *l, const char *label)
{
    size_t i;
    for (i = 0; i < l->n_skipped; i++) {
        if (strcmp(l->skipped_labels[i], label) == 0) return 1;
    }
    return 0;
}

/*
 * #949: the discs a pack is on, per the catalog in use, without the
 * ones the reader skipped.  Returns how many are left (copied to
 * `vols`), or -1 when the catalog names no disc for it (none in use,
 * the pack unknown or on no volume, or a query error).  `*all_skipped`
 * is 1 when it names discs and every one of them was skipped.
 */
static int
offered_discs(lcsas_disc_locator *l, const char *hex,
              lcsas_catalog_volume vols[8], int *all_skipped)
{
    lcsas_catalog *cat = effective_catalog(l);
    lcsas_catalog_pack pk;
    int n;
    int i;
    int kept = 0;

    *all_skipped = 0;
    if (!cat || lcsas_catalog_find_pack(cat, hex, &pk) != 0) return -1;
    n = lcsas_catalog_volumes_for_pack(cat, pk.pack_id, vols, 8);
    if (n <= 0) return -1;
    for (i = 0; i < n; i++) {
        /* #1072: nor a disc whose copy failed for this blob. */
        if (!label_skipped(l, vols[i].label)
                && !label_rejected(l, vols[i].label))
            vols[kept++] = vols[i];
    }
    *all_skipped = kept == 0;
    return kept;
}

/*
 * #966: 1 when `path` is a folder straight under a mount folder that
 * is itself a disc (it has data/): a folder of that disc (data,
 * metadata, ...), not a disc.  It is still searched, as every folder
 * under a mount folder is (a "data" folder there may be another
 * disc's neighbour, not a disc's own), but the box does not list it.
 */
static int
folder_of_a_disc(const lcsas_disc_locator *l, const char *path)
{
    size_t i;
    for (i = 0; i < l->n_mount_parents; i++) {
        const char *p = l->mount_parents[i];
        size_t n = p ? strlen(p) : 0;
        char data[4096];
        struct stat st;
        int rc;
        if (n == 0 || strncmp(path, p, n) != 0 || path[n] != '/'
                || strchr(path + n + 1, '/') != NULL)
            continue;
        rc = snprintf(data, sizeof data, "%s/data", p);
        if (rc > 0 && (size_t)rc < sizeof data && stat(data, &st) == 0
                && S_ISDIR(st.st_mode))
            return 1;
    }
    return 0;
}

/* #1227: 1 when a disc in a drive has the pack asked for, but its copy
 * could not be read (the set-aside list is this blob's, so this
 * pack's; a copy in the cache or the repository is on no disc). */
static int
disc_copy_unreadable(const lcsas_disc_locator *l)
{
    size_t i, k;
    size_t n = l->n_paths + l->n_discovered;
    for (i = 0; i < l->n_rejected; i++) {
        for (k = 0; k < n && l->rejected_unreadable[i]; k++) {
            const char *root = k < l->n_paths
                ? l->search_paths[k] : l->discovered_paths[k - l->n_paths];
            if (inside_root(l->rejected[i], root)) return 1;
        }
    }
    return 0;
}

static void
print_prompt(lcsas_disc_locator *l, const char *hex, int names_discs)
{
    FILE *o = l->prompt_out;
    lcsas_catalog *cat = effective_catalog(l);
    size_t i;
    int listed;
    const char *image;

    fputc('\n', o);
    fputs("+----------------------------------------------------------+\n", o);
    /* #1008: no pack id on the heir's screen.  "is required for the
     * next file" is what the test harnesses look for. */
    fputs("| A disc is required for the next file.                    |\n", o);
    /* The Python reader's words (_print_swap_prompt). */
    if (disc_copy_unreadable(l)) {
        fputs("| A disc in the drive has it, but it could not be read.    |\n", o);
        fputs("| Take it out, clean it, put it back and press ENTER, or   |\n", o);
        fputs("| insert another disc that has it.                         |\n", o);
    }

    if (cat) {
        lcsas_catalog_pack pk;
        int fr = lcsas_catalog_find_pack(cat, hex, &pk);
        if (fr == 0) {
            lcsas_catalog_volume vols[8];
            int n = lcsas_catalog_volumes_for_pack(
                        cat, pk.pack_id, vols, 8);
            if (n > 0) {
                fputs("| It is on any disc labelled:                              |\n", o);
                {
                    int j;
                    for (j = 0; j < n; j++) {
                        /* #949: not a disc the reader said is gone;
                         * #1072: nor one whose copy failed. */
                        if (!label_skipped(l, vols[j].label)
                                && !label_rejected(l, vols[j].label)) {
                            print_search_path(o, vols[j].label);
                        }
                    }
                }
            } else if (n == 0) {
                char newest[64];
                fputs("| (catalog has the pack, but lists no disc for it)         |\n", o);
                /* #957: a catalog lists only the discs burned before
                 * it, so the pack is on a newer one.  The Python
                 * reader's words (_print_swap_prompt). */
                if (lcsas_catalog_newest_label(cat, newest,
                                               sizeof newest) == 1) {
                    fputs("| It is on a disc newer than:                              |\n", o);
                    print_search_path(o, newest);
                    fputs("| Insert your newest data disc: its catalog names it.      |\n", o);
                }
            } else {
                fr = -1;
            }
        } else if (fr > 0) {
            /* Issue #657 — a pack the catalog has never seen was most
             * likely never burned (a snapshot newer than the discs).
             * The catalog in use may still be an older disc's, so keep
             * prompting, but say what to do if the newest disc was
             * already read. */
            fputs("| (catalog has no record of this pack ID)                  |\n", o);
            fputs("| If the NEWEST data disc has already been read, this pack |\n", o);
            fputs("| was never burned: the snapshot is newer than the discs.  |\n", o);
            /* #966: the option is --list-snapshots (both scripts take
             * it too); the Python reader's words. */
            fputs("| Type 'q', then list the snapshots (--list-snapshots)     |\n", o);
            fputs("| and restore an older one with --snapshot <id>.           |\n", o);
        }
        /* A query error.  Do NOT claim "no record": we never asked. */
        if (fr < 0) print_catalog_error(o, cat);
    } else {
        fputs("| (no disc catalog yet: insert your newest data disc)      |\n", o);
    }

    fputs("|                                                          |\n", o);
    fputs("| Currently searching:                                     |\n", o);
    listed = 0;
    for (i = 0; i < l->n_paths; i++) {
        /* #1008: not a disc taken out (its mount folder is gone). */
        if (!is_dir(l->search_paths[i])) continue;
        print_search_path(o, l->search_paths[i]);
        listed++;
    }
    for (i = 0; i < l->n_discovered; i++) {
        /* #966: not a disc's own folders (the Python reader lists
         * none either). */
        if (folder_of_a_disc(l, l->discovered_paths[i])) continue;
        if (!is_dir(l->discovered_paths[i])) continue;
        print_search_path(o, l->discovered_paths[i]);
        listed++;
    }
    if (listed == 0) print_search_path(o, "(no disc found)");

    fputs("|                                                          |\n", o);
    /* #1303: restore.sh sets it to 1 when the META disc is mounted from
     * an image file: it is in no drive, and an eject would take out the
     * data disc. */
    image = getenv("LCSAS_META_IMAGE");
    if (l->meta_disc && meta_disc_is_live(l->meta_disc)
            && !(image && strcmp(image, "1") == 0)) {
        fputs("| Single-drive restore: if your machine has only ONE       |\n", o);
        fputs("| optical drive, eject the META disc first, then           |\n", o);
        fputs("| insert the disc named above into the SAME drive.         |\n", o);
        fputs("|                                                          |\n", o);
    }
    fputs("| Insert the right disc and press ENTER to retry.          |\n", o);
    /* #949: the third answer.  Naming discs, 's' skips those discs;
     * naming none, it stops all disc questions. */
    if (names_discs) {
        fputs("| If you do not have it: type 's' then ENTER.  The files   |\n", o);
        fputs("| that need it are skipped and listed at the end.          |\n", o);
    } else {
        fputs("| If you have no more discs: type 's' then ENTER.  Files   |\n", o);
        fputs("| on discs not in a drive are skipped and listed at the    |\n", o);
        fputs("| end; no disc is asked for again.                         |\n", o);
    }
    fputs("| Type 'q' then ENTER to stop for now.                     |\n", o);
    if (auto_detect_active(l)) {
        fputs("| (A disc that mounts by itself is found without ENTER.)   |\n", o);
    }
    fputs("+----------------------------------------------------------+\n", o);
    fputs("> ", o);
    fflush(o);
    l->mid_prompt_line = 1;
}

/*
 * Next byte of the heir's answer.  With fd >= 0 (the auto-detect
 * path) read(2) the descriptor directly: select() can't see bytes
 * already sitting in a FILE buffer, so mixing the two would strand
 * typed-ahead input -- a buffered 'q' would sit unseen while the poll
 * waited on an empty pipe.  fd < 0 reads through stdio as before.
 */
static int
next_answer_char(lcsas_disc_locator *l, int fd)
{
#ifndef _WIN32
    if (fd >= 0) {
        unsigned char ch;
        ssize_t n;
        do {
            n = read(fd, &ch, 1);
        } while (n < 0 && errno == EINTR);
        return n == 1 ? (int)ch : EOF;
    }
#else
    (void)fd;
#endif
    return fgetc(l->prompt_in);
}

/* #949: read_response()'s answer 's' ("I do not have this disc"). */
#define ANSWER_SKIP 2

/*
 * Read one line of the heir's answer (see next_answer_char for
 * `fd`).  Returns 0 if the heir pressed Enter, ANSWER_SKIP if they
 * typed 's'/'S' (#949), -1 if they typed 'q'/'Q' to abort, or -1 on
 * EOF.  #1219: the answer is the line's first character that is not
 * blank (tier 3: _disc_search.py).
 */
static int
read_response(lcsas_disc_locator *l, int fd)
{
    int c;
    int answer = 0;
    l->mid_prompt_line = 0;   /* the answer's newline ends the line */
    if (l->prompt_in == NULL) return -1;
    do {
        c = next_answer_char(l, fd);
    } while (c == ' ' || c == '\t');
    if (c == EOF) return -1;
    if (c == 'q' || c == 'Q') answer = -1;
    if (c == 's' || c == 'S') answer = ANSWER_SKIP;
    /* Consume the rest of the line. */
    while (c != EOF && c != '\n') {
        c = next_answer_char(l, fd);
    }
    return answer;
}

/*
 * Wait for the heir's answer to the prompt.  With auto-detect on
 * (#455), re-scan for the missing pack every poll_ms while waiting, so
 * a disc the OS mounts by itself resumes the restore with no ENTER.
 * Returns 1 if a re-scan found the pack (out_path filled), otherwise
 * read_response()'s 0 (ENTER), ANSWER_SKIP ('s') or -1 ('q' / EOF).
 */
static int
wait_for_answer_or_disc(lcsas_disc_locator *l, const char *hex,
                        char *out_path, size_t out_path_cap)
{
#ifndef _WIN32
    int fd;
    int announced;

    if (!auto_detect_active(l)) return read_response(l, -1);
    fd = fileno(l->prompt_in);
    for (;;) {
        fd_set rfds;
        struct timeval tv;
        int n;

        FD_ZERO(&rfds);
        FD_SET(fd, &rfds);
        tv.tv_sec  = l->poll_ms / 1000;
        tv.tv_usec = (l->poll_ms % 1000) * 1000;
        n = select(fd + 1, &rfds, NULL, NULL, &tv);
        if (n > 0) return read_response(l, fd);
        if (n < 0 && errno != EINTR) {
            /* Not a select()able descriptor after all.  Stop polling
             * for the rest of the run and block on the answer as
             * before; nothing has gone through stdio's buffer yet, so
             * switching to it loses no input. */
            l->auto_mount = 0;
            return read_response(l, -1);
        }
        announced = refresh_discovered(l);
        if (scan_paths(l, hex, out_path, out_path_cap)) return 1;
        if (announced) {
            /* A disc went in, but not the one with this pack.  Say so,
             * and put the "> " back under the line just printed. */
            print_still_not_found(l, hex);
            fputs("> ", l->prompt_out);
            fflush(l->prompt_out);
            l->mid_prompt_line = 1;
        }
    }
#else
    (void)hex; (void)out_path; (void)out_path_cap;
    return read_response(l, -1);
#endif
}

int
lcsas_disc_locate_pack(lcsas_disc_locator *l,
                       const unsigned char pack_id[32],
                       char *out_path, size_t out_path_cap)
{
    char hex[65];

    lcsas_hex_encode(pack_id, 32, hex);
    hex[64] = '\0';
    l->last_miss_skipped = 0;

    /* Fast path: scan all known search paths once (with whatever
     * discoveries are already cached from a prior call). */
    if (scan_paths(l, hex, out_path, out_path_cap)) return 0;

    /* Discover any newly-mounted discs before giving up.  Also
     * re-picks the freshest catalog -- if the heir inserted the
     * right disc just before the first read, we may find the pack
     * without ever prompting.  On Windows the optical drives are
     * always looked at, mount parents or not. */
    if (l->n_mount_parents > 0 || DRIVE_ROOTS) {
        refresh_discovered(l);
        if (scan_paths(l, hex, out_path, out_path_cap)) return 0;
    }

    /* #1072: a copy failed for this blob and no other is in a drive.
     * No skip is counted: the caller says the pack is damaged. */
    if (l->n_damaged > 0 && (l->stop_asking || !l->interactive))
        return -1;
    if (l->stop_asking) {
        /* #1008: counted at the end of the restore, not printed. */
        l->skipped_misses++;
        l->last_miss_skipped = 1;
        return -1;
    }
    /* #1046: the caller (lcsas_repo_read_blob) says "pack not found";
     * saying it here too printed it twice per item. */
    if (!l->interactive) return -1;

    /* Before we block on the heir's input, make sure the process is not
     * holding the meta disc captive via its current working directory.
     * If cwd is anywhere under meta_disc, drop to "/" so the heir can
     * eject.  On Windows "/" is the root of the CURRENT drive, the meta
     * disc itself, so go to the system drive's root instead. */
    if (l->meta_disc) {
        char cwd[4096];
        /* On Windows getcwd and chdir are the UTF-8 shims (#619). */
        const char *gcwd = getcwd(cwd, sizeof cwd);
        if (gcwd && path_under(cwd, l->meta_disc)) {
#ifdef _WIN32
            const char *sys = getenv("SystemDrive");
            char sysroot[8];
            if (!sys || strlen(sys) != 2 || sys[1] != ':') sys = "C:";
            sprintf(sysroot, "%s\\", sys);
            if (chdir(sysroot) != 0) {
                /* Best effort -- fall through and prompt anyway. */
            }
#else
            if (chdir("/") != 0) {
                /* Best effort -- fall through and prompt anyway. */
            }
#endif
        }
    }

    /* Interactive: prompt-and-retry loop.  Prompt with whatever
     * discoveries are already current; after Enter, refresh to catch
     * a disc the heir mounted between prompt and keypress.  The
     * freshest catalog is re-picked at each refresh so pack->label
     * hints stay accurate after a disc swap.  With auto-detect on,
     * the same refresh also runs every poll_ms while waiting. */
    for (;;) {
        int answer;
        lcsas_catalog_volume vols[8];
        int all_skipped;
        int n_vols = offered_discs(l, hex, vols, &all_skipped);

        /* #1072: a copy failed for this blob.  Ask for another disc
         * only when the catalog names one (not one whose copy failed,
         * nor one skipped); otherwise the pack is damaged, as before. */
        if (l->n_damaged > 0 && n_vols <= 0) return -1;
        /* #949: every disc that holds the pack was skipped: not found
         * at once, as in a run with no terminal. */
        if (all_skipped) {
            /* #1008: counted at the end of the restore, not printed. */
            l->skipped_misses++;
            l->last_miss_skipped = 1;
            return -1;
        }
        l->misses++;
        print_prompt(l, hex, n_vols > 0);
        answer = wait_for_answer_or_disc(l, hex, out_path, out_path_cap);
        if (answer == ANSWER_SKIP) {
            int j;
            begin_line(l);
            l->skipped_misses++;
            l->last_miss_skipped = 1;
            if (n_vols <= 0) {
                l->stop_asking = 1;
                fprintf(l->prompt_out,
                        "[lcsas-restore] no disc is asked for again; files "
                        "on discs not in a drive are listed at the end.\n");
                return -1;
            }
            for (j = 0; j < n_vols; j++) {
                if (l->n_skipped < LCSAS_SKIPPED_MAX) {
                    strcpy(l->skipped_labels[l->n_skipped++], vols[j].label);
                }
                fprintf(l->prompt_out,
                        "[lcsas-restore] skipping disc %s; the files that "
                        "need it are listed at the end.\n", vols[j].label);
            }
            return -1;
        }
        if (answer < 0) {
            /* #1008: main() says the restore stopped, and the script
             * how to carry on; a blank line sets that apart (and ends
             * the "> " line when the input ended there). */
            fputc('\n', l->prompt_out);
            l->reader_quit = 1;
            return -1;
        }
        if (answer > 0) {
            begin_line(l);
            fputs("[lcsas-restore] new disc detected -- no ENTER needed.\n"
                  "[lcsas-restore] found the disc; continuing.\n",
                  l->prompt_out);
            return 0;
        }
        forget_unreadable(l);    /* #1134 */
        forget_partial(l, NULL); /* #1354 */
        refresh_discovered(l);
        if (scan_paths(l, hex, out_path, out_path_cap)) {
            fputs("[lcsas-restore] found the disc; continuing.\n",
                  l->prompt_out);
            return 0;
        }
        print_still_not_found(l, hex);
    }
}

int
lcsas_disc_locator_names_disc(lcsas_disc_locator *l,
                              const unsigned char pack_id[32])
{
    lcsas_catalog_volume vols[8];
    int all_skipped;
    char hex[65];

    lcsas_hex_encode(pack_id, 32, hex);
    hex[64] = '\0';
    return offered_discs(l, hex, vols, &all_skipped) >= 0;
}
