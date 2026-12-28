/*
 * repo.h -- restic repository reader.
 *
 * Loads the master key by decrypting a key file with the repository's
 * password; loads index and snapshot lists; provides blob lookup and
 * decryption.
 *
 * See docs/RESTIC_FORMAT_SPEC.md for the on-disc format.
 */
#ifndef LCSAS_REPO_H
#define LCSAS_REPO_H

#include <stddef.h>
#include <stdio.h>

#define LCSAS_BLOB_ID_LEN 32         /* SHA-256 digest length */
#define LCSAS_HEX_BLOB_ID_LEN 64     /* hex string length */

typedef struct {
    unsigned char encrypt[32];       /* AES-256-CTR data key */
    unsigned char mac_k[16];         /* AES-128 key for Poly1305 nonce */
    unsigned char mac_r[16];         /* Poly1305 r key */
} lcsas_master_key;

/*
 * Decrypt restic AEAD ciphertext.  Format: IV(16) || ct || MAC(16).
 *
 *   key:        master key.
 *   data:       full ciphertext bytes.
 *   data_len:   total bytes (>= 33).
 *   out:        caller-allocated buffer of >= (data_len - 32) bytes.
 *   out_len:    on success, set to number of plaintext bytes written.
 *
 * Returns 0 on success, -1 on MAC failure or size error.
 */
int lcsas_repo_decrypt(const lcsas_master_key *key,
                       const unsigned char *data, size_t data_len,
                       unsigned char *out, size_t *out_len);

/*
 * Distinct failure code returned by lcsas_repo_decrypt on a Poly1305
 * MAC mismatch -- the one decrypt outcome that means "this key did not
 * authenticate the ciphertext" (e.g. a wrong password), as opposed
 * to the generic -1 it returns for a structurally too-short input
 * where no MAC is ever computed.  Same numeric value as
 * LCSAS_REPO_ERR_WRONG_PASSWORD: at the key-file layer a MAC mismatch
 * IS a positively-rejected password.
 */
#define LCSAS_REPO_ERR_MAC (-2)

/*
 * Distinct failure code for "a structurally valid key file POSITIVELY
 * rejected the password" (Poly1305 MAC mismatch on the KEK-encrypted
 * master key).  main.c maps this -- and ONLY this -- to the terminal
 * wrong-password exit status 77 (#384).  Unreadable/absent keys dir,
 * malformed/truncated key files, and allocation failures return the
 * generic -1 so the recovery cascade is NOT told the password is wrong
 * when it may not be.
 */
#define LCSAS_REPO_ERR_WRONG_PASSWORD (-2)

/*
 * Load and decrypt one key file with the given password.  Returns 0
 * on success and fills *mk, LCSAS_REPO_ERR_WRONG_PASSWORD when the
 * file parsed but its MAC rejected the derived key (wrong password),
 * and -1 for any other failure (unreadable, malformed, OOM).
 */
int lcsas_repo_load_key_file(const char *path,
                             const unsigned char *password, size_t pw_len,
                             lcsas_master_key *mk);

/*
 * Try every regular file in keys_dir until one decrypts.  Returns 0
 * on success; LCSAS_REPO_ERR_WRONG_PASSWORD when at least one key
 * file positively rejected the password (and none succeeded); -1 when
 * the directory is unreadable, holds no candidate key files, or an
 * allocation failed -- i.e. "could not even try", not "wrong password".
 */
int lcsas_repo_load_keys_dir(const char *keys_dir,
                             const unsigned char *password, size_t pw_len,
                             lcsas_master_key *mk);

/*
 * Strip a restic v2 leading compression-type byte if present.  Returns
 * pointer to (possibly offset) start and updates *len.
 *
 *   - leading 0x00, 0x01, or 0x02: strip one byte
 *   - if 1..5 begin with the zstd magic 28 b5 2f fd, callers must
 *     decompress (we return success but mark *needs_zstd = 1)
 */
int lcsas_repo_strip_v2_prefix(unsigned char **buf, size_t *len,
                               int *needs_zstd);

/* ---- Blob index ---- */

typedef struct {
    unsigned char id[LCSAS_BLOB_ID_LEN];
    unsigned char pack_id[LCSAS_BLOB_ID_LEN];
    long long offset;
    long long length;
    int is_tree;                     /* 0 = data, 1 = tree */
    long long uncompressed_length;   /* -1 if absent */
} lcsas_blob_loc;

typedef struct {
    lcsas_blob_loc *entries;
    size_t count;
    size_t cap;
} lcsas_blob_index;

void lcsas_blob_index_init(lcsas_blob_index *ix);
void lcsas_blob_index_free(lcsas_blob_index *ix);

/*
 * Walk repo_path/index/, read each index file, decrypt, parse, and
 * accumulate blob locations into *ix.  Respects `supersedes`.
 */
int lcsas_repo_load_index(const char *repo_path,
                          const lcsas_master_key *mk,
                          lcsas_blob_index *ix);

/* Binary search for a blob by 32-byte ID; returns NULL if missing.
 * #1241: a blob the index lists in more than one pack (after a prune
 * that repacked, or a backup that wrote it again) has an entry for
 * each; this returns the first, by pack id. */
const lcsas_blob_loc *
lcsas_blob_index_find(const lcsas_blob_index *ix,
                      const unsigned char id[LCSAS_BLOB_ID_LEN]);

/* #1241: the blob's next entry (by pack id) after `loc`, an entry of
 * `ix`, in another pack; NULL when there is none. */
const lcsas_blob_loc *
lcsas_blob_index_next(const lcsas_blob_index *ix, const lcsas_blob_loc *loc);

/* ---- Snapshots ---- */

typedef struct {
    char file_name[LCSAS_HEX_BLOB_ID_LEN + 1];  /* snapshot file name (hex id) */
    char tree_id_hex[LCSAS_HEX_BLOB_ID_LEN + 1];
    char time[64];                              /* ISO 8601 string */
    char first_path[1024];                      /* first path in `paths` list */
    /* #1008: the snapshot's summary (rustic writes one): its count of
     * items that are not folders and their bytes; -1 when absent. */
    long long total_files;
    long long total_bytes;
    /* #1191: what the snapshot is a backup of (tier 3: snapshot_source):
     * the computer's name ("" when none is recorded, or when it is a
     * Docker container ID), then each folder of `paths`, sorted, each
     * ended by a NUL, in one malloc'd block (NULL: neither recorded);
     * n_paths folders.  lcsas_snapshot_list_free frees it. */
    char *source;
    size_t n_paths;
    unsigned char note;   /* #1191: lcsas_snapshot_say_other_sources's */
} lcsas_snapshot;

typedef struct {
    lcsas_snapshot *items;
    size_t count;
    size_t cap;
    /* Issue #662 — snapshot files that could not be read or failed
     * authentication.  The newest of these may be newer than every
     * loaded snapshot, so "latest" must not be chosen silently. */
    size_t unreadable;
    char unreadable_name[LCSAS_HEX_BLOB_ID_LEN + 1];  /* first one seen */
} lcsas_snapshot_list;

void lcsas_snapshot_list_init(lcsas_snapshot_list *l);
void lcsas_snapshot_list_free(lcsas_snapshot_list *l);

int lcsas_repo_load_snapshots(const char *repo_path,
                              const lcsas_master_key *mk,
                              lcsas_snapshot_list *out);

/* Return index of latest snapshot (newest instant), or -1 if empty. */
long lcsas_snapshot_latest(const lcsas_snapshot_list *l);

/* Issue #663 — order two snapshot `time` strings by the instant they
 * name (UTC offsets applied), not by their text.  Falls back to text
 * order when either string does not parse.  <0, 0, >0 like strcmp. */
int lcsas_snapshot_time_cmp(const char *a, const char *b);

/* Issue #952 — a snapshot's date as the heir reads it: "YYYY-MM-DD
 * HH:MM", the date and minute of the backup computer's own clock (the
 * offset is not applied).  A `when` (a snapshot's `time`) of another
 * form is given as it is, an empty one as "(no date recorded)".  Cut
 * to `cap` bytes. */
void lcsas_snapshot_date_text(const char *when, char *out, size_t cap);

/* Find snapshot by exact match or unique prefix; -1 when it is not found,
 * when several start with `id`, and for an empty `id`. */
long lcsas_snapshot_find(const lcsas_snapshot_list *l, const char *id);

/* #1191 -- the window within which a snapshot of other folders, made
 * before the newest, is taken as part of the same backup run (tier 3:
 * SAME_RUN_SECONDS). */
#define LCSAS_SAME_RUN_SECONDS (24L * 3600L)

/*
 * #1191 -- "latest" restores one snapshot, items[latest], the newest
 * of the whole backup set.  When the set also has snapshots of other
 * folders (or of another computer) made within LCSAS_SAME_RUN_SECONDS
 * before it, say on `o` which (the newest of each, newest first, at
 * most 5) and how to restore one.  The rule and the words are tier 3's
 * (restic_fallback.py: other_sources, _say_other_sources): snapshots
 * are grouped by their folders; the computer's name splits a group
 * only when two computers have snapshots of the same folders in the
 * window; a snapshot whose folders are all the newest one's, from the
 * same computer or one with no name, is left out; a time that does
 * not parse counts as within the window.  Says nothing when there are
 * none.
 */
void lcsas_snapshot_say_other_sources(lcsas_snapshot_list *l,
                                      long latest, FILE *o);

/*
 * Issue #909 -- why lcsas_repo_read_blob could not read a blob, for the
 * per-item row in RESTORE_FAILURES.txt (tier 3 gives the same reasons).
 * The restore lists the item and goes on.  Any other failure (out of
 * memory) is -1: the restore stops.  All are negative, so a caller that tests `!= 0` still sees a
 * failure.
 *
 *   LCSAS_REPO_ERR_NOT_FOUND    no copy of the pack was found.  Also
 *                               after 'q' (or the end of input) at the
 *                               disc prompt: the locator's reader_quit
 *                               is then set, and the caller stops the
 *                               restore (exit 75) instead.
 *   LCSAS_REPO_ERR_DAMAGED      the pack is shorter than the index says,
 *                               the MAC fails, the zstd frame is bad or
 *                               the content hash is wrong
 *   LCSAS_REPO_ERR_UNREADABLE   a copy was found but could not be opened
 *                               or read (EIO, EACCES, a drive that went)
 *   LCSAS_REPO_ERR_TOO_BIG      #1219: the blob is larger than tier 1
 *                               holds in memory (LCSAS_PLAIN_MAX, repo.c)
 */
#define LCSAS_REPO_ERR_NOT_FOUND   (-3)
#define LCSAS_REPO_ERR_DAMAGED     (-4)
#define LCSAS_REPO_ERR_UNREADABLE  (-5)
#define LCSAS_REPO_ERR_TOO_BIG     (-6)

/*
 * Read, decrypt, and authenticate a blob.  Returns malloc'd buffer in *out
 * (caller frees) and length in *out_len.  Returns 0 on success, one of
 * the LCSAS_REPO_ERR_* codes above, or -1.
 *
 * `repo_path` is searched first (back-compat single-disc behaviour).
 * Then if `extra_locator` is non-NULL, it provides additional pack
 * search paths and optional interactive prompting.
 *
 * Zstd-compressed blobs are decompressed transparently.
 */
struct lcsas_disc_locator;
int lcsas_repo_read_blob(const char *repo_path,
                         const lcsas_master_key *mk,
                         const lcsas_blob_loc *loc,
                         struct lcsas_disc_locator *extra_locator,
                         unsigned char **out, size_t *out_len);

/*
 * #1241 -- lcsas_repo_read_blob of the blob whose first entry is `loc`
 * (lcsas_blob_index_find's), trying its entries in other packs in turn
 * (lcsas_blob_index_next; the first LCSAS_BLOB_LOCS_MAX, and a line says
 * so when there are more) while a pack is not found, damaged or
 * unreadable.  With a locator that asks for discs, every pack is first
 * looked for without asking, so no disc is asked for while another pack
 * of the blob is in a drive.  Then discs are asked for, in the same
 * order: for each pack the catalog places on a disc, by its discs (for
 * a pack whose copy was damaged or unreadable, another copy, as for a
 * blob in one pack; that copy's damage is not said again); a pack it
 * places on none only when it places none of them, and only the first
 * such pack not found (an 's' at a box that names no disc stops all
 * asking).  Last, the packs not asked for are looked for once more in
 * the drives.  The Python reader does the same (restic_fallback.py,
 * _read_blob_any).
 *
 * Returns what lcsas_repo_read_blob returns.  When no entry serves, the
 * failure is the worst one (damaged, then unreadable, then not found;
 * of packs not found, one that was asked for; else the first entry
 * with it), and *failed is its entry: its pack is the one to name.
 * "pack not found: <id>" is printed for that pack only, and not when
 * its disc was skipped.
 */
#define LCSAS_BLOB_LOCS_MAX 16
int lcsas_repo_read_blob_any(const char *repo_path,
                             const lcsas_master_key *mk,
                             const lcsas_blob_index *ix,
                             const lcsas_blob_loc *loc,
                             struct lcsas_disc_locator *extra_locator,
                             unsigned char **out, size_t *out_len,
                             const lcsas_blob_loc **failed);

#endif
