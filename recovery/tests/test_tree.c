/*
 * test_tree.c -- tree-walk guards (T1C-04).
 *
 * Links tree.c with stub definitions of its only two repo.c
 * dependencies (lcsas_blob_index_find + lcsas_repo_read_blob_any), so we
 * can feed arbitrary tree blobs to lcsas_tree_restore without an
 * encrypted fixture.  Covers:
 *   - depth cap: a tree deeper than lcsas_tree_max_depth fails loud
 *     (rc != 0) instead of SIGSEGV.
 *   - path-length guard: a joined path > 4095 bytes fails loud and
 *     leaves no truncated-path file behind.
 *   - malformed blob: a non-array / garbage tree fails cleanly.
 *   - #653: equal inode numbers are a hardlink only with links > 1 and
 *     the same device_id.
 *   - #654: a read-only directory with children restores (non-root),
 *     and a second run over it succeeds.
 *   - #655: a part-written read-only file is reopened by a resume.
 *   - #661: the resume skip needs size AND mtime to match.
 *   - #781: escaped node names are decoded; refused names are named
 *     and make the walk return LCSAS_TREE_INCOMPLETE.
 *   - #782: every symlink is restored with its stored target (up and
 *     out, absolute, dangling, linktarget_raw); a target that cannot be
 *     used is an error.
 *   - #783: a FIFO is made; a device a non-root run cannot make is
 *     listed without failing; an unknown type is an error; every item
 *     not restored has a row in RESTORE_FAILURES.txt, and a clean run
 *     removes an old one.
 *   - #784: a restore over an earlier one never writes through a
 *     symlink and never removes a folder.
 *   - #785 (root only): the owner is set before the mode, so setuid
 *     survives.
 *   - #909: a file or folder whose data cannot be read is listed with
 *     the shared reason and the walk goes on (LCSAS_TREE_INCOMPLETE);
 *     nothing is left at its path, an older copy is kept, 'q' at the
 *     disc prompt still stops the walk, a hardlink never points at a
 *     file that failed, and a file is written as a partial file first.
 *   - #1058: the partial file is ".lcsas-<16 hex>.partial" (the same
 *     name as tier 3's), a name of 255 bytes restores, and a partial
 *     file left under the old "<name>.lcsas-partial" name is removed.
 *   - #1059: a name too long for the file system (a folder, a file, the
 *     partial file's path) and a file too big for it (EFBIG, made with
 *     RLIMIT_FSIZE) are listed with a plain reason; the walk goes on.
 *   - #1060: the ftruncate that sets the size after a tail of zeros is
 *     checked: a size the file system cannot hold lists the file.
 *   - #1068: a name equal to an earlier one apart from case, on a file
 *     system that treats them as one (made here with hard links), is
 *     listed; where they stay apart, both are made, fresh and resumed.
 *   - #1129: likewise for names apart only in trailing dots and
 *     spaces, which FAT32 and exFAT drop.
 *   - #1133: a tree blob that is not the shape of a tree lists its
 *     folder; a file node whose content is no list of ids (or none,
 *     with a size above 0), or a folder node whose subtree is no id,
 *     is listed and nothing is made at its path.  "badly stored in the
 *     backup: <tree id>", as in tier 3; the walk goes on.
 *   - #1079: the FILETIME a Windows build sets, and lcsas_read_file
 *     refuses a file larger than size_t holds (a seam stands in for
 *     a 32-bit system).
 *   - #1354: a large file is flushed before it gets its name, and an
 *     error of that is a failed write; a resume reads a small one and
 *     keeps it only when its data is right; a blob goes out in as few
 *     writes as its holes allow.  Also the two Windows rules that can be
 *     checked anywhere: where a folder path starts, and which reparse
 *     points are links.
 */
#include "tree.h"
#include "repo.h"
#include "json_q.h"   /* lcsas_json_max_tok_bytes + lcsas_json_tok (#383) */
#include "disc_locator.h"   /* reader_quit (#909) */
#include "lcsas_io.h"   /* lcsas_read_file, FILETIME (#1079) */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <utime.h>
#include <signal.h>
#include <sys/resource.h>   /* RLIMIT_FSIZE (#1059, #1060) */
#include <sys/uio.h>        /* writev (#1354) */

static int fails = 0;

/* ── stub blob source ───────────────────────────────────────────── */

/* The harness hands lcsas_tree_restore a chain of synthetic tree
 * blobs.  g_blob_fn produces the blob for call N; returning a NULL
 * pointer makes lcsas_repo_read_blob fail (terminates the walk). */
static char *(*g_blob_fn)(int call, size_t *len_out);
static int g_call;
/* #909: what lcsas_repo_read_blob returns for call N when there is no
 * blob for it (0: -1, the walk stops). */
static int g_fail_codes[8];

/* The index entry of every blob in it (#1219: a resume reads the blob's
 * length there; 0: not known). */
static lcsas_blob_loc g_loc;

/* An id starting ee ee is not in the index (#909). */
const lcsas_blob_loc *
lcsas_blob_index_find(const lcsas_blob_index *ix,
                      const unsigned char id[LCSAS_BLOB_ID_LEN])
{
    (void)ix;
    if (id[0] == 0xee && id[1] == 0xee) return NULL;
    return &g_loc;
}

int
lcsas_repo_read_blob(const char *repo_path,
                     const lcsas_master_key *mk,
                     const lcsas_blob_loc *loc,
                     struct lcsas_disc_locator *extra_locator,
                     unsigned char **out, size_t *out_len)
{
    char *blob;
    size_t len = 0;
    (void)repo_path; (void)mk; (void)loc; (void)extra_locator;
    if (!g_blob_fn) return -1;
    blob = g_blob_fn(g_call, &len);
    g_call++;
    if (!blob) {
        int code = g_call - 1 < 8 ? g_fail_codes[g_call - 1] : 0;
        return code ? code : -1;
    }
    *out = (unsigned char *)blob;
    *out_len = len;
    return 0;
}

/* #1241: tree.c reads every blob through this; each blob has one entry
 * here (repo.c's own is tested in test_repo.c). */
int
lcsas_repo_read_blob_any(const char *repo_path,
                         const lcsas_master_key *mk,
                         const lcsas_blob_index *ix,
                         const lcsas_blob_loc *loc,
                         struct lcsas_disc_locator *extra_locator,
                         unsigned char **out, size_t *out_len,
                         const lcsas_blob_loc **failed)
{
    (void)ix;
    *failed = loc;
    return lcsas_repo_read_blob(repo_path, mk, loc, extra_locator,
                                out, out_len);
}

/* ── helpers ────────────────────────────────────────────────────── */

#define TREE_ID \
    "0000000000000000000000000000000000000000000000000000000000000000"
/* The SHA-256 of "abc", "A\n" and "Z\n": a resume reads a small file and
 * keeps it only when its blobs hash to their ids (#1354). */
#define ABC_ID \
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
#define A_ID \
    "06f961b802bc46ee168555f066d28f4f0e9afdf3f88174c1ee6f9de004fc30a0"
#define Z_ID \
    "ec39b67830c0c34d71b0b6bf1d1c424eb7caab9222eb401fdaef044cf2145e9b"

/* #1354: this program's own fsync and write, which the code under test
 * then calls.  fsync fails `g_sync_fails` times with g_sync_errno. */
static int g_syncs, g_sync_fails, g_sync_errno;
int fsync(int fd)
{
    (void)fd;
    g_syncs++;
    if (g_sync_fails == 0) return 0;
    g_sync_fails--;
    errno = g_sync_errno;
    return -1;
}

static int g_writes;
ssize_t write(int fd, const void *buf, size_t len)
{
    struct iovec v;
    v.iov_base = (void *)buf;
    v.iov_len = len;
    g_writes++;
    return writev(fd, &v, 1);
}

static void rmrf(const char *path)
{
    DIR *d;
    (void)chmod(path, 0700);   /* #654 tests leave 0555 directories */
    d = opendir(path);
    if (d) {
        struct dirent *e;
        while ((e = readdir(d)) != NULL) {
            char child[8192];
            struct stat st;
            if (strcmp(e->d_name, ".") == 0 || strcmp(e->d_name, "..") == 0)
                continue;
            sprintf(child, "%s/%s", path, e->d_name);
            if (lstat(child, &st) == 0 && S_ISDIR(st.st_mode))
                rmrf(child);
            else
                unlink(child);
        }
        closedir(d);
    }
    rmdir(path);
}

static char *mktarget(void)
{
    static char buf[256];
    sprintf(buf, "/tmp/lcsas_test_tree_%ld", (long)getpid());
    rmrf(buf);
    mkdir(buf, 0700);
    return buf;
}

/* Each call returns a one-node tree: a dir with a 250-char name and a
 * subtree pointer.  The chain never terminates on its own; the depth
 * cap or the path-length guard must stop it.  250, not more: a name
 * the file system cannot hold is listed and its folder skipped (#1059),
 * which would stop the chain before the guard. */
static char *deep_chain_blob(int call, size_t *len_out)
{
    static char name[251];
    char *blob = (char *)malloc(2048);
    (void)call;
    if (!blob) return NULL;  /* injected malloc failure: read fails */
    memset(name, 'a', 250);
    name[250] = '\0';
    sprintf(blob,
            "{\"nodes\":[{\"name\":\"%s\",\"type\":\"dir\","
            "\"mode\":493,\"subtree\":\"" TREE_ID "\"}]}", name);
    *len_out = strlen(blob);
    return blob;
}

/* Each call returns a one-node tree: a dir with a short name and a
 * subtree pointer.  Short names keep the joined path well under 4096
 * so only the depth cap can stop the chain. */
static char *deep_chain_short(int call, size_t *len_out)
{
    char *blob = (char *)malloc(256);
    (void)call;
    if (!blob) return NULL;
    sprintf(blob,
            "{\"nodes\":[{\"name\":\"d\",\"type\":\"dir\","
            "\"mode\":493,\"subtree\":\"" TREE_ID "\"}]}");
    *len_out = strlen(blob);
    return blob;
}

/* Garbage that parses but isn't a tree object's "nodes" array. */
static char *garbage_blob(int call, size_t *len_out)
{
    char *blob;
    (void)call;
    blob = strdup("{\"nodes\":[-]}");
    if (!blob) return NULL;
    *len_out = strlen(blob);
    return blob;
}

/* Valid JSON whose root token is NOT an object (an array); exercises the
 * "root token not OBJECT" reject that is distinct from the invalid-JSON
 * (parse-fail) path garbage_blob hits (#383). */
static char *not_object_blob(int call, size_t *len_out)
{
    char *blob;
    (void)call;
    blob = strdup("[1,2,3]");
    if (!blob) return NULL;
    *len_out = strlen(blob);
    return blob;
}

/* A one-node tree with a symlink whose linktarget decodes to a string
 * containing an embedded NUL (JSON \u0000): decode_path_component returns
 * DECODE_PATH_NUL, so the symlink must be skipped (path-safety guard, #383). */
static char *symlink_nul_blob(int call, size_t *len_out)
{
    char *blob;
    (void)call;
    blob = strdup("{\"nodes\":[{\"name\":\"lnk\",\"type\":\"symlink\","
                  "\"linktarget\":\"a\\u0000b\"}]}");
    if (!blob) return NULL;
    *len_out = strlen(blob);
    return blob;
}

/* A small but multi-token tree blob; combined with a tiny
 * lcsas_json_max_tok_bytes ceiling it drives lcsas_json_parse_alloc to
 * return -2 (over the ceiling), #383. */
static char *tiny_tree_blob(int call, size_t *len_out)
{
    char *blob;
    (void)call;
    blob = strdup("{\"nodes\":[]}");
    if (!blob) return NULL;
    *len_out = strlen(blob);
    return blob;
}

/* Scripted blobs: call N returns a copy of g_blobs[N] (NULL ends). */
static const char *g_blobs[8];
/* #1219: the zero bytes that follow g_blobs[N] in call N's blob. */
static size_t g_zeros[8];
/* #1354: every g_punch-th byte of call 1's blob is a zero (0: none). */
static size_t g_punch;

static char *scripted_blob(int call, size_t *len_out)
{
    char *blob;
    size_t len, k;
    if (call < 0 || call >= 8 || !g_blobs[call]) return NULL;
    len = strlen(g_blobs[call]);
    blob = (char *)malloc(len + g_zeros[call] + 1);
    if (!blob) return NULL;
    memcpy(blob, g_blobs[call], len);
    memset(blob + len, 0, g_zeros[call] + 1);
    for (k = g_punch; call == 1 && k > 0 && k < len; k += g_punch)
        blob[k] = '\0';
    *len_out = len + g_zeros[call];
    return blob;
}

/* #1008: the counts of the last scripted run (progress lines off). */
static lcsas_progress g_progress;

static int run_scripted(const char *target)
{
    lcsas_master_key mk;
    lcsas_blob_index ix;
    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = scripted_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;
    lcsas_progress_init(&g_progress);
    g_progress.enabled = 0;
    return lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                              target, target, NULL, &g_progress);
}

static void write_file(const char *path, const char *data, int mode)
{
    FILE *f = fopen(path, "wb");
    if (f) { fputs(data, f); fclose(f); }
    (void)chmod(path, (mode_t)mode);
}

static void read_file(const char *path, char *buf, size_t cap)
{
    FILE *f = fopen(path, "rb");
    size_t n = 0;
    if (f) { n = fread(buf, 1, cap - 1, f); fclose(f); }
    buf[n] = '\0';
}

/* Two empty file nodes "a" and "b" sharing inode 42, with the given
 * extra fields; returns 1 when the restore made them one inode. */
static int restored_as_one_inode(const char *a_extra, const char *b_extra,
                                 const char *tag)
{
    char *target = mktarget();
    char blob[512], pa[512], pb[512];
    struct stat sa, sb;
    int linked = -1;
    sprintf(blob,
            "{\"nodes\":["
            "{\"name\":\"a\",\"type\":\"file\",\"mode\":420,"
            "\"size\":0,\"inode\":42%s,\"content\":[]},"
            "{\"name\":\"b\",\"type\":\"file\",\"mode\":420,"
            "\"size\":0,\"inode\":42%s,\"content\":[]}]}",
            a_extra, b_extra);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL %s: restore rc != 0\n", tag);
        fails++;
    } else {
        sprintf(pa, "%s/a", target);
        sprintf(pb, "%s/b", target);
        if (stat(pa, &sa) != 0 || stat(pb, &sb) != 0) {
            fprintf(stderr, "FAIL %s: a or b missing\n", tag);
            fails++;
        } else {
            linked = (sa.st_ino == sb.st_ino);
        }
    }
    rmrf(target);
    return linked;
}

static void test_inode_collision_not_linked(void)
{
    /* #653: rustic records "inode" on every file.  Equal inode numbers
     * with links == 1 (or no links field) are two different files. */
    if (restored_as_one_inode(",\"links\":1", ",\"links\":1",
                              "inode_links1") == 1) {
        fprintf(stderr, "FAIL inode_links1: links==1 nodes were "
                "restored as one inode\n");
        fails++;
    }
    if (restored_as_one_inode("", "", "inode_nolinks") == 1) {
        fprintf(stderr, "FAIL inode_nolinks: nodes without links were "
                "restored as one inode\n");
        fails++;
    }
    /* A device_id that is present but not a number makes the node a
     * non-candidate: two files, never a guessed link. */
    if (restored_as_one_inode(",\"links\":2,\"device_id\":\"x\"",
                              ",\"links\":2,\"device_id\":\"x\"",
                              "inode_bad_device") == 1) {
        fprintf(stderr, "FAIL inode_bad_device: nodes with a non-numeric "
                "device_id were restored as one inode\n");
        fails++;
    }
    /* A device_id that is a number but not a whole one: the same. */
    if (restored_as_one_inode(",\"links\":2,\"device_id\":1.5",
                              ",\"links\":2,\"device_id\":1.5",
                              "inode_part_device") == 1) {
        fprintf(stderr, "FAIL inode_part_device: nodes whose device_id is "
                "not a whole number were restored as one inode\n");
        fails++;
    }
    /* links that is not a number: not a hardlink candidate. */
    if (restored_as_one_inode(",\"links\":\"2\"", ",\"links\":\"2\"",
                              "inode_bad_links") == 1) {
        fprintf(stderr, "FAIL inode_bad_links: nodes with a non-numeric "
                "links were restored as one inode\n");
        fails++;
    }
    /* Equal inode on two different devices: two files. */
    if (restored_as_one_inode(",\"links\":2,\"device_id\":1",
                              ",\"links\":2,\"device_id\":2",
                              "inode_two_devices") == 1) {
        fprintf(stderr, "FAIL inode_two_devices: nodes on different "
                "devices were restored as one inode\n");
        fails++;
    }
}

static void test_real_hardlink_kept(void)
{
    /* #653 must not over-correct: same device, same inode, links > 1
     * is a real hardlink and stays one inode (#192). */
    if (restored_as_one_inode(",\"links\":2,\"device_id\":7",
                              ",\"links\":2,\"device_id\":7",
                              "real_hardlink") != 1) {
        fprintf(stderr, "FAIL real_hardlink: a true hardlink pair was "
                "not restored as one inode\n");
        fails++;
    }
    /* No device_id recorded (older snapshots): links > 1 alone, same
     * inode, is still a hardlink (device 0 on both sides). */
    if (restored_as_one_inode(",\"links\":2", ",\"links\":2",
                              "hardlink_no_device") != 1) {
        fprintf(stderr, "FAIL hardlink_no_device: links>1 pair without "
                "device_id was not restored as one inode\n");
        fails++;
    }
}

static void test_readonly_dir_with_children(void)
{
    /* #654: a 0555 directory holding a file must restore for a
     * non-root user, end with mode 0555, and a second run over the
     * finished (read-only) tree must also succeed. */
    char *target = mktarget();
    char dpath[512], fpath[512];
    struct stat st;
    int run;
    g_blobs[0] = "{\"nodes\":[{\"name\":\"ro\",\"type\":\"dir\","
                 "\"mode\":365,\"subtree\":\"" TREE_ID "\"}]}";
    g_blobs[1] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":420,\"size\":0,\"content\":[]}]}";
    g_blobs[2] = NULL;
    sprintf(dpath, "%s/ro", target);
    sprintf(fpath, "%s/ro/f", target);
    for (run = 1; run <= 2; run++) {
        if (run_scripted(target) != 0) {
            fprintf(stderr, "FAIL ro_dir: run %d rc != 0\n", run);
            fails++;
        }
        if (stat(fpath, &st) != 0) {
            fprintf(stderr, "FAIL ro_dir: run %d: ro/f missing\n", run);
            fails++;
        }
        if (stat(dpath, &st) != 0 || (st.st_mode & 07777) != 0555) {
            fprintf(stderr, "FAIL ro_dir: run %d: ro mode %o, want 555\n",
                    run, (unsigned)(st.st_mode & 07777));
            fails++;
        }
    }
    rmrf(target);
}

static void test_resume_readonly_partial(void)
{
    /* #655: a part-written 0444 file (wrong size) from an interrupted
     * run must be reopened and finished, then end at mode 0444. */
    char *target = mktarget();
    char fpath[512];
    struct stat st;
    sprintf(fpath, "%s/f", target);
    write_file(fpath, "xx", 0444);
    /* #1133: a file with data has content. */
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":292,\"size\":5,\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = "hello";
    g_blobs[2] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL ro_partial: rc != 0\n");
        fails++;
    }
    if (stat(fpath, &st) != 0 || st.st_size != 5
            || (st.st_mode & 07777) != 0444) {
        fprintf(stderr, "FAIL ro_partial: size %ld mode %o, want 5 444\n",
                (long)st.st_size, (unsigned)(st.st_mode & 07777));
        fails++;
    }
    rmrf(target);
}

static void test_resume_skip_needs_mtime(void)
{
    /* #661: a same-size file whose mtime differs from the node is not
     * this snapshot's file and must be rewritten; a same-size file
     * with the node's mtime (and, #1354, its content) is skipped. */
    char *target = mktarget();
    char fpath[512], buf[16];
    struct stat st;
    struct utimbuf ub;
    sprintf(fpath, "%s/f", target);
    /* #1133: a file with data has content. */
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":420,\"size\":3,"
                 "\"mtime\":\"2020-01-01T00:00:00Z\","
                 "\"content\":[\"" ABC_ID "\"]}]}";
    g_blobs[1] = "xyz";
    g_blobs[2] = NULL;
    g_loc.length = 35;      /* 3 bytes, the IV and the MAC */

    write_file(fpath, "abc", 0644);
    ub.actime = ub.modtime = (time_t)1000000000;
    (void)utime(fpath, &ub);
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL skip_mtime: rewrite run rc != 0\n");
        fails++;
    }
    read_file(fpath, buf, sizeof buf);
    if (strcmp(buf, "abc") == 0) {
        fprintf(stderr, "FAIL skip_mtime: old same-size file was kept\n");
        fails++;
    }
    if (stat(fpath, &st) != 0 || (long)st.st_mtime != 1577836800L) {
        fprintf(stderr, "FAIL skip_mtime: mtime not the node's\n");
        fails++;
    }

    write_file(fpath, "abc", 0644);
    ub.actime = ub.modtime = (time_t)1577836800L;
    (void)utime(fpath, &ub);
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL skip_mtime: skip run rc != 0\n");
        fails++;
    }
    read_file(fpath, buf, sizeof buf);
    if (strcmp(buf, "abc") != 0) {
        fprintf(stderr, "FAIL skip_mtime: finished file was rewritten\n");
        fails++;
    }
    g_loc.length = 0;
    rmrf(target);
}

static void test_blob_failure_message(void)
{
    /* #654: a file whose data blob cannot be read fails the walk (rc != 0)
     * and the failure line carries no stale system error. */
    char *target = mktarget();
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":420,\"size\":4,\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) == 0) {
        fprintf(stderr, "FAIL blob_failure: rc 0 for an unreadable blob\n");
        fails++;
    }
    rmrf(target);
}

static int path_exists(const char *dir, const char *name)
{
    char p[1024];
    struct stat st;
    sprintf(p, "%s/%s", dir, name);
    return lstat(p, &st) == 0;
}

static int count_entries(const char *dir)
{
    DIR *d = opendir(dir);
    struct dirent *e;
    int n = 0;
    if (!d) return -1;
    while ((e = readdir(d)) != NULL) {
        if (strcmp(e->d_name, ".") != 0 && strcmp(e->d_name, "..") != 0)
            n++;
    }
    closedir(d);
    return n;
}

/* ── #782-#785 helpers ──────────────────────────────────────────── */

#define FAILURES "RESTORE_FAILURES.txt"

static char g_list[16384];

/* Read target/RESTORE_FAILURES.txt into g_list; 0 when absent. */
static int read_failures(const char *target)
{
    char p[1024];
    FILE *f;
    size_t n;
    g_list[0] = '\0';
    sprintf(p, "%s/%s", target, FAILURES);
    f = fopen(p, "rb");
    if (!f) return 0;
    n = fread(g_list, 1, sizeof g_list - 1, f);
    fclose(f);
    g_list[n] = '\0';
    return 1;
}

/* Rows after the "path\treason\tblob_id" line; -1 when no file. */
static int failure_rows(const char *target)
{
    const char *p;
    int rows = 0;
    if (!read_failures(target)) return -1;
    p = strstr(g_list, "path\treason\tblob_id\n");
    if (!p) return -2;
    p = strchr(p, '\n') + 1;
    while (*p) {
        if (*p == '\n') rows++;
        p++;
    }
    return rows;
}

static int failures_has(const char *target, const char *text)
{
    return read_failures(target) && strstr(g_list, text) != NULL;
}

static int link_is(const char *dir, const char *name, const char *want)
{
    char p[1024], got[1024];
    ssize_t n;
    sprintf(p, "%s/%s", dir, name);
    n = readlink(p, got, sizeof got - 1);
    if (n < 0) return 0;
    got[n] = '\0';
    return strcmp(got, want) == 0;
}

static void test_escaped_names(void)
{
    /* #781: rustic stores a name that holds '"', '\', a control
     * character or a non-UTF-8 byte in Go-quoted form.  Each one must
     * be restored under its real (decoded) bytes; a name that decodes
     * to something unsafe, or that cannot be decoded, is refused,
     * named on stderr and makes the walk return LCSAS_TREE_INCOMPLETE
     * -- after every other node was restored. */
    /* Each entry is one node; kept apart because one literal would
     * pass the 509 bytes C89 promises to support. */
    static const char *const nodes[] = {
        /* JSON "quo\\\"te" -> rustic text quo\"te -> quo"te */
        "{\"name\":\"quo\\\\\\\"te\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"back\\\\\\\\slash\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"tab\\\\there\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"latin\\\\xe9\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"esc\\u001bx\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        /* refused: decodes to "..", to "/", holds NUL, bad escape,
         * ".", empty, a name that is not a JSON string, half of a
         * surrogate pair */
        "{\"name\":\"\\\\x2e\\\\x2e\",\"type\":\"dir\",\"mode\":493,\"subtree\":\"" TREE_ID "\"}",
        "{\"name\":\"a\\\\x2fb\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"n\\\\x00ul\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"bad\\\\q\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\".\",\"type\":\"dir\",\"mode\":493}",
        "{\"name\":\"\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":7,\"type\":\"file\",\"mode\":420,\"content\":[]}",
        "{\"name\":\"half\\ud83d\",\"type\":\"file\",\"mode\":420,\"content\":[]}",
        /* a directory after the refused ones still restores */
        "{\"name\":\"d\\\\tir\",\"type\":\"dir\",\"mode\":493,\"subtree\":\"" TREE_ID "\"}"
    };
    static char blob[2048];
    char *target = mktarget();
    char sub[512];
    size_t i;
    int rc;
    strcpy(blob, "{\"nodes\":[");
    for (i = 0; i < sizeof nodes / sizeof nodes[0]; i++) {
        if (i) strcat(blob, ",");
        strcat(blob, nodes[i]);
    }
    strcat(blob, "]}");
    g_blobs[0] = blob;
    g_blobs[1] =
        "{\"nodes\":[{\"name\":\"in\\\\nside\",\"type\":\"file\","
        "\"mode\":420,\"content\":[]}]}";
    g_blobs[2] = NULL;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL escaped_names: rc %d, want %d\n",
                rc, LCSAS_TREE_INCOMPLETE);
        fails++;
    }
    if (!path_exists(target, "quo\"te") || !path_exists(target, "back\\slash")
            || !path_exists(target, "tab\there")
            || !path_exists(target, "latin\xe9")
            || !path_exists(target, "esc\x1bx")
            || !path_exists(target, "d\tir")) {
        fprintf(stderr, "FAIL escaped_names: a decoded name is missing\n");
        fails++;
    }
    sprintf(sub, "%s/d\tir", target);
    if (!path_exists(sub, "in\nside")) {
        fprintf(stderr, "FAIL escaped_names: subtree name not decoded\n");
        fails++;
    }
    /* Nothing else: no escaped spelling, no refused node; only the
     * list of the 8 refused ones (#783). */
    if (count_entries(target) != 7) {
        fprintf(stderr, "FAIL escaped_names: %d entries, want 7\n",
                count_entries(target));
        fails++;
    }
    if (failure_rows(target) != 8 || !failures_has(target, "name refused")) {
        fprintf(stderr, "FAIL escaped_names: %d rows in %s, want 8\n",
                failure_rows(target), FAILURES);
        fails++;
    }
    /* The reasons are tier 3's (#1226). */
    if (!failures_has(target, "half\\ud83d\t"
                              "name refused: the name cannot be decoded\t")
            || !failures_has(target, "name refused: the name is too long or "
                                     "badly stored\t")) {
        fprintf(stderr, "FAIL escaped_names: a reason is wrong:\n%s\n",
                g_list);
        fails++;
    }
    if (path_exists(target, "a") || path_exists(target, "n")) {
        fprintf(stderr, "FAIL escaped_names: a refused name was written\n");
        fails++;
    }
    rmrf(target);
}

static void test_long_name_refused(void)
{
    /* #781: a name longer than the 1023-byte buffer is refused and
     * counted, not silently dropped. */
    char *target = mktarget();
    char blob[2048];
    char name[1101];
    memset(name, 'n', 1100);
    name[1100] = '\0';
    sprintf(blob, "{\"nodes\":[{\"name\":\"%s\",\"type\":\"file\","
            "\"mode\":420,\"content\":[]}]}", name);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL long_name: not reported as incomplete\n");
        fails++;
    }
    /* Only the list of items not restored (#783). */
    if (count_entries(target) != 1 || !path_exists(target, FAILURES)) {
        fprintf(stderr, "FAIL long_name: something was written\n");
        fails++;
    }
    if (!failures_has(target, "the name is too long or badly stored")) {
        fprintf(stderr, "FAIL long_name: the reason is wrong:\n%s\n", g_list);
        fails++;
    }
    rmrf(target);
}


static void test_links_as_stored(void)
{
    /* #782: links are made with the stored target, wherever it points;
     * #841 finding: linktarget_raw (base64 of the exact bytes) wins
     * over the lossy linktarget.  dGd06Q== is "tgt" + byte 0xE9. */
    char *target = mktarget();
    g_blobs[0] =
        "{\"nodes\":["
        "{\"name\":\"up\",\"type\":\"symlink\",\"linktarget\":\"../b/f\"},"
        "{\"name\":\"out\",\"type\":\"symlink\","
        "\"linktarget\":\"../../../../outside\"},"
        "{\"name\":\"abs\",\"type\":\"symlink\","
        "\"linktarget\":\"/etc/hostname\"},"
        "{\"name\":\"dangling\",\"type\":\"symlink\","
        "\"linktarget\":\"nowhere\"},"
        "{\"name\":\"raw\",\"type\":\"symlink\","
        "\"linktarget\":\"tgt\\ufffd\",\"linktarget_raw\":\"dGd06Q==\"}"
        "]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL links_as_stored: rc != 0\n");
        fails++;
    }
    if (!link_is(target, "up", "../b/f")
            || !link_is(target, "out", "../../../../outside")
            || !link_is(target, "abs", "/etc/hostname")
            || !link_is(target, "dangling", "nowhere")) {
        fprintf(stderr, "FAIL links_as_stored: a link is missing or wrong\n");
        fails++;
    }
    if (!link_is(target, "raw", "tgt\xe9")) {
        fprintf(stderr, "FAIL links_as_stored: linktarget_raw not used\n");
        fails++;
    }
    if (path_exists(target, FAILURES)) {
        fprintf(stderr, "FAIL links_as_stored: %s written\n", FAILURES);
        fails++;
    }
    rmrf(target);
}

static void test_link_target_refused(void)
{
    /* #782/#783: a target that cannot be used is an error: reported,
     * listed, no link made, and the walk ends incomplete. */
    static char blob[12000];
    char *target = mktarget();
    char longt[5001];
    int rc;
    memset(longt, 'x', 5000);
    longt[5000] = '\0';
    sprintf(blob,
            "{\"nodes\":["
            "{\"name\":\"empty\",\"type\":\"symlink\",\"linktarget\":\"\"},"
            "{\"name\":\"nul\",\"type\":\"symlink\","
            "\"linktarget\":\"a\\u0000b\"},"
            "{\"name\":\"none\",\"type\":\"symlink\"},"
            "{\"name\":\"badraw\",\"type\":\"symlink\","
            "\"linktarget\":\"x\",\"linktarget_raw\":\"*not base64*\"},"
            "{\"name\":\"long\",\"type\":\"symlink\",\"linktarget\":\"%s\"},"
            "{\"name\":\"ok\",\"type\":\"symlink\",\"linktarget\":\"t\"}"
            "]}", longt);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL link_refused: rc %d, want %d\n", rc,
                LCSAS_TREE_INCOMPLETE);
        fails++;
    }
    if (path_exists(target, "empty") || path_exists(target, "nul")
            || path_exists(target, "none") || path_exists(target, "badraw")
            || path_exists(target, "long") || !link_is(target, "ok", "t")) {
        fprintf(stderr, "FAIL link_refused: wrong links made\n");
        fails++;
    }
    if (failure_rows(target) != 5
            || !failures_has(target, "link refused: the link target is too long")
            || !failures_has(target, "the link target holds a NUL byte")
            || !failures_has(target, "the link target cannot be decoded")) {
        fprintf(stderr, "FAIL link_refused: list is wrong:\n%s\n", g_list);
        fails++;
    }
    rmrf(target);
}

static void test_special_files(void)
{
    /* #783: a FIFO is made (as rustic does, no privilege needed); a
     * device needs root: without it, it is listed and the walk still
     * ends 0.  An unknown type is an error. */
    char *target = mktarget();
    char p[512];
    struct stat st;
    int rc;
    g_blobs[0] =
        "{\"nodes\":["
        "{\"name\":\"ff\",\"type\":\"fifo\",\"mode\":33554868},"
        "{\"name\":\"null\",\"type\":\"chardev\",\"mode\":420,"
        "\"device\":259},"
        "{\"name\":\"sock\",\"type\":\"socket\",\"mode\":16777725},"
        "{\"name\":\"blk\",\"type\":\"dev\",\"mode\":420,"
        "\"device\":1992}"
        "]}";
    g_blobs[1] = NULL;
    rc = run_scripted(target);
    if (rc != 0) {
        fprintf(stderr, "FAIL special: rc %d, want 0\n", rc);
        fails++;
    }
    sprintf(p, "%s/ff", target);
    if (lstat(p, &st) != 0 || !S_ISFIFO(st.st_mode)
            || (st.st_mode & 0777) != 0664) {
        fprintf(stderr, "FAIL special: ff is not a 0664 FIFO\n");
        fails++;
    }
    sprintf(p, "%s/null", target);
    if (geteuid() == 0) {
        if (lstat(p, &st) != 0 || !S_ISCHR(st.st_mode)
                || st.st_rdev != (dev_t)259) {
            fprintf(stderr, "FAIL special: root did not make the device\n");
            fails++;
        }
    } else if (lstat(p, &st) == 0 || failure_rows(target) != 2
               || !failures_has(target,
                                "special file (character device) not "
                                "created")
               || !failures_has(target,
                                "special file (block device) not created")) {
        fprintf(stderr, "FAIL special: device not listed:\n%s\n", g_list);
        fails++;
    }
    sprintf(p, "%s/sock", target);
    if (lstat(p, &st) != 0 || !S_ISSOCK(st.st_mode)) {
        fprintf(stderr, "FAIL special: sock is not a socket\n");
        fails++;
    }
    rmrf(target);

    target = mktarget();
    g_blobs[0] = "{\"nodes\":[{\"name\":\"d\",\"type\":\"door\"}]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE
            || !failures_has(target, "unknown item type: door")) {
        fprintf(stderr, "FAIL special: unknown type not an error\n");
        fails++;
    }
    rmrf(target);
}

static void test_failures_file_lifecycle(void)
{
    /* #783: a clean run removes the list an earlier run wrote, and
     * leaves alone a file of that name we did not write. */
    char *target = mktarget();
    char p[512];
    g_blobs[0] = "{\"nodes\":[{\"name\":\"d\",\"type\":\"door\"}]}";
    g_blobs[1] = NULL;
    (void)run_scripted(target);
    if (!path_exists(target, FAILURES)) {
        fprintf(stderr, "FAIL failures_file: not written\n");
        fails++;
    }
    g_blobs[0] = "{\"nodes\":[]}";
    if (run_scripted(target) != 0 || path_exists(target, FAILURES)) {
        fprintf(stderr, "FAIL failures_file: old list kept\n");
        fails++;
    }
    /* A folder of that name: the list cannot be written; no crash. */
    g_blobs[0] = "{\"nodes\":[{\"name\":\"d\",\"type\":\"door\"}]}";
    sprintf(p, "%s/%s", target, FAILURES);
    mkdir(p, 0700);
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL failures_file: folder case rc\n");
        fails++;
    }
    rmdir(p);
    g_blobs[0] = "{\"nodes\":[]}";
    write_file(p, "my own notes\n", 0644);
    (void)run_scripted(target);
    if (!path_exists(target, FAILURES)) {
        fprintf(stderr, "FAIL failures_file: removed a file not ours\n");
        fails++;
    }
    rmrf(target);
}

static void test_restore_over_links(void)
{
    /* #784: the target holds an earlier restore with links where this
     * snapshot has a file ("x"), a folder ("d") and a link ("l" is a
     * folder here); "q" is a FIFO where the snapshot has a file.
     * Nothing outside the target may change, no folder is removed. */
    char *target = mktarget();
    char outside[512], odir[512], p[512], q[512], buf[64];
    struct stat st;
    int rc;
    sprintf(outside, "%s_outside", target);
    sprintf(odir, "%s_odir", target);
    rmrf(odir);
    mkdir(odir, 0751);
    write_file(outside, "OUTSIDE", 0644);
    sprintf(p, "%s/x", target);
    if (symlink(outside, p) != 0) perror("symlink x");
    sprintf(p, "%s/d", target);
    if (symlink(odir, p) != 0) perror("symlink d");
    sprintf(p, "%s/l", target);
    mkdir(p, 0700);
    sprintf(q, "%s/l/keep", target);
    write_file(q, "keep", 0644);
    sprintf(p, "%s/q", target);
    if (mkfifo(p, 0600) != 0) perror("mkfifo q");

    g_blobs[0] =
        "{\"nodes\":["
        "{\"name\":\"x\",\"type\":\"file\",\"mode\":420,\"size\":0,"
        "\"content\":[]},"
        "{\"name\":\"d\",\"type\":\"dir\",\"mode\":448,"
        "\"subtree\":\"" TREE_ID "\"},"
        "{\"name\":\"l\",\"type\":\"symlink\",\"linktarget\":\"x\"},"
        "{\"name\":\"q\",\"type\":\"file\",\"mode\":420,\"size\":0,"
        "\"content\":[]}"
        "]}";
    g_blobs[1] = "{\"nodes\":[{\"name\":\"inner\",\"type\":\"file\","
                 "\"mode\":420,\"size\":0,\"content\":[]}]}";
    g_blobs[2] = NULL;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL over_links: rc %d, want %d (folder at l)\n",
                rc, LCSAS_TREE_INCOMPLETE);
        fails++;
    }
    read_file(outside, buf, sizeof buf);
    if (strcmp(buf, "OUTSIDE") != 0) {
        fprintf(stderr, "FAIL over_links: wrote through the link x\n");
        fails++;
    }
    if (path_exists(odir, "inner")
            || stat(odir, &st) != 0 || (st.st_mode & 0777) != 0751) {
        fprintf(stderr, "FAIL over_links: wrote through the link d\n");
        fails++;
    }
    sprintf(p, "%s/x", target);
    if (lstat(p, &st) != 0 || !S_ISREG(st.st_mode)) {
        fprintf(stderr, "FAIL over_links: x is not a regular file\n");
        fails++;
    }
    sprintf(p, "%s/d", target);
    if (lstat(p, &st) != 0 || !S_ISDIR(st.st_mode)
            || !path_exists(p, "inner")) {
        fprintf(stderr, "FAIL over_links: d is not a real folder\n");
        fails++;
    }
    sprintf(p, "%s/q", target);
    if (lstat(p, &st) != 0 || !S_ISREG(st.st_mode)) {
        fprintf(stderr, "FAIL over_links: the FIFO q was not replaced\n");
        fails++;
    }
    if (lstat(q, &st) != 0
            || !failures_has(target,
                             "a folder with this name is already there")) {
        fprintf(stderr, "FAIL over_links: folder l removed or not listed\n");
        fails++;
    }
    rmrf(target);
    rmrf(odir);
    unlink(outside);
}


static void test_malformed_nodes(void)
{
    /* #783: a node with no name or no type is an error, not a silent
     * skip; a link whose name the file system refuses (over 255 bytes)
     * is an error too. */
    static char blob[2048];
    char *target = mktarget();
    char longname[301];
    memset(longname, 'n', 300);
    longname[300] = '\0';
    sprintf(blob,
            "{\"nodes\":["
            "{\"type\":\"file\",\"content\":[]},"
            "{\"name\":\"notype\"},"
            "{\"name\":\"%s\",\"type\":\"symlink\",\"linktarget\":\"t\"}"
            "]}", longname);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE
            || failure_rows(target) != 3
            || !failures_has(target, "unknown item type: ?")
            || !failures_has(target, "link not created: ")) {
        fprintf(stderr, "FAIL malformed_nodes: list is wrong:\n%s\n", g_list);
        fails++;
    }
    rmrf(target);
}

static void test_read_only_target(void)
{
    /* #784: a link that cannot be removed is reported, never written
     * through; #783: when the list cannot be written the restore says
     * so and carries on.  Root ignores the read-only mode: skip. */
    char *target;
    char outside[512], p[512], buf[64];
    if (geteuid() == 0) return;
    target = mktarget();
    sprintf(outside, "%s_outside", target);
    write_file(outside, "OUTSIDE", 0644);
    sprintf(p, "%s/x", target);
    if (symlink(outside, p) != 0) perror("symlink x");
    chmod(target, 0555);
    g_blobs[0] = "{\"nodes\":[{\"name\":\"x\",\"type\":\"symlink\","
                 "\"linktarget\":\"y\"}]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL read_only_target: not incomplete\n");
        fails++;
    }
    read_file(outside, buf, sizeof buf);
    if (strcmp(buf, "OUTSIDE") != 0 || !link_is(target, "x", outside)) {
        fprintf(stderr, "FAIL read_only_target: link touched\n");
        fails++;
    }
    rmrf(target);
    unlink(outside);
}


static void test_list_rows_visible(void)
{
    /* #783: a row shows a name the way tier 3's _visible() does: valid
     * UTF-8 as is, every other byte as \xNN.  The refused name holds
     * '/' and raw bytes: e-acute, euro, U+0800, U+D7FF, U+10000,
     * U+10FFFF (all valid), then 0xFF, a bad second byte, a bad third
     * byte and a truncated sequence (all not). */
    static const char name[] =
        "\xc3\xa9\xe2\x82\xac\xe0\xa0\x80\xed\x9f\xbf"
        "\xf0\x90\x80\x80\xf4\x8f\xbf\xbf"
        "\xff\xe2\x28\xe2\x82\x28/\xc3";
    static const char want[] =
        "\xc3\xa9\xe2\x82\xac\xe0\xa0\x80\xed\x9f\xbf"
        "\xf0\x90\x80\x80\xf4\x8f\xbf\xbf"
        "\\xff\\xe2(\\xe2\\x82(/\\xc3\t"
        "name refused: the name holds '/'\t\n";
    static char blob[512];
    char *target = mktarget();
    const char *row;
    sprintf(blob, "{\"nodes\":[{\"name\":\"%s\",\"type\":\"file\","
            "\"content\":[]}]}", name);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    (void)run_scripted(target);
    (void)read_failures(target);
    row = strstr(g_list, "blob_id\n");
    row = row ? strchr(row, '\n') + 1 : "";
    if (strncmp(row, target, strlen(target)) == 0) {
        row += strlen(target) + 1;                    /* past "<target>/" */
    }
    if (strcmp(row, want) != 0) {
        fprintf(stderr, "FAIL list_rows_visible: row is %s\n", row);
        fails++;
    }
    rmrf(target);
}

static void test_link_target_raw_limits(void)
{
    /* #852: linktarget_raw too long for the base64 buffer, decoding to
     * more than 4095 bytes, or badly stored; and a badly stored plain
     * linktarget.  Each is an error; nothing is made. */
    static char blob[16384];
    char *target = mktarget();
    char a6000[6001], a5500[5501];
    memset(a6000, 'A', 6000);
    a6000[6000] = '\0';
    memset(a5500, 'A', 5500);
    a5500[5500] = '\0';
    sprintf(blob,
            "{\"nodes\":["
            "{\"name\":\"r1\",\"type\":\"symlink\",\"linktarget_raw\":\"%s\"},"
            "{\"name\":\"r2\",\"type\":\"symlink\",\"linktarget_raw\":\"%s\"},"
            "{\"name\":\"r3\",\"type\":\"symlink\","
            "\"linktarget_raw\":\"QQ\\q\"},"
            "{\"name\":\"t1\",\"type\":\"symlink\",\"linktarget\":\"a\\q\"}"
            "]}", a6000, a5500);
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE
            || failure_rows(target) != 4
            || path_exists(target, "r1") || path_exists(target, "r2")
            || path_exists(target, "r3") || path_exists(target, "t1")) {
        fprintf(stderr, "FAIL raw_limits: list is wrong:\n%s\n", g_list);
        fails++;
    }
    rmrf(target);
}

static void test_file_at_link_path(void)
{
    /* #784: a regular file where the snapshot has a link or a folder
     * is replaced (only folders are never removed). */
    char *target = mktarget();
    char p[512];
    struct stat st;
    sprintf(p, "%s/l", target);
    write_file(p, "old", 0644);
    sprintf(p, "%s/d", target);
    write_file(p, "old", 0644);
    g_blobs[0] = "{\"nodes\":["
                 "{\"name\":\"l\",\"type\":\"symlink\",\"linktarget\":\"t\"},"
                 "{\"name\":\"d\",\"type\":\"dir\",\"mode\":493}"
                 "]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) != 0 || !link_is(target, "l", "t")
            || lstat(p, &st) != 0 || !S_ISDIR(st.st_mode)) {
        fprintf(stderr, "FAIL file_at_link_path\n");
        fails++;
    }
    rmrf(target);
}

static void test_root_setuid_kept(void)
{
    /* #785: as root, the owner is set before the mode (a change of
     * owner clears setuid/setgid).  Go mode: bit 23 setuid, bit 22
     * setgid; 8389101 = setuid + 0755, 4194797 = setgid + 0755. */
    char *target;
    char p[512];
    struct stat st;
    if (geteuid() != 0) {
        printf("test_tree: root_setuid SKIP (not root)\n");
        return;
    }
    target = mktarget();
    g_blobs[0] =
        "{\"nodes\":["
        "{\"name\":\"su\",\"type\":\"file\",\"mode\":8389101,"
        "\"uid\":1234,\"gid\":1234,\"size\":0,\"content\":[]},"
        "{\"name\":\"sg\",\"type\":\"file\",\"mode\":4194797,"
        "\"uid\":1234,\"gid\":1234,\"size\":0,\"content\":[]}"
        "]}";
    g_blobs[1] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL root_setuid: rc != 0\n");
        fails++;
    }
    sprintf(p, "%s/su", target);
    if (stat(p, &st) != 0 || (st.st_mode & 07777) != 04755
            || st.st_uid != 1234) {
        fprintf(stderr, "FAIL root_setuid: su mode %o uid %ld\n",
                (unsigned)(st.st_mode & 07777), (long)st.st_uid);
        fails++;
    }
    sprintf(p, "%s/sg", target);
    if (stat(p, &st) != 0 || (st.st_mode & 07777) != 02755
            || st.st_gid != 1234) {
        fprintf(stderr, "FAIL root_setuid: sg mode %o gid %ld\n",
                (unsigned)(st.st_mode & 07777), (long)st.st_gid);
        fails++;
    }
    rmrf(target);
}

/* ── tests ──────────────────────────────────────────────────────── */

static void test_path_too_long(void)
{
    /* 250-char dir names: after ~16 levels the joined path exceeds the
     * 4096-byte node_path buffer.  With a generous depth cap the
     * path-length guard must fire first.  #1219: the folder there is
     * listed as what it is, and the walk ends as one that listed an
     * item: it used to stop the whole restore. */
    char *target = mktarget();
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = deep_chain_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;   /* let the path guard win, not depth */

    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    if (rc != LCSAS_TREE_INCOMPLETE || failure_rows(target) != 1
            || !failures_has(target, "aaa/\tthe path is too long "
                                     "(over 4095 bytes)\t")) {
        fprintf(stderr,
                "FAIL path_too_long: rc %d, %d rows, or not the path "
                "guard's\n", rc, failure_rows(target));
        fails++;
    }
    rmrf(target);
}

static void test_depth_cap(void)
{
    /* Short names so the path guard never fires; the depth cap must
     * stop the otherwise-infinite chain. */
    char *target = mktarget();
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = deep_chain_short;  /* short names: only depth can stop it */
    g_call = 0;
    lcsas_tree_max_depth = 4;

    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    if (rc == 0) {
        fprintf(stderr,
                "FAIL depth_cap: expected rc != 0 at depth 4, got 0\n");
        fails++;
    }
    rmrf(target);
}

static void test_malformed_no_crash(void)
{
    char *target = mktarget();
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = garbage_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;

    /* The contract is "doesn't crash"; rc may be 0 or non-zero
     * depending on how the parser classifies the garbage element. */
    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    (void)rc;
    rmrf(target);
}

static void test_root_not_object(void)
{
    /* A tree blob that parses as valid JSON but whose root is an array,
     * not an object, must be rejected (rc != 0) - the reject distinct
     * from the parse-fail path (#383). */
    char *target = mktarget();
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = not_object_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;

    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    if (rc == 0) {
        fprintf(stderr,
                "FAIL root_not_object: expected rc != 0, got 0\n");
        fails++;
    }
    rmrf(target);
}

static void test_symlink_embedded_nul_skipped(void)
{
    /* A symlink node whose linktarget decodes to a string containing an
     * embedded NUL must be SKIPPED, not created - the path-safety guard
     * (#383).  The walk continues cleanly; no target/lnk may appear. */
    char *target = mktarget();
    char linkpath[512];
    struct stat st;
    lcsas_master_key mk;
    lcsas_blob_index ix;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = symlink_nul_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;

    (void)lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                             target, target, NULL, NULL);
    sprintf(linkpath, "%s/lnk", target);
    if (lstat(linkpath, &st) == 0) {
        fprintf(stderr,
                "FAIL symlink_nul: unsafe symlink with embedded-NUL "
                "target was created at %s\n", linkpath);
        fails++;
    }
    rmrf(target);
}

/* #1219: the reason for a folder over the token ceiling. */
#define TOO_MANY "the folder has too many entries for this program " \
    "(LCSAS_MAX_JSON_MIB)"

static void listed(const char *target, const char *name, const char *reason,
                   const char *tag);

static void test_tree_blob_too_large(void)
{
    /* With the JSON token-buffer ceiling clamped tiny, a multi-token
     * tree blob overflows the token cap: lcsas_json_parse_alloc returns
     * -2 and the folder is listed (#1219), never cut short (#383).
     * Same clamp technique as T1C-01 (test_repo.c). */
    char *target = mktarget();
    size_t saved = lcsas_json_max_tok_bytes;
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;

    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = tiny_tree_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;
    lcsas_json_max_tok_bytes = sizeof(lcsas_json_tok);  /* -> cap 1 token */

    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    lcsas_json_max_tok_bytes = saved;
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr,
                "FAIL tree_too_large: rc %d, want INCOMPLETE\n", rc);
        fails++;
    }
    listed(target, "/", TOO_MANY, "tree_too_large");
    rmrf(target);
}

/* ── #909: unreadable data is listed, the walk goes on ──────────── */

#define ZERO_PACK \
    "0000000000000000000000000000000000000000000000000000000000000000"
#define NOT_IN_INDEX \
    "eeee000000000000000000000000000000000000000000000000000000000000"

/* A file node "<name>" with one content blob (id TREE_ID: in the
 * index), size `size`. */
#define FILE_NODE(name, size) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":" \
    #size ",\"content\":[\"" TREE_ID "\"]}"
/* The same with a blob id of its own. */
#define FILE_NODE_ID(name, size, id) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":" \
    #size ",\"content\":[\"" id "\"]}"

static int run_scripted_with(const char *target,
                             struct lcsas_disc_locator *locator)
{
    lcsas_master_key mk;
    lcsas_blob_index ix;
    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = scripted_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;
    lcsas_progress_init(&g_progress);
    g_progress.enabled = 0;
    return lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                              target, target, locator, &g_progress);
}

static void file_is(const char *target, const char *name, const char *want,
                    const char *tag)
{
    char p[1024], buf[256];
    sprintf(p, "%s/%s", target, name);
    if (!path_exists(target, name)) {
        fprintf(stderr, "FAIL %s: %s missing\n", tag, name);
        fails++;
        return;
    }
    read_file(p, buf, sizeof buf);
    if (strcmp(buf, want) != 0) {
        fprintf(stderr, "FAIL %s: %s holds '%s', want '%s'\n",
                tag, name, buf, want);
        fails++;
    }
}

/* `name` is listed with exactly `reason` (the path column is
 * target/name, or the target itself for an empty name). */
static void listed(const char *target, const char *name, const char *reason,
                   const char *tag)
{
    char row[1024];
    /* #1008: "/" is the target itself, as a folder. */
    if (strcmp(name, "/") == 0)
        sprintf(row, "\n%s/\t%s\t", target, reason);
    else if (*name) sprintf(row, "\n%s/%s\t%s\t", target, name, reason);
    else sprintf(row, "\n%s\t%s\t", target, reason);
    if (!failures_has(target, row)) {
        fprintf(stderr, "FAIL %s: no row '%s' in:\n%s\n", tag, row + 1,
                g_list);
        fails++;
    }
}

/* #1058: the partial file's name for `name`, in `out` (32 bytes). */
static const char *partial_of(const char *name, char out[32])
{
    lcsas_partial_name(name, strlen(name), out);
    return out;
}

static void no_partial(const char *target, const char *name, const char *tag)
{
    char p[512], pn[32];
    sprintf(p, "%s.lcsas-partial", name);
    if (path_exists(target, p)
            || path_exists(target, partial_of(name, pn))) {
        fprintf(stderr, "FAIL %s: a partial file of %s left behind\n",
                tag, name);
        fails++;
    }
}

/* Files a, b, z; b's one blob cannot be read (`code`).  A code the walk
 * lists gives LCSAS_TREE_INCOMPLETE, a and z restored, b listed with
 * `reason` and nothing at its path; -1 stops the walk at b. */
static void file_read_fails(int code, const char *reason, const char *tag)
{
    char *target = mktarget();
    int rc;
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("a", 2) "," FILE_NODE("b", 2) ","
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = NULL;
    g_blobs[3] = "Z\n";
    g_blobs[4] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[2] = code;
    rc = run_scripted(target);
    file_is(target, "a", "A\n", tag);
    no_partial(target, "b", tag);
    if (path_exists(target, "b")) {
        fprintf(stderr, "FAIL %s: b left at its path\n", tag);
        fails++;
    }
    if (reason) {
        if (rc != LCSAS_TREE_INCOMPLETE) {
            fprintf(stderr, "FAIL %s: rc %d, want %d\n", tag, rc,
                    LCSAS_TREE_INCOMPLETE);
            fails++;
        }
        file_is(target, "z", "Z\n", tag);
        listed(target, "b", reason, tag);
        if (failure_rows(target) != 1) {
            fprintf(stderr, "FAIL %s: %d rows, want 1\n", tag,
                    failure_rows(target));
            fails++;
        }
    } else {
        if (rc != -1) {
            fprintf(stderr, "FAIL %s: rc %d, want -1\n", tag, rc);
            fails++;
        }
        if (path_exists(target, "z") || failure_rows(target) > 0) {
            fprintf(stderr, "FAIL %s: the walk went on after -1\n", tag);
            fails++;
        }
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_909_file_read_failures(void)
{
    file_read_fails(LCSAS_REPO_ERR_NOT_FOUND,
                    "pack not found: " ZERO_PACK, "909_not_found");
    file_read_fails(LCSAS_REPO_ERR_DAMAGED,
                    "pack damaged: " ZERO_PACK, "909_damaged");
    file_read_fails(LCSAS_REPO_ERR_UNREADABLE,
                    "pack unreadable: " ZERO_PACK, "909_unreadable");
    file_read_fails(-1, NULL, "909_stop");
}

static void test_909_blob_not_in_index(void)
{
    /* An id the index does not hold, one that is not hex, and one of
     * the wrong length: each file is listed and the walk goes on. */
    char *target = mktarget();
    static char blob[1024];
    int rc;
    /* Built in parts: C89 allows string literals of 509 bytes. */
    strcpy(blob, "{\"nodes\":["
                 "{\"name\":\"x\",\"type\":\"file\",\"size\":1,"
                 "\"content\":[\"" NOT_IN_INDEX "\"]},"
                 "{\"name\":\"g\",\"type\":\"file\",\"size\":1,\"content\":"
                 "[\"gggggggggggggggggggggggggggggggggggggggggggggggggggggggg"
                 "gggggggg\"]},");
    strcat(blob, "{\"name\":\"s\",\"type\":\"file\",\"size\":1,"
                 "\"content\":[\"abc\"]},"
                 "{\"name\":\"l\",\"type\":\"file\",\"size\":1,\"content\":"
                 "[\"" TREE_ID "123456\"]},"
                 FILE_NODE("z", 2) "]}");
    g_blobs[0] = blob;
    g_blobs[1] = "Z\n";
    g_blobs[2] = NULL;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_index: rc %d\n", rc);
        fails++;
    }
    listed(target, "x", "blob not in index: " NOT_IN_INDEX, "909_index");
    listed(target, "g", "blob not in index: gggggggggggggggggggggggggggggggg"
           "gggggggggggggggggggggggggggggggg", "909_index");
    listed(target, "s", "blob not in index: abc", "909_index");
    /* An id longer than 64 characters: its first 64 are shown. */
    listed(target, "l", "blob not in index: " TREE_ID, "909_index");
    file_is(target, "z", "Z\n", "909_index");
    if (path_exists(target, "x") || path_exists(target, "g")
            || path_exists(target, "s")) {
        fprintf(stderr, "FAIL 909_index: a listed file was left\n");
        fails++;
    }
    rmrf(target);
}

static void test_909_older_copy_kept(void)
{
    /* An earlier restore left b (0640, "old"); this run cannot read b's
     * data: b stays exactly as it was. */
    char *target = mktarget();
    char p[512];
    struct stat st;
    sprintf(p, "%s/b", target);
    write_file(p, "older\n", 0640);
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("b", 4) "]}";
    g_blobs[1] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[1] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_older: rc not INCOMPLETE\n");
        fails++;
    }
    file_is(target, "b", "older\n", "909_older");
    if (stat(p, &st) != 0 || (st.st_mode & 07777) != 0640) {
        fprintf(stderr, "FAIL 909_older: mode changed\n");
        fails++;
    }
    no_partial(target, "b", "909_older");
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_909_partial_file(void)
{
    /* The new content replaces an older file only when complete, and a
     * link left at the partial file's path is never written through. */
    char *target = mktarget();
    char p[512], outside[512], buf[64], pn[32];
    struct stat st;
    sprintf(outside, "%s.outside", target);
    write_file(outside, "outside\n", 0644);
    sprintf(p, "%s/b", target);
    write_file(p, "older\n", 0644);
    sprintf(p, "%s/%s", target, partial_of("b", pn));
    if (symlink(outside, p) != 0) {
        fprintf(stderr, "FAIL 909_partial: symlink\n");
        fails++;
    }
    g_blobs[0] = "{\"nodes\":[{\"name\":\"b\",\"type\":\"file\",\"mode\":"
                 "416,\"size\":4,\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = "new\n";
    g_blobs[2] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 909_partial: rc != 0\n");
        fails++;
    }
    file_is(target, "b", "new\n", "909_partial");
    sprintf(p, "%s/b", target);
    if (stat(p, &st) != 0 || (st.st_mode & 07777) != 0640) {
        fprintf(stderr, "FAIL 909_partial: b mode %o, want 640\n",
                (unsigned)(st.st_mode & 07777));
        fails++;
    }
    no_partial(target, "b", "909_partial");
    read_file(outside, buf, sizeof buf);
    if (strcmp(buf, "outside\n") != 0) {
        fprintf(stderr, "FAIL 909_partial: wrote through the link\n");
        fails++;
    }
    /* A folder at the partial file's path: #1187 the file is listed
     * and the walk goes on, as in tier 3; the folder and the file
     * already there are kept. */
    sprintf(p, "%s/%s", target, partial_of("b", pn));
    mkdir(p, 0700);
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("b", 9) "]}";   /* not a resume */
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_partial: a folder in the way, rc != 4\n");
        fails++;
    }
    file_is(target, "b", "new\n", "909_partial_dir");
    {
        char why[128];
        sprintf(why, "a folder with this name is already there: %s", pn);
        listed(target, "b", why, "909_partial_dir");
    }
    if (!path_exists(target, pn)) {
        fprintf(stderr, "FAIL 909_partial: the folder in the way is gone\n");
        fails++;
    }
    rmrf(target);
    unlink(outside);
}

static void test_909_resume_removes_stale_partial(void)
{
    /* A finished file is skipped, and the partial file a killed later
     * run left next to it is removed (tier 3 does the same). */
    char *target = mktarget();
    char p[512], pn[32];
    struct utimbuf ub;
    sprintf(p, "%s/f", target);
    write_file(p, "abc", 0644);
    ub.actime = ub.modtime = (time_t)1577836800L;
    (void)utime(p, &ub);
    sprintf(p, "%s/%s", target, partial_of("f", pn));
    write_file(p, "a", 0600);
    /* #1133: a file with data has content. */
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":420,\"size\":3,"
                 "\"mtime\":\"2020-01-01T00:00:00Z\","
                 "\"content\":[\"" ABC_ID "\"]}]}";
    g_blobs[1] = "xyz";
    g_blobs[2] = NULL;
    g_loc.length = 35;      /* 3 bytes, the IV and the MAC */
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 909_resume: rc != 0\n");
        fails++;
    }
    file_is(target, "f", "abc", "909_resume");
    no_partial(target, "f", "909_resume");
    g_loc.length = 0;
    rmrf(target);
}

static void test_909_folder_listing_fails(void)
{
    /* sub's tree blob cannot be read: sub is made (with its own mode),
     * listed once, and z after it is restored.  A subtree id that is
     * not hex is listed as not in the index. */
    char *target = mktarget();
    char p[512];
    struct stat st;
    int rc;
    g_blobs[0] = "{\"nodes\":["
                 FILE_NODE("a", 2) ","
                 "{\"name\":\"sub\",\"type\":\"dir\",\"mode\":488,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 "{\"name\":\"bad\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"gggggggggggggggggggggggggggggggggggggggggggg"
                 "gggggggggggggggggggg\"},"
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = NULL;          /* sub's listing */
    g_blobs[3] = "Z\n";
    g_blobs[4] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[2] = LCSAS_REPO_ERR_DAMAGED;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_folder: rc %d\n", rc);
        fails++;
    }
    file_is(target, "a", "A\n", "909_folder");
    file_is(target, "z", "Z\n", "909_folder");
    /* #1008: a folder's path ends in "/". */
    listed(target, "sub/", "pack damaged: " ZERO_PACK, "909_folder");
    listed(target, "bad/", "blob not in index: gggggggggggggggggggggggggggg"
           "gggggggggggggggggggggggggggggggggggg", "909_folder");
    if (failure_rows(target) != 2) {
        fprintf(stderr, "FAIL 909_folder: %d rows, want 2\n",
                failure_rows(target));
        fails++;
    }
    sprintf(p, "%s/sub", target);
    if (stat(p, &st) != 0 || !S_ISDIR(st.st_mode)
            || (st.st_mode & 07777) != 0750 || count_entries(p) != 0) {
        fprintf(stderr, "FAIL 909_folder: sub is not an empty 0750 folder\n");
        fails++;
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_909_root_listing_fails(void)
{
    /* The snapshot's own tree cannot be read: the target is listed
     * (#1008: its path, as a folder's, ends in "/"), and the walk ends
     * INCOMPLETE. */
    char *target = mktarget();
    g_blobs[0] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[0] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_root: rc not INCOMPLETE\n");
        fails++;
    }
    listed(target, "/", "pack not found: " ZERO_PACK, "909_root");
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_1008_counts(void)
{
    /* What main's closing lines are made of: items made that are not
     * folders (a, z, the link l), and the rows: the folder sub and the
     * file b, both on a disc the reader answered 's' for (the locator's
     * last_miss_skipped): "pack not found" rows, with no NOT RESTORED
     * line.  A file an earlier run finished counts its bytes. */
    char *target = mktarget();
    lcsas_disc_locator loc;
    memset(&loc, 0, sizeof loc);
    loc.last_miss_skipped = 1;
    g_loc.length = 34;      /* 2 bytes, the IV and the MAC */
    g_blobs[0] = "{\"nodes\":["
                 FILE_NODE_ID("a", 2, A_ID) ","
                 "{\"name\":\"sub\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("b", 2) ","
                 "{\"name\":\"l\",\"type\":\"symlink\",\"linktarget\":\"a\"},"
                 FILE_NODE_ID("z", 2, Z_ID) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = NULL;          /* sub's listing */
    g_blobs[3] = NULL;          /* b's data */
    g_blobs[4] = "Z\n";
    g_blobs[5] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[2] = LCSAS_REPO_ERR_NOT_FOUND;
    g_fail_codes[3] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted_with(target, &loc) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1008_counts: rc not INCOMPLETE\n");
        fails++;
    }
    listed(target, "sub/", "pack not found: " ZERO_PACK, "1008_counts");
    listed(target, "b", "pack not found: " ZERO_PACK, "1008_counts");
    if (g_progress.files_done != 3 || g_progress.bytes_done != 4
            || g_progress.items_failed != 2 || g_progress.items_missing != 2
            || g_progress.items_listed != 0) {
        fprintf(stderr, "FAIL 1008_counts: done %llu bytes %llu failed %lu "
                "missing %lu listed %lu\n", g_progress.files_done,
                g_progress.bytes_done, g_progress.items_failed,
                g_progress.items_missing, g_progress.items_listed);
        fails++;
    }
    /* Again: a and z were finished by that run, so no data is read for
     * them (the calls are the root, sub's listing and b's data), and
     * their bytes count all the same. */
    g_blobs[1] = NULL;
    g_blobs[2] = NULL;
    g_blobs[3] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[1] = LCSAS_REPO_ERR_NOT_FOUND;
    g_fail_codes[2] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted_with(target, &loc) != LCSAS_TREE_INCOMPLETE
            || g_progress.files_done != 3 || g_progress.bytes_done != 4) {
        fprintf(stderr, "FAIL 1008_counts: resumed run done %llu bytes %llu\n",
                g_progress.files_done, g_progress.bytes_done);
        fails++;
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_loc.length = 0;
    rmrf(target);

    /* A hardlink counts its file's size, or 0 when its node has none:
     * a and b share an inode; b (no "size") is made as a link to a. */
    target = mktarget();
    g_blobs[0] = "{\"nodes\":["
                 "{\"name\":\"a\",\"type\":\"file\",\"mode\":420,"
                 "\"size\":2,\"inode\":42,\"links\":2,"
                 "\"content\":[\"" TREE_ID "\"]},"
                 "{\"name\":\"b\",\"type\":\"file\",\"mode\":420,"
                 "\"inode\":42,\"links\":2,"
                 "\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = NULL;
    if (run_scripted(target) != 0 || g_progress.files_done != 2
            || g_progress.bytes_done != 2) {
        fprintf(stderr, "FAIL 1008_counts: hardlink done %llu bytes %llu\n",
                g_progress.files_done, g_progress.bytes_done);
        fails++;
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_1134_skip_unreadable(void)
{
    /* #1134: 's' for the disc of a pack that could not be read: the
     * folder sub and the file b are listed "pack unreadable", quietly
     * (skip_caused: no NOT RESTORED line, as for "pack not found"),
     * and the walk goes on to z. */
    char *target = mktarget();
    lcsas_disc_locator loc;
    char errpath[512], err[4096];
    int saved, fd, rc;
    FILE *f;
    size_t n;
    memset(&loc, 0, sizeof loc);
    loc.last_miss_skipped = 1;
    g_blobs[0] = "{\"nodes\":["
                 "{\"name\":\"sub\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("b", 2) "," FILE_NODE("z", 2) "]}";
    g_blobs[1] = NULL;          /* sub's listing */
    g_blobs[2] = NULL;          /* b's data */
    g_blobs[3] = "Z\n";
    g_blobs[4] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[1] = LCSAS_REPO_ERR_UNREADABLE;
    g_fail_codes[2] = LCSAS_REPO_ERR_UNREADABLE;
    sprintf(errpath, "%s.stderr", target);
    fflush(stderr);
    saved = dup(2);
    fd = open(errpath, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (saved >= 0 && fd >= 0) dup2(fd, 2);
    if (fd >= 0) close(fd);
    rc = run_scripted_with(target, &loc);
    fflush(stderr);
    if (saved >= 0) {
        dup2(saved, 2);
        close(saved);
    }
    err[0] = '\0';
    f = fopen(errpath, "r");
    if (f) {
        n = fread(err, 1, sizeof err - 1, f);
        err[n] = '\0';
        fclose(f);
    }
    unlink(errpath);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1134_skip: rc not INCOMPLETE\n");
        fails++;
    }
    if (strstr(err, "NOT RESTORED") != NULL) {
        fprintf(stderr, "FAIL 1134_skip: a NOT RESTORED line:\n%s\n", err);
        fails++;
    }
    listed(target, "sub/", "pack unreadable: " ZERO_PACK, "1134_skip");
    listed(target, "b", "pack unreadable: " ZERO_PACK, "1134_skip");
    file_is(target, "z", "Z\n", "1134_skip");
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_1008_progress_lines(void)
{
    /* The line has the snapshot's totals when it has them. */
    lcsas_progress p;
    lcsas_progress_init(&p);
    lcsas_progress_start(&p);
    p.files_total = 73;
    p.bytes_total = 5LL * 1024 * 1024;
    p.files_done = 13;
    p.bytes_done = 2ULL * 1024 * 1024;
    lcsas_progress_start(&p);
    lcsas_progress_finish(&p);
    p.enabled = 0;
    lcsas_progress_start(&p);
    lcsas_progress_start(NULL);
}

/* The progress lines `p` prints when it is asked `times` times whether
 * one is due: counted off a file put in the place of stderr. */
static int
timed_lines(lcsas_progress *p, int times)
{
    FILE *log = tmpfile();
    char line[256];
    int n = 0;
    int saved = dup(2);
    fflush(stderr);
    if (log == NULL || saved < 0) return -1;
    dup2(fileno(log), 2);
    while (times-- > 0) lcsas_progress_tick(p, 1000);
    fflush(stderr);
    dup2(saved, 2);
    close(saved);
    rewind(log);
    while (fgets(line, sizeof line, log) != NULL) {
        if (strstr(line, "[lcsas-restore] progress: ") != NULL) n++;
    }
    fclose(log);
    return n;
}

static void test_1303_progress_by_time(void)
{
    /* Not by the number of blobs: a line after 5 seconds, then one
     * every 30.  The time of the last line is moved back, not waited
     * for. */
    lcsas_progress p;
    int n[5];
    lcsas_progress_init(&p);
    n[0] = timed_lines(&p, 500);        /* no time has passed */
    p.last_line = time(NULL) - 6;
    n[1] = timed_lines(&p, 500);        /* the first: after 5 s */
    p.last_line = time(NULL) - 15;
    n[2] = timed_lines(&p, 500);        /* the next: not after 15 s */
    p.last_line = time(NULL) - 31;
    n[3] = timed_lines(&p, 500);        /* but after 30 s */
    p.last_line = time(NULL) + 7200;    /* the clock was set back 2 h */
    n[4] = timed_lines(&p, 500);
    if (n[0] != 0 || n[1] != 1 || n[2] != 0 || n[3] != 1 || n[4] != 0
            || p.last_line > time(NULL)) {
        fprintf(stderr, "FAIL 1303 progress by time: %d %d %d %d %d\n",
                n[0], n[1], n[2], n[3], n[4]);
        fails++;
    }
}

static void test_909_quit_stops(void)
{
    /* 'q' at the disc prompt (the locator's reader_quit): the walk
     * stops (main exits 75), nothing is listed, and the file it was
     * writing is not left behind. */
    char *target = mktarget();
    lcsas_disc_locator loc;
    memset(&loc, 0, sizeof loc);
    loc.reader_quit = 1;
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("a", 2) "," FILE_NODE("b", 2) ","
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = NULL;
    g_blobs[3] = "Z\n";
    g_blobs[4] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[2] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted_with(target, &loc) != -1) {
        fprintf(stderr, "FAIL 909_quit: the walk did not stop\n");
        fails++;
    }
    file_is(target, "a", "A\n", "909_quit");
    if (path_exists(target, "b") || path_exists(target, "z")
            || failure_rows(target) > 0) {
        fprintf(stderr, "FAIL 909_quit: b, z or a row is there\n");
        fails++;
    }
    no_partial(target, "b", "909_quit");
    /* The same at a folder's listing. */
    g_blobs[0] = NULL;
    g_fail_codes[0] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted_with(target, &loc) != -1 || failure_rows(target) > 0) {
        fprintf(stderr, "FAIL 909_quit: a listing after q was listed\n");
        fails++;
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_909_hardlink_not_to_failed_file(void)
{
    /* a and b are one hardlinked file.  An earlier restore left an old
     * a; this run cannot read a's data.  b must get its own content,
     * never a link to the old a. */
    char *target = mktarget();
    char pa[512], pb[512];
    struct stat sa, sb;
    sprintf(pa, "%s/a", target);
    sprintf(pb, "%s/b", target);
    write_file(pa, "older\n", 0644);
    g_blobs[0] = "{\"nodes\":["
                 "{\"name\":\"a\",\"type\":\"file\",\"mode\":420,\"size\":4,"
                 "\"inode\":42,\"links\":2,\"content\":[\"" TREE_ID "\"]},"
                 "{\"name\":\"b\",\"type\":\"file\",\"mode\":420,\"size\":4,"
                 "\"inode\":42,\"links\":2,\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = NULL;
    g_blobs[2] = "new\n";
    g_blobs[3] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[1] = LCSAS_REPO_ERR_NOT_FOUND;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 909_hardlink: rc not INCOMPLETE\n");
        fails++;
    }
    file_is(target, "a", "older\n", "909_hardlink");
    file_is(target, "b", "new\n", "909_hardlink");
    if (stat(pa, &sa) == 0 && stat(pb, &sb) == 0 && sa.st_ino == sb.st_ino) {
        fprintf(stderr, "FAIL 909_hardlink: b is a link to the old a\n");
        fails++;
    }
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    rmrf(target);
}

static void test_909_readonly_stale_partial(void)
{
    /* #655 meets #909: a killed run of an older build left a read-only
     * (0444) part-written file at the partial file's path.  It is made
     * writable and reused (lcsas_create_file's retry), and the finished
     * file ends at its own mode with no partial file left. */
    char *target = mktarget();
    char p[512], pn[32];
    struct stat st;
    sprintf(p, "%s/%s", target, partial_of("f", pn));
    write_file(p, "xx", 0444);
    /* #1133: a file with data has content. */
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":292,\"size\":5,\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = "hello";
    g_blobs[2] = NULL;
    if (geteuid() == 0) {   /* root ignores the mode: nothing to retry */
        rmrf(target);
        return;
    }
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 909_ro_partial: rc != 0\n");
        fails++;
    }
    sprintf(p, "%s/f", target);
    if (stat(p, &st) != 0 || st.st_size != 5
            || (st.st_mode & 07777) != 0444) {
        fprintf(stderr, "FAIL 909_ro_partial: f not restored at 0444\n");
        fails++;
    }
    no_partial(target, "f", "909_ro_partial");
    rmrf(target);
}

static void test_1058_partial_name(void)
{
    /* The same name tier 3 gives (test_restic_fallback.py pins the same
     * vectors): a plain name and one with a byte that is not UTF-8. */
    char pn[32];
    lcsas_partial_name("b", 1, pn);
    if (strcmp(pn, ".lcsas-3e23e8160039594a.partial") != 0) {
        fprintf(stderr, "FAIL 1058_name: b -> %s\n", pn);
        fails++;
    }
    lcsas_partial_name("caf\xe9", 4, pn);
    if (strcmp(pn, ".lcsas-dafd66c0b98965e6.partial") != 0
            || strlen(pn) != 31) {
        fprintf(stderr, "FAIL 1058_name: caf\\xe9 -> %s\n", pn);
        fails++;
    }
}

static void test_1058_long_names(void)
{
    /* Names of 254 and 255 bytes restore (the old "<name>.lcsas-partial"
     * passed NAME_MAX and stopped the walk), and so does z after them.
     * An old-style partial file of z is removed; one that is a folder
     * (y's) is left alone. */
    char *target = mktarget();
    static char blob[2048];
    char n254[256], n255[256], p[1024];
    struct stat st;
    memset(n254, 'a', 250);
    strcpy(n254 + 250, ".txt");
    memset(n255, 'b', 251);
    strcpy(n255 + 251, ".txt");
    sprintf(blob, "{\"nodes\":["
            "{\"name\":\"%s\",\"type\":\"file\",\"mode\":420,\"size\":2,"
            "\"content\":[\"" TREE_ID "\"]},"
            "{\"name\":\"%s\",\"type\":\"file\",\"mode\":420,\"size\":2,"
            "\"content\":[\"" TREE_ID "\"]},", n254, n255);
    strcat(blob, "{\"name\":\"y\",\"type\":\"file\",\"mode\":420,\"size\":2,"
                 "\"content\":[\"" TREE_ID "\"]},"
                 FILE_NODE("z", 2) "]}");
    sprintf(p, "%s/z.lcsas-partial", target);
    write_file(p, "old", 0600);
    sprintf(p, "%s/y.lcsas-partial", target);
    mkdir(p, 0700);
    g_blobs[0] = blob;
    g_blobs[1] = "A\n";
    g_blobs[2] = "B\n";
    g_blobs[3] = "Y\n";
    g_blobs[4] = "Z\n";
    g_blobs[5] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 1058_long: rc != 0\n");
        fails++;
    }
    file_is(target, n254, "A\n", "1058_long");
    file_is(target, n255, "B\n", "1058_long");
    file_is(target, "z", "Z\n", "1058_long");
    no_partial(target, n255, "1058_long");
    no_partial(target, "z", "1058_long");
    sprintf(p, "%s/y.lcsas-partial", target);
    if (stat(p, &st) != 0 || !S_ISDIR(st.st_mode)) {
        fprintf(stderr, "FAIL 1058_long: a folder y.lcsas-partial was "
                "removed\n");
        fails++;
    }
    rmrf(target);
}

/* ── #1059 / #1060: errors the target file system gives one item ─── */

#define TOO_LONG "the name is too long for the target file system"
#define TOO_BIG  "the file is too big for the target file system"

static void test_1059_reasons(void)
{
    /* EINVAL and EILSEQ (a name FAT32 or exFAT cannot hold) cannot be
     * made on this test's file system: the reasons are pinned here. */
    const char *r;
    r = lcsas_target_error_reason(ENAMETOOLONG, 0);
    if (!r || strcmp(r, TOO_LONG) != 0) {
        fprintf(stderr, "FAIL 1059_reasons: ENAMETOOLONG\n"); fails++;
    }
    r = lcsas_target_error_reason(EFBIG, 1);
    if (!r || strcmp(r, TOO_BIG) != 0) {
        fprintf(stderr, "FAIL 1059_reasons: EFBIG\n"); fails++;
    }
    r = lcsas_target_error_reason(EINVAL, 1);
    if (!r || strcmp(r, TOO_BIG) != 0) {
        fprintf(stderr, "FAIL 1059_reasons: EINVAL writing\n"); fails++;
    }
    r = lcsas_target_error_reason(EINVAL, 0);
    if (!r || strcmp(r, "the target file system cannot hold this name") != 0) {
        fprintf(stderr, "FAIL 1059_reasons: EINVAL\n"); fails++;
    }
    r = lcsas_target_error_reason(EILSEQ, 0);
    if (!r || strcmp(r, "the target file system cannot hold this name") != 0) {
        fprintf(stderr, "FAIL 1059_reasons: EILSEQ\n"); fails++;
    }
    if (lcsas_target_error_reason(ENOSPC, 1)
            || lcsas_target_error_reason(EDQUOT, 0)
            || lcsas_target_error_reason(EIO, 1)) {
        fprintf(stderr, "FAIL 1059_reasons: a full disk or EIO listed\n");
        fails++;
    }
}

static void test_1059_names_too_long(void)
{
    /* A folder and a file whose names are 256 bytes (one past what the
     * file system holds) are listed, and z after them restores.  Before
     * #1059 the file stopped the walk with -1 (exit 1). */
    char *target = mktarget();
    static char blob[2048];
    char dname[257], fname[257], row[400];
    memset(dname, 'd', 256);
    dname[256] = '\0';
    memset(fname, 'f', 256);
    fname[256] = '\0';
    sprintf(blob, "{\"nodes\":["
            "{\"name\":\"%s\",\"type\":\"dir\",\"mode\":2147484141,"
            "\"subtree\":\"" TREE_ID "\"},"
            "{\"name\":\"%s\",\"type\":\"file\",\"mode\":420,\"size\":2,"
            "\"content\":[\"" TREE_ID "\"]},", dname, fname);
    strcat(blob, FILE_NODE("z", 2) "]}");
    g_blobs[0] = blob;
    g_blobs[1] = "F\n";
    g_blobs[2] = "Z\n";
    g_blobs[3] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1059_long: rc != LCSAS_TREE_INCOMPLETE\n");
        fails++;
    }
    sprintf(row, "%s/", dname);
    listed(target, row, TOO_LONG, "1059_long");
    listed(target, fname, TOO_LONG, "1059_long");
    file_is(target, "z", "Z\n", "1059_long");
    no_partial(target, fname, "1059_long");
    if (count_entries(target) != 2) {   /* z, RESTORE_FAILURES.txt */
        fprintf(stderr, "FAIL 1059_long: something else was left\n");
        fails++;
    }
    rmrf(target);
}

static void test_1059_partial_path_too_long(void)
{
    /* A folder so deep that "<folder>/f" fits in a path and the partial
     * file's path does not: the create fails with ENAMETOOLONG, f is
     * listed, and g after it is listed too (the walk went on). */
    char *base = mktarget();
    static char deep[4200];
    char comp[256];
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;
    strcpy(deep, base);
    memset(comp, 'p', 200);
    comp[200] = '\0';
    while (strlen(deep) + 201 < 4064) {
        strcat(deep, "/");
        strcat(deep, comp);
        mkdir(deep, 0700);
    }
    strcat(deep, "/");
    memset(comp, 'q', 4070 - strlen(deep));
    comp[4070 - strlen(deep)] = '\0';
    strcat(deep, comp);
    if (mkdir(deep, 0700) != 0) {
        fprintf(stderr, "FAIL 1059_deep: cannot make the deep folder\n");
        fails++;
        rmrf(base);
        return;
    }
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("f", 2) "," FILE_NODE("g", 2) "]}";
    g_blobs[1] = "F\n";
    g_blobs[2] = "G\n";
    g_blobs[3] = NULL;
    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = scripted_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;
    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID, deep, base, NULL,
                            NULL);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1059_deep: rc %d\n", rc);
        fails++;
    }
    if (!failures_has(base, "/f\t" TOO_LONG "\t")
            || !failures_has(base, "/g\t" TOO_LONG "\t")) {
        fprintf(stderr, "FAIL 1059_deep: f and g not listed:\n%s\n", g_list);
        fails++;
    }
    rmrf(base);
}

/* A file node "<name>" of size `size` (a number) and one blob. */
#define SIZED_NODE(name, size) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":" \
    size ",\"content\":[\"" TREE_ID "\"]}"

static struct rlimit g_fsize;

/* Files over `limit` bytes cannot be written (EFBIG, as on FAT32 past
 * 4 GiB); SIGXFSZ is ignored so the write fails instead. */
static void fsize_limit(rlim_t limit)
{
    struct rlimit rl;
    getrlimit(RLIMIT_FSIZE, &g_fsize);
    rl = g_fsize;
    rl.rlim_cur = limit;
    signal(SIGXFSZ, SIG_IGN);
    setrlimit(RLIMIT_FSIZE, &rl);
}

static void fsize_unlimit(void)
{
    setrlimit(RLIMIT_FSIZE, &g_fsize);
    signal(SIGXFSZ, SIG_DFL);
}

static void test_1059_write_too_big(void)
{
    /* EFBIG while the data is written lists the file; nothing is left
     * at its path and z after it restores. */
    char *target = mktarget();
    static char big[9001];
    memset(big, 'A', 9000);
    big[9000] = '\0';
    g_blobs[0] = "{\"nodes\":[" SIZED_NODE("big", "9000") ","
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = big;
    g_blobs[2] = "Z\n";
    g_blobs[3] = NULL;
    fsize_limit(8192);
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1059_efbig: rc != LCSAS_TREE_INCOMPLETE\n");
        fails++;
    }
    fsize_unlimit();
    listed(target, "big", TOO_BIG, "1059_efbig");
    file_is(target, "z", "Z\n", "1059_efbig");
    if (path_exists(target, "big")) {
        fprintf(stderr, "FAIL 1059_efbig: part of big was left\n");
        fails++;
    }
    no_partial(target, "big", "1059_efbig");
    rmrf(target);
}

static void test_1060_truncate_too_big(void)
{
    /* The file's end is set by ftruncate after its data (a tail of
     * zeros is a hole).  A size the target cannot hold used to leave a
     * short file and a clean walk; now the file is listed. */
    char *target = mktarget();
    g_blobs[0] = "{\"nodes\":[" SIZED_NODE("sparse", "20000") ","
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_zeros[1] = 19998;
    g_blobs[2] = "Z\n";
    g_blobs[3] = NULL;
    fsize_limit(8192);
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1060: rc != LCSAS_TREE_INCOMPLETE\n");
        fails++;
    }
    fsize_unlimit();
    g_zeros[1] = 0;
    listed(target, "sparse", TOO_BIG, "1060");
    file_is(target, "z", "Z\n", "1060");
    if (path_exists(target, "sparse")) {
        fprintf(stderr, "FAIL 1060: a short sparse was left\n");
        fails++;
    }
    no_partial(target, "sparse", "1060");
    rmrf(target);
}

/* ── #1219: a file whose "size" is not the length of its content ─── */

static long size_of(const char *dir, const char *name)
{
    char p[1024];
    struct stat st;
    sprintf(p, "%s/%s", dir, name);
    return lstat(p, &st) == 0 ? (long)st.st_size : -1L;
}

static void test_1219_content_length(void)
{
    /* The file changed while it was backed up: all of its content is
     * restored and nothing added to it, a tail of zeros too, with a
     * "size" that is too small, too large, or not there. */
    char *target = mktarget();
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("grew", 3) ","
                 FILE_NODE("shrank", 30000) "," FILE_NODE("tail", 2) ","
                 "{\"name\":\"none\",\"type\":\"file\",\"mode\":420,"
                 "\"content\":[\"" TREE_ID "\"]}]}";
    g_blobs[1] = "all of it\n";
    g_blobs[2] = "less\n";
    g_blobs[3] = "Z\n";
    g_blobs[4] = "N\n";
    g_blobs[5] = NULL;
    g_zeros[3] = g_zeros[4] = 10000;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 1219_length: rc != 0\n");
        fails++;
    }
    g_zeros[3] = g_zeros[4] = 0;
    file_is(target, "grew", "all of it\n", "1219_length");
    file_is(target, "shrank", "less\n", "1219_length");
    if (size_of(target, "shrank") != 5 || size_of(target, "tail") != 10002
            || size_of(target, "none") != 10002) {
        fprintf(stderr, "FAIL 1219_length: sizes %ld %ld %ld\n",
                size_of(target, "shrank"), size_of(target, "tail"),
                size_of(target, "none"));
        fails++;
    }
    rmrf(target);
}

static void test_1219_too_big_is_listed(void)
{
    /* A folder with too many entries, a file and a folder listing whose
     * blob is too big: each is listed and what follows is restored.  The
     * ceiling has room for the root folder (56 tokens), not for big. */
    char *target = mktarget();
    static char big[4096];
    size_t saved = lcsas_json_max_tok_bytes;
    int k, rc;
    strcpy(big, "{\"nodes\":[" FILE_NODE("n", 2));
    for (k = 0; k < 9; k++) strcat(big, "," FILE_NODE("n", 2));
    strcat(big, "]}");
    g_blobs[0] = "{\"nodes\":["
                 "{\"name\":\"big\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("a", 2) "," FILE_NODE("huge", 2) ","
                 "{\"name\":\"d\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = big;
    g_blobs[2] = "A\n";
    g_blobs[3] = NULL;
    g_blobs[4] = NULL;
    g_blobs[5] = "Z\n";
    g_blobs[6] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    g_fail_codes[3] = LCSAS_REPO_ERR_TOO_BIG;
    g_fail_codes[4] = LCSAS_REPO_ERR_TOO_BIG;
    lcsas_json_max_tok_bytes = 70 * sizeof(lcsas_json_tok);
    rc = run_scripted(target);
    lcsas_json_max_tok_bytes = saved;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    if (rc != LCSAS_TREE_INCOMPLETE || failure_rows(target) != 3) {
        fprintf(stderr, "FAIL 1219_too_big: rc %d, %d rows\n", rc,
                failure_rows(target));
        fails++;
    }
    listed(target, "big/", TOO_MANY, "1219_too_big");
    listed(target, "huge", "part of the backup is too big for this program",
           "1219_too_big");
    listed(target, "d/", "part of the backup is too big for this program",
           "1219_too_big");
    file_is(target, "a", "A\n", "1219_too_big");
    file_is(target, "z", "Z\n", "1219_too_big");
    rmrf(target);
}

static void test_1219_inode_of_two_files(void)
{
    /* Two file systems in one backup, no "device_id": a and b have one
     * inode number and different data, and are two files.  c, another
     * name of a, is a link to a: its data is not read (call 4 is d's). */
    char *target = mktarget();
    char p[512];
    struct stat a, b, c;
#define LINKED(name, id) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":2," \
    "\"inode\":42,\"links\":2,\"content\":[\"" id "\"]}"
#define OTHER_ID \
    "1111111111111111111111111111111111111111111111111111111111111111"
    g_blobs[0] = "{\"nodes\":[" LINKED("a", TREE_ID) ","
                 LINKED("b", OTHER_ID) "," LINKED("c", TREE_ID) ","
                 FILE_NODE("d", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = "B\n";
    g_blobs[3] = "D\n";
    g_blobs[4] = NULL;
    if (run_scripted(target) != 0) {
        fprintf(stderr, "FAIL 1219_inode: rc != 0\n");
        fails++;
    }
    file_is(target, "a", "A\n", "1219_inode");
    file_is(target, "b", "B\n", "1219_inode");
    file_is(target, "c", "A\n", "1219_inode");
    file_is(target, "d", "D\n", "1219_inode");
    memset(&a, 0, sizeof a);
    memset(&b, 0, sizeof b);
    memset(&c, 0, sizeof c);
    sprintf(p, "%s/a", target);
    (void)stat(p, &a);
    sprintf(p, "%s/b", target);
    (void)stat(p, &b);
    sprintf(p, "%s/c", target);
    (void)stat(p, &c);
    if (a.st_ino == b.st_ino || a.st_ino != c.st_ino) {
        fprintf(stderr, "FAIL 1219_inode: a and b are one file, or a and c "
                "two\n");
        fails++;
    }
    rmrf(target);
}

static void test_1219_resume_by_content(void)
{
    /* A finished file is known by the length of its content: with a
     * "size" of 9 the 3 bytes of f are kept (stored as they are, then
     * compressed), and 9 bytes are not f. */
    static const long long lengths[2][2] = { { 35, -1 }, { 99, 3 } };
    char *target = mktarget();
    char p[512];
    struct utimbuf ub;
    int k;
    sprintf(p, "%s/f", target);
    ub.actime = ub.modtime = (time_t)1577836800L;
    g_blobs[0] = "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\","
                 "\"mode\":420,\"size\":9,"
                 "\"mtime\":\"2020-01-01T00:00:00Z\","
                 "\"content\":[\"" ABC_ID "\"]}]}";
    g_blobs[1] = "xyz";
    g_blobs[2] = NULL;
    for (k = 0; k < 2; k++) {
        g_loc.length = lengths[k][0];
        g_loc.uncompressed_length = lengths[k][1];
        write_file(p, "abc", 0644);
        (void)utime(p, &ub);
        if (run_scripted(target) != 0 || g_call != 1) {
            fprintf(stderr, "FAIL 1219_resume: %d: f read again\n", k);
            fails++;
        }
        file_is(target, "f", "abc", "1219_resume");
        write_file(p, "123456789", 0644);
        (void)utime(p, &ub);
        if (run_scripted(target) != 0) {
            fprintf(stderr, "FAIL 1219_resume: %d: rc != 0\n", k);
            fails++;
        }
        file_is(target, "f", "xyz", "1219_resume");
    }
    memset(&g_loc, 0, sizeof g_loc);
    rmrf(target);
}

/* ── #1068: names that differ only in upper/lower case ──────────── */

#define CLASH "same name as another item in this folder apart from " \
    "upper/lower case or trailing dots and spaces; this computer treats them as one"

/* An empty file node with the mtime the resume check wants. */
#define EMPTY_NODE(name) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":0," \
    "\"mtime\":\"2020-01-01T00:00:00Z\",\"content\":[]}"

static void test_1068_case_clash(void)
{
    /* A file system that ignores case is made here with hard links:
     * README (finished, so the resume keeps it), and Readme and readme,
     * more names of the same file.  To this reader they are README, as
     * on Windows or macOS: the folder Readme and the file readme are
     * listed, README is not touched, and the walk goes on. */
    char *target = mktarget();
    char a[512], b[512], c[512];
    struct utimbuf ub;
    struct stat st;
    sprintf(a, "%s/README", target);
    sprintf(b, "%s/readme", target);
    sprintf(c, "%s/Readme", target);
    write_file(a, "", 0644);
    ub.actime = ub.modtime = (time_t)1577836800L;
    (void)utime(a, &ub);
    if (link(a, b) != 0 || link(a, c) != 0) {
        fprintf(stderr, "FAIL 1068_clash: no hard links here\n");
        fails++;
        rmrf(target);
        return;
    }
    g_blobs[0] = "{\"nodes\":[" EMPTY_NODE("README") ","
                 "{\"name\":\"Readme\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("readme", 2) "," FILE_NODE("z", 2) "]}";
    g_blobs[1] = "Z\n";
    g_blobs[2] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1068_clash: rc != LCSAS_TREE_INCOMPLETE\n");
        fails++;
    }
    listed(target, "Readme/", CLASH, "1068_clash");
    listed(target, "readme", CLASH, "1068_clash");
    file_is(target, "z", "Z\n", "1068_clash");
    if (stat(a, &st) != 0 || st.st_nlink != 3 || st.st_size != 0) {
        fprintf(stderr, "FAIL 1068_clash: README was changed\n");
        fails++;
    }
    no_partial(target, "readme", "1068_clash");
    rmrf(target);
}

static void test_1068_case_kept_apart(void)
{
    /* This file system keeps README and readme apart: both are made,
     * fresh and on a resume, and nothing is listed.  The folder has 40
     * more names (the table and its name buffer grow). */
    char *target = mktarget();
    static char blob[16384];
    char nm[160];
    int i, k;
    strcpy(blob, "{\"nodes\":[" EMPTY_NODE("README") "," EMPTY_NODE("readme"));
    for (i = 0; i < 40; i++) {
        sprintf(nm, ",{\"name\":\"n%03d", i);
        strcat(blob, nm);
        memset(nm, 'x', 120);
        nm[120] = '\0';
        strcat(blob, nm);
        strcat(blob, "\",\"type\":\"file\",\"mode\":420,\"size\":0,"
                     "\"content\":[]}");
    }
    strcat(blob, "]}");
    g_blobs[0] = blob;
    g_blobs[1] = NULL;
    for (k = 0; k < 2; k++) {   /* fresh, then a resume over it */
        if (run_scripted(target) != 0) {
            fprintf(stderr, "FAIL 1068_apart: run %d rc != 0\n", k);
            fails++;
        }
        if (!path_exists(target, "README") || !path_exists(target, "readme")
                || count_entries(target) != 42) {
            fprintf(stderr, "FAIL 1068_apart: run %d did not make all\n",
                    k);
            fails++;
        }
    }
    rmrf(target);
}

/* ── #1129: names apart only in trailing dots and spaces ─────────── */

static void test_1129_tail_clash(void)
{
    /* FAT32 and exFAT drop a trailing dot or space: "dot." opens "dot".
     * Made here with hard links, as for #1068: dot (finished, so the
     * resume keeps it), and "dot ", "dot." and "DOT ." more names of
     * it.  The folder "dot ", the file "dot." and "DOT ." (case and
     * tail) are listed; dot is not touched. */
    char *target = mktarget();
    char a[512], b[512], c[512], d[512];
    struct utimbuf ub;
    struct stat st;
    sprintf(a, "%s/dot", target);
    sprintf(b, "%s/dot ", target);
    sprintf(c, "%s/dot.", target);
    sprintf(d, "%s/DOT .", target);
    write_file(a, "", 0644);
    ub.actime = ub.modtime = (time_t)1577836800L;
    (void)utime(a, &ub);
    if (link(a, b) != 0 || link(a, c) != 0 || link(a, d) != 0) {
        fprintf(stderr, "FAIL 1129_clash: no hard links here\n");
        fails++;
        rmrf(target);
        return;
    }
    g_blobs[0] = "{\"nodes\":[" EMPTY_NODE("dot") ","
                 "{\"name\":\"dot \",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("dot.", 2) "," FILE_NODE("DOT .", 2) ","
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "Z\n";
    g_blobs[2] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1129_clash: rc != LCSAS_TREE_INCOMPLETE\n");
        fails++;
    }
    listed(target, "dot /", CLASH, "1129_clash");
    listed(target, "dot.", CLASH, "1129_clash");
    listed(target, "DOT .", CLASH, "1129_clash");
    file_is(target, "z", "Z\n", "1129_clash");
    if (stat(a, &st) != 0 || st.st_nlink != 4 || st.st_size != 0) {
        fprintf(stderr, "FAIL 1129_clash: dot was changed\n");
        fails++;
    }
    no_partial(target, "dot.", "1129_clash");
    rmrf(target);
}

static void test_1129_tails_kept_apart(void)
{
    /* This file system keeps "dot", "dot." and "dot. " apart, and
     * "..." and ". .": all are made, fresh and on a resume, and
     * nothing is listed. */
    char *target = mktarget();
    int k;
    g_blobs[0] = "{\"nodes\":[" EMPTY_NODE(". .") "," EMPTY_NODE("...") ","
                 EMPTY_NODE("dot") "," EMPTY_NODE("dot.") ","
                 EMPTY_NODE("dot. ") "]}";
    g_blobs[1] = NULL;
    for (k = 0; k < 2; k++) {   /* fresh, then a resume over it */
        if (run_scripted(target) != 0) {
            fprintf(stderr, "FAIL 1129_apart: run %d rc != 0\n", k);
            fails++;
        }
        if (!path_exists(target, "dot") || !path_exists(target, "dot.")
                || !path_exists(target, "dot. ")
                || !path_exists(target, "...")
                || !path_exists(target, ". .")
                || count_entries(target) != 5) {
            fprintf(stderr, "FAIL 1129_apart: run %d did not make all\n", k);
            fails++;
        }
    }
    rmrf(target);
}

/* ── #1133: tree blobs that are not the shape of a tree ─────────── */

#define BADLY "badly stored in the backup: "

/* a, the folder d whose tree blob is `doc`, z.  `want_row`: d is listed
 * as badly stored (else it is an empty folder and nothing is listed). */
static void folder_doc(const char *doc, int want_row, const char *tag)
{
    char *target = mktarget();
    char p[512];
    struct stat st;
    int rc, rows;
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("a", 2) ","
                 "{\"name\":\"d\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = doc;
    g_blobs[3] = "Z\n";
    g_blobs[4] = NULL;
    rc = run_scripted(target);
    if (rc != (want_row ? LCSAS_TREE_INCOMPLETE : 0)) {
        fprintf(stderr, "FAIL %s: rc %d\n", tag, rc);
        fails++;
    }
    file_is(target, "a", "A\n", tag);
    file_is(target, "z", "Z\n", tag);
    if (want_row) listed(target, "d/", BADLY TREE_ID, tag);
    rows = failure_rows(target);
    if (rows < 0) rows = 0;          /* no list: nothing listed */
    if (rows != (want_row ? 1 : 0)) {
        fprintf(stderr, "FAIL %s: %d rows\n", tag, rows);
        fails++;
    }
    sprintf(p, "%s/d", target);
    if (stat(p, &st) != 0 || !S_ISDIR(st.st_mode) || count_entries(p) != 0) {
        fprintf(stderr, "FAIL %s: d is not an empty folder\n", tag);
        fails++;
    }
    rmrf(target);
}

static void test_1133_folder_badly_stored(void)
{
    static char deep[100001];
    static const char *docs[13];
    int k;
    memset(deep, '[', sizeof deep - 1);
    docs[0] = "\x80";
    docs[1] = "not json";
    docs[2] = "null";
    docs[3] = "[]";
    docs[4] = "7";
    docs[5] = "\"nodes\"";
    docs[6] = "{\"nodes\": 5}";
    docs[7] = "{\"nodes\": {\"name\": \"f\"}}";
    docs[8] = "{\"nodes\": [null]}";
    docs[9] = "{\"nodes\": [{\"name\": \"f\", \"type\": \"file\"}, 3]}";
    docs[10] = "{\"nodes\": [null, " FILE_NODE("k", 2) "]}";
    docs[11] = deep;
    docs[12] = NULL;
    for (k = 0; docs[k]; k++) {
        char tag[64];
        sprintf(tag, "1133_folder[%d]", k);
        folder_doc(docs[k], 1, tag);
    }
    /* No "nodes", or null (Go's empty list): an empty folder. */
    folder_doc("{}", 0, "1133_empty[{}]");
    folder_doc("{\"nodes\": null}", 0, "1133_empty[null]");
    folder_doc("{\"nodes\": []}", 0, "1133_empty[[]]");
}

static void test_1133_root_badly_stored(void)
{
    /* The snapshot's own tree: the target is listed, as a folder. */
    char *target = mktarget();
    g_blobs[0] = "null";
    g_blobs[1] = NULL;
    if (run_scripted(target) != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1133_root: rc not INCOMPLETE\n");
        fails++;
    }
    listed(target, "/", BADLY TREE_ID, "1133_root");
    rmrf(target);
}

/* A node "<name>" of type file, size `size`, and `rest` (JSON members). */
#define RAW_FILE(name, size, rest) \
    "{\"name\":\"" name "\",\"type\":\"file\",\"mode\":420,\"size\":" \
    #size rest "}"

static void test_1133_items_badly_stored(void)
{
    /* Each bad record is listed before anything is made at its path,
     * and none of its data is read: a, then z, are the only blobs.  A
     * zero-size file with no content is an empty file. */
    static const char *const bad[] = {
        "c-null", "c-str", "c-num", "c-obj", "c-ids-num", "c-mixed",
        "c-empty", "c-absent", NULL
    };
    char *target = mktarget();
    char p[512];
    struct stat st;
    int k, rc;
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("a", 2) ","
        RAW_FILE("c-null", 5, ",\"content\":null") ","
        RAW_FILE("c-str", 5, ",\"content\":\"abc\"") ","
        RAW_FILE("c-num", 5, ",\"content\":7") ","
        RAW_FILE("c-obj", 5, ",\"content\":{\"id\":\"x\"}") ","
        RAW_FILE("c-ids-num", 5, ",\"content\":[7]") ","
        RAW_FILE("c-mixed", 62, ",\"content\":[\"" TREE_ID "\",7]") ","
        RAW_FILE("c-empty", 5, ",\"content\":[]") ","
        RAW_FILE("c-absent", 5, "") ","
        "{\"name\":\"d-five\",\"type\":\"dir\",\"subtree\":5},"
        "{\"name\":\"d-null\",\"type\":\"dir\",\"subtree\":null},"
        "{\"name\":\"d-list\",\"type\":\"dir\",\"subtree\":[\"ab\"]},"
        "{\"name\":\"d-short\",\"type\":\"dir\",\"subtree\":\"ab\"},"
        "{\"name\":\"d-long\",\"type\":\"dir\",\"subtree\":\"" TREE_ID "0\"},"
        "{\"name\":\"d-none\",\"type\":\"dir\"},"
        RAW_FILE("e-null", 0, ",\"content\":null") ","
        RAW_FILE("e-empty", 0, ",\"content\":[]") ","
        RAW_FILE("e-absent", 0, "") ","
        FILE_NODE("z", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = "Z\n";
    g_blobs[3] = NULL;
    rc = run_scripted(target);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1133_items: rc %d\n", rc);
        fails++;
    }
    file_is(target, "a", "A\n", "1133_items");
    file_is(target, "z", "Z\n", "1133_items");
    for (k = 0; bad[k]; k++) {
        listed(target, bad[k], BADLY TREE_ID, "1133_items");
        no_partial(target, bad[k], "1133_items");
        if (path_exists(target, bad[k])) {
            fprintf(stderr, "FAIL 1133_items: %s left at its path\n", bad[k]);
            fails++;
        }
    }
    listed(target, "d-five/", BADLY TREE_ID, "1133_items");
    listed(target, "d-null/", BADLY TREE_ID, "1133_items");
    listed(target, "d-list/", BADLY TREE_ID, "1133_items");
    if (path_exists(target, "d-five") || path_exists(target, "d-null")
            || path_exists(target, "d-list")) {
        fprintf(stderr, "FAIL 1133_items: a bad folder was made\n");
        fails++;
    }
    /* A subtree id that is not 64 characters is not in the index (#909;
     * it used to leave the folder empty with no row). */
    listed(target, "d-short/", "blob not in index: ab", "1133_items");
    /* Longer: never read as the tree its first 64 characters name (the
     * row shows 64 of them, #909). */
    listed(target, "d-long/", "blob not in index: " TREE_ID, "1133_items");
    sprintf(p, "%s/d-long", target);
    if (count_entries(p) != 0) {
        fprintf(stderr, "FAIL 1133_items: d-long is not empty\n");
        fails++;
    }
    if (failure_rows(target) != 13) {
        fprintf(stderr, "FAIL 1133_items: %d rows, want 13:\n%s\n",
                failure_rows(target), g_list);
        fails++;
    }
    sprintf(p, "%s/d-none", target);
    if (stat(p, &st) != 0 || !S_ISDIR(st.st_mode)) {
        fprintf(stderr, "FAIL 1133_items: d-none is not a folder\n");
        fails++;
    }
    file_is(target, "e-null", "", "1133_items");
    file_is(target, "e-empty", "", "1133_items");
    file_is(target, "e-absent", "", "1133_items");
    rmrf(target);
}

/* ── #1079: Windows file times; lcsas_read_file's size limit ───── */

static void test_1079_filetime(void)
{
    /* SetFileTime takes 100-ns steps since 1601 (Windows only; the
     * conversion is checked here). */
    if (lcsas_filetime_from_unix(0, 0) != 116444736000000000ULL
            || lcsas_filetime_from_unix(1577836800LL, 123456789L)
               != 132223104001234567ULL
            || lcsas_filetime_from_unix(-11644473600LL, 99L) != 0ULL
            || lcsas_filetime_from_unix(-11644473601LL, 0L) != 0ULL) {
        fprintf(stderr, "FAIL 1079_filetime: wrong FILETIME\n");
        fails++;
    }
}

static void test_1079_read_file_too_big(void)
{
    /* A file of lcsas_read_file_max bytes or more is refused (EFBIG)
     * instead of read short: on a 32-bit system the limit is 4 GiB. */
    char *target = mktarget();
    char p[512];
    unsigned char *buf = NULL;
    size_t len = 0;
    unsigned long long saved = lcsas_read_file_max;
    sprintf(p, "%s/f", target);
    write_file(p, "0123456789A", 0644);   /* 11 bytes */
    lcsas_read_file_max = 11;
    errno = 0;
    if (lcsas_read_file(p, &buf, &len) == 0 || errno != EFBIG) {
        fprintf(stderr, "FAIL 1079_read_file: 11 bytes not refused\n");
        fails++;
        free(buf);
        buf = NULL;
    }
    lcsas_read_file_max = 12;
    if (lcsas_read_file(p, &buf, &len) != 0 || len != 11) {
        fprintf(stderr, "FAIL 1079_read_file: 11 bytes refused at 12\n");
        fails++;
    }
    free(buf);
    lcsas_read_file_max = saved;
    rmrf(target);
}

/* #1187: a file or folder the target would not take for a reason
 * #1059 does not name (here EACCES: a folder this user may not write
 * to) is listed with the system's words, and the walk goes on, as in
 * tier 3; it stopped the whole restore before.  The walk restores into
 * <target>/ro (0555) and lists into <target>, which can be written. */
static void test_1187_target_errors(void)
{
    char *target;
    char ro[512], p[520];
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;
    if (geteuid() == 0) return;   /* root writes into a 0555 folder */
    target = mktarget();
    snprintf(ro, sizeof ro, "%s/ro", target);
    mkdir(ro, 0755);
    snprintf(p, sizeof p, "%s/sub", ro);
    mkdir(p, 0755);
    chmod(ro, 0555);
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("a", 2) ","
                 "{\"name\":\"new\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"},"
                 "{\"name\":\"sub\",\"type\":\"dir\",\"mode\":493,"
                 "\"subtree\":\"" TREE_ID "\"}]}";
    /* a is never read, nor new's listing: sub's listing, then s. */
    g_blobs[1] = "{\"nodes\":[" FILE_NODE("s", 2) "]}";
    g_blobs[2] = "S\n";
    g_blobs[3] = NULL;
    memset(g_fail_codes, 0, sizeof g_fail_codes);
    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = scripted_blob;
    g_call = 0;
    lcsas_tree_max_depth = 1000;
    lcsas_progress_init(&g_progress);
    g_progress.enabled = 0;
    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID, ro, target, NULL,
                            &g_progress);
    chmod(ro, 0755);
    if (rc != LCSAS_TREE_INCOMPLETE) {
        fprintf(stderr, "FAIL 1187: rc %d, want %d\n", rc,
                LCSAS_TREE_INCOMPLETE);
        fails++;
    }
    listed(target, "ro/a", "the file could not be written: "
           "Permission denied", "1187");
    listed(target, "ro/new/", "the folder could not be made: "
           "Permission denied", "1187");
    if (failure_rows(target) != 2) {
        fprintf(stderr, "FAIL 1187: %d rows, want 2\n",
                failure_rows(target));
        fails++;
    }
    file_is(target, "ro/sub/s", "S\n", "1187");
    if (path_exists(ro, "a") || path_exists(ro, "new") || g_call != 3) {
        fprintf(stderr, "FAIL 1187: a or new made, or %d reads\n", g_call);
        fails++;
    }
    rmrf(target);
}

#if defined(__SANITIZE_ADDRESS__)
#define NO_AS_LIMIT 1       /* its own maps would fail too */
#elif defined(__has_feature)
#if __has_feature(address_sanitizer)
#define NO_AS_LIMIT 1
#endif
#endif

#ifndef NO_AS_LIMIT
static struct rlimit g_as;
static int g_as_set;

static void as_unlimit(void)
{
    if (g_as_set) setrlimit(RLIMIT_AS, &g_as);
}

/* From here on the program may take 16 MiB more memory, not more. */
static void as_limit(void)
{
    struct rlimit rl;
    unsigned long pages = 0;
    void *volatile p;
    FILE *f = fopen("/proc/self/statm", "r");
    if (!f) return;
    if (fscanf(f, "%lu", &pages) != 1) pages = 0;
    fclose(f);
    if (pages == 0 || getrlimit(RLIMIT_AS, &g_as) != 0) return;
    rl = g_as;
    rl.rlim_cur = (rlim_t)pages * (rlim_t)sysconf(_SC_PAGESIZE)
        + ((rlim_t)16 << 20);
    if (setrlimit(RLIMIT_AS, &rl) != 0) return;
    g_as_set = 1;
    /* Where the limit is taken but does nothing: no test. */
    p = malloc((size_t)32 << 20);
    if (p) {
        free(p);
        as_unlimit();
        g_as_set = 0;
    }
}

/* A root folder with "big" and z; big's list is 600,000 tokens, whose
 * buffer (20 MiB or more) goes over the limit set with it. */
#define MANY 600000L
static char *no_memory_blob(int call, size_t *len_out)
{
    char *blob;
    long k;
    if (call == 1) {
        blob = (char *)malloc(16 + 2 * (size_t)MANY);
        if (!blob) return NULL;
        strcpy(blob, "{\"nodes\":[");
        *len_out = strlen(blob);
        for (k = 0; k < MANY; k++) {
            blob[(*len_out)++] = '0';
            blob[(*len_out)++] = k + 1 < MANY ? ',' : ']';
        }
        blob[(*len_out)++] = '}';
        as_limit();
        return blob;
    }
    as_unlimit();
    blob = strdup(call == 0
        ? "{\"nodes\":[{\"name\":\"big\",\"type\":\"dir\",\"mode\":493,"
          "\"subtree\":\"" TREE_ID "\"}," FILE_NODE("z", 2) "]}"
        : "Z\n");
    if (!blob) return NULL;
    *len_out = strlen(blob);
    return blob;
}
#endif

static void test_1219_no_memory_is_listed(void)
{
    /* No memory for a folder's tokens (lcsas_json_parse_alloc: -3) ended
     * the whole restore: the folder is listed, z after it restored. */
#ifndef NO_AS_LIMIT
    char *target = mktarget();
    lcsas_master_key mk;
    lcsas_blob_index ix;
    int rc;
    memset(&mk, 0, sizeof mk);
    memset(&ix, 0, sizeof ix);
    g_blob_fn = no_memory_blob;
    g_call = 0;
    g_as_set = 0;
    lcsas_tree_max_depth = 1000;
    rc = lcsas_tree_restore("/repo", &mk, &ix, TREE_ID,
                            target, target, NULL, NULL);
    as_unlimit();
    if (!g_as_set) {
        fprintf(stderr, "SKIP 1219_no_memory: no memory limit here\n");
    } else {
        if (rc != LCSAS_TREE_INCOMPLETE) {
            fprintf(stderr, "FAIL 1219_no_memory: rc %d\n", rc);
            fails++;
        }
        listed(target, "big/",
               "not enough memory to read what is in this folder",
               "1219_no_memory");
        file_is(target, "z", "Z\n", "1219_no_memory");
    }
    rmrf(target);
#endif
}

/* ── #1354: a power cut; the writes of a blob; Windows paths ───── */

static void test_1354_flush(void)
{
    /* big (2000000 bytes) is flushed before it gets its name, small is
     * not.  A flush the disk refuses is a failed write: big is listed
     * (EIO) or the walk stops (a full disk), and nothing of it is left.
     * One that is interrupted is done again; a file system that cannot
     * flush does not fail the file. */
    static const struct { int err, rc, syncs; } cases[] = {
        { 0, 0, 1 },
        { EIO, LCSAS_TREE_INCOMPLETE, 1 },
        { ENOSPC, LCSAS_TREE_DISK_FULL, 1 },
        { EDQUOT, LCSAS_TREE_DISK_FULL, 1 },
        { EINTR, 0, 2 },
        { EINVAL, 0, 1 }
    };
    char why[128];
    size_t k;
    sprintf(why, "the file could not be written: %.60s", strerror(EIO));
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("big", 2000000) ","
                 FILE_NODE("small", 2) "]}";
    g_blobs[1] = "A\n";
    g_blobs[2] = "Z\n";
    g_blobs[3] = NULL;
    g_zeros[1] = 1999998;
    for (k = 0; k < sizeof cases / sizeof cases[0]; k++) {
        char *target = mktarget();
        int rc;
        g_syncs = 0;
        g_sync_errno = cases[k].err;
        g_sync_fails = cases[k].err != 0;
        rc = run_scripted(target);
        if (rc != cases[k].rc || g_syncs != cases[k].syncs) {
            fprintf(stderr, "FAIL 1354_flush: %lu: rc %d, %d flushes\n",
                    (unsigned long)k, rc, g_syncs);
            fails++;
        }
        if (path_exists(target, "big") != (cases[k].rc == 0)) {
            fprintf(stderr, "FAIL 1354_flush: %lu: big there: %d\n",
                    (unsigned long)k, path_exists(target, "big"));
            fails++;
        }
        no_partial(target, "big", "1354_flush");
        if (rc == LCSAS_TREE_INCOMPLETE) listed(target, "big", why, "1354_flush");
        if (rc != LCSAS_TREE_DISK_FULL)
            file_is(target, "small", "Z\n", "1354_flush");
        rmrf(target);
    }
    g_sync_fails = 0;
    g_zeros[1] = 0;
}

/* f in `target` with `len` bytes of `text` (then zeros) and the date
 * the backup has. */
static void finished_file(const char *target, const char *text, long len)
{
    char p[512];
    struct utimbuf ub;
    sprintf(p, "%s/f", target);
    write_file(p, text, 0644);
    if (truncate(p, (off_t)len) != 0) perror("truncate");
    ub.actime = ub.modtime = (time_t)1577836800L;
    (void)utime(p, &ub);
}

static void test_1354_resume_reads_small(void)
{
    /* The size and the date are right each time.  What a power cut left
     * (other data, zeros) is restored again; the right data is kept,
     * also of a file of two blobs.  A file of 1 MiB was flushed, and is
     * kept unread. */
#define DATED(content) \
    "{\"nodes\":[{\"name\":\"f\",\"type\":\"file\",\"mode\":420," \
    "\"size\":3,\"mtime\":\"2020-01-01T00:00:00Z\"," \
    "\"content\":[" content "]}]}"
    char *target = mktarget();
    g_blobs[0] = DATED("\"" ABC_ID "\"");
    g_blobs[1] = "abc";
    g_blobs[2] = NULL;
    g_loc.length = 35;
    finished_file(target, "xyz", 3);
    if (run_scripted(target) != 0 || g_call != 2) {
        fprintf(stderr, "FAIL 1354_resume: other data was kept\n");
        fails++;
    }
    file_is(target, "f", "abc", "1354_resume");
    finished_file(target, "", 3);
    if (run_scripted(target) != 0 || g_call != 2) {
        fprintf(stderr, "FAIL 1354_resume: zeros were kept\n");
        fails++;
    }
    file_is(target, "f", "abc", "1354_resume");

    g_blobs[0] = DATED("\"" A_ID "\",\"" Z_ID "\"");
    g_loc.length = 34;
    finished_file(target, "A\nZ\n", 4);
    if (run_scripted(target) != 0 || g_call != 1) {
        fprintf(stderr, "FAIL 1354_resume: a good file was read again\n");
        fails++;
    }

    g_blobs[0] = DATED("\"" ABC_ID "\"");
    g_loc.length = 32 + 1048576;
    finished_file(target, "", 1048576);
    if (run_scripted(target) != 0 || g_call != 1) {
        fprintf(stderr, "FAIL 1354_resume: a large file was read again\n");
        fails++;
    }
    g_loc.length = 0;
    rmrf(target);
}

static void test_1354_few_writes(void)
{
    /* A zero in every 100 bytes: one write, not 400.  The data is
     * right, and a hole at the end still is one. */
    char *target = mktarget();
    static char big[20001];
    char p[512];
    unsigned char *got = NULL;
    size_t len = 0, k, wrong = 0;
    memset(big, 'x', 20000);
    g_blobs[0] = "{\"nodes\":[" FILE_NODE("f", 28192) "]}";
    g_blobs[1] = big;
    g_blobs[2] = NULL;
    g_zeros[1] = 8192;
    g_punch = 100;
    g_writes = 0;
    if (run_scripted(target) != 0 || g_writes != 1) {
        fprintf(stderr, "FAIL 1354_writes: %d writes\n", g_writes);
        fails++;
    }
    g_punch = 0;
    g_zeros[1] = 0;
    sprintf(p, "%s/f", target);
    if (lcsas_read_file(p, &got, &len) != 0 || len != 28192) {
        fprintf(stderr, "FAIL 1354_writes: %lu bytes\n", (unsigned long)len);
        fails++;
        len = 0;
    }
    for (k = 0; k < len; k++) {
        int want = k >= 20000 || (k > 0 && k % 100 == 0) ? 0 : 'x';
        if (got[k] != want) wrong++;
    }
    if (wrong) {
        fprintf(stderr, "FAIL 1354_writes: %lu bytes differ\n",
                (unsigned long)wrong);
        fails++;
    }
    free(got);
    rmrf(target);
}

static void test_1354_windows_paths(void)
{
    /* Where mkdir can start, and which reparse points are links.  Both
     * are used on Windows only; they are checked here. */
    static const struct { const char *path; size_t start; } starts[] = {
        { "", 1 }, { "a", 1 }, { "a\\b", 1 }, { "/a/b", 1 }, { "\\a\\b", 1 },
        { "C:", 2 }, { "C:a", 2 }, { "C:\\a", 3 }, { "C:/a", 3 },
        { "\\\\nas\\photos\\restored", 13 },
        { "//nas/photos/restored", 13 },
        { "\\\\nas\\photos", 12 }, { "\\\\nas\\photos\\", 13 },
        { "\\\\nas", 5 }
    };
    size_t k;
    for (k = 0; k < sizeof starts / sizeof starts[0]; k++) {
        size_t got = lcsas_win_path_start(starts[k].path);
        if (got != starts[k].start) {
            fprintf(stderr, "FAIL 1354_paths: %s: %lu\n", starts[k].path,
                    (unsigned long)got);
            fails++;
        }
    }
    /* A symlink, a junction, not known; then OneDrive's folders. */
    if (!lcsas_reparse_is_link(0xA000000CUL)
            || !lcsas_reparse_is_link(0xA0000003UL)
            || !lcsas_reparse_is_link(0UL)
            || lcsas_reparse_is_link(0x9000001AUL)
            || lcsas_reparse_is_link(0x9000601AUL)) {
        fprintf(stderr, "FAIL 1354_paths: link or not\n");
        fails++;
    }
}

int main(void)
{
    test_path_too_long();
    test_depth_cap();
    test_malformed_no_crash();
    test_root_not_object();
    test_symlink_embedded_nul_skipped();
    test_tree_blob_too_large();
    test_inode_collision_not_linked();
    test_real_hardlink_kept();
    test_readonly_dir_with_children();
    test_resume_readonly_partial();
    test_resume_skip_needs_mtime();
    test_blob_failure_message();
    test_escaped_names();
    test_long_name_refused();
    test_links_as_stored();
    test_link_target_refused();
    test_special_files();
    test_failures_file_lifecycle();
    test_restore_over_links();
    test_malformed_nodes();
    test_read_only_target();
    test_list_rows_visible();
    test_link_target_raw_limits();
    test_file_at_link_path();
    test_root_setuid_kept();
    /* #909: last, so the earlier tests' allocations (and the fault
     * sweep's first-100 window) are unchanged. */
    test_909_file_read_failures();
    test_909_blob_not_in_index();
    test_909_older_copy_kept();
    test_909_partial_file();
    test_909_resume_removes_stale_partial();
    test_909_folder_listing_fails();
    test_909_root_listing_fails();
    test_1008_counts();
    test_1008_progress_lines();
    test_1303_progress_by_time();
    test_1134_skip_unreadable();
    test_909_quit_stops();
    test_909_hardlink_not_to_failed_file();
    test_909_readonly_stale_partial();
    test_1058_partial_name();
    test_1058_long_names();
    test_1059_reasons();
    test_1059_names_too_long();
    test_1059_partial_path_too_long();
    test_1059_write_too_big();
    test_1060_truncate_too_big();
    test_1068_case_clash();
    test_1068_case_kept_apart();
    test_1129_tail_clash();
    test_1129_tails_kept_apart();
    test_1133_folder_badly_stored();
    test_1133_root_badly_stored();
    test_1133_items_badly_stored();
    test_1079_filetime();
    test_1079_read_file_too_big();
    test_1187_target_errors();
    test_1219_content_length();
    test_1219_resume_by_content();
    test_1219_inode_of_two_files();
    test_1219_too_big_is_listed();
    test_1219_no_memory_is_listed();
    test_1354_flush();
    test_1354_resume_reads_small();
    test_1354_few_writes();
    test_1354_windows_paths();
    if (fails) {
        fprintf(stderr, "test_tree: %d FAIL\n", fails);
        return 1;
    }
    printf("test_tree: ALL OK\n");
    return 0;
}
