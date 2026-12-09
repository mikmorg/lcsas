/*
 * catalog.c -- SQLite catalog reader.
 *
 * Wraps the vendored SQLite amalgamation (vendored/sqlite/sqlite3.h).
 * Read-only access: never opens a catalog for writing.
 *
 * Queries only the frozen tier-1 surface (TIER1_FROZEN_SURFACE in
 * src/lcsas/db/schema.py), which every schema version since 5 keeps;
 * catalogs written today are newer than that.  See
 * LCSAS_TIER1_SCHEMA_MAX below and docs/FORMAT.txt.
 */
#include "catalog.h"
#include "../../vendored/sqlite/sqlite3.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/*
 * Highest schema version whose query surface this binary understands.
 * The frozen v5 surface is enumerated in src/lcsas/db/schema.py
 * ("TIER-1 FROZEN SURFACE") and pinned by
 * tests/unit/test_schema_v5_columns_frozen.py.  A catalog whose version
 * exceeds this may have renamed/dropped a column tier-1 queries; we warn
 * once and surface query errors as errors (not misses) so the heir is
 * told to prefer the tools on the newest meta disc.
 */
#define LCSAS_TIER1_SCHEMA_MAX 5

struct lcsas_catalog {
    sqlite3 *db;
    int schema_version;   /* cached at open; -1 if unreadable */
    int skew_warned;      /* emit the newer-schema warning at most once */
};

/* The longest catalog path opened: the locator's own paths are 4 KiB. */
#define CATALOG_PATH_MAX 4096

/*
 * Write into `u` (CATALOG_URI_MAX bytes) a "file:" URI for `path` with
 * ?immutable=1.  '%', '?' and '#' would escape or end the path inside a
 * URI, so they are percent-encoded.  An absolute path gets an empty
 * authority ("file://" + "/abs"), so a leading "//" can't be read as a
 * host.  -1 when the path is longer than CATALOG_PATH_MAX.
 */
#define CATALOG_URI_MAX (7 + 3 * CATALOG_PATH_MAX + sizeof "?immutable=1")
static int
immutable_uri(const char *path, char *u)
{
    static const char hexd[] = "0123456789ABCDEF";
    static const char query[] = "?immutable=1";
    size_t n = strlen(path);
    size_t i;
    size_t j;

    if (n > CATALOG_PATH_MAX) return -1;
    strcpy(u, path[0] == '/' ? "file://" : "file:");
    j = strlen(u);
    for (i = 0; i < n; i++) {
        unsigned char ch = (unsigned char)path[i];
        if (ch == '%' || ch == '?' || ch == '#') {
            u[j++] = '%';
            u[j++] = hexd[ch >> 4];
            u[j++] = hexd[ch & 15];
        } else {
            u[j++] = (char)ch;
        }
    }
    memcpy(u + j, query, sizeof query);
    return 0;
}

/*
 * A catalog is always opened as immutable: no locks, no -shm, no -wal.
 * A disc never changes, and tier 1 reads only a disc's catalog or a
 * copy of one.  #543: a WAL-mode catalog on read-only media opened
 * plainly, but every query then failed ("unable to open database
 * file"): SQLite has to create the -shm and -wal files beside it, and
 * can't.  #967: on a disc copied to a folder, where it can, the plain
 * open left an empty -shm and -wal beside the copy.  A -wal beside a
 * copy is not read: a disc's catalog is whole in its main file.  The
 * Python readers open it the same way.
 */
lcsas_catalog *
lcsas_catalog_open(const char *path)
{
    lcsas_catalog *c;
    char uri[CATALOG_URI_MAX];
    int rc;

    if (immutable_uri(path, uri) != 0) {
        fprintf(stderr, "catalog open failed: the path is too long\n");
        return NULL;
    }
    c = (lcsas_catalog *)malloc(sizeof(*c));
    if (!c) return NULL;
    c->db = NULL;
    c->schema_version = -1;
    c->skew_warned = 0;
    rc = sqlite3_open_v2(uri, &c->db,
                         SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, NULL);
    if (rc != SQLITE_OK) {
        fprintf(stderr, "catalog open failed: %s\n",
                c->db ? sqlite3_errmsg(c->db) : "unknown");
        sqlite3_close(c->db);
        free(c);
        return NULL;
    }
    c->schema_version = lcsas_catalog_schema_version(c);
    return c;
}

/*
 * Emit the newer-schema warning to stderr at most once per catalog.
 * Called from the lookup paths so it fires only when disc-swap hints are
 * actually being consulted, not merely on open, and only when the
 * failure looks like skew: not for a catalog that can't be read (#543).
 */
static void
warn_schema_skew_once(lcsas_catalog *c)
{
    if (c->skew_warned) return;
    if (c->schema_version > LCSAS_TIER1_SCHEMA_MAX
            && lcsas_catalog_error_is_skew(c)) {
        fprintf(stderr,
            "[catalog] schema v%d is newer than this recovery binary "
            "(supports v%d). Disc-swap hints may be missing -- prefer the "
            "restore tools from the NEWEST META disc, or proceed "
            "and insert discs when prompted.\n",
            c->schema_version, LCSAS_TIER1_SCHEMA_MAX);
        c->skew_warned = 1;
    }
}

const char *
lcsas_catalog_errmsg(lcsas_catalog *c)
{
    return sqlite3_errmsg(c->db);
}

/*
 * Not from the schema version: catalogs written by the current LCSAS
 * are past LCSAS_TIER1_SCHEMA_MAX by design (later versions only add to
 * the frozen v5 surface), so a damaged one would count as skew too.  A
 * query naming a table or column the catalog lacks is what skew looks
 * like.
 */
int
lcsas_catalog_error_is_skew(lcsas_catalog *c)
{
    return strncmp(sqlite3_errmsg(c->db), "no such ", 8) == 0;
}

void
lcsas_catalog_close(lcsas_catalog *c)
{
    if (!c) return;
    if (c->db) sqlite3_close(c->db);
    free(c);
}

int
lcsas_catalog_check(lcsas_catalog *c)
{
    sqlite3_stmt *st = NULL;
    int ok = 0;

    if (c->schema_version < 0) return -1;
    if (sqlite3_prepare_v2(c->db, "PRAGMA quick_check", -1, &st,
                           NULL) != SQLITE_OK)
        return -1;
    if (sqlite3_step(st) == SQLITE_ROW) {
        const unsigned char *t = sqlite3_column_text(st, 0);
        ok = t != NULL && strcmp((const char *)t, "ok") == 0;
    }
    sqlite3_finalize(st);
    return ok ? 0 : -1;
}

int
lcsas_catalog_schema_version(lcsas_catalog *c)
{
    sqlite3_stmt *st = NULL;
    int rc;
    int version = -1;

    /* #961: the highest row is the catalog's version.  A master
     * migrated step by step keeps a row for each version it went
     * through, oldest first.  No row at all reads as NULL: no version. */
    rc = sqlite3_prepare_v2(c->db,
            "SELECT MAX(version) FROM schema_version", -1, &st, NULL);
    if (rc != SQLITE_OK) return -1;
    if (sqlite3_step(st) == SQLITE_ROW
            && sqlite3_column_type(st, 0) != SQLITE_NULL) {
        version = sqlite3_column_int(st, 0);
    }
    sqlite3_finalize(st);
    return version;
}

/*
 * The first column of the first row `sql` gives (with ?1 bound to
 * `text`), or `none` when it gives no row; -1 when it cannot be asked.
 */
static long long
query_int(lcsas_catalog *c, const char *sql, const char *text, long long none)
{
    sqlite3_stmt *st = NULL;
    long long v = -1;
    int rc;

    if (sqlite3_prepare_v2(c->db, sql, -1, &st, NULL) != SQLITE_OK)
        return -1;
    if (text) sqlite3_bind_text(st, 1, text, -1, SQLITE_STATIC);
    rc = sqlite3_step(st);
    if (rc == SQLITE_ROW) v = sqlite3_column_int64(st, 0);
    if (rc == SQLITE_DONE) v = none;
    sqlite3_finalize(st);
    return v;
}

int
lcsas_catalog_knows_repo(lcsas_catalog *c, const char *repo_id)
{
    return (int)query_int(c, "SELECT 1 FROM packs WHERE repo_id = ?1 LIMIT 1",
                          repo_id, 0);
}

long long
lcsas_catalog_label_mark(lcsas_catalog *c)
{
    return query_int(c, "PRAGMA user_version", NULL, -1);
}

long long
lcsas_catalog_volume_count(lcsas_catalog *c)
{
    return query_int(c, "SELECT COUNT(*) FROM volumes", NULL, -1);
}

static void
copy_text_col(sqlite3_stmt *st, int col, char *dst, size_t cap)
{
    const unsigned char *t = sqlite3_column_text(st, col);
    size_t n;
    if (!t) { dst[0] = '\0'; return; }
    n = strlen((const char *)t);
    if (n >= cap) n = cap - 1;
    memcpy(dst, t, n);
    dst[n] = '\0';
}

int
lcsas_catalog_find_pack(lcsas_catalog *c, const char *sha256_hex,
                        lcsas_catalog_pack *out)
{
    sqlite3_stmt *st = NULL;
    int rc;

    rc = sqlite3_prepare_v2(c->db,
            "SELECT pack_id, sha256, size_bytes, repo_id "
            "FROM packs WHERE sha256 = ?", -1, &st, NULL);
    if (rc != SQLITE_OK) {
        warn_schema_skew_once(c);
        return -1;
    }
    sqlite3_bind_text(st, 1, sha256_hex, -1, SQLITE_STATIC);
    rc = sqlite3_step(st);
    if (rc == SQLITE_ROW) {
        out->pack_id = sqlite3_column_int64(st, 0);
        copy_text_col(st, 1, out->sha256_hex, sizeof(out->sha256_hex));
        out->size_bytes = sqlite3_column_int64(st, 2);
        copy_text_col(st, 3, out->repo_id, sizeof(out->repo_id));
    }
    sqlite3_finalize(st);
    /* A failing step (an I/O error, a damaged page) is a read error,
     * not a miss: "no record of this pack" would be a false answer.
     * finalize leaves the step's error on the handle for errmsg. */
    if (rc == SQLITE_ROW) return 0;
    return rc == SQLITE_DONE ? 1 : -1;
}

/* #1043: see catalog.h. */
int
lcsas_catalog_shares_packs(lcsas_catalog *c, lcsas_catalog *ref)
{
    sqlite3_stmt *st = NULL;
    lcsas_catalog_pack p;
    char sha[sizeof p.sha256_hex];
    char set[sizeof p.repo_id];
    int found = 0;
    int rc;

    rc = sqlite3_prepare_v2(c->db,
            "SELECT sha256, repo_id FROM packs WHERE pack_id IN "
            "(SELECT pack_id FROM volume_packs) ORDER BY pack_id LIMIT 16",
            -1, &st, NULL);
    if (rc != SQLITE_OK) { sqlite3_finalize(st); return 0; }
    while (!found && sqlite3_step(st) == SQLITE_ROW) {
        copy_text_col(st, 0, sha, sizeof sha);
        copy_text_col(st, 1, set, sizeof set);
        found = set[0] && lcsas_catalog_find_pack(ref, sha, &p) == 0
                && strcmp(p.repo_id, set) == 0;
    }
    sqlite3_finalize(st);
    return found;
}

int
lcsas_catalog_volumes_for_pack(lcsas_catalog *c, long long pack_id,
                               lcsas_catalog_volume *out,
                               size_t max_vols)
{
    sqlite3_stmt *st = NULL;
    int rc;
    size_t count = 0;

    rc = sqlite3_prepare_v2(c->db,
            "SELECT v.volume_id, v.label, v.status "
            "FROM volumes v "
            "JOIN volume_packs vp ON vp.volume_id = v.volume_id "
            "WHERE vp.pack_id = ? AND v.status != 'DESTROYED' "
            "ORDER BY v.volume_id DESC",
            -1, &st, NULL);
    if (rc != SQLITE_OK) {
        warn_schema_skew_once(c);
        return -1;
    }
    sqlite3_bind_int64(st, 1, pack_id);
    rc = SQLITE_DONE;
    while (count < max_vols && (rc = sqlite3_step(st)) == SQLITE_ROW) {
        out[count].volume_id = sqlite3_column_int64(st, 0);
        copy_text_col(st, 1, out[count].label, sizeof(out[count].label));
        copy_text_col(st, 2, out[count].status,
                      sizeof(out[count].status));
        count++;
    }
    sqlite3_finalize(st);
    /* As in find_pack: a failing step is a read error, not "on no
     * volume".  rc is SQLITE_ROW when the cap stopped the loop. */
    if (rc != SQLITE_ROW && rc != SQLITE_DONE) return -1;
    return (int)count;
}

int
lcsas_catalog_newest_label(lcsas_catalog *c, char *out, size_t cap)
{
    sqlite3_stmt *st = NULL;
    int found = 0;

    if (sqlite3_prepare_v2(c->db,
            "SELECT label FROM volumes "
            "WHERE status != 'DESTROYED' AND label IS NOT NULL "
            "ORDER BY volume_id DESC LIMIT 1",
            -1, &st, NULL) != SQLITE_OK)
        return -1;
    if (sqlite3_step(st) == SQLITE_ROW) {
        copy_text_col(st, 0, out, cap);
        found = 1;
    }
    sqlite3_finalize(st);
    return found;
}

/* Prints the disc plan of the whole archive, or of one repository with
 * `repo_id` (#798: packs.repo_id, a frozen column, so a size for one
 * backup set needs no sqlite3 command).  Pruned packs are counted too
 * (is_pruned is not on the frozen surface), so it can overstate a
 * little.  Not a per-snapshot plan -- by design (#350, resolved
 * won't-fix).  A snapshot-filtered pick-list needs
 * the snapshot->pack mapping, which the catalog does NOT hold: the catalog
 * maps pack->volume (packs/volume_packs/volumes), while which packs a given
 * snapshot's blobs live in is derivable only from the repo index/trees.
 * (The Python planner is no different -- restore/planner.py takes the pack
 * list as INPUT, sourced from a rustic dry-run, and uses the catalog only
 * for the pack->disc half.)  Giving the durable tier-1 binary a per-snapshot
 * preview would mean either enlarging the disc catalog
 * with a snapshot_packs table (paid on every disc) or adding a repo
 * index-walk in C89 to the 50-year path -- both taxing the "minimal durable
 * binary" thesis to save disc fetches on a multi-hundred-disc restore.
 * Deliberately declined: correctness is unaffected (the over-broad list
 * still restores the right data) and the per-snapshot optimisation stays a
 * tier-2 (rustic) capability.  See issue #350 for the full analysis.
 *
 * #951: the total counts each pack once, however many volumes hold it
 * (an archive kept in two places, a lost volume burned again).  The
 * per-disc lines count a pack on every disc that holds it, so the last
 * line does not promise that every disc listed is needed.  The total is
 * worked out first: a catalog it cannot be read from gets nothing on
 * stdout, and -1. */
int
lcsas_catalog_print_pending_packs(lcsas_catalog *c, const char *repo_id)
{
    sqlite3_stmt *st = NULL;
    long long total_packs;
    long long total_bytes;
    long long listed = 0;
    long long total_discs = 0;
    const char *packs_s;
    const char *discs_s;

    /* Every pack of the set that is on a volume not DESTROYED (the
     * filter of lcsas_catalog_volumes_for_pack), once. */
    if (sqlite3_prepare_v2(c->db,
            "SELECT COUNT(*), COALESCE(SUM(p.size_bytes), 0) FROM packs p "
            "WHERE (?1 IS NULL OR p.repo_id = ?1) "
            "AND EXISTS (SELECT 1 FROM volume_packs vp "
            "JOIN volumes v ON v.volume_id = vp.volume_id "
            "WHERE vp.pack_id = p.pack_id AND v.status != 'DESTROYED')",
            -1, &st, NULL) != SQLITE_OK)
        goto fail;
    sqlite3_bind_text(st, 1, repo_id, -1, SQLITE_STATIC);
    if (sqlite3_step(st) != SQLITE_ROW) goto fail;
    total_packs = sqlite3_column_int64(st, 0);
    total_bytes = sqlite3_column_int64(st, 1);
    sqlite3_finalize(st);

    /* Each disc, with the packs of the set it holds, most first. */
    if (sqlite3_prepare_v2(c->db,
            "SELECT v.label, COUNT(p.pack_id), SUM(p.size_bytes) "
            "FROM packs p "
            "JOIN volume_packs vp ON p.pack_id = vp.pack_id "
            "JOIN volumes v ON vp.volume_id = v.volume_id "
            "WHERE v.status != 'DESTROYED' "
            "AND (?1 IS NULL OR p.repo_id = ?1) "
            "GROUP BY v.label "
            "ORDER BY COUNT(p.pack_id) DESC",
            -1, &st, NULL) != SQLITE_OK)
        goto fail;
    sqlite3_bind_text(st, 1, repo_id, -1, SQLITE_STATIC);
    if (repo_id) {
        printf("Pending packs by disc, repository %s only:\n", repo_id);
    } else {
        printf("Pending packs by disc:\n");
    }
    while (sqlite3_step(st) == SQLITE_ROW) {
        const unsigned char *label = sqlite3_column_text(st, 0);
        long long n_packs = sqlite3_column_int64(st, 1);
        printf("  %s: %lld pack%s (%.1f MB)\n",
               label ? (const char *)label : "(unknown)",
               n_packs, n_packs == 1 ? "" : "s",
               (double)sqlite3_column_int64(st, 2) / (1024.0 * 1024.0));
        listed += n_packs;
        total_discs++;
    }
    sqlite3_finalize(st);

    /* The words are worked out first, so the line's two halves are
     * adjacent in this file (the docs quote it whole). */
    packs_s = total_packs == 1 ? "" : "s";
    discs_s = total_discs == 1 ? "" : "s";
    printf("Total: %lld pack%s, %.1f MB.", total_packs, packs_s,
           (double)total_bytes / (1024.0 * 1024.0));
    /* A pack listed on two discs: there are two discs or more. */
    if (listed > total_packs)
        printf(" They are on %lld discs; some hold the same packs.",
               total_discs);
    else if (total_discs > 0)
        printf(" They are on %lld disc%s.", total_discs, discs_s);
    printf("\n");
    return 0;

fail:
    fprintf(stderr, "catalog query failed: %s\n", sqlite3_errmsg(c->db));
    sqlite3_finalize(st);
    return -1;
}

void
lcsas_catalog_describe(lcsas_catalog *c)
{
    sqlite3_stmt *st = NULL;
    int v = lcsas_catalog_schema_version(c);

    fprintf(stderr, "[catalog] schema v%d\n", v);
    if (sqlite3_prepare_v2(c->db,
            "SELECT COUNT(*) FROM packs", -1, &st, NULL) == SQLITE_OK) {
        if (sqlite3_step(st) == SQLITE_ROW) {
            fprintf(stderr, "[catalog] packs: %d\n",
                    sqlite3_column_int(st, 0));
        }
        sqlite3_finalize(st);
    }
    if (sqlite3_prepare_v2(c->db,
            "SELECT COUNT(*) FROM volumes WHERE status != 'DESTROYED'",
            -1, &st, NULL) == SQLITE_OK) {
        if (sqlite3_step(st) == SQLITE_ROW) {
            fprintf(stderr, "[catalog] volumes: %d\n",
                    sqlite3_column_int(st, 0));
        }
        sqlite3_finalize(st);
    }
    if (sqlite3_prepare_v2(c->db,
            "SELECT COUNT(*) FROM snapshots",
            -1, &st, NULL) == SQLITE_OK) {
        if (sqlite3_step(st) == SQLITE_ROW) {
            fprintf(stderr, "[catalog] snapshots: %d\n",
                    sqlite3_column_int(st, 0));
        }
        sqlite3_finalize(st);
    }
}
