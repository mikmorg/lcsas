/*
 * json_q.c -- minimal JSON tokenizer + typed accessors.
 *
 * Strict C89.  No allocations.  Tokens are caller-provided.
 */
#include "json_q.h"

#include <limits.h>
#include <stdlib.h>

/* Strict C89 limits.h may predate the long long extension and lack
 * LLONG_MAX; fall back to the standard two's-complement value. */
#ifndef LLONG_MAX
#define LLONG_MAX 9223372036854775807LL
#endif

/* 2 GiB, or 256 MiB where addresses have 32 bits (#1219). */
size_t lcsas_json_max_tok_bytes =
    (size_t)1 << (sizeof(size_t) >= 8 ? 31 : 28);

typedef struct {
    const char *src;
    size_t len;
    size_t pos;
    lcsas_json_tok *toks;
    size_t max_toks;
    long ntoks;
    long parent;
    int depth;    /* open objects/arrays; capped at LCSAS_JSON_MAX_DEPTH */
} parser;

static int
nyb_v(int c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static long alloc_tok(parser *p) {
    if ((size_t)p->ntoks >= p->max_toks) return -2;
    p->toks[p->ntoks].type = LCSAS_JSON_INVALID;
    p->toks[p->ntoks].start = 0;
    p->toks[p->ntoks].end = 0;
    p->toks[p->ntoks].size = 0;
    p->toks[p->ntoks].parent = p->parent;
    return p->ntoks++;
}

static void skip_ws(parser *p) {
    while (p->pos < p->len) {
        char c = p->src[p->pos];
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') p->pos++;
        else break;
    }
}

static long parse_value(parser *p);

static long parse_string(parser *p) {
    long idx;
    size_t start;

    if (p->pos >= p->len || p->src[p->pos] != '"') return -1;
    p->pos++;
    start = p->pos;
    while (p->pos < p->len && p->src[p->pos] != '"') {
        if (p->src[p->pos] == '\\') {
            if (p->pos + 1 >= p->len) return -1;
            p->pos += 2;
            continue;
        }
        if ((unsigned char)p->src[p->pos] < 0x20) return -1;
        p->pos++;
    }
    if (p->pos >= p->len) return -1;
    idx = alloc_tok(p);
    if (idx < 0) return idx;
    p->toks[idx].type = LCSAS_JSON_STRING;
    p->toks[idx].start = start;
    p->toks[idx].end = p->pos;
    p->toks[idx].size = (long)(p->pos - start);
    p->pos++; /* skip closing quote */
    return idx;
}

static long parse_number(parser *p) {
    long idx;
    size_t start = p->pos;
    if (p->pos < p->len && p->src[p->pos] == '-') p->pos++;
    while (p->pos < p->len) {
        char c = p->src[p->pos];
        if ((c >= '0' && c <= '9') || c == '.' || c == 'e' || c == 'E' ||
                c == '+' || c == '-') {
            p->pos++;
        } else break;
    }
    if (p->pos == start) return -1;
    idx = alloc_tok(p);
    if (idx < 0) return idx;
    p->toks[idx].type = LCSAS_JSON_NUMBER;
    p->toks[idx].start = start;
    p->toks[idx].end = p->pos;
    return idx;
}

static long parse_literal(parser *p, const char *lit, lcsas_json_type t) {
    size_t i = 0;
    long idx;
    size_t start = p->pos;
    while (lit[i]) {
        if (p->pos >= p->len || p->src[p->pos] != lit[i]) return -1;
        p->pos++; i++;
    }
    idx = alloc_tok(p);
    if (idx < 0) return idx;
    p->toks[idx].type = t;
    p->toks[idx].start = start;
    p->toks[idx].end = p->pos;
    return idx;
}

static long parse_object(parser *p) {
    long obj_idx;
    long count = 0;
    long saved_parent;

    if (p->pos >= p->len || p->src[p->pos] != '{') return -1;
    obj_idx = alloc_tok(p);
    if (obj_idx < 0) return obj_idx;
    p->toks[obj_idx].type = LCSAS_JSON_OBJECT;
    p->toks[obj_idx].start = p->pos;
    p->pos++;
    saved_parent = p->parent;
    p->parent = obj_idx;

    skip_ws(p);
    if (p->pos < p->len && p->src[p->pos] == '}') {
        p->toks[obj_idx].end = p->pos + 1;
        p->toks[obj_idx].size = 0;
        p->pos++;
        p->parent = saved_parent;
        return obj_idx;
    }

    for (;;) {
        long krc, vrc;
        skip_ws(p);
        krc = parse_string(p);
        if (krc < 0) { p->parent = saved_parent; return krc; }
        skip_ws(p);
        if (p->pos >= p->len || p->src[p->pos] != ':') {
            p->parent = saved_parent; return -1;
        }
        p->pos++;
        vrc = parse_value(p);
        if (vrc < 0) { p->parent = saved_parent; return vrc; }
        count++;
        skip_ws(p);
        if (p->pos < p->len && p->src[p->pos] == ',') { p->pos++; continue; }
        if (p->pos < p->len && p->src[p->pos] == '}') {
            p->toks[obj_idx].end = p->pos + 1;
            p->toks[obj_idx].size = count;
            p->pos++;
            p->parent = saved_parent;
            return obj_idx;
        }
        p->parent = saved_parent;
        return -1;
    }
}

static long parse_array(parser *p) {
    long arr_idx;
    long count = 0;
    long saved_parent;

    if (p->pos >= p->len || p->src[p->pos] != '[') return -1;
    arr_idx = alloc_tok(p);
    if (arr_idx < 0) return arr_idx;
    p->toks[arr_idx].type = LCSAS_JSON_ARRAY;
    p->toks[arr_idx].start = p->pos;
    p->pos++;
    saved_parent = p->parent;
    p->parent = arr_idx;

    skip_ws(p);
    if (p->pos < p->len && p->src[p->pos] == ']') {
        p->toks[arr_idx].end = p->pos + 1;
        p->toks[arr_idx].size = 0;
        p->pos++;
        p->parent = saved_parent;
        return arr_idx;
    }

    for (;;) {
        long vrc;
        skip_ws(p);
        vrc = parse_value(p);
        if (vrc < 0) { p->parent = saved_parent; return vrc; }
        count++;
        skip_ws(p);
        if (p->pos < p->len && p->src[p->pos] == ',') { p->pos++; continue; }
        if (p->pos < p->len && p->src[p->pos] == ']') {
            p->toks[arr_idx].end = p->pos + 1;
            p->toks[arr_idx].size = count;
            p->pos++;
            p->parent = saved_parent;
            return arr_idx;
        }
        p->parent = saved_parent;
        return -1;
    }
}

static long parse_value(parser *p) {
    char c;
    skip_ws(p);
    if (p->pos >= p->len) return -1;
    c = p->src[p->pos];
    if (c == '{' || c == '[') {
        /* parse_object/parse_array recurse back into parse_value, so
         * without a cap the nesting depth is limited only by the token
         * buffer -- which parse_alloc grows to len+1 (#487). */
        long rc;
        if (p->depth >= LCSAS_JSON_MAX_DEPTH) return -1;
        p->depth++;
        rc = c == '{' ? parse_object(p) : parse_array(p);
        p->depth--;
        return rc;
    }
    if (c == '"') return parse_string(p);
    if (c == 't') return parse_literal(p, "true",  LCSAS_JSON_TRUE);
    if (c == 'f') return parse_literal(p, "false", LCSAS_JSON_FALSE);
    if (c == 'n') return parse_literal(p, "null",  LCSAS_JSON_NULL);
    if (c == '-' || (c >= '0' && c <= '9')) return parse_number(p);
    return -1;
}

long
lcsas_json_parse(const char *src, size_t len,
                 lcsas_json_tok *toks, size_t max_toks)
{
    parser p;
    long root;
    p.src = src; p.len = len; p.pos = 0;
    p.toks = toks; p.max_toks = max_toks;
    p.ntoks = 0; p.parent = -1; p.depth = 0;

    root = parse_value(&p);
    if (root < 0) return root;
    skip_ws(&p);
    if (p.pos != len) return -1;
    return p.ntoks;
}

long
lcsas_json_parse_alloc(const char *src, size_t len,
                       lcsas_json_tok **toks_out, size_t initial_toks)
{
    size_t cap;
    size_t ceil_toks;
    size_t max_toks_by_bytes;

    *toks_out = NULL;
    if (initial_toks < 1) initial_toks = 1;

    /* Exact upper bound: each token consumes >= 1 source byte, so a
     * len-byte document holds at most len tokens; +1 covers the empty /
     * single-literal document. */
    ceil_toks = len + 1;

    /* Memory ceiling, in tokens.  Guard the divide against a zero-or-
     * tiny override that would make the ceiling 0. */
    max_toks_by_bytes = lcsas_json_max_tok_bytes / sizeof(lcsas_json_tok);
    if (max_toks_by_bytes < 1) max_toks_by_bytes = 1;
    if (ceil_toks > max_toks_by_bytes) ceil_toks = max_toks_by_bytes;

    cap = initial_toks;
    if (cap > ceil_toks) cap = ceil_toks;

    for (;;) {
        lcsas_json_tok *toks;
        long rc;

        /* calloc (zero-init).  Every tok-walk must also bound itself by
         * the returned count: a zeroed slot has start == 0, so it never
         * satisfies a `start >= end` guard, and a buffer filled exactly
         * to `cap` has no spare slot at all (T1C-04, #487). */
        toks = (lcsas_json_tok *)calloc(cap, sizeof(lcsas_json_tok));
        if (!toks) return -3;

        rc = lcsas_json_parse(src, len, toks, cap);
        if (rc >= 0) {
            *toks_out = toks;
            return rc;
        }
        free(toks);
        if (rc == -1) return -1;          /* malformed: growing won't help */

        /* rc == -2: cap-hit.  Grow unless we are already at the ceiling. */
        if (cap >= ceil_toks) return -2;
        cap *= 2;
        if (cap > ceil_toks) cap = ceil_toks;
    }
}

/*
 * Find a key inside an object.  Walks tokens after `obj_idx` until
 * `size` keys have been seen.  Inside an object, child tokens are
 * arranged in source order: key, value, key, value, ...  All children
 * have `parent == obj_idx`.
 *
 * Returns the token index of the value, or -1 if not found.
 */
long
lcsas_json_obj_get(const char *src,
                   const lcsas_json_tok *toks,
                   long obj_idx,
                   const char *key)
{
    long i;
    long pairs_seen = 0;
    long target_pairs;
    size_t keylen = 0;
    int next_is_key = 1;   /* In an object, direct children alternate
                            * key, value, key, value, ...  Track parity. */

    if (obj_idx < 0) return -1;
    if (toks[obj_idx].type != LCSAS_JSON_OBJECT) return -1;
    target_pairs = toks[obj_idx].size;
    if (target_pairs == 0) return -1;

    while (key[keylen]) keylen++;

    for (i = obj_idx + 1; pairs_seen < target_pairs; i++) {
        if (toks[i].start >= toks[obj_idx].end) break;
        if (toks[i].parent == obj_idx) {
            if (next_is_key) {
                /* This must be a STRING by JSON syntax. */
                if (toks[i].type == LCSAS_JSON_STRING
                        && (size_t)toks[i].size == keylen) {
                    size_t k;
                    int match = 1;
                    for (k = 0; k < keylen; k++) {
                        if (src[toks[i].start + k] != key[k]) {
                            match = 0; break;
                        }
                    }
                    if (match) return i + 1;
                }
                next_is_key = 0;
            } else {
                pairs_seen++;
                next_is_key = 1;
            }
        }
    }
    return -1;
}

/* The value of the \uXXXX escape at src[i], which must end before `end`,
 * or -1 when there is none. */
static long
u_escape(const char *src, size_t i, size_t end)
{
    long v = 0;
    int k;
    if (i + 5 >= end || src[i] != '\\' || src[i + 1] != 'u') return -1;
    for (k = 2; k < 6; k++) {
        int d = nyb_v((int)(unsigned char)src[i + (size_t)k]);
        if (d < 0) return -1;
        v = (v << 4) | d;
    }
    return v;
}

long
lcsas_json_decode_string(const char *src,
                         const lcsas_json_tok *tok,
                         char *out, size_t out_cap)
{
    size_t i;
    size_t n = 0;
    if (tok->type != LCSAS_JSON_STRING) return -1;
    /* Must have room for at least the trailing NUL. */
    if (out_cap == 0) return -1;
    for (i = tok->start; i < tok->end; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '\\' && i + 1 < tok->end) {
            char e = src[i + 1];
            switch (e) {
                case '"':  if (n + 1 >= out_cap) return -1; out[n++] = '"';  break;
                case '\\': if (n + 1 >= out_cap) return -1; out[n++] = '\\'; break;
                case '/':  if (n + 1 >= out_cap) return -1; out[n++] = '/';  break;
                case 'b':  if (n + 1 >= out_cap) return -1; out[n++] = '\b'; break;
                case 'f':  if (n + 1 >= out_cap) return -1; out[n++] = '\f'; break;
                case 'n':  if (n + 1 >= out_cap) return -1; out[n++] = '\n'; break;
                case 'r':  if (n + 1 >= out_cap) return -1; out[n++] = '\r'; break;
                case 't':  if (n + 1 >= out_cap) return -1; out[n++] = '\t'; break;
                case 'u': {
                    long cp = u_escape(src, i, tok->end);
                    if (cp < 0) return -1;
                    if (cp >= 0xD800L && cp <= 0xDFFFL) {
                        /* #1226: a character above U+FFFF is two escapes,
                         * a high surrogate and a low one: one 4-byte UTF-8
                         * character.  Half a pair is no character (tier 3
                         * refuses it too). */
                        long low = u_escape(src, i + 6, tok->end);
                        if (cp > 0xDBFFL || low < 0xDC00L || low > 0xDFFFL)
                            return -1;
                        cp = 0x10000L + ((cp - 0xD800L) << 10)
                             + (low - 0xDC00L);
                        i += 6;
                    }
                    if (cp < 0x80) {
                        if (n + 1 >= out_cap) return -1;
                        out[n++] = (char)cp;
                    } else if (cp < 0x800) {
                        if (n + 2 >= out_cap) return -1;
                        out[n++] = (char)(0xC0 | (cp >> 6));
                        out[n++] = (char)(0x80 | (cp & 0x3F));
                    } else if (cp < 0x10000L) {
                        if (n + 3 >= out_cap) return -1;
                        out[n++] = (char)(0xE0 |  (cp >> 12));
                        out[n++] = (char)(0x80 | ((cp >>  6) & 0x3F));
                        out[n++] = (char)(0x80 |  (cp        & 0x3F));
                    } else {
                        if (n + 4 >= out_cap) return -1;
                        out[n++] = (char)(0xF0 |  (cp >> 18));
                        out[n++] = (char)(0x80 | ((cp >> 12) & 0x3F));
                        out[n++] = (char)(0x80 | ((cp >>  6) & 0x3F));
                        out[n++] = (char)(0x80 |  (cp        & 0x3F));
                    }
                    i += 4;
                    break;
                }
                default: return -1;
            }
            i++; /* skip escape char */
        } else {
            if (n + 1 >= out_cap) return -1;
            out[n++] = (char)c;
        }
    }
    out[n] = '\0';
    return (long)n;
}

int
lcsas_json_decode_int(const char *src,
                      const lcsas_json_tok *tok,
                      long long *out)
{
    long long v = 0;
    int neg = 0;
    size_t i = tok->start;
    if (tok->type != LCSAS_JSON_NUMBER) return -1;
    if (i < tok->end && src[i] == '-') { neg = 1; i++; }
    if (i >= tok->end) return -1;
    while (i < tok->end) {
        char c = src[i];
        int d;
        if (c < '0' || c > '9') return -1;
        d = c - '0';
        /* Reject signed overflow (UB in C).  We never accept a value
         * above LLONG_MAX, so the later negation -v cannot reach
         * LLONG_MIN and stays well-defined. */
        if (v > (LLONG_MAX - d) / 10) return -1;
        v = v * 10 + d;
        i++;
    }
    *out = neg ? -v : v;
    return 0;
}
