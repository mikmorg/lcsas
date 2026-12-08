/*
 * test_ecc.c -- unit tests for the in-house RS03 codec (lcsas-ecc).
 *
 * Covers: GF(2^8) field over 0x187, CRC-32 vectors, RS03 header parse,
 * layout derivation, sector-index interleaving, the 64-bit offset
 * helper, and full small-image encode -> corrupt -> verify -> fix ->
 * byte-identical round trips with NO dvdisaster dependency (the
 * always-on gate path), including damage to the CRC layer itself
 * (#1066) in images with and without CrcBlocks.
 *
 * The encoder here is a TEST FIXTURE GENERATOR, not part of the shipped
 * tool: it builds a small, unpadded RS03-format image so verify/fix can
 * be exercised in milliseconds.  It uses the same erasure decoder as the
 * shipped fix path to fill the parity layers, which guarantees the
 * parity it writes is exactly what the decoder treats as valid.
 */
#include "gf256.h"
#include "rs03.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int fails = 0;

#define CHECK(cond, msg) do { \
    if (!(cond)) { fprintf(stderr, "FAIL: %s\n", msg); fails++; } \
} while (0)

/* Internal decoder is static in rs03.c; re-expose a tiny encoder here
 * that mirrors the decode math by treating parity positions as the
 * unknowns.  We reach the decoder indirectly: zero the parity sectors,
 * mark them "bad", and call rs03_fix -- the very routine under test --
 * which fills them to satisfy the RS constraints. */

/* ---- field tests ---------------------------------------------------- */

static void test_gf(void)
{
    int i;
    gf_init();

    /* a * a^-1 == 1 for every non-zero element. */
    for (i = 1; i < 256; i++) {
        unsigned char a = (unsigned char) i;
        CHECK(gf_mul(a, gf_inv(a)) == 1, "gf inverse");
    }
    /* multiplication is commutative and 1 is identity. */
    CHECK(gf_mul(0x53, 0xca) == gf_mul(0xca, 0x53), "gf commute");
    CHECK(gf_mul(0x53, 1) == 0x53, "gf identity");
    CHECK(gf_mul(0, 0x53) == 0, "gf zero");
    /* exp/log round trip. */
    for (i = 1; i < 256; i++) {
        unsigned char a = (unsigned char) i;
        CHECK(gf_exp(gf_log(a)) == a, "gf exp/log roundtrip");
    }
    /* alpha^255 == alpha^0 == 1 (field order). */
    CHECK(gf_exp(0) == 1, "gf alpha^0");
    CHECK(gf_exp(255) == 1, "gf alpha^255 wraps");
}

/* ---- crc tests ------------------------------------------------------ */

static void test_crc(void)
{
    /* dvdisaster's RS03 CRC is the standard reflected CRC-32 WITHOUT the
     * final inversion (src/crc32.c Crc32 returns the raw running register).
     * Standard CRC-32("123456789") = 0xCBF43926, so the dvdisaster value is
     * that with the final XOR undone: 0xCBF43926 ^ 0xffffffff = 0x340BC6D9.
     * The empty input yields the un-inverted init register, 0xFFFFFFFF.
     * (Conformance to dvdisaster proven against a real augmented image: a
     * 2048-byte zero sector's stored CRC is 0x0E174561.) */
    CHECK(rs03_crc32((const unsigned char *) "123456789", 9) == 0x340BC6D9UL,
          "crc32 check vector (dvdisaster, no final inversion)");
    CHECK(rs03_crc32((const unsigned char *) "", 0) == 0xFFFFFFFFUL,
          "crc32 empty (un-inverted init register)");
    {
        /* A 2048-byte zero sector matches dvdisaster's stored zero CRC. */
        unsigned char zero[RS03_SECTOR_SIZE];
        memset(zero, 0, sizeof(zero));
        CHECK(rs03_crc32(zero, RS03_SECTOR_SIZE) == 0x0E174561UL,
              "crc32 zero sector == dvdisaster 0x0E174561");
    }
}

/* ---- 64-bit offsets (#1067) ----------------------------------------- */

static void test_offset(void)
{
    rs03_off o;
    CHECK(sizeof(rs03_off) >= 8, "rs03_off is 64-bit");
    /* Sector 2^21 is byte 2^32: wraps to 0 in a 32-bit offset. */
    o = rs03_sector_offset(0x200000UL);
    CHECK(o > 0, "offset of sector 2^21 does not wrap");
    CHECK((o >> 16) == (rs03_off) 0x10000L && (o & 0xffff) == 0,
          "offset of sector 2^21 == 2^32");
    /* The last sector of a quad-layer BDXL image (~123.7 GB). */
    o = rs03_sector_offset(255UL * RS03_MAX_SPL - 1);
    CHECK(o / RS03_SECTOR_SIZE == (rs03_off) (255UL * RS03_MAX_SPL - 1)
          && o % RS03_SECTOR_SIZE == 0,
          "offset of the last BDXL sector is exact");
    CHECK((o >> 32) == 28, "offset of the last BDXL sector is past 2^36");
}

/* ---- build a small RS03 image in memory ----------------------------- */
/*
 * Choose tiny geometry: sectors_per_layer = SPL, ndata = NDATA (incl
 * the CRC layer), nroots = 255 - NDATA.  data_sectors = D such that the
 * header sits at sector D and D < first_crc_pos.
 */
#define SPL    3
#define NDATA  85          /* 84 data layers + 1 CRC layer */
#define NROOTS (255 - NDATA)

static void put_u32le(unsigned char *p, unsigned long v)
{
    p[0] = (unsigned char) (v & 0xff);
    p[1] = (unsigned char) ((v >> 8) & 0xff);
    p[2] = (unsigned char) ((v >> 16) & 0xff);
    p[3] = (unsigned char) ((v >> 24) & 0xff);
}

/* Fill a synthetic augmented image; returns malloc'd buffer + len.
 * `crcblocks` 0 builds the CRC layer without CrcBlocks, as lcsas-ecc
 * augment wrote it before #1066. */
static unsigned char *build_image_ex(rs03_layout *L, size_t *len_out,
                                     int crcblocks)
{
    unsigned long spl = SPL;
    unsigned long total = 255UL * spl;
    size_t len = (size_t) total * RS03_SECTOR_SIZE;
    unsigned char *img = (unsigned char *) calloc(len, 1);
    unsigned long first_crc = (unsigned long) (NDATA - 1) * spl;
    unsigned long data_sectors = first_crc - 2; /* header + 1 reserved, < first_crc */
    unsigned char *hdr;
    unsigned long pos, sec;
    int layer;
    unsigned char *bad;
    long uncorr;
    rs03_io io;
    rs03_mem mem;

    if (!img) { return NULL; }

    /* Fill ISO data sectors with deterministic pseudo-random bytes. */
    for (sec = 0; sec < data_sectors; sec++) {
        unsigned long s;
        for (s = 0; s < RS03_SECTOR_SIZE; s++) {
            img[(size_t) sec * RS03_SECTOR_SIZE + s] =
                (unsigned char) ((sec * 131 + s * 7 + 11) & 0xff);
        }
    }

    /* Write the ECC header at sector data_sectors. */
    hdr = img + (size_t) data_sectors * RS03_SECTOR_SIZE;
    memcpy(hdr + 0, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(hdr + 12, "RS03", 4);
    put_u32le(hdr + 68, data_sectors);   /* sectors */
    put_u32le(hdr + 76, NDATA);          /* dataBytes  */
    put_u32le(hdr + 80, NROOTS);         /* eccBytes   */
    put_u32le(hdr + 120, spl);           /* sectorsPerLayer */

    rs03_io_mem(&io, &mem, img, len);
    if (rs03_parse(&io, L) != 0) {
        free(img);
        return NULL;
    }

    /* Compute the CRC layer the way dvdisaster does (chain-back): for
     * every data-layer sector (0..ndata-2, ALL positions incl. the header
     * and padding sectors), store crc32 of the sector at codeword position
     * `pos` in CRC sector at position (pos-1)%spl, slot `layer`.  This
     * mirrors rs03_verify so the self round-trip stays valid. */
    for (layer = 0; layer < L->ndata - 1; layer++) {
        for (pos = 0; pos < L->sectors_per_layer; pos++) {
            unsigned long crc_pos;
            unsigned long crc_sec;
            unsigned long crc;
            sec = rs03_sector_index(L, layer, pos);
            crc = rs03_crc32(
                img + (size_t) sec * RS03_SECTOR_SIZE, RS03_SECTOR_SIZE);
            crc_pos = (pos + L->sectors_per_layer - 1)
                      % L->sectors_per_layer;
            crc_sec = L->first_crc_pos + crc_pos;
            put_u32le(img + (size_t) crc_sec * RS03_SECTOR_SIZE
                          + (size_t) layer * 4, crc);
        }
    }
    if (crcblocks) {
        for (pos = 0; pos < L->sectors_per_layer; pos++) {
            rs03_crcblock_write(img + (size_t) (L->first_crc_pos + pos)
                                      * RS03_SECTOR_SIZE, L, 2048);
        }
    }

    /* Compute the parity layers by treating them as erasures and letting
     * rs03_fix solve them.  Mark every parity sector "bad", run fix. */
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(total), 1);
    if (!bad) { free(img); return NULL; }
    for (layer = L->ndata; layer < 255; layer++) {
        for (pos = 0; pos < L->sectors_per_layer; pos++) {
            sec = rs03_sector_index(L, layer, pos);
            rs03_set_bit(bad, sec, 1);
        }
    }
    uncorr = rs03_fix(&io, L, bad);
    free(bad);
    if (uncorr != 0) {
        free(img);
        return NULL;
    }

    *len_out = len;
    return img;
}

/* Building an image solves 170 parity roots at every position, which
 * is slow; build each kind once and hand out copies. */
static unsigned char *built[2];
static rs03_layout built_L[2];
static size_t built_len[2];

static unsigned char *image_copy(rs03_layout *L, size_t *len_out,
                                 int crcblocks)
{
    unsigned char *img;
    int k = crcblocks ? 1 : 0;
    if (!built[k]) {
        built[k] = build_image_ex(&built_L[k], &built_len[k], crcblocks);
        if (!built[k]) {
            return NULL;
        }
    }
    img = (unsigned char *) malloc(built_len[k]);
    if (!img) {
        return NULL;
    }
    memcpy(img, built[k], built_len[k]);
    *L = built_L[k];
    *len_out = built_len[k];
    return img;
}

static unsigned char *build_image(rs03_layout *L, size_t *len_out)
{
    return image_copy(L, len_out, 1);
}

/* verify/fix over an in-memory image. */
static long mem_verify(unsigned char *img, size_t len, const rs03_layout *L,
                       unsigned char *bad)
{
    rs03_io io;
    rs03_mem mem;
    rs03_io_mem(&io, &mem, img, len);
    return rs03_verify(&io, L, bad);
}

static long mem_fix(unsigned char *img, size_t len, const rs03_layout *L,
                    const unsigned char *bad)
{
    rs03_io io;
    rs03_mem mem;
    rs03_io_mem(&io, &mem, img, len);
    return rs03_fix(&io, L, bad);
}

static void zero_sector(unsigned char *img, unsigned long sec)
{
    memset(img + (size_t) sec * RS03_SECTOR_SIZE, 0, RS03_SECTOR_SIZE);
}

static void flip_sector(unsigned char *img, unsigned long sec)
{
    size_t base = (size_t) sec * RS03_SECTOR_SIZE, j;
    for (j = 0; j < RS03_SECTOR_SIZE; j++) {
        img[base + j] ^= 0xff;
    }
}

/* ---- layout test ---------------------------------------------------- */

static void test_layout(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *img = build_image(&L, &len);
    CHECK(img != NULL, "build_image");
    if (!img) { return; }

    CHECK(L.ndata == NDATA, "layout ndata");
    CHECK(L.nroots == NROOTS, "layout nroots");
    CHECK(L.sectors_per_layer == SPL, "layout spl");
    CHECK(L.total_sectors == 255UL * SPL, "layout total");
    CHECK(L.first_crc_pos == (unsigned long)(NDATA - 1) * SPL, "layout firstcrc");
    CHECK(L.first_ecc_pos == L.first_crc_pos + SPL, "layout firstecc");

    /* interleaving: data layer 0 pos 0 -> sector 0. */
    CHECK(rs03_sector_index(&L, 0, 0) == 0, "idx data 0");
    CHECK(rs03_sector_index(&L, 0, 1) == 1, "idx data 1");
    /* CRC layer (ndata-1). */
    CHECK(rs03_sector_index(&L, NDATA - 1, 0) == L.first_crc_pos, "idx crc");
    /* first parity layer (ndata). */
    CHECK(rs03_sector_index(&L, NDATA, 0) == L.first_ecc_pos, "idx ecc");

    /* Every CRC sector carries a valid CrcBlock; a flipped bit breaks it. */
    CHECK(rs03_crcblock_valid(img + (size_t) L.first_crc_pos
                                    * RS03_SECTOR_SIZE),
          "CRC sector carries a valid CrcBlock");
    img[(size_t) L.first_crc_pos * RS03_SECTOR_SIZE + 3] ^= 1;
    CHECK(!rs03_crcblock_valid(img + (size_t) L.first_crc_pos
                                     * RS03_SECTOR_SIZE),
          "a flipped slot bit fails the CrcBlock self-CRC");

    free(img);
}

/* ---- verify clean --------------------------------------------------- */

static void test_verify_clean(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *img;
    unsigned char *bad;
    int legacy;
    for (legacy = 0; legacy < 2; legacy++) {
        img = image_copy(&L, &len, !legacy);
        if (!img) { fails++; return; }
        bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
        if (!bad) { free(img); fails++; return; }
        CHECK(mem_verify(img, len, &L, bad) == 0,
              legacy ? "verify clean legacy image == 0 damage"
                     : "verify clean image == 0 damage");
        free(bad);
        free(img);
    }
}

/* ---- corrupt + repair round trip ------------------------------------ */

/*
 * Corrupt `nv` sectors of a fresh image (zeroed when `zero`, else every
 * byte flipped), then check verify flags exactly those sectors, fix
 * repairs byte-identically, and the result verifies clean.
 */
static void round_trip(const char *name, int crcblocks,
                       const unsigned long *victims, int nv, int zero)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = image_copy(&L, &len, crcblocks);
    unsigned char *img, *bad;
    unsigned long s, flagged = 0, expected = 0;
    long ndmg, uncorr;
    int i;
    char msg[160];

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !bad) { free(img); free(bad); free(orig); fails++; return; }
    memcpy(img, orig, len);
    for (i = 0; i < nv; i++) {
        if (zero) {
            zero_sector(img, victims[i]);
        } else {
            flip_sector(img, victims[i]);
        }
    }

    ndmg = mem_verify(img, len, &L, bad);
    sprintf(msg, "%s: verify counts the damaged sectors", name);
    CHECK(ndmg == nv, msg);
    for (s = 0; s < L.total_sectors; s++) {
        int want = 0;
        for (i = 0; i < nv; i++) {
            if (victims[i] == s) {
                want = 1;
            }
        }
        flagged += (unsigned long) (rs03_bit(bad, s) == want);
        expected++;
    }
    sprintf(msg, "%s: verify flags exactly the damaged sectors", name);
    CHECK(flagged == expected, msg);

    uncorr = mem_fix(img, len, &L, bad);
    sprintf(msg, "%s: fix reports fully corrected", name);
    CHECK(uncorr == 0, msg);
    sprintf(msg, "%s: repaired image byte-identical", name);
    CHECK(memcmp(img, orig, len) == 0, msg);
    sprintf(msg, "%s: re-verify clean after fix", name);
    CHECK(mem_verify(img, len, &L, bad) == 0, msg);

    free(bad);
    free(img);
    free(orig);
}

static void test_repair(void)
{
    unsigned long v[3];
    unsigned long first_crc = (unsigned long) (NDATA - 1) * SPL;

    /* Three data sectors at different codeword positions. */
    v[0] = 0;                        /* layer 0, pos 0 */
    v[1] = 1;                        /* layer 0, pos 1 */
    v[2] = 5UL * SPL + 2;            /* layer 5, pos 2 */
    round_trip("data sectors", 1, v, 3, 0);
    round_trip("data sectors, legacy image", 0, v, 3, 0);

    /* #1066: one zeroed CRC sector (as `dd conv=noerror,sync` leaves an
     * unreadable one), data intact: one damaged sector, not 84. */
    v[0] = first_crc + 1;            /* covers the data at position 2 */
    round_trip("CRC sector alone", 1, v, 1, 1);
    round_trip("CRC sector alone, legacy image", 0, v, 1, 1);

    /* ... plus one data sector it vouched for (position 2): the decoder
     * finds it through the syndromes. */
    v[1] = 7UL * SPL + 2;
    round_trip("CRC sector + data it covers", 1, v, 2, 1);
    round_trip("CRC sector + data it covers, legacy image", 0, v, 2, 1);

    /* ... plus one data sector another CRC sector vouches for. */
    v[1] = 7UL * SPL + 0;
    round_trip("CRC sector + other data", 1, v, 2, 1);

    /* The wrap: the last CRC sector covers position 0. */
    v[0] = first_crc + SPL - 1;
    v[1] = 3UL * SPL + 0;
    round_trip("last CRC sector + position-0 data", 1, v, 2, 1);

    /* A flipped (not zeroed) CRC sector and a damaged parity sector at
     * the position it leaves unverified. */
    v[0] = first_crc + 0;
    v[1] = (unsigned long) (NDATA - 1 + 1) * SPL + 1;   /* parity, pos 1 */
    round_trip("CRC sector + parity it leaves unverified", 1, v, 2, 0);
}

/* ---- the unverified data cannot be resolved ------------------------- */

static void test_crc_damage_beyond_capacity(void)
{
    /* A damaged CRC sector and more damaged data at the position it
     * covered than the syndromes can locate: verify must still report
     * the damage, and fix must refuse rather than mis-repair. */
    rs03_layout L;
    size_t len;
    unsigned char *img = build_image(&L, &len);
    unsigned char *bad;
    long ndmg, uncorr;
    int layer;

    if (!img) { fails++; return; }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!bad) { free(img); fails++; return; }
    zero_sector(img, L.first_crc_pos + 0);          /* covers position 1 */
    for (layer = 0; layer < L.ndata - 1; layer++) {
        flip_sector(img, rs03_sector_index(&L, layer, 1));
    }
    for (layer = L.ndata; layer < L.ndata + 90; layer++) {
        flip_sector(img, rs03_sector_index(&L, layer, 1));
    }
    ndmg = mem_verify(img, len, &L, bad);
    CHECK(ndmg > 0, "beyond-capacity CRC + data damage is reported");
    uncorr = mem_fix(img, len, &L, bad);
    CHECK(uncorr > 0 || mem_verify(img, len, &L, bad) != 0,
          "beyond-capacity CRC + data damage is not reported as repaired");
    free(bad);
    free(img);
}

/* ---- uncorrectable: too many erasures in one codeword --------------- */

static void test_uncorrectable(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *bad;
    long uncorr;
    int layer;
    if (!orig) { fails++; return; }

    /* Erase nroots+1 layers at pos 0 -> beyond capacity. */
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    if (!bad) { free(orig); fails++; return; }
    for (layer = 0; layer <= L.nroots; layer++) {
        rs03_set_bit(bad, rs03_sector_index(&L, layer, 0), 1);
    }
    uncorr = mem_fix(orig, len, &L, bad);
    CHECK(uncorr > 0, "fix flags uncorrectable codeword");
    free(bad);
    free(orig);
}

/* #1071: a decode that fails at a byte past the first is counted. */
static void test_uncorrectable_late_byte(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *img = build_image(&L, &len);
    unsigned char *bad;
    int layer;
    long uncorr;
    if (!img) { fails++; return; }

    /* One sector flagged at position 0 (so fix decodes the position),
     * and 100 unflagged sectors wrong in byte 1 only: byte 0 decodes,
     * byte 1 has more errors than the 169 spare roots can locate.  The
     * old fix counted a position only when byte 0 failed, so it said 0
     * and the caller trusted a half-decoded position. */
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    if (!bad) { free(img); fails++; return; }
    rs03_set_bit(bad, rs03_sector_index(&L, 0, 0), 1);
    for (layer = 1; layer <= 100; layer++) {
        img[(size_t) rs03_sector_index(&L, layer, 0) * RS03_SECTOR_SIZE
            + 1] ^= 0x5a;
    }
    uncorr = mem_fix(img, len, &L, bad);
    CHECK(uncorr == 1, "a decode failure at byte 1 counts the position");
    free(bad);
    free(img);
}

/* ---- truncated image ------------------------------------------------ */

static void test_truncated(void)
{
    /* The last parity layer is cut off: verify flags it, and fix (on a
     * zero-extended copy) rebuilds it byte-identically. */
    rs03_layout L;
    size_t len, cut;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *bad;
    long ndmg;
    if (!orig) { fails++; return; }
    img = (unsigned char *) calloc(len, 1);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !bad) { free(img); free(bad); free(orig); fails++; return; }
    cut = len - (size_t) SPL * RS03_SECTOR_SIZE;
    memcpy(img, orig, cut);
    ndmg = mem_verify(img, cut, &L, bad);
    CHECK(ndmg == SPL, "verify flags the missing parity sectors");
    CHECK(mem_fix(img, len, &L, bad) == 0, "fix rebuilds missing parity");
    CHECK(memcmp(img, orig, len) == 0, "rebuilt parity byte-identical");
    free(bad);
    free(img);
    free(orig);
}

/* ---- reject non-RS03 input ------------------------------------------ */

static int parse_buf(unsigned char *buf, size_t len, rs03_layout *L)
{
    rs03_io io;
    rs03_mem mem;
    rs03_io_mem(&io, &mem, buf, len);
    return rs03_parse(&io, L);
}

static void test_parse_reject(void)
{
    rs03_layout L;
    unsigned char buf[RS03_SECTOR_SIZE * 2];
    memset(buf, 0, sizeof(buf));
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0, "parse rejects non-RS03");
    CHECK(parse_buf(buf, 10, &L) != 0, "parse rejects tiny input");

    /* #402: a well-formed-looking header whose ndata/nroots are huge
     * positive i32s.  The geometry check must bound each count BEFORE
     * summing them -- ndata + nroots with both near INT_MAX is signed
     * overflow (UB) that a compiler may assume unreachable and elide
     * the reject.  Craft the header at sector 0 so the stored sectors
     * field (0) matches the cookie position and parsing reaches the
     * geometry check. */
    memcpy(buf + 0, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(buf + 12, "RS03", 4);
    put_u32le(buf + 68, 0);              /* sectors = hdr sector 0   */
    put_u32le(buf + 76, 0x7fffffffUL);   /* ndata  = INT_MAX         */
    put_u32le(buf + 80, 0x7fffffffUL);   /* nroots = INT_MAX         */
    put_u32le(buf + 120, 1);             /* sectorsPerLayer          */
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects huge ndata/nroots without summing them (#402)");

    /* The asymmetric shape too: INT_MAX + 1 wraps to INT_MIN. */
    put_u32le(buf + 80, 1);              /* nroots = 1               */
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects INT_MAX ndata with tiny nroots (#402)");
}

/* #1070: sectors_per_layer is bounded before 255 * spl is formed. */
static void test_parse_spl_bound(void)
{
    rs03_layout L;
    unsigned char buf[RS03_SECTOR_SIZE * 2];
    memset(buf, 0, sizeof(buf));
    memcpy(buf + 0, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(buf + 12, "RS03", 4);
    put_u32le(buf + 68, 0);
    put_u32le(buf + 76, 85);
    put_u32le(buf + 80, 170);

    /* 255 * 16843010 wraps to 254 in a 32-bit unsigned long: the
     * corrupt header behind the heap overwrite on Windows/armv7. */
    put_u32le(buf + 120, 16843010UL);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects spl whose 255x wraps 32 bits (#1070)");
    put_u32le(buf + 120, RS03_MAX_SPL + 1);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects spl past the largest medium (#1070)");
    put_u32le(buf + 120, RS03_MAX_SPL);
    CHECK(parse_buf(buf, sizeof(buf), &L) == 0
          && L.total_sectors == 255UL * RS03_MAX_SPL,
          "parse accepts the quad-layer BDXL spl");
    /* A set high word of a 64-bit field is corruption. */
    put_u32le(buf + 124, 1);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects a set high word of sectorsPerLayer");
    put_u32le(buf + 124, 0);
    put_u32le(buf + 72, 1);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects a set high word of sectors");
}

/* The header right after the ISO volume (PVD volume size) is found
 * first, even with a stray augmented header earlier in the data. */
static void test_parse_pvd(void)
{
    rs03_layout L;
    unsigned long hdr = 40;
    size_t len = (size_t) 64 * RS03_SECTOR_SIZE;
    unsigned char *img = (unsigned char *) calloc(len, 1);
    unsigned char *h;
    if (!img) { fails++; return; }
    img[16 * RS03_SECTOR_SIZE] = 1;
    memcpy(img + 16 * RS03_SECTOR_SIZE + 1, "CD001", 5);
    put_u32le(img + 16 * RS03_SECTOR_SIZE + 80, hdr);
    /* A stray header at sector 20 claiming its own position. */
    h = img + 20 * RS03_SECTOR_SIZE;
    memcpy(h, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(h + 12, "RS03", 4);
    put_u32le(h + 68, 20);
    put_u32le(h + 76, 85);
    put_u32le(h + 80, 170);
    put_u32le(h + 120, 1);
    /* The real one at the PVD's volume size. */
    h = img + hdr * RS03_SECTOR_SIZE;
    memcpy(h, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(h + 12, "RS03", 4);
    put_u32le(h + 68, hdr);
    put_u32le(h + 76, 85);
    put_u32le(h + 80, 170);
    put_u32le(h + 120, 2);
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == hdr
          && L.sectors_per_layer == 2,
          "parse takes the header after the ISO volume");
    /* Without the PVD the scan takes the first consistent header. */
    img[16 * RS03_SECTOR_SIZE] = 0;
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == 20,
          "parse scan takes the first consistent header");
    /* A cookie whose sectors field is not its own position is skipped. */
    put_u32le(img + 20 * RS03_SECTOR_SIZE + 68, 21);
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == hdr,
          "parse scan skips a header that is not at its own position");
    free(img);
}

/* ---- rs03_calc_layout: medium selection for the augment encoder ----- */
/* Spec §4.3 worked example: a 1648-sector payload lands on the BDXL ladder
 * with dataBytes(ndata)=85, eccBytes(nroots)=170, sectorsPerLayer=1409,
 * totalSectors=359295, firstCrcPos=118356, firstEccPos=119765. */

static void test_calc_layout(void)
{
    rs03_layout L;
    CHECK(rs03_calc_layout(1648UL, &L) == 0, "calc_layout 1648 ok");
    CHECK(L.ndata == 85, "calc_layout ndata=85");
    CHECK(L.nroots == 170, "calc_layout nroots=170");
    CHECK(L.sectors_per_layer == 1409, "calc_layout spl=1409");
    CHECK(L.total_sectors == 359295UL, "calc_layout total=359295");
    CHECK(L.first_crc_pos == 118356UL, "calc_layout firstcrc=118356");
    CHECK(L.first_ecc_pos == 119765UL, "calc_layout firstecc=119765");
    CHECK(L.ndata + L.nroots == 255, "calc_layout ndata+nroots=255");
}

int main(void)
{
    test_gf();
    test_crc();
    test_offset();
    test_layout();
    test_calc_layout();
    test_verify_clean();
    test_repair();
    test_crc_damage_beyond_capacity();
    test_uncorrectable();
    test_uncorrectable_late_byte();
    test_truncated();
    test_parse_reject();
    test_parse_spl_bound();
    test_parse_pvd();

    free(built[0]);
    free(built[1]);
    if (fails == 0) {
        printf("test_ecc: OK\n");
    }
    return fails ? 1 : 0;
}
