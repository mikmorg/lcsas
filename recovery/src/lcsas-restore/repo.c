/*
 * repo.c -- restic repository reader.
 */
#include "repo.h"
#include "aes.h"
#include "poly1305.h"
#include "sha256.h"
#include "scrypt.h"
#include "b64.h"
#include "hex.h"
#include "lcsas_io.h"
#include "json_q.h"
#include "zstd_dec.h"

#include "disc_locator.h"
#include "tree.h"   /* lcsas_fput_visible (#1191) */
#include "posix_compat.h"

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef LLONG_MAX
#define LLONG_MAX 9223372036854775807LL
#endif

/* #1219: the most bytes one blob, or one index or snapshot file, may
 * have once decompressed: 1 GiB, or 256 MiB where addresses have 32 bits
 * (it is held in memory whole).  One bigger is said as such. */
#define LCSAS_PLAIN_MAX \
    ((long long)1 << (sizeof(size_t) >= 8 ? 30 : 28))

/* Generous upper bound on a single blob's on-disc (compressed) length:
 * half as much again (twice as much with 32 bits) is ample, and rejects
 * astronomical index values before they reach malloc/pread. */
#define LCSAS_BLOB_LEN_MAX \
    (sizeof(size_t) >= 8 ? LCSAS_PLAIN_MAX + LCSAS_PLAIN_MAX / 2 \
                         : LCSAS_PLAIN_MAX * 2)

/* zstd magic; if we see this in plaintext we cannot proceed yet. */
static const unsigned char ZSTD_MAGIC[4] = { 0x28, 0xB5, 0x2F, 0xFD };

int
lcsas_repo_decrypt(const lcsas_master_key *key,
                   const unsigned char *data, size_t data_len,
                   unsigned char *out, size_t *out_len)
{
    const unsigned char *iv;
    const unsigned char *ct;
    const unsigned char *mac;
    size_t ct_len;
    unsigned char s[16];
    unsigned char tag[16];
    lcsas_aes128_key mac_kk;
    lcsas_aes256_key data_kk;

    /* Structural: too short to even hold IV+MAC.  This is NOT an
     * authentication verdict -- no MAC is computed -- so it returns the
     * generic -1, distinct from the MAC-mismatch code below.  Callers
     * that classify "wrong password" (lcsas_repo_load_key_file, #384)
     * rely on that distinction. */
    if (data_len < 33) return -1;
    iv = data;
    ct = data + 16;
    ct_len = data_len - 32;
    mac = data + data_len - 16;

    lcsas_aes128_set_key(&mac_kk, key->mac_k);
    lcsas_aes128_encrypt(&mac_kk, iv, s);
    lcsas_poly1305_mac(key->mac_r, s, ct, ct_len, tag);
    /* Authentication failure: the derived key did not produce the
     * stored tag -- the one condition that means "wrong key" (for a
     * key file, "wrong password").  Distinct code so key-file loading
     * can tell a rejected password from a malformed ciphertext. */
    if (lcsas_ct_memcmp(tag, mac, 16) != 0)
        return LCSAS_REPO_ERR_MAC;

    lcsas_aes256_set_key(&data_kk, key->encrypt);
    lcsas_aes256_ctr(&data_kk, iv, ct, out, ct_len);
    *out_len = ct_len;
    return 0;
}

/* Decrypt a base64 field, returning a malloc'd buffer or NULL. */
static unsigned char *
b64_decode_field(const char *src,
                 const lcsas_json_tok *toks, long idx,
                 size_t *out_len)
{
    long n;
    unsigned char *raw;
    if (idx < 0) return NULL;
    if (toks[idx].type != LCSAS_JSON_STRING) return NULL;
    n = lcsas_b64_decode(src + toks[idx].start,
                         toks[idx].end - toks[idx].start, NULL);
    if (n < 0) return NULL;
    raw = (unsigned char *)malloc((size_t)n + 1);
    if (!raw) return NULL;
    n = lcsas_b64_decode(src + toks[idx].start,
                        toks[idx].end - toks[idx].start, raw);
    if (n < 0) { free(raw); return NULL; }
    raw[n] = '\0';
    *out_len = (size_t)n;
    return raw;
}

int
lcsas_repo_load_key_file(const char *path,
                         const unsigned char *password, size_t pw_len,
                         lcsas_master_key *mk)
{
    unsigned char *file_buf = NULL;
    size_t file_len = 0;
    lcsas_json_tok toks[64];
    long ntoks;
    long salt_idx, n_idx, r_idx, p_idx, data_idx;
    unsigned char *salt = NULL;
    size_t salt_len = 0;
    unsigned char *encrypted = NULL;
    size_t encrypted_len = 0;
    long long N = 32768, R = 8, P = 1;
    unsigned char derived[64];
    lcsas_master_key kek;
    unsigned char *master_json = NULL;
    size_t master_len = 0;
    lcsas_json_tok mtoks[64];
    long mntoks;
    long e_idx, mac_idx, mk_idx, mr_idx;
    unsigned char *eb = NULL, *mkb = NULL, *mrb = NULL;
    size_t eb_n = 0, mkb_n = 0, mrb_n = 0;
    int rc = -1;

    if (lcsas_read_file(path, &file_buf, &file_len) != 0) return -1;
    ntoks = lcsas_json_parse((const char *)file_buf, file_len, toks, 64);
    if (ntoks <= 0) goto out;
    if (toks[0].type != LCSAS_JSON_OBJECT) goto out;

    salt_idx = lcsas_json_obj_get((char *)file_buf, toks, 0, "salt");
    n_idx    = lcsas_json_obj_get((char *)file_buf, toks, 0, "N");
    r_idx    = lcsas_json_obj_get((char *)file_buf, toks, 0, "r");
    p_idx    = lcsas_json_obj_get((char *)file_buf, toks, 0, "p");
    data_idx = lcsas_json_obj_get((char *)file_buf, toks, 0, "data");
    if (salt_idx < 0 || data_idx < 0) goto out;

    salt      = b64_decode_field((char *)file_buf, toks, salt_idx, &salt_len);
    encrypted = b64_decode_field((char *)file_buf, toks, data_idx, &encrypted_len);
    if (!salt || !encrypted) goto out;

    /* Refuse out-of-range KDF parameters BEFORE deriving (#470).  They
     * are read before any MAC check, so a corrupt or hostile key file
     * could otherwise run scrypt for hours or exhaust memory.  Range-
     * check the long long values before narrowing them: on 32-bit armv7
     * an unsigned long cast would turn N = 2^32 + 2 into a valid N = 2,
     * whose wrong key then MAC-fails and is reported as a wrong
     * password, which stops the cascade.  A field that is present but
     * not an integer (e.g. 32768.0) is refused the same way rather than
     * silently replaced by the default.  The generic -1 lets the
     * cascade try another tier. */
    if ((n_idx >= 0
            && lcsas_json_decode_int((char *)file_buf, &toks[n_idx], &N) != 0)
        || (r_idx >= 0
            && lcsas_json_decode_int((char *)file_buf, &toks[r_idx], &R) != 0)
        || (p_idx >= 0
            && lcsas_json_decode_int((char *)file_buf, &toks[p_idx], &P) != 0)) {
        fprintf(stderr, "[lcsas-restore] key file %s: scrypt N, r or p is not "
                "an integer (corrupt key file?); skipping it\n", path);
        goto out;
    }
    if (N < 1 || R < 1 || P < 1
        || N > (long long)LCSAS_SCRYPT_MAX_WORK
        || R > (long long)LCSAS_SCRYPT_MAX_WORK
        || P > (long long)LCSAS_SCRYPT_MAX_WORK
        || !lcsas_scrypt_params_ok((unsigned long)N, (unsigned long)R,
                                   (unsigned long)P)) {
        fprintf(stderr, "[lcsas-restore] key file %s: scrypt parameters "
                "N=%lld r=%lld p=%lld are out of range (corrupt key file?); "
                "skipping it\n", path, N, R, P);
        goto out;
    }

    if (lcsas_scrypt(password, pw_len, salt, salt_len,
                     (unsigned long)N, (unsigned long)R, (unsigned long)P,
                     derived, 64) != 0) goto out;

    {
        size_t i;
        for (i = 0; i < 32; i++) kek.encrypt[i] = derived[i];
        for (i = 0; i < 16; i++) kek.mac_k[i]   = derived[32 + i];
        for (i = 0; i < 16; i++) kek.mac_r[i]   = derived[48 + i];
    }

    master_json = (unsigned char *)malloc(encrypted_len + 1);
    if (!master_json) goto out;
    {
        int drc = lcsas_repo_decrypt(&kek, encrypted, encrypted_len,
                                     master_json, &master_len);
        if (drc == LCSAS_REPO_ERR_MAC) {
            /* MAC mismatch: the file is a well-formed key file and the
             * derived key failed to authenticate -- the one failure
             * that genuinely means "wrong password" (#384). */
            rc = LCSAS_REPO_ERR_WRONG_PASSWORD;
            goto out;
        }
        if (drc != 0) {
            /* Structurally malformed ciphertext (too short, etc.) --
             * the password was never actually tested against a MAC, so
             * leave rc at the generic -1 (a media/format problem, not a
             * password verdict). */
            goto out;
        }
    }
    master_json[master_len] = '\0';

    mntoks = lcsas_json_parse((const char *)master_json, master_len, mtoks, 64);
    if (mntoks <= 0) goto out;

    e_idx   = lcsas_json_obj_get((char *)master_json, mtoks, 0, "encrypt");
    mac_idx = lcsas_json_obj_get((char *)master_json, mtoks, 0, "mac");
    if (e_idx < 0 || mac_idx < 0) goto out;
    mk_idx  = lcsas_json_obj_get((char *)master_json, mtoks, mac_idx, "k");
    mr_idx  = lcsas_json_obj_get((char *)master_json, mtoks, mac_idx, "r");
    if (mk_idx < 0 || mr_idx < 0) goto out;

    eb  = b64_decode_field((char *)master_json, mtoks, e_idx,  &eb_n);
    mkb = b64_decode_field((char *)master_json, mtoks, mk_idx, &mkb_n);
    mrb = b64_decode_field((char *)master_json, mtoks, mr_idx, &mrb_n);
    if (!eb || !mkb || !mrb || eb_n != 32 || mkb_n != 16 || mrb_n != 16) goto out;

    {
        size_t i;
        for (i = 0; i < 32; i++) mk->encrypt[i] = eb[i];
        for (i = 0; i < 16; i++) mk->mac_k[i]   = mkb[i];
        for (i = 0; i < 16; i++) mk->mac_r[i]   = mrb[i];
    }
    rc = 0;

out:
    free(file_buf); free(salt); free(encrypted);
    free(master_json); free(eb); free(mkb); free(mrb);
    return rc;
}

int
lcsas_repo_load_keys_dir(const char *keys_dir,
                         const unsigned char *password, size_t pw_len,
                         lcsas_master_key *mk)
{
    DIR *d;
    struct dirent *e;
    char (*names)[LCSAS_HEX_BLOB_ID_LEN + 1] = NULL;
    size_t ncount = 0;
    size_t ncap = 0;
    int found = 0;
    int saw_reject = 0;    /* >=1 key file positively MAC-rejected */
    int rc = -1;
    size_t i;

    d = opendir(keys_dir);
    if (!d) return -1;
    while ((e = readdir(d)) != NULL) {
        char (*p)[LCSAS_HEX_BLOB_ID_LEN + 1];
        if (e->d_name[0] == '.') continue;
        if (strlen(e->d_name) > LCSAS_HEX_BLOB_ID_LEN) continue;
        if (ncount >= 1000000) {
            fprintf(stderr, "[lcsas-restore] key count exceeded sanity limit\n");
            closedir(d);
            goto out;
        }
        if (ncount == ncap) {
            size_t newcap = ncap ? ncap * 2 : 256;
            p = (char (*)[LCSAS_HEX_BLOB_ID_LEN + 1])realloc(
                names, newcap * (LCSAS_HEX_BLOB_ID_LEN + 1));
            if (!p) { closedir(d); goto out; }
            names = p;
            ncap = newcap;
        }
        strcpy(names[ncount++], e->d_name);
    }
    closedir(d);

    /* Sort ascending (deterministic). */
    {
        size_t a, b;
        for (a = 0; a < ncount; a++) {
            for (b = a + 1; b < ncount; b++) {
                if (strcmp(names[b], names[a]) < 0) {
                    char tmp[LCSAS_HEX_BLOB_ID_LEN + 1];
                    strcpy(tmp, names[a]);
                    strcpy(names[a], names[b]);
                    strcpy(names[b], tmp);
                }
            }
        }
    }

    for (i = 0; i < ncount; i++) {
        char path[4096];
        int r;
        snprintf(path, sizeof path, "%s/%s", keys_dir, names[i]);
        r = lcsas_repo_load_key_file(path, password, pw_len, mk);
        if (r == 0) {
            found = 1;
            break;
        }
        if (r == LCSAS_REPO_ERR_WRONG_PASSWORD) saw_reject = 1;
    }
    /* Terminal wrong-password (mapped to exit 77) when a key file
     * CONCLUSIVELY rejected the password via a Poly1305 MAC mismatch
     * and none decrypted.  "No key file even reached its MAC check"
     * (unreadable/malformed/truncated -- load_key_file returned the
     * generic -1) stays -1 so the cascade can still try another tier,
     * because the password was never actually tested.
     *
     * CLOSED DESIGN DECISION (#384; do not re-litigate).  When keys/
     * holds >1 file and one MAC-rejects while another is untestable,
     * tier-1 cannot tell "wrong password + a stray/corrupt file"
     * (review round 3: should be terminal) from "multi-key repo, right
     * password, matching key is the one tier-1 can't parse" (review
     * round 2: should fall through) -- the two are indistinguishable
     * from here.  We break the tie toward the #384 charter: a
     * conclusive MAC reject is TERMINAL.  This is a no-op for real
     * LCSAS archives (one key file per repo, so saw_reject alone is
     * exact); it only bites a hand-rolled restic MULTI-KEY repo whose
     * matching key tier-1 cannot parse, where a correct password would
     * be wrongly reported wrong.  That case is not produced by LCSAS
     * and is a documented limitation in TIERS.txt (#399, closed). */
    if (found)
        rc = 0;
    else if (saw_reject)
        rc = LCSAS_REPO_ERR_WRONG_PASSWORD;
    else
        rc = -1;

out:
    free(names);
    return rc;
}

int
lcsas_repo_strip_v2_prefix(unsigned char **buf, size_t *len, int *needs_zstd)
{
    if (*len < 1) return -1;
    *needs_zstd = 0;

    if (*len > 5
            && (*buf)[1] == ZSTD_MAGIC[0]
            && (*buf)[2] == ZSTD_MAGIC[1]
            && (*buf)[3] == ZSTD_MAGIC[2]
            && (*buf)[4] == ZSTD_MAGIC[3]) {
        /* compression-type byte (0x01 or 0x02) followed by zstd frame */
        (*buf) += 1;
        (*len) -= 1;
        *needs_zstd = 1;
        return 0;
    }
    if (*len > 1
            && ((*buf)[0] == 0x00 || (*buf)[0] == 0x01 || (*buf)[0] == 0x02)
            && (*buf)[0] != '{') {
        (*buf) += 1;
        (*len) -= 1;
        return 0;
    }
    return 0;  /* v1 — no prefix */
}

/* ---- Blob index ---- */

void
lcsas_blob_index_init(lcsas_blob_index *ix)
{
    ix->entries = NULL;
    ix->count = 0;
    ix->cap = 0;
}

void
lcsas_blob_index_free(lcsas_blob_index *ix)
{
    free(ix->entries);
    ix->entries = NULL;
    ix->count = ix->cap = 0;
}

static int
blob_index_push(lcsas_blob_index *ix, const lcsas_blob_loc *loc)
{
    if (ix->count == ix->cap) {
        size_t newcap = ix->cap ? ix->cap * 2 : 256;
        lcsas_blob_loc *p = (lcsas_blob_loc *)realloc(
            ix->entries, newcap * sizeof(lcsas_blob_loc));
        if (!p) return -1;
        ix->entries = p;
        ix->cap = newcap;
    }
    ix->entries[ix->count++] = *loc;
    return 0;
}

/* Comparator for qsort: sort lcsas_blob_loc entries by their `id`
 * field (32-byte SHA-256).  Used once at the tail of
 * lcsas_repo_load_index to enable O(log n) lookup in
 * lcsas_blob_index_find.
 *
 * memcmp is fine here (not constant-time): blob IDs are SHA-256
 * digests of public ciphertext, not secret material — timing
 * leakage of the sort/search position reveals nothing.
 */
static int
blob_id_qsort_cmp(const void *a, const void *b)
{
    const lcsas_blob_loc *la = (const lcsas_blob_loc *)a;
    const lcsas_blob_loc *lb = (const lcsas_blob_loc *)b;
    int c = memcmp(la->id, lb->id, LCSAS_BLOB_ID_LEN);
    /* #1241: the entries of one blob in pack id order, then offset, so
     * the order they are tried in does not hang on readdir or on
     * qsort, which is not stable.  Tier 3 sorts them the same way. */
    if (c == 0) c = memcmp(la->pack_id, lb->pack_id, LCSAS_BLOB_ID_LEN);
    if (c == 0 && la->offset != lb->offset)
        c = la->offset < lb->offset ? -1 : 1;
    return c;
}

/* Comparator for bsearch: key is the raw id bytes, item is a
 * lcsas_blob_loc.  Same rationale as blob_id_qsort_cmp for memcmp. */
static int
blob_id_bsearch_cmp(const void *key, const void *entry)
{
    const lcsas_blob_loc *e = (const lcsas_blob_loc *)entry;
    return memcmp(key, e->id, LCSAS_BLOB_ID_LEN);
}

/* Sort the blob index by id so lcsas_blob_index_find can use bsearch.
 * Idempotent; safe to call repeatedly.  Caller must NOT mutate
 * entries[] after this (or must call it again).  Internal helper —
 * lcsas_repo_load_index calls this once on its own ix; no other
 * caller needs it because nothing else mutates ix->entries. */
static void
blob_index_sort(lcsas_blob_index *ix)
{
    if (ix->count > 1) {
        qsort(ix->entries, ix->count, sizeof(lcsas_blob_loc),
              blob_id_qsort_cmp);
    }
}

const lcsas_blob_loc *
lcsas_blob_index_find(const lcsas_blob_index *ix,
                      const unsigned char id[LCSAS_BLOB_ID_LEN])
{
    const lcsas_blob_loc *hit;
    if (ix->count == 0) return NULL;
    hit = (const lcsas_blob_loc *)bsearch(
        id, ix->entries, ix->count,
        sizeof(lcsas_blob_loc), blob_id_bsearch_cmp
    );
    /* #1241: bsearch lands on any of the blob's entries; the first. */
    while (hit && hit > ix->entries
           && memcmp(hit[-1].id, id, LCSAS_BLOB_ID_LEN) == 0) {
        hit--;
    }
    return hit;
}

const lcsas_blob_loc *
lcsas_blob_index_next(const lcsas_blob_index *ix, const lcsas_blob_loc *loc)
{
    const lcsas_blob_loc *end = ix->entries + ix->count;
    const lcsas_blob_loc *n = loc + 1;
    /* The same pack again (two index files that list one entry) is not
     * tried twice. */
    while (n < end && memcmp(n->id, loc->id, LCSAS_BLOB_ID_LEN) == 0
           && memcmp(n->pack_id, loc->pack_id, LCSAS_BLOB_ID_LEN) == 0) {
        n++;
    }
    if (n < end && memcmp(n->id, loc->id, LCSAS_BLOB_ID_LEN) == 0) return n;
    return NULL;
}

/* Reason a decrypt_repo_file call returned NULL.  Callers that must
 * distinguish "skippable" (a stray/corrupt single file) from "fatal for
 * the whole load" (an index this tier provably cannot read in full) pass
 * an int* and switch on this; pass NULL to ignore (key/config/snapshot
 * loads keep their current behaviour). */
enum lcsas_decrypt_err {
    LCSAS_DEC_OK = 0,
    LCSAS_DEC_IO,      /* read or alloc failure */
    LCSAS_DEC_MAC,     /* authentication (Poly1305/decrypt) failure */
    LCSAS_DEC_TOOBIG,  /* zstd frame declares > LCSAS_PLAIN_MAX */
    LCSAS_DEC_ZSTD     /* malformed zstd frame (probe/decode failed) */
};

/* Decrypt a repository file and strip any v2 compression prefix.
 * For Phase 1, refuses zstd-compressed file content.
 * Returns malloc'd pointer + len, or NULL on error.  If `why` is
 * non-NULL it is set to an lcsas_decrypt_err classifying the outcome
 * (LCSAS_DEC_OK on success). */
static unsigned char *
decrypt_repo_file(const char *path, const lcsas_master_key *mk,
                  size_t *out_len, int *why)
{
    unsigned char *raw = NULL;
    size_t raw_len = 0;
    unsigned char *pt = NULL;
    size_t pt_len = 0;
    unsigned char *p;
    size_t plen;
    int needs_zstd = 0;
    unsigned char *result = NULL;

    if (why) *why = LCSAS_DEC_IO;
    if (lcsas_read_file(path, &raw, &raw_len) != 0) return NULL;
    pt = (unsigned char *)malloc(raw_len + 1);
    if (!pt) { free(raw); return NULL; }
    if (lcsas_repo_decrypt(mk, raw, raw_len, pt, &pt_len) != 0) {
        if (why) *why = LCSAS_DEC_MAC;
        free(raw); free(pt);
        return NULL;
    }
    free(raw);

    p = pt;
    plen = pt_len;
    if (lcsas_repo_strip_v2_prefix(&p, &plen, &needs_zstd) != 0) {
        if (why) *why = LCSAS_DEC_ZSTD;
        free(pt);
        return NULL;
    }
    if (needs_zstd) {
        /* Not a long: it has 32 bits on Windows. */
        unsigned long long dsz = lcsas_zstd_frame_size(p, plen);
        unsigned char *out;
        long got;
        if (dsz == 0 || dsz > (unsigned long long)LCSAS_PLAIN_MAX) {
            /* A zero probe means the frame header is malformed (ZSTD);
             * a too-large value means a well-formed frame that declares
             * more than tier-1 will decompress (TOOBIG). */
            if (why) *why = (dsz > 0) ? LCSAS_DEC_TOOBIG : LCSAS_DEC_ZSTD;
            fprintf(stderr,
                    "ERROR: zstd frame at %s reports invalid size %llu\n",
                    path, dsz);
            free(pt);
            return NULL;
        }
        out = (unsigned char *)malloc((size_t)dsz + 1);
        if (!out) { free(pt); return NULL; }
        got = lcsas_zstd_decode(p, plen, out, (size_t)dsz);
        if (got < 0) {
            if (why) *why = LCSAS_DEC_ZSTD;
            fprintf(stderr, "ERROR: zstd decompression failed for %s\n", path);
            free(out); free(pt);
            return NULL;
        }
        out[got] = '\0';
        *out_len = (size_t)got;
        if (why) *why = LCSAS_DEC_OK;
        free(pt);
        return out;
    }

    /* Copy (so we can free pt's original head). */
    result = (unsigned char *)malloc(plen + 1);
    if (!result) { free(pt); return NULL; }
    memcpy(result, p, plen);
    result[plen] = '\0';
    *out_len = plen;
    if (why) *why = LCSAS_DEC_OK;
    free(pt);
    return result;
}

static int
parse_blob_entry(const char *src,
                 const lcsas_json_tok *toks,
                 long blob_idx,
                 const unsigned char pack_id_raw[32],
                 lcsas_blob_loc *out)
{
    long id_i = lcsas_json_obj_get(src, toks, blob_idx, "id");
    long off_i = lcsas_json_obj_get(src, toks, blob_idx, "offset");
    long len_i = lcsas_json_obj_get(src, toks, blob_idx, "length");
    long type_i = lcsas_json_obj_get(src, toks, blob_idx, "type");
    long ulen_i = lcsas_json_obj_get(src, toks, blob_idx, "uncompressed_length");
    char buf[128];
    long long off, len;

    if (id_i < 0 || off_i < 0 || len_i < 0 || type_i < 0) return -1;
    if (toks[id_i].type != LCSAS_JSON_STRING) return -1;
    if (toks[id_i].size != 64) return -1;
    if (lcsas_hex_decode(src + toks[id_i].start, 32, out->id) != 0) return -1;
    if (lcsas_json_decode_int(src, &toks[off_i], &off) != 0) return -1;
    if (lcsas_json_decode_int(src, &toks[len_i], &len) != 0) return -1;
    /* Range-validate before these values reach need_end/malloc/pread in
     * read_blob.  off+len must not overflow long long, and len must be a
     * plausible blob size.  A failure here skips the entry; -2 tells
     * the caller to name it once the file is known not to be
     * superseded (#789). */
    if (off < 0 || len <= 0 || len > LCSAS_BLOB_LEN_MAX
            || off > LLONG_MAX - len) {
        return -2;
    }
    out->offset = off;
    out->length = len;
    {
        size_t i;
        for (i = 0; i < 32; i++) out->pack_id[i] = pack_id_raw[i];
    }
    if (lcsas_json_decode_string(src, &toks[type_i], buf, sizeof buf) < 0) return -1;
    out->is_tree = (strcmp(buf, "tree") == 0);
    out->uncompressed_length = -1;
    if (ulen_i >= 0) {
        long long ul = -1;
        if (lcsas_json_decode_int(src, &toks[ulen_i], &ul) == 0) {
            out->uncompressed_length = ul;
        }
    }
    return 0;
}

/* One index file's place in the load (#789): its entries are
 * ix->entries[first, last), kept until every file's `supersedes` list
 * is known.  `bad` counts entries skipped for an invalid offset or
 * length, `bad_id` names the first of them. */
struct index_file_span {
    size_t first;
    size_t last;
    unsigned long bad;
    char bad_id[65];
};

/* Load the blob entries of one decrypted, parsed index file into `ix`,
 * and note the names it supersedes in super_set.  Returns 0, or -1 on
 * an allocation failure or a supersedes list too long to hold. */
static int
index_file_load(const char *plain, const lcsas_json_tok *toks, long ntoks,
                lcsas_blob_index *ix, struct index_file_span *span,
                char (*super_set)[72], size_t *super_count)
{
    long sup_arr = lcsas_json_obj_get(plain, toks, 0, "supersedes");
    long packs_arr = lcsas_json_obj_get(plain, toks, 0, "packs");

    if (sup_arr >= 0 && toks[sup_arr].type == LCSAS_JSON_ARRAY) {
        long t;
        long children = toks[sup_arr].size;
        long found = 0;
        for (t = sup_arr + 1; t < ntoks && found < children; t++) {
            if (toks[t].parent == sup_arr) {
                if (toks[t].type == LCSAS_JSON_STRING
                        && toks[t].size <= 64) {
                    if (*super_count >= 8192) {
                        fprintf(stderr,
                            "[lcsas-restore] supersedes overflow at %d"
                            " — repository state may be pathological\n",
                            (int)*super_count);
                        return -1;
                    }
                    memcpy(super_set[*super_count], plain + toks[t].start,
                           (size_t)toks[t].size);
                    super_set[*super_count][toks[t].size] = '\0';
                    (*super_count)++;
                }
                found++;
            }
            if (toks[t].start >= toks[sup_arr].end) break;
        }
    }

    if (packs_arr >= 0 && toks[packs_arr].type == LCSAS_JSON_ARRAY) {
        long pack_idx;
        long pack_count = toks[packs_arr].size;
        long p_found = 0;
        for (pack_idx = packs_arr + 1;
             pack_idx < ntoks && p_found < pack_count; pack_idx++) {
            if (toks[pack_idx].parent == packs_arr
                    && toks[pack_idx].type == LCSAS_JSON_OBJECT) {
                long id_i = lcsas_json_obj_get(plain, toks, pack_idx, "id");
                long blobs_i = lcsas_json_obj_get(plain, toks, pack_idx,
                                                  "blobs");
                unsigned char pack_id[32];
                long b_idx;
                long blob_count;
                long b_found = 0;

                p_found++;

                if (id_i < 0 || blobs_i < 0) continue;
                if (toks[id_i].size != 64) continue;
                if (lcsas_hex_decode(plain + toks[id_i].start,
                                     32, pack_id) != 0) continue;
                if (toks[blobs_i].type != LCSAS_JSON_ARRAY) continue;
                blob_count = toks[blobs_i].size;
                for (b_idx = blobs_i + 1;
                     b_idx < ntoks && b_found < blob_count; b_idx++) {
                    if (toks[b_idx].parent == blobs_i
                            && toks[b_idx].type == LCSAS_JSON_OBJECT) {
                        lcsas_blob_loc loc;
                        int prc;
                        b_found++;
                        prc = parse_blob_entry(plain, toks, b_idx,
                                               pack_id, &loc);
                        if (prc == 0) {
                            if (blob_index_push(ix, &loc) != 0) return -1;
                        } else if (prc == -2) {
                            if (span->bad++ == 0) {
                                long id_i2 = lcsas_json_obj_get(
                                    plain, toks, b_idx, "id");
                                memcpy(span->bad_id,
                                       plain + toks[id_i2].start, 64);
                                span->bad_id[64] = '\0';
                            }
                        }
                    }
                    if (toks[b_idx].start >= toks[blobs_i].end) break;
                }
            }
            if (toks[pack_idx].start >= toks[packs_arr].end) break;
        }
    }
    return 0;
}

int
lcsas_repo_load_index(const char *repo_path,
                      const lcsas_master_key *mk,
                      lcsas_blob_index *ix)
{
    char index_dir[4096];
    DIR *d;
    struct dirent *e;
    /* Big arrays moved to the heap so we don't overflow Windows'
     * 1 MB default thread stack.  Per-file token buffers are likewise
     * heap-allocated (and grown) by lcsas_json_parse_alloc. */
    char (*names)[72] = NULL;
    size_t ncount = 0;
    size_t names_cap = 0;
    char (*super_set)[72] = NULL;
    size_t super_count = 0;
    struct index_file_span *spans = NULL;
    size_t auth_failures = 0;   /* index files that failed MAC/decrypt */
    size_t w;

    size_t i;
    int rc = -1;

    /* calloc (zero-init) because the tok walks below tolerate looking
     * one token past the last-parsed entry; on Windows uninitialized
     * heap is genuinely random and was causing intermittent failures.
     * Token buffers are now grown per-file by lcsas_json_parse_alloc
     * (T1C-01) so index size is no longer capped at a fixed token
     * count. */
    names      = (char (*)[72])calloc(2048, 72);
    super_set  = (char (*)[72])calloc(8192, 72);
    if (!names || !super_set) goto out;
    names_cap = 2048;

    snprintf(index_dir, sizeof index_dir, "%s/index", repo_path);
    d = opendir(index_dir);
    if (!d) goto out;   /* #789: the two buffers above are freed */
    while ((e = readdir(d)) != NULL) {
        char (*p)[72];
        if (e->d_name[0] == '.') continue;
        if (strlen(e->d_name) > 64) continue;
        if (ncount >= 1000000) {
            fprintf(stderr, "[lcsas-restore] index count exceeded sanity limit\n");
            closedir(d);
            goto out;
        }
        if (ncount == names_cap) {
            size_t newcap = names_cap * 2;
            p = (char (*)[72])realloc(names, newcap * 72);
            if (!p) { closedir(d); goto out; }
            names = p;
            names_cap = newcap;
        }
        strcpy(names[ncount++], e->d_name);
    }
    closedir(d);
    spans = (struct index_file_span *)calloc(ncount ? ncount : 1,
                                             sizeof *spans);
    if (!spans) goto out;

    /* Issue #789: each index file is read, decrypted and parsed ONCE.
     * Its entries go into the index straight away, and the entries of
     * files another file supersedes are dropped at the end, when every
     * `supersedes` list is known. */
    for (i = 0; i < ncount; i++) {
        char path[4096];
        unsigned char *plain;
        size_t plen;
        lcsas_json_tok *toks = NULL;
        long ntoks;
        int why = LCSAS_DEC_OK;

        spans[i].first = spans[i].last = ix->count;
        snprintf(path, sizeof path, "%s/%s", index_dir, names[i]);
        plain = decrypt_repo_file(path, mk, &plen, &why);
        if (!plain) {
            if (why == LCSAS_DEC_TOOBIG || why == LCSAS_DEC_ZSTD) {
                /* A frame this tier provably cannot read in full (cap
                 * exceeded, or malformed zstd): the index — and every
                 * blob it described — would silently vanish, surfacing
                 * later as a cryptic "blob not in index".  Fail BEFORE
                 * any restore I/O so the heir can switch to tier-2. */
                if (why == LCSAS_DEC_TOOBIG) {
                    fprintf(stderr,
                            "ERROR: index file %s exceeds the %ld MiB "
                            "tier-1 decompress cap; use tier-2 (rustic)\n",
                            names[i], (long)(LCSAS_PLAIN_MAX >> 20));
                } else {
                    fprintf(stderr,
                            "ERROR: index file %s is corrupt (zstd); "
                            "use tier-2 (rustic)\n", names[i]);
                }
                goto out;
            }
            /* MAC/decrypt or I/O failure stays non-fatal here (a stray
             * or corrupt single file must not sink the whole load), but
             * it is no longer silent: warn per file and tally a summary.
             * Issue #662 — a read error is reported as a read error,
             * not as "failed authentication". */
            if (why == LCSAS_DEC_IO) {
                fprintf(stderr,
                        "WARNING: index file %s could not be read; "
                        "skipping\n", names[i]);
            } else {
                fprintf(stderr,
                        "WARNING: index file %s failed authentication; "
                        "skipping\n", names[i]);
            }
            auth_failures++;
            continue;
        }
        ntoks = lcsas_json_parse_alloc((const char *)plain, plen, &toks, 16384);
        if (ntoks == -2) {
            fprintf(stderr,
                    "ERROR: index file %s is too large for tier-1 to parse;\n"
                    "       use tier-2 (rustic) for this repository\n", path);
            free(plain); goto out;
        }
        if (ntoks <= 0) {
            fprintf(stderr,
                    "ERROR: index file %s: invalid JSON after decrypt\n", path);
            free(plain); free(toks); goto out;
        }
        if (index_file_load((const char *)plain, toks, ntoks, ix, &spans[i],
                            super_set, &super_count) != 0) {
            free(plain); free(toks); goto out;
        }
        spans[i].last = ix->count;
        free(plain);
        free(toks);
    }

    /* Drop the entries of superseded files, keeping the order of the
     * rest.  Spans are in load order, so the copy only moves entries
     * down. */
    w = 0;
    for (i = 0; i < ncount; i++) {
        size_t s;
        int superseded = 0;
        for (s = 0; s < super_count; s++) {
            if (strcmp(super_set[s], names[i]) == 0) { superseded = 1; break; }
        }
        if (superseded) continue;
        if (spans[i].bad > 0) {
            fprintf(stderr,
                    "ERROR: index entry for blob %.64s has invalid "
                    "offset/length\n", spans[i].bad_id);
            if (spans[i].bad > 1) {
                fprintf(stderr,
                        "ERROR: %lu more entries of index file %s have an "
                        "invalid offset/length\n", spans[i].bad - 1,
                        names[i]);
            }
        }
        if (w != spans[i].first) {
            memmove(&ix->entries[w], &ix->entries[spans[i].first],
                    (spans[i].last - spans[i].first) * sizeof *ix->entries);
        }
        w += spans[i].last - spans[i].first;
    }
    ix->count = w;

    if (auth_failures > 0) {
        fprintf(stderr,
                "[lcsas-restore] %lu index file(s) failed authentication "
                "and were skipped\n", (unsigned long)auth_failures);
    }
    /* Sort by id so lcsas_blob_index_find can bsearch in O(log n)
     * instead of the previous O(n) linear scan (issue #181).  This is
     * a one-time cost at end of load_index; per-find cost drops by
     * ~6 orders of magnitude at 1M entries. */
    blob_index_sort(ix);
    rc = 0;

out:
    free(names);
    free(super_set);
    free(spans);
    return rc;
}

/* ---- Snapshots ---- */

void
lcsas_snapshot_list_init(lcsas_snapshot_list *l)
{
    l->items = NULL; l->count = 0; l->cap = 0;
    l->unreadable = 0; l->unreadable_name[0] = '\0';
}

void
lcsas_snapshot_list_free(lcsas_snapshot_list *l)
{
    size_t i;
    for (i = 0; i < l->count; i++) free(l->items[i].source);
    free(l->items);
    l->items = NULL; l->count = l->cap = 0;
}

static int
snap_list_push(lcsas_snapshot_list *l, const lcsas_snapshot *s)
{
    if (l->count == l->cap) {
        size_t newcap = l->cap ? l->cap * 2 : 16;
        lcsas_snapshot *p = (lcsas_snapshot *)realloc(
            l->items, newcap * sizeof(lcsas_snapshot));
        if (!p) return -1;
        l->items = p;
        l->cap = newcap;
    }
    l->items[l->count++] = *s;
    return 0;
}

/* Comparator for qsort: sort lcsas_snapshot entries ascending by
 * their ISO-8601 `time` field.  Sorting by time (not by file_name,
 * which is a content-addressed hash and thus filesystem-order-
 * equivalent) is what makes `lcsas_snapshot_latest` agree with
 * rustic's `latest` selector (closes #194).
 *
 * Issue #663 — the text order is only chronological when every time
 * string carries the same UTC offset.  rustic writes the backup host's
 * local offset, so the repeated hour when daylight saving time ends, or
 * a backup made in a UTC container next to one made on a host in local
 * time, sorts wrongly as text.  Compare the parsed instants. */
int
lcsas_snapshot_time_cmp(const char *a, const char *b)
{
    long long sa = 0, sb = 0;
    long na = 0, nb = 0;
    if (lcsas_parse_iso8601_utc(a, &sa, &na) == 0
            && lcsas_parse_iso8601_utc(b, &sb, &nb) == 0) {
        if (sa != sb) return sa < sb ? -1 : 1;
        if (na != nb) return na < nb ? -1 : 1;
        return 0;
    }
    return strcmp(a, b);
}

void
lcsas_snapshot_date_text(const char *when, char *out, size_t cap)
{
    /* "YYYY-MM-DDTHH:MM": 'd' a digit, anything else that very byte. */
    static const char form[] = "dddd-dd-ddTdd:dd";
    size_t i;
    int ok = 1;

    for (i = 0; ok && form[i] != '\0'; i++) {
        char c = when[i];
        if (form[i] == 'd') ok = c >= '0' && c <= '9';
        else if (form[i] == 'T') ok = c == 'T' || c == 't' || c == ' ';
        else ok = c == form[i];
    }
    if (ok) {
        snprintf(out, cap, "%.10s %.5s", when, when + 11);
    } else {
        snprintf(out, cap, "%s", *when ? when : "(no date recorded)");
    }
}

static int
snap_time_qsort_cmp(const void *a, const void *b)
{
    const lcsas_snapshot *sa = (const lcsas_snapshot *)a;
    const lcsas_snapshot *sb = (const lcsas_snapshot *)b;
    int c = lcsas_snapshot_time_cmp(sa->time, sb->time);
    /* #1191: equal times in file-name order, as tier 3's stable sort of
     * the names leaves them (qsort is not stable), so both readers take
     * the same snapshot as "latest". */
    return c != 0 ? c : strcmp(sa->file_name, sb->file_name);
}

/* #1191: reverse the `n` bytes at `p`. */
static void
reverse_bytes(char *p, size_t n)
{
    while (n > 1) {
        char t = p[0];
        p[0] = p[n - 1];
        p[n - 1] = t;
        p++;
        n -= 2;
    }
}

/* #1191: the snapshot's source (lcsas_snapshot.source): its "hostname"
 * (none when it is a Docker container ID: twelve of 0-9 a-f) and the
 * strings of its "paths", sorted by their bytes, as tier 3's
 * snapshot_source.  Each string is decoded into the end of the block
 * and rotated into its place.  Returns 0, or -1 when out of memory. */
static int
snapshot_source(const char *src, const lcsas_json_tok *toks, long ntoks,
                lcsas_snapshot *snap)
{
    long host_i = lcsas_json_obj_get(src, toks, 0, "hostname");
    long paths_i = lcsas_json_obj_get(src, toks, 0, "paths");
    size_t cap = 1, used, k;
    long t, n;

    if (host_i >= 0 && toks[host_i].type == LCSAS_JSON_STRING)
        cap += (size_t)toks[host_i].size;
    if (paths_i >= 0 && toks[paths_i].type != LCSAS_JSON_ARRAY) paths_i = -1;
    for (t = paths_i + 1; paths_i >= 0 && t < ntoks
             && toks[t].start < toks[paths_i].end; t++) {
        if (toks[t].parent == paths_i && toks[t].type == LCSAS_JSON_STRING)
            cap += (size_t)toks[t].size + 1;
    }
    snap->source = (char *)malloc(cap);
    if (!snap->source) return -1;
    n = -1;
    if (host_i >= 0 && toks[host_i].type == LCSAS_JSON_STRING)
        n = lcsas_json_decode_string(src, &toks[host_i], snap->source, cap);
    if (n == 12) {
        for (k = 0; k < 12; k++) {
            char c = snap->source[k];
            if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) break;
        }
        if (k == 12) n = 0;
    }
    if (n < 0) n = 0;
    snap->source[n] = '\0';
    used = (size_t)n + 1;
    for (t = paths_i + 1; paths_i >= 0 && t < ntoks
             && toks[t].start < toks[paths_i].end; t++) {
        size_t at = (size_t)n + 1, len;
        long m;
        if (toks[t].parent != paths_i || toks[t].type != LCSAS_JSON_STRING)
            continue;
        m = lcsas_json_decode_string(src, &toks[t], snap->source + used,
                                     cap - used);
        if (m < 0) continue;   /* an escape that does not decode */
        len = strlen(snap->source + used) + 1;
        /* The first folder after it in byte order is where it goes. */
        for (k = 0; k < snap->n_paths; k++) {
            if (strcmp(snap->source + at, snap->source + used) > 0) break;
            at += strlen(snap->source + at) + 1;
        }
        /* Rotate [at, used) and the new string: three reversals. */
        reverse_bytes(snap->source + at, used - at);
        reverse_bytes(snap->source + used, len);
        reverse_bytes(snap->source + at, used + len - at);
        used += len;
        snap->n_paths++;
    }
    return 0;
}

/* #1008: the counts of the snapshot's "summary" object (rustic writes
 * one): total_files_processed, the items that are not folders, and
 * total_bytes_processed, their bytes.  -1 for one that is absent or not
 * a whole number of 0 or more. */
static long long
summary_count(const char *src, const lcsas_json_tok *toks, long obj,
              const char *key)
{
    long long n = -1;
    long i = lcsas_json_obj_get(src, toks, obj, key);
    if (i < 0 || toks[i].type != LCSAS_JSON_NUMBER
            || lcsas_json_decode_int(src, &toks[i], &n) != 0 || n < 0)
        return -1;
    return n;
}

static void
snapshot_summary(const char *src, const lcsas_json_tok *toks,
                 lcsas_snapshot *snap)
{
    long sum = lcsas_json_obj_get(src, toks, 0, "summary");
    snap->total_files = -1;
    snap->total_bytes = -1;
    if (sum < 0 || toks[sum].type != LCSAS_JSON_OBJECT) return;
    snap->total_files = summary_count(src, toks, sum, "total_files_processed");
    snap->total_bytes = summary_count(src, toks, sum, "total_bytes_processed");
}

int
lcsas_repo_load_snapshots(const char *repo_path,
                          const lcsas_master_key *mk,
                          lcsas_snapshot_list *out)
{
    char snap_dir[4096];
    DIR *d;
    struct dirent *e;
    int rc = -1;

    snprintf(snap_dir, sizeof snap_dir, "%s/snapshots", repo_path);
    d = opendir(snap_dir);
    if (!d) return -1;

    while ((e = readdir(d)) != NULL) {
        char path[4096];
        unsigned char *plain;
        size_t plen;
        lcsas_json_tok *toks = NULL;
        long ntoks;
        long tree_i, time_i, paths_i;
        lcsas_snapshot snap;
        int why;

        if (e->d_name[0] == '.') continue;
        if (strlen(e->d_name) > LCSAS_HEX_BLOB_ID_LEN) continue;

        snprintf(path, sizeof path, "%s/%s", snap_dir, e->d_name);
        why = LCSAS_DEC_OK;
        plain = decrypt_repo_file(path, mk, &plen, &why);
        if (!plain) {
            /* A snapshot that fails authentication vanishes from the
             * list — that is silent selection data loss, so name it.
             * Issue #662 — also count it, so that a restore of
             * "latest" stops (or asks) instead of quietly taking an
             * older snapshot, and say what kind of failure it was. */
            if (why == LCSAS_DEC_IO) {
                fprintf(stderr,
                        "WARNING: snapshot file %s could not be read; "
                        "skipping\n", e->d_name);
            } else if (why == LCSAS_DEC_MAC) {
                fprintf(stderr,
                        "WARNING: snapshot file %s failed authentication; "
                        "skipping\n", e->d_name);
            } else {
                fprintf(stderr,
                        "WARNING: snapshot file %s is corrupt; "
                        "skipping\n", e->d_name);
            }
            if (out->unreadable == 0) {
                /* Names longer than 64 were skipped above, so this fits. */
                size_t nl = strlen(e->d_name);
                memcpy(out->unreadable_name, e->d_name, nl);
                out->unreadable_name[nl] = '\0';
            }
            out->unreadable++;
            continue;
        }
        ntoks = lcsas_json_parse_alloc((const char *)plain, plen, &toks, 256);
        if (ntoks == -2) {
            fprintf(stderr,
                    "ERROR: snapshot file %s is too large for tier-1 to "
                    "parse;\n       use tier-2 (rustic) for this repository\n",
                    path);
            free(plain); closedir(d); return -1;
        }
        if (ntoks <= 0) {
            fprintf(stderr,
                    "ERROR: snapshot file %s: invalid JSON after decrypt\n",
                    path);
            free(plain); closedir(d); return -1;
        }

        memset(&snap, 0, sizeof snap);
        {
            size_t nl = strlen(e->d_name);
            if (nl >= sizeof(snap.file_name)) nl = sizeof(snap.file_name) - 1;
            memcpy(snap.file_name, e->d_name, nl);
            snap.file_name[nl] = '\0';
        }

        tree_i = lcsas_json_obj_get((char *)plain, toks, 0, "tree");
        time_i = lcsas_json_obj_get((char *)plain, toks, 0, "time");
        paths_i = lcsas_json_obj_get((char *)plain, toks, 0, "paths");

        if (tree_i >= 0 && toks[tree_i].type == LCSAS_JSON_STRING) {
            size_t k, n = (size_t)toks[tree_i].size;
            if (n > sizeof(snap.tree_id_hex) - 1) n = sizeof(snap.tree_id_hex) - 1;
            for (k = 0; k < n; k++) {
                snap.tree_id_hex[k] = ((char *)plain)[toks[tree_i].start + k];
            }
            snap.tree_id_hex[n] = '\0';
        }
        if (time_i >= 0) {
            lcsas_json_decode_string((char *)plain, &toks[time_i],
                                     snap.time, sizeof snap.time);
        }
        if (paths_i >= 0 && toks[paths_i].type == LCSAS_JSON_ARRAY
                && toks[paths_i].size > 0) {
            long t;
            long t_end = paths_i + 64;
            if (t_end >= ntoks) t_end = ntoks - 1;
            for (t = paths_i + 1; t <= t_end; t++) {
                if (toks[t].parent == paths_i
                        && toks[t].type == LCSAS_JSON_STRING) {
                    lcsas_json_decode_string((char *)plain, &toks[t],
                                             snap.first_path,
                                             sizeof snap.first_path);
                    break;
                }
            }
        }

        snapshot_summary((char *)plain, toks, &snap);
        if (snapshot_source((char *)plain, toks, ntoks, &snap) != 0
                || snap_list_push(out, &snap) != 0) {
            /* #1191: out of memory (a snapshot dropped silently before). */
            free(snap.source);
            free(plain); free(toks); closedir(d);
            return -1;
        }
        free(plain);
        free(toks);
    }
    closedir(d);

    /* Sort ascending by the instant in `time` so that items[count-1]
     * is the chronologically newest snapshot — what
     * `lcsas_snapshot_latest` returns and what rustic's `latest`
     * selector also picks (#194, #663). */
    if (out->count > 1) {
        qsort(out->items, out->count, sizeof(lcsas_snapshot),
              snap_time_qsort_cmp);
    }
    rc = 0;
    return rc;
}

long
lcsas_snapshot_latest(const lcsas_snapshot_list *l)
{
    if (l->count == 0) return -1;
    return (long)(l->count - 1);
}

long
lcsas_snapshot_find(const lcsas_snapshot_list *l, const char *id)
{
    size_t i;
    size_t idlen = 0;
    long match = -1;
    int multi = 0;

    while (id[idlen]) idlen++;
    if (idlen == 0) return -1;   /* the start of every id names none */

    for (i = 0; i < l->count; i++) {
        if (strcmp(l->items[i].file_name, id) == 0) return (long)i;
    }
    for (i = 0; i < l->count; i++) {
        if (strncmp(l->items[i].file_name, id, idlen) == 0) {
            if (match >= 0) multi = 1;
            match = (long)i;
        }
    }
    if (multi) return -1;
    return match;
}

/* #1191: a snapshot's computer ("" when none) and its first folder
 * (the others follow it, each after the NUL of the one before). */
static const char *
snap_host(const lcsas_snapshot *s)
{
    return s->source ? s->source : "";
}

static const char *
snap_paths(const lcsas_snapshot *s)
{
    return s->source ? s->source + strlen(s->source) + 1 : "";
}

/* #1191: 1 when a and b back up the same folders. */
static int
same_paths(const lcsas_snapshot *a, const lcsas_snapshot *b)
{
    const char *p = snap_paths(a), *q = snap_paths(b);
    size_t k;
    if (a->n_paths != b->n_paths) return 0;
    for (k = 0; k < a->n_paths; k++) {
        if (strcmp(p, q) != 0) return 0;
        p += strlen(p) + 1;
        q += strlen(q) + 1;
    }
    return 1;
}

/* #1191: 1 when every folder of a is one of b's. */
static int
paths_within(const lcsas_snapshot *a, const lcsas_snapshot *b)
{
    const char *p = snap_paths(a);
    size_t k, j;
    for (k = 0; k < a->n_paths; k++, p += strlen(p) + 1) {
        const char *q = snap_paths(b);
        for (j = 0; j < b->n_paths; j++, q += strlen(q) + 1) {
            if (strcmp(p, q) == 0) break;
        }
        if (j == b->n_paths) return 0;
    }
    return 1;
}

/* #1191: is `s` within LCSAS_SAME_RUN_SECONDS before `latest`?  A time
 * that does not parse counts as within.  Times are cut to whole
 * microseconds, as tier 3's datetimes are, so both readers agree at the
 * one-day edge. */
static int
same_run(const lcsas_snapshot *s, const lcsas_snapshot *latest)
{
    long long d = 0, ws = 0;
    long du = 0, wu = 0;
    if (lcsas_parse_iso8601_utc(latest->time, &d, &du) != 0
            || lcsas_parse_iso8601_utc(s->time, &ws, &wu) != 0)
        return 1;
    d -= ws;
    du = du / 1000L - wu / 1000L;
    if (du < 0) {
        d--;
        du += 1000000L;
    }
    return d >= 0 && (d < LCSAS_SAME_RUN_SECONDS
                      || (d == LCSAS_SAME_RUN_SECONDS && du == 0));
}

#define NOTE_WINDOW 1   /* within the window */
#define NOTE_SPLIT  2   /* two computers back up its folders: named */
#define NOTE_SAID   4   /* the newest of its group: said */

/* #1191: are a and b (in the window) in one group? */
static int
same_group(const lcsas_snapshot *a, const lcsas_snapshot *b)
{
    return same_paths(a, b)
        && (!(a->note & NOTE_SPLIT)
            || strcmp(snap_host(a), snap_host(b)) == 0);
}

void
lcsas_snapshot_say_other_sources(lcsas_snapshot_list *l, long latest,
                                 FILE *o)
{
    const lcsas_snapshot *me;
    size_t i, j, n = 0, shown = 0;
    int named = 0;

    if (latest < 0 || (size_t)latest >= l->count) return;
    me = &l->items[latest];
    for (i = 0; i < l->count; i++) {
        l->items[i].note = same_run(&l->items[i], me) ? NOTE_WINDOW : 0;
    }
    /* A group's computer is named only when two computers have
     * snapshots of the same folders in the window. */
    for (i = 0; i < l->count; i++) {
        const char *first = NULL;
        if (!(l->items[i].note & NOTE_WINDOW)) continue;
        for (j = 0; j < l->count; j++) {
            const char *h = snap_host(&l->items[j]);
            if (!(l->items[j].note & NOTE_WINDOW) || !*h
                    || !same_paths(&l->items[i], &l->items[j]))
                continue;
            if (!first) first = h;
            else if (strcmp(first, h) != 0) {
                l->items[i].note |= NOTE_SPLIT;
                break;
            }
        }
    }
    /* Left out: the newest snapshot's group, and a snapshot of only
     * the newest one's folders from its computer or none; then the
     * newest of each group is said. */
    for (i = 0; i < l->count; i++) {
        const lcsas_snapshot *s = &l->items[i];
        const char *h = snap_host(s);
        if (!(s->note & NOTE_WINDOW) || same_group(s, me)
                || (paths_within(s, me)
                    && (!*h || strcmp(h, snap_host(me)) == 0)))
            continue;
        l->items[i].note |= NOTE_SAID;
        for (j = 0; j < i; j++) {
            if ((l->items[j].note & NOTE_SAID)
                    && same_group(&l->items[j], s))
                l->items[j].note &= (unsigned char)~NOTE_SAID;
        }
    }
    for (i = 0; i < l->count; i++) {
        if (!(l->items[i].note & NOTE_SAID)) continue;
        n++;
        if ((l->items[i].note & NOTE_SPLIT) && *snap_host(&l->items[i]))
            named = 1;
    }
    if (n == 0) return;
    fprintf(o, "[lcsas-restore] Note: a restore takes one snapshot, the "
               "newest.  This backup\n"
               "[lcsas-restore]       set also has %lu snapshot%s of %s,\n"
               "[lcsas-restore]       made within a day of it:\n",
            (unsigned long)n, n == 1 ? "" : "s",
            named ? "other folders or computers" : "other folders");
    for (i = l->count; i-- > 0 && shown < 5;) {
        const lcsas_snapshot *s = &l->items[i];
        const char *p = snap_paths(s);
        char date[64];
        size_t k;
        if (!(s->note & NOTE_SAID)) continue;
        shown++;
        fputs("[lcsas-restore]         ", o);
        /* Tier 3: ", ".join(paths) or "(no folders)". */
        if (s->n_paths == 0 || (s->n_paths == 1 && !*p))
            fputs("(no folders)", o);
        else for (k = 0; k < s->n_paths; k++) {
            if (k) fputs(", ", o);
            lcsas_fput_visible(o, p, strlen(p));
            p += strlen(p) + 1;
        }
        if ((s->note & NOTE_SPLIT) && *snap_host(s)) {
            fputs(" on computer ", o);
            lcsas_fput_visible(o, snap_host(s), strlen(snap_host(s)));
        }
        lcsas_snapshot_date_text(s->time, date, sizeof date);
        fputs("  (", o);
        lcsas_fput_visible(o, date, strlen(date));
        fputs(")\n", o);
    }
    if (n > 5)
        fprintf(o, "[lcsas-restore]         and %lu more\n",
                (unsigned long)(n - 5));
    fputs("[lcsas-restore]       --list-snapshots lists every snapshot; "
          "to restore one,\n"
          "[lcsas-restore]       run again with --snapshot ID.\n", o);
}

/* #1219: a blob over LCSAS_PLAIN_MAX (LCSAS_REPO_ERR_TOO_BIG). */
static void
say_too_big(unsigned long long size)
{
    fprintf(stderr, "ERROR: part of the backup is %llu bytes, more than "
                    "the %lld this program can hold in memory\n",
            size, LCSAS_PLAIN_MAX);
}

/*
 * #1072: read, decrypt and authenticate the blob `loc` from the copy of
 * its pack at `path` (`hex`: the pack id), for lcsas_repo_read_blob,
 * with its return codes.
 *
 * FD LIFETIME: all file handles opened in this function are closed
 * before it returns.  Do not hold fds across a disc unmount.
 */
static int
read_blob_at(const char *path, const char *hex,
             const lcsas_master_key *mk, const lcsas_blob_loc *loc,
             unsigned char **out, size_t *out_len)
{
    int fd;
    unsigned char *enc = NULL;
    unsigned char *pt = NULL;
    size_t pt_len = 0;
    unsigned char digest[32];
    int rc = -1;
    int do_decompress;

    fd = open(path, O_RDONLY | O_BINARY);
    if (fd < 0) {
        /* Issue #222 — surface drive-disconnect / read-error
         * classes explicitly.  open() can fail with ENOENT (the
         * disc was found by stat() above but ejected before we
         * opened it), EIO (media error), ENXIO (no such device —
         * the cdemu / USB drive vanished), or EACCES.  Without
         * this hint the heir sees "blob not in index"-shaped
         * silence and has no idea the drive went away. */
        int saved_errno = errno;
        if (saved_errno == ENOENT || saved_errno == EIO
                || saved_errno == ENXIO || saved_errno == EBADF
                || saved_errno == EACCES) {
            fprintf(stderr,
                    "ERROR: source disc read failed "
                    "(pack=%s, path=%s, errno=%d)\n",
                    hex, path, saved_errno);
        }
        return LCSAS_REPO_ERR_UNREADABLE;
    }
    /* Issue #220 — surface a clear diagnostic when the on-disc pack
     * is shorter than what the index says we need.  Without this the
     * pread short-read just becomes a generic "tree restore failed"
     * far up the call stack and heirs can't tell whether the disc
     * is unreadable, the catalog is stale, or the pack itself was
     * truncated during burn/copy.  We fstat first so the message can
     * name the actual on-disc size vs. the index-declared end offset. */
    /* Defensive: parse_blob_entry range-checks length, but read_blob is
     * also reachable with caller-supplied locs.  A non-positive length
     * would make the casts to size_t below wrap into a wild malloc. */
    if (loc->length <= 0) { close(fd); return LCSAS_REPO_ERR_DAMAGED; }
    {
        struct stat fst;
        long long need_end = (long long)loc->offset + (long long)loc->length;
        if (fstat(fd, &fst) == 0 && fst.st_size < (off_t)need_end) {
            fprintf(stderr,
                    "ERROR: pack truncated: %s "
                    "(size=%lld, need offset+length=%lld)\n",
                    path, (long long)fst.st_size, need_end);
            close(fd);
            return LCSAS_REPO_ERR_DAMAGED;
        }
    }
    enc = (unsigned char *)malloc((size_t)loc->length);
    if (!enc) { close(fd); return -1; }
    if (lcsas_pread_exact(fd, enc, (size_t)loc->length, loc->offset) != 0) {
        /* Issue #222 — pread classifies the same way as open().
         * EIO covers both real media errors and our internal
         * "unexpected EOF" mapping (see lcsas_io.c).  Issue #220's
         * fstat short-circuits truncation above, but a pack that
         * grew/shrank between fstat and pread (cdemu race) or a
         * genuine media error still surfaces here. */
        int saved_errno = errno;
        if (saved_errno == EIO || saved_errno == ENXIO
                || saved_errno == EBADF || saved_errno == ENOENT) {
            fprintf(stderr,
                    "ERROR: source disc read failed mid-pack "
                    "(pack=%s, path=%s, off=%lld, len=%llu, errno=%d)\n",
                    hex, path,
                    (long long)loc->offset,
                    (unsigned long long)loc->length,
                    saved_errno);
        } else {
            fprintf(stderr,
                    "ERROR: pack read failed (short read or I/O error): %s "
                    "at offset %lld length %lld\n",
                    path, (long long)loc->offset, (long long)loc->length);
        }
        close(fd); free(enc); return LCSAS_REPO_ERR_UNREADABLE;
    }
    close(fd);

    pt = (unsigned char *)malloc((size_t)loc->length);
    if (!pt) { free(enc); return -1; }
    if (lcsas_repo_decrypt(mk, enc, (size_t)loc->length, pt, &pt_len) != 0) {
        free(enc); free(pt); return LCSAS_REPO_ERR_DAMAGED;
    }
    free(enc);

    /*
     * The restic repo-v2 index contract is the discriminator: a blob is
     * zstd-compressed iff its index entry carries uncompressed_length
     * (loc->uncompressed_length > 0; -1 means absent).  Auto-compression
     * stores incompressible blobs (e.g. an archived .zst file) UNcompressed,
     * and those can legitimately begin with the zstd magic -- so never infer
     * compression from leading bytes when the index has spoken.
     */
    do_decompress = 0;
    if (loc->uncompressed_length > 0) {
        do_decompress = 1;
    } else if (pt_len >= 4
            && pt[0] == ZSTD_MAGIC[0] && pt[1] == ZSTD_MAGIC[1]
            && pt[2] == ZSTD_MAGIC[2] && pt[3] == ZSTD_MAGIC[3]) {
        /*
         * Index silent (v1 repo / legacy index): the raw SHA-256 is
         * authoritative.  Only decompress if the raw bytes do not already
         * hash to the blob id.
         */
        lcsas_sha256(pt, pt_len, digest);
        if (lcsas_ct_memcmp(digest, loc->id, 32) != 0) {
            do_decompress = 1;
        }
    }

    if (do_decompress) {
        unsigned long long dsz;
        unsigned char *dec;
        long got;

        if (loc->uncompressed_length > 0) {
            dsz = (unsigned long long)loc->uncompressed_length;
        } else {
            dsz = lcsas_zstd_frame_size(pt, pt_len);
        }
        if (dsz == 0) {
            fprintf(stderr, "ERROR: bad zstd blob size\n");
            free(pt);
            return LCSAS_REPO_ERR_DAMAGED;
        }
        if (dsz > (unsigned long long)LCSAS_PLAIN_MAX) {
            say_too_big(dsz);
            free(pt);
            return LCSAS_REPO_ERR_TOO_BIG;
        }
        dec = (unsigned char *)malloc((size_t)dsz);
        if (!dec) { free(pt); return -1; }
        got = lcsas_zstd_decode(pt, pt_len, dec, (size_t)dsz);
        if (got < 0) {
            fprintf(stderr, "ERROR: zstd blob decompression failed\n");
            free(dec); free(pt);
            return LCSAS_REPO_ERR_DAMAGED;
        }
        free(pt);
        pt = dec;
        pt_len = (size_t)got;
    }

    lcsas_sha256(pt, pt_len, digest);
    if (lcsas_ct_memcmp(digest, loc->id, 32) != 0) {
        fprintf(stderr, "blob hash mismatch\n");
        free(pt);
        return LCSAS_REPO_ERR_DAMAGED;
    }

    *out = pt;
    *out_len = pt_len;
    rc = 0;
    return rc;
}

/* #1241: 1 while lcsas_repo_read_blob_any tries the packs of a blob
 * the index lists in more than one: a pack not found is not named
 * here, but once, by lcsas_repo_read_blob_any, for the one it reports. */
static int g_quiet_miss = 0;

/* #1241: 1 while lcsas_repo_read_blob_any reads a pack again whose copy
 * it found damaged before, to ask for another copy: the copy's damage
 * was said then and is not said again. */
static int g_quiet_seen = 0;

int
lcsas_repo_read_blob(const char *repo_path,
                     const lcsas_master_key *mk,
                     const lcsas_blob_loc *loc,
                     struct lcsas_disc_locator *extra_locator,
                     unsigned char **out, size_t *out_len)
{
    char path[4096];
    char hex[65];
    struct stat st;
    int rc;
    int in_repo = 1;     /* #1072: the --repo copy is not set aside */
    int damaged = 0;     /* #1072: a copy failed authentication */
    int unreadable = 0;  /* #1134: a copy could not be opened or read */

    /* #1219: before any disc is asked for. */
    if (loc->uncompressed_length > LCSAS_PLAIN_MAX) {
        say_too_big((unsigned long long)loc->uncompressed_length);
        return LCSAS_REPO_ERR_TOO_BIG;
    }
    lcsas_hex_encode(loc->pack_id, 32, hex);
    hex[64] = '\0';

    /* #1072: a copy is set aside for this blob only.  A pack holds many
     * blobs and damage spoils only some of them, so the same copy may
     * serve the next blob. */
    if (extra_locator != NULL) lcsas_disc_locator_clear_rejected(extra_locator);
    for (;;) {
        int found = 0;
        int from_repo = 0;

        if (in_repo) {
            /* Try two-level layout: data/<XX>/<id> in the primary repo. */
            snprintf(path, sizeof path, "%s/data/%c%c/%s", repo_path,
                     hex[0], hex[1], hex);
            if (stat(path, &st) == 0) {
                found = 1;
            } else {
                /* Flat layout: data/<id> */
                snprintf(path, sizeof path, "%s/data/%s", repo_path, hex);
                if (stat(path, &st) == 0) found = 1;
            }
            from_repo = found;
        }

        /* Fall through to the disc locator if the primary repo doesn't
         * have it.  The locator may scan additional mount points and
         * may prompt the heir interactively.  It never gives back a
         * copy set aside below. */
        if (!found && extra_locator != NULL) {
            if (lcsas_disc_locate_pack(extra_locator, loc->pack_id,
                                       path, sizeof path) == 0) {
                found = 1;
            }
        }

        if (!found && damaged) {
            /* #1072: every copy found failed: damaged, as with one. */
            rc = LCSAS_REPO_ERR_DAMAGED;
            break;
        }
        if (!found && unreadable) {
            /* #1134: no copy could be read (its line is above). */
            rc = LCSAS_REPO_ERR_UNREADABLE;
            break;
        }
        if (!found) {
            /* #1008: not for a disc the reader answered 's' for (the end
             * of the restore counts those), nor after 'q' (the restore
             * stops). */
            if (!g_quiet_miss
                    && (extra_locator == NULL
                        || (!extra_locator->last_miss_skipped
                            && !extra_locator->reader_quit)))
                fprintf(stderr, "pack not found: %s\n", hex);
            rc = LCSAS_REPO_ERR_NOT_FOUND;
            break;
        }

        rc = read_blob_at(path, hex, mk, loc, out, out_len);
        if (rc == 0 && damaged) {
            /* The Python reader prints the same (_disc_search.py). */
            fprintf(stderr, "[lcsas-restore] read from another copy at "
                            "%s.\n", path);
        }
        if (rc == LCSAS_REPO_ERR_UNREADABLE && extra_locator != NULL) {
            /* #1072, #1134: a copy that could not be opened or read (its
             * line is above), the first one or one after a damaged one.
             * Look on, as the Python reader does; when none serves, the
             * pack is damaged if a copy was, else unreadable. */
            if (lcsas_disc_locator_reject_unreadable(extra_locator,
                                                     path) != 0) {
                if (damaged) rc = LCSAS_REPO_ERR_DAMAGED;
                break;
            }
            if (from_repo) in_repo = 0;
            unreadable = 1;
            continue;
        }
        if (rc != LCSAS_REPO_ERR_DAMAGED || extra_locator == NULL) break;

        /* #1072: this copy failed authentication.  Set it aside and
         * look for another: on the discs in a drive, then (at the disc
         * prompt) on the other discs the catalog lists for the pack. */
        if (lcsas_disc_locator_reject_copy(extra_locator, path) != 0) break;
        if (!g_quiet_seen)
            fprintf(stderr, "[lcsas-restore] the copy at %s is damaged; "
                            "looking for another copy.\n", path);
        if (from_repo) in_repo = 0;
        damaged = 1;
    }
    if (extra_locator != NULL) lcsas_disc_locator_clear_rejected(extra_locator);
    return rc;
}

/* #1241: how much a failure of lcsas_repo_read_blob says: a copy that
 * was read and failed, one that was found and could not be read, no
 * copy found. */
static int
read_fail_rank(int rc)
{
    if (rc == LCSAS_REPO_ERR_DAMAGED) return 3;
    if (rc == LCSAS_REPO_ERR_UNREADABLE) return 2;
    return 1;
}

/* #1241: one try of a blob's entry `loc`: its failure in *res and
 * *skp (its disc was skipped).  Returns 1 when the try ends the search:
 * it served, or it failed for another reason than its pack (out of
 * memory, a blob too big), or the reader answered 'q'. */
static int
try_entry(const char *repo_path, const lcsas_master_key *mk,
          const lcsas_blob_loc *loc, struct lcsas_disc_locator *l,
          unsigned char **out, size_t *out_len, int *res, int *skp)
{
    int r = lcsas_repo_read_blob(repo_path, mk, loc, l, out, out_len);
    *res = r;
    *skp = l != NULL && l->last_miss_skipped;
    return r == 0
        || (r != LCSAS_REPO_ERR_NOT_FOUND && r != LCSAS_REPO_ERR_DAMAGED
            && r != LCSAS_REPO_ERR_UNREADABLE)
        || (l != NULL && l->reader_quit);
}

int
lcsas_repo_read_blob_any(const char *repo_path,
                         const lcsas_master_key *mk,
                         const lcsas_blob_index *ix,
                         const lcsas_blob_loc *loc,
                         struct lcsas_disc_locator *extra_locator,
                         unsigned char **out, size_t *out_len,
                         const lcsas_blob_loc **failed)
{
    const lcsas_blob_loc *locs[LCSAS_BLOB_LOCS_MAX];
    int res[LCSAS_BLOB_LOCS_MAX];      /* each entry's failure */
    int skp[LCSAS_BLOB_LOCS_MAX];      /* ... because its disc was skipped */
    int named[LCSAS_BLOB_LOCS_MAX];    /* the catalog names its discs */
    int asked[LCSAS_BLOB_LOCS_MAX];    /* asked for in round 2 */
    size_t n = 0, k, worst = 0;
    int any_named = 0, first_missing = -1, stop = 0;
    int asks = extra_locator != NULL ? extra_locator->interactive : 0;
    int rounds = asks && !extra_locator->stop_asking ? 2 : 1;
    const lcsas_blob_loc *c;

    *failed = loc;
    if (lcsas_blob_index_next(ix, loc) == NULL) {
        return lcsas_repo_read_blob(repo_path, mk, loc, extra_locator,
                                    out, out_len);
    }
    for (c = loc; c != NULL && n < LCSAS_BLOB_LOCS_MAX;
         c = lcsas_blob_index_next(ix, c))
        locs[n++] = c;
    if (c != NULL)
        fprintf(stderr, "[lcsas-restore] the index lists a blob in more "
                        "than %d packs; the first %d are tried.\n",
                LCSAS_BLOB_LOCS_MAX, LCSAS_BLOB_LOCS_MAX);
#define TRY_ENTRY(k) try_entry(repo_path, mk, locs[k], extra_locator, \
                                 out, out_len, &res[k], &skp[k])
    g_quiet_miss = 1;
    /* Round 1: every pack, looked for in the drives only. */
    if (asks) extra_locator->interactive = rounds == 1 ? asks : 0;
    for (k = 0; k < n; k++) {
        named[k] = asked[k] = 0;
        if (TRY_ENTRY(k)) goto settled;
    }
    if (rounds == 2) {
        /* Round 2, at a terminal: discs are asked for.  For the packs
         * the catalog places on a disc, by their discs: one not found,
         * or one whose copy was damaged or unreadable (another copy, as
         * for a blob in one pack, #1072).  A pack it places on none (a
         * pack a prune removed, or no catalog yet) only when it places
         * none of them, and then only the first: an 's' at a box that
         * names no disc stops all asking, so it must not cost the disc
         * of another pack of the blob. */
        extra_locator->interactive = asks;
        for (k = 0; k < n; k++) {
            named[k] = lcsas_disc_locator_names_disc(extra_locator,
                                                     locs[k]->pack_id);
            if (named[k]) any_named = 1;
            if (first_missing < 0 && res[k] == LCSAS_REPO_ERR_NOT_FOUND)
                first_missing = (int)k;
        }
        for (k = 0; k < n; k++) {
            if (any_named ? !named[k] : (int)k != first_missing) continue;
            asked[k] = 1;
            g_quiet_seen = res[k] == LCSAS_REPO_ERR_DAMAGED;
            stop = TRY_ENTRY(k);
            g_quiet_seen = 0;
            if (stop) goto settled;
        }
        /* The packs not asked for, once more in the drives only: a
         * disc may have gone in at the prompt. */
        extra_locator->interactive = 0;
        stop = extra_locator->stop_asking;
        extra_locator->stop_asking = 0;
        for (k = 0; k < n; k++) {
            if (!asked[k] && res[k] == LCSAS_REPO_ERR_NOT_FOUND
                    && TRY_ENTRY(k)) break;
        }
        extra_locator->stop_asking = stop;
        if (k < n) goto settled;
    }
    /* None served: the worst failure, the first entry with it; of
     * packs not found, one the reader was asked for. */
    for (k = 1; k < n; k++) {
        int a = read_fail_rank(res[k]), b = read_fail_rank(res[worst]);
        if (a > b || (a == b && asked[k] && !asked[worst])) worst = k;
    }
    *failed = locs[worst];
    if (extra_locator != NULL) extra_locator->last_miss_skipped = skp[worst];
    if (res[worst] == LCSAS_REPO_ERR_NOT_FOUND && !skp[worst]) {
        char hex[LCSAS_HEX_BLOB_ID_LEN + 1];
        lcsas_hex_encode(locs[worst]->pack_id, LCSAS_BLOB_ID_LEN, hex);
        hex[LCSAS_HEX_BLOB_ID_LEN] = '\0';
        fprintf(stderr, "pack not found: %s\n", hex);
    }
    k = worst;
#undef TRY_ENTRY
settled:
    g_quiet_miss = 0;
    if (asks) extra_locator->interactive = asks;
    *failed = locs[k];
    return res[k];
}
