/*
 * test_ecc.c -- unit tests for the in-house RS03 codec (lcsas-ecc).
 *
 * Covers: GF(2^8) field over 0x187, CRC-32 vectors, RS03 header parse,
 * layout derivation, sector-index interleaving, the 64-bit offset
 * helper, and full small-image encode -> corrupt -> verify -> fix ->
 * byte-identical round trips with NO dvdisaster dependency (the
 * always-on gate path), including damage to the CRC layer itself
 * (#1066) in images with and without CrcBlocks, a part repair that
 * keeps every position it can prove (#1188), and zero-filled sectors
 * as erasures (#1189).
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

/* `kind` bits for image_copy / header_case.  NO_PVD clears the legacy
 * image's volume descriptor (its type byte) in the copy.  PARSE_ONLY
 * (header_case alone) stops after the parse: the verify and fix that
 * follow are the same as another case's, and each solves the parity
 * (the fault-injection sweep runs this binary 100 times). */
#define WITH_CRCBLOCKS 1
#define NO_PVD         2
#define PARSE_ONLY     4

/* Fill a synthetic augmented image; returns malloc'd buffer + len.
 * `crcblocks` 0 builds the CRC layer without CrcBlocks, as lcsas-ecc
 * augment wrote it before #1066; that image also has an ISO primary
 * volume descriptor at sector 16 whose volume size is data_sectors, as
 * on every real disc, which the layout is computed from when the header
 * is gone (#1121).  (Built into the one legacy image rather than a
 * third: each build solves 170 roots at every position, and the
 * fault-injection sweep runs this binary 100 times.) */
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
    if (!crcblocks) {
        unsigned char *pvd = img + (size_t) 16 * RS03_SECTOR_SIZE;
        memset(pvd, 0, RS03_SECTOR_SIZE);
        pvd[0] = 1;
        memcpy(pvd + 1, "CD001", 5);
        put_u32le(pvd + 80, data_sectors);   /* volume space size */
    }

    /* Write the ECC header at sector data_sectors. */
    hdr = img + (size_t) data_sectors * RS03_SECTOR_SIZE;
    memcpy(hdr + 0, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(hdr + 12, "RS03", 4);
    put_u32le(hdr + 68, data_sectors);   /* sectors */
    put_u32le(hdr + 76, NDATA);          /* dataBytes  */
    put_u32le(hdr + 80, NROOTS);         /* eccBytes   */
    put_u32le(hdr + 120, spl);           /* sectorsPerLayer */
    rs03_header_seal(hdr);               /* self-CRC, as dvdisaster */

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

/* A copy of the image of `kind` (a plain 1 is WITH_CRCBLOCKS; NO_PVD
 * clears the legacy image's volume descriptor). */
static unsigned char *image_copy(rs03_layout *L, size_t *len_out,
                                 int kind)
{
    unsigned char *img;
    int k = kind & WITH_CRCBLOCKS;
    if (!built[k]) {
        built[k] = build_image_ex(&built_L[k], &built_len[k], k);
        if (!built[k]) {
            return NULL;
        }
    }
    img = (unsigned char *) malloc(built_len[k]);
    if (!img) {
        return NULL;
    }
    memcpy(img, built[k], built_len[k]);
    if (kind & NO_PVD) {
        img[(size_t) 16 * RS03_SECTOR_SIZE] = 0;
    }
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

/* The repair lcsas-ecc fix runs: rs03_repair, which writes a position
 * only when the CRC layer bears its decode out (#1188). */
static long mem_fix(unsigned char *img, size_t len, const rs03_layout *L,
                    const unsigned char *bad)
{
    rs03_io io;
    rs03_mem mem;
    rs03_io_mem(&io, &mem, img, len);
    return rs03_repair(&io, L, bad, NULL, NULL);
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

/* ---- progress (#1219) ----------------------------------------------- */

static int g_stage, g_runs[4], g_ended[4], g_wrong;
static unsigned long g_done;

static void note_progress(int stage, unsigned long done,
                          unsigned long total)
{
    if (stage < 1 || stage > 3 || total != SPL || done > total) {
        g_wrong++;
        return;
    }
    if (done == 0) {
        if (g_stage != 0) {
            g_wrong++;           /* the stage before did not end */
        }
        g_stage = stage;
        g_runs[stage]++;
    } else if (stage != g_stage || done <= g_done) {
        g_wrong++;
    }
    g_done = done;
    if (done == total) {
        g_ended[stage]++;
        g_stage = 0;
    }
}

static void test_progress(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *img = image_copy(&L, &len, 1), *bad;

    if (!img) { fails++; return; }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!bad) { free(img); fails++; return; }
    /* A CRC sector and a data sector it covers: verify needs both of its
     * passes. */
    zero_sector(img, L.first_crc_pos + 1);
    flip_sector(img, 7UL * SPL + 2);
    rs03_set_progress(note_progress);
    CHECK(mem_verify(img, len, &L, bad) > 0, "progress: damage found");
    CHECK(g_runs[RS03_STAGE_CHECK] == 1 && g_ended[RS03_STAGE_CHECK] == 1,
          "progress: verify's check starts and ends once");
    CHECK(g_runs[RS03_STAGE_DAMAGE] == 1 && g_ended[RS03_STAGE_DAMAGE] == 1,
          "progress: verify's second pass starts and ends once");
    CHECK(g_runs[RS03_STAGE_REPAIR] == 0, "progress: verify repairs nothing");
    CHECK(mem_fix(img, len, &L, bad) == 0, "progress: repaired");
    CHECK(g_runs[RS03_STAGE_REPAIR] == 1 && g_ended[RS03_STAGE_REPAIR] == 1,
          "progress: the repair starts and ends once");
    CHECK(g_wrong == 0, "progress: each stage grows to its total");
    rs03_set_progress(NULL);
    CHECK(mem_verify(img, len, &L, bad) == 0, "progress: clean after");
    CHECK(g_runs[RS03_STAGE_CHECK] == 1, "progress: off again");
    free(bad);
    free(img);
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
    rs03_header_seal(buf);   /* a good self-CRC: the geometry must reject */
    CHECK(rs03_header_valid(buf), "the #402 header carries a good CRC");
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects huge ndata/nroots without summing them (#402)");

    /* The asymmetric shape too: INT_MAX + 1 wraps to INT_MIN. */
    put_u32le(buf + 80, 1);              /* nroots = 1               */
    rs03_header_seal(buf);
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
    rs03_header_seal(buf);   /* good CRCs: the bound itself must reject */
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects spl whose 255x wraps 32 bits (#1070)");
    put_u32le(buf + 120, RS03_MAX_SPL + 1);
    rs03_header_seal(buf);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects spl past the largest medium (#1070)");
    put_u32le(buf + 120, RS03_MAX_SPL);
    rs03_header_seal(buf);
    CHECK(parse_buf(buf, sizeof(buf), &L) == 0
          && L.total_sectors == 255UL * RS03_MAX_SPL
          && L.source == RS03_SRC_HEADER,
          "parse accepts the quad-layer BDXL spl");
    /* A set high word of a 64-bit field is corruption. */
    put_u32le(buf + 124, 1);
    rs03_header_seal(buf);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects a set high word of sectorsPerLayer");
    put_u32le(buf + 124, 0);
    put_u32le(buf + 72, 1);
    rs03_header_seal(buf);
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "parse rejects a set high word of sectors");
    /* A header whose geometry is fine but whose self-CRC fails is not
     * taken as it stands (#1070); this blank image confirms nothing. */
    put_u32le(buf + 72, 0);
    rs03_header_seal(buf);
    CHECK(parse_buf(buf, sizeof(buf), &L) == 0, "sealed header parses");
    buf[84] ^= 1;
    CHECK(!rs03_header_valid(buf), "a flipped byte fails the header CRC");
    CHECK(parse_buf(buf, sizeof(buf), &L) != 0,
          "a header failing its CRC is not trusted as it stands (#1070)");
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
    rs03_header_seal(h);
    /* The real one at the PVD's volume size. */
    h = img + hdr * RS03_SECTOR_SIZE;
    memcpy(h, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(h + 12, "RS03", 4);
    put_u32le(h + 68, hdr);
    put_u32le(h + 76, 85);
    put_u32le(h + 80, 170);
    put_u32le(h + 120, 2);
    rs03_header_seal(h);
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == hdr
          && L.sectors_per_layer == 2,
          "parse takes the header after the ISO volume");
    /* Without the PVD the scan takes the first consistent header. */
    img[16 * RS03_SECTOR_SIZE] = 0;
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == 20,
          "parse scan takes the first consistent header");
    /* A cookie whose sectors field is not its own position is skipped. */
    put_u32le(img + 20 * RS03_SECTOR_SIZE + 68, 21);
    rs03_header_seal(img + 20 * RS03_SECTOR_SIZE);
    CHECK(parse_buf(img, len, &L) == 0 && L.data_sectors == hdr,
          "parse scan skips a header that is not at its own position");
    free(img);
}

/* ---- #1070: a header that fails its self-CRC ------------------------ */

/*
 * Damage the ECC header of a fresh image (the byte at `off`, or the
 * whole sector when off < 0), then check parse rebuilds the geometry
 * from `want_source` (or refuses, want_source < 0), verify flags the
 * header sector alone, and fix restores it byte-identically.
 */
static void header_case(const char *name, int kind, int off,
                        int want_source)
{
    rs03_layout L, P;
    size_t len;
    unsigned char *orig = image_copy(&L, &len, kind);
    unsigned char *img, *bad, *h;
    rs03_io io;
    rs03_mem mem;
    int rc;
    char msg[160];

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !bad) { free(img); free(bad); free(orig); fails++; return; }
    memcpy(img, orig, len);
    h = img + (size_t) L.data_sectors * RS03_SECTOR_SIZE;
    CHECK(rs03_header_valid(h), "the fixture header passes its CRC");
    if (off < 0) {
        memset(h, 0, RS03_SECTOR_SIZE);
    } else {
        h[off] ^= 0x10;
    }
    CHECK(!rs03_header_valid(h), "the damaged header fails its CRC");

    memset(&P, 0, sizeof(P));
    rs03_io_mem(&io, &mem, img, len);
    rc = rs03_parse(&io, &P);
    if (want_source < 0) {
        sprintf(msg, "%s: parse refuses", name);
        CHECK(rc == -1, msg);
    } else {
        sprintf(msg, "%s: parse rebuilds the geometry", name);
        CHECK(rc == 0 && P.source == want_source && P.ndata == L.ndata
              && P.sectors_per_layer == L.sectors_per_layer
              && P.data_sectors == L.data_sectors
              && P.total_sectors == L.total_sectors, msg);
    }
    if (want_source >= 0 && !(kind & PARSE_ONLY)) {
        sprintf(msg, "%s: verify flags the header sector alone", name);
        CHECK(mem_verify(img, len, &P, bad) == 1
              && rs03_bit(bad, L.data_sectors), msg);
        sprintf(msg, "%s: fix restores the header", name);
        CHECK(mem_fix(img, len, &P, bad) == 0
              && memcmp(img, orig, len) == 0, msg);
        sprintf(msg, "%s: the restored header is taken as it stands", name);
        CHECK(rs03_parse(&io, &P) == 0 && P.source == RS03_SRC_HEADER, msg);
    }
    free(bad);
    free(img);
    free(orig);
}

static void test_header_crc(void)
{
    /* The sectors field: the old parser said "no RS03 header". */
    header_case("sectors field, CrcBlocks", 1, 68, RS03_SRC_CRCBLOCK);
    /* The whole sector unreadable (zeros). */
    header_case("zeroed header, CrcBlocks", 1, -1, RS03_SRC_CRCBLOCK);
    /* sectorsPerLayer: a wrong geometry is never trusted. */
    header_case("spl field, CrcBlocks", 1, 120, RS03_SRC_CRCBLOCK);
    /* A byte that is not geometry: the fields are confirmed by the
     * CrcBlocks, or -- with none, as before #1066 -- by the parity. */
    header_case("creator byte, CrcBlocks", 1, 84, RS03_SRC_CRCBLOCK);
    header_case("creator byte, no CrcBlocks", 0, 84, RS03_SRC_PARITY);
    /* No CrcBlocks, the geometry itself damaged, and no ISO volume
     * descriptor to compute it from: nothing to rebuild it from, so no
     * geometry rather than a wrong one. */
    header_case("spl field, no CrcBlocks, no PVD", NO_PVD, 120, -1);
    header_case("ndata field, no CrcBlocks, no PVD", NO_PVD, 76, -1);
    header_case("zeroed header, no CrcBlocks, no PVD", NO_PVD, -1, -1);
    /* #1121: with the volume descriptor, the layout computed from its
     * volume size and the medium size, once the parity confirms it. */
    header_case("zeroed header, no CrcBlocks", 0, -1, RS03_SRC_LAYOUT);
    header_case("spl field, no CrcBlocks", PARSE_ONLY, 120, RS03_SRC_LAYOUT);
    header_case("ndata field, no CrcBlocks", PARSE_ONLY, 76, RS03_SRC_LAYOUT);
}

/* The CrcBlock fallback's own checks. */
static void test_crcblock_fallback(void)
{
    rs03_layout L, P;
    size_t len;
    unsigned char *img, *crc0;
    rs03_io io;
    rs03_mem mem;

    /* A lone valid CrcBlock is confirmed by the parity at an undamaged
     * position.  With spl 3 and the header (position 1) zeroed, that
     * is position 0: its codeword holds CRC sector 0, its CRC slots live
     * in CRC sector 2.  So CRC sector 1 is zeroed and CRC sector 2 keeps
     * its slots but loses its CrcBlock (a byte of its self-CRC). */
    img = image_copy(&L, &len, 1);
    if (!img) { fails++; return; }
    zero_sector(img, L.data_sectors);
    zero_sector(img, L.first_crc_pos + 1);
    img[(size_t) (L.first_crc_pos + 2) * RS03_SECTOR_SIZE + 1120] ^= 0x01;
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_parse(&io, &P) == 0 && P.source == RS03_SRC_CRCBLOCK
          && P.ndata == L.ndata && P.sectors_per_layer == L.sectors_per_layer,
          "a lone CrcBlock is confirmed by the parity");
    free(img);

    /* A valid CrcBlock that is not inside the CRC layer it describes
     * (here copied into a data sector of an image with no other) is
     * not taken. */
    img = image_copy(&L, &len, 1);
    if (!img) { fails++; return; }
    crc0 = img + (size_t) L.first_crc_pos * RS03_SECTOR_SIZE;
    memcpy(img + (size_t) 10 * RS03_SECTOR_SIZE, crc0, RS03_SECTOR_SIZE);
    zero_sector(img, L.data_sectors);
    zero_sector(img, L.first_crc_pos);
    zero_sector(img, L.first_crc_pos + 1);
    zero_sector(img, L.first_crc_pos + 2);
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_parse(&io, &P) == -1,
          "a CrcBlock outside its own CRC layer is not taken");
    free(img);

    /* A CrcBlock whose geometry is impossible is not taken. */
    img = image_copy(&L, &len, 1);
    if (!img) { fails++; return; }
    zero_sector(img, L.data_sectors);
    crc0 = img + (size_t) L.first_crc_pos * RS03_SECTOR_SIZE;
    put_u32le(crc0 + 1112 + 4, 1);       /* sectorsPerLayer high word */
    rs03_crcblock_seal(crc0);
    CHECK(rs03_crcblock_valid(crc0), "resealed CrcBlock is valid");
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_parse(&io, &P) == 0 && P.source == RS03_SRC_CRCBLOCK
          && P.sectors_per_layer == L.sectors_per_layer,
          "a CrcBlock with a set high word is skipped for the next one");
    free(img);

    /* A damaged header whose fields are wrong is refused by the parity,
     * not trusted: ndata 86 instead of 85, no CrcBlocks. */
    img = image_copy(&L, &len, 0);
    if (!img) { fails++; return; }
    put_u32le(img + (size_t) L.data_sectors * RS03_SECTOR_SIZE + 76, 86);
    put_u32le(img + (size_t) L.data_sectors * RS03_SECTOR_SIZE + 80, 169);
    rs03_io_mem(&io, &mem, img, len);
    /* #1121: the layout computed from the volume descriptor is taken
     * instead -- the right one, not the header's. */
    CHECK(rs03_parse(&io, &P) == 0 && P.source == RS03_SRC_LAYOUT
          && P.ndata == L.ndata,
          "a damaged header's wrong geometry gives way to the computed one");
    img[(size_t) 16 * RS03_SECTOR_SIZE] = 0;          /* no PVD */
    CHECK(rs03_parse(&io, &P) == -1,
          "a damaged header with a wrong geometry is refused (#1070)");

    /* ... and a damaged header whose fields are right is not confirmed
     * once the image is cut short of the parity. */
    put_u32le(img + (size_t) L.data_sectors * RS03_SECTOR_SIZE + 76, 85);
    put_u32le(img + (size_t) L.data_sectors * RS03_SECTOR_SIZE + 80, 170);
    img[(size_t) L.data_sectors * RS03_SECTOR_SIZE + 84] ^= 1;
    rs03_io_mem(&io, &mem, img, (size_t) L.first_ecc_pos * RS03_SECTOR_SIZE);
    CHECK(rs03_parse(&io, &P) == -1,
          "the parity cannot confirm a geometry whose parity is missing");
    free(img);
}

/*
 * The scan's own cross-check.  confirm_geometry probes 8 CRC sectors and
 * 8 parity positions; when every probe is damaged, a CrcBlock elsewhere
 * in the CRC layer is left unconfirmed -- and the next CrcBlock the scan
 * meets that records the same geometry confirms it.  The image: spl 16
 * (probes at the even positions), no header, no parity (cut short at
 * the parity, so the parity confirms nothing), CrcBlocks only at the
 * unprobed positions 1 and (when `two`) 3, recording data_sectors ds1
 * and ds2.
 */
static int cross_check_parse(unsigned long ds1, unsigned long ds2,
                             int two, rs03_layout *P)
{
    rs03_layout L;
    size_t len;
    unsigned char *img;
    rs03_io io;
    rs03_mem mem;
    int rc;

    memset(&L, 0, sizeof(L));
    L.ndata = NDATA;
    L.nroots = NROOTS;
    L.sectors_per_layer = 16;
    L.total_sectors = 255UL * 16;
    L.first_crc_pos = (unsigned long) (NDATA - 1) * 16;
    L.first_ecc_pos = L.first_crc_pos + 16;
    len = (size_t) L.first_ecc_pos * RS03_SECTOR_SIZE;
    img = (unsigned char *) calloc(len, 1);
    if (!img) {
        return -3;
    }
    L.data_sectors = L.ecc_header_pos = ds1;
    rs03_crcblock_write(img + (size_t) (L.first_crc_pos + 1)
                              * RS03_SECTOR_SIZE, &L, 2048);
    if (two) {
        L.data_sectors = L.ecc_header_pos = ds2;
        rs03_crcblock_write(img + (size_t) (L.first_crc_pos + 3)
                                  * RS03_SECTOR_SIZE, &L, 2048);
    }
    rs03_io_mem(&io, &mem, img, len);
    memset(P, 0, sizeof(*P));
    rc = rs03_parse(&io, P);
    free(img);
    return rc;
}

static void test_crcblock_cross_check(void)
{
    rs03_layout P;

    CHECK(cross_check_parse(1000, 1000, 1, &P) == 0
          && P.source == RS03_SRC_CRCBLOCK && P.data_sectors == 1000
          && P.ndata == NDATA && P.sectors_per_layer == 16
          && P.first_crc_pos == (unsigned long) (NDATA - 1) * 16,
          "two unprobed CrcBlocks that agree confirm each other");
    CHECK(cross_check_parse(1000, 0, 0, &P) == -1,
          "a lone CrcBlock no probe confirms is not taken");
    CHECK(cross_check_parse(1000, 1001, 1, &P) == -1,
          "two CrcBlocks that disagree confirm nothing");
}

/* ---- #1121: the layout computed from the ISO volume size ------------ */
/*
 * The images here have a PVD at sector 16, no CrcBlocks, and their
 * header sector (250, layer 83 position 1) zeroed: nothing records the
 * layout.  It is computed as dvdisaster does: spl from the medium size
 * (765 sectors: the ladder's CD-R first, then 765 / 255 = 3 and one
 * either side), ndata from the volume size (250 -> 84 + 1).
 */

/* A `len`-byte buffer holding the headless image (cut short of it, or
 * zero-filled past it); *orig gets a copy of the intact image. */
static unsigned char *headless(size_t len, rs03_layout *L,
                               unsigned char **orig, size_t *orig_len)
{
    unsigned char *img;
    *orig = image_copy(L, orig_len, 0);
    img = (unsigned char *) calloc(len, 1);
    if (!*orig || !img) {
        free(img);
        free(*orig);
        *orig = NULL;
        return NULL;
    }
    memcpy(img, *orig, len < *orig_len ? len : *orig_len);
    if ((L->data_sectors + 1) * RS03_SECTOR_SIZE <= len) {
        zero_sector(img, L->data_sectors);
    }
    return img;
}

static int same_layout(const rs03_layout *a, const rs03_layout *b)
{
    return a->data_sectors == b->data_sectors && a->ndata == b->ndata
        && a->nroots == b->nroots
        && a->sectors_per_layer == b->sectors_per_layer
        && a->total_sectors == b->total_sectors
        && a->first_crc_pos == b->first_crc_pos
        && a->first_ecc_pos == b->first_ecc_pos;
}

static void test_computed_layout(void)
{
    rs03_layout L, P;
    size_t len, cut = (size_t) 600 * RS03_SECTOR_SIZE;
    unsigned char *orig, *img, *full, *bad;

    /* Cut at sector 600, inside the parity: 600 / 255 = 2, and the
     * candidate one above it, 3, is the layout.  55 parity layers are
     * missing, which leaves the parity roots to spare. */
    img = headless(cut, &L, &orig, &len);
    if (!img) { fails++; return; }
    memset(&P, 0, sizeof(P));
    CHECK(parse_buf(img, cut, &P) == 0 && P.source == RS03_SRC_LAYOUT
          && same_layout(&P, &L),
          "a cut image's layout is computed from its volume size (#1121)");
    full = (unsigned char *) calloc(len, 1);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (full && bad) {
        CHECK(mem_verify(img, cut, &P, bad) == 1 + 165
              && rs03_bit(bad, L.data_sectors),
              "verify flags the header sector and the missing tail");
        memcpy(full, img, cut);
        CHECK(mem_fix(full, len, &P, bad) == 0
              && memcmp(full, orig, len) == 0,
              "fix under the computed layout is byte-identical");
    } else {
        fails++;
    }
    free(full);
    free(bad);
    free(img);
    free(orig);
}

/*
 * Each refusal starts from the headless image the computed layout
 * repairs, so it shows the fallback is there and declines.
 */
static void test_computed_refusals(void)
{
    rs03_layout L, P;
    size_t len, full = (size_t) 255 * SPL * RS03_SECTOR_SIZE;
    unsigned char *orig, *img;

    img = headless(full, &L, &orig, &len);
    if (!img) { fails++; return; }
    CHECK(parse_buf(img, len, &P) == 0 && P.source == RS03_SRC_LAYOUT
          && same_layout(&P, &L),
          "a headless image with no CrcBlocks: the computed layout");

    /* A wrong PVD volume size: 252 gives ndata 86.  The spl is right,
     * so the codewords hold exactly; only the CRC slots, read from a
     * parity sector, refuse it. */
    put_u32le(img + 16 * RS03_SECTOR_SIZE + 80, 252);
    CHECK(parse_buf(img, len, &P) == -1,
          "a wrong volume size is refused, not guessed (#1121)");
    free(img);
    free(orig);

    /* A wrong medium size: 510 sectors more (1275 / 255 = 5; 4, 5, 6
     * and the CD-R's 1409 are all wrong). */
    img = headless(full + (size_t) 510 * RS03_SECTOR_SIZE, &L, &orig, &len);
    if (!img) { fails++; return; }
    CHECK(parse_buf(img, full + (size_t) 510 * RS03_SECTOR_SIZE, &P) == -1,
          "a wrong medium size is refused, not guessed (#1121)");
    free(img);
    free(orig);

    /* Cut short of the CRC layer (it ends at sector 254), and inside
     * it: 200 / 255 and 254 / 255 are 0, so spl 1 at most. */
    img = headless((size_t) 200 * RS03_SECTOR_SIZE, &L, &orig, &len);
    if (!img) { fails++; return; }
    CHECK(parse_buf(img, (size_t) 200 * RS03_SECTOR_SIZE, &P) == -1,
          "an image cut short of its CRC layer is refused (#1121)");
    free(img);
    free(orig);
    img = headless((size_t) 254 * RS03_SECTOR_SIZE, &L, &orig, &len);
    if (!img) { fails++; return; }
    CHECK(parse_buf(img, (size_t) 254 * RS03_SECTOR_SIZE, &P) == -1,
          "an image cut inside its CRC layer is refused (#1121)");
    free(img);
    free(orig);
}

/* A read callback that fails single-sector reads from sector `from`
 * on (the parity probes'), passing the rest to a memory backend. */
typedef struct {
    rs03_io inner;
    unsigned long from;
} fail_io;

static int fail_read(void *ctx, unsigned long first, unsigned long count,
                     unsigned char *buf)
{
    fail_io *f = (fail_io *) ctx;
    if (count == 1 && first >= f->from) {
        return -1;
    }
    return f->inner.read(f->inner.ctx, first, count, buf);
}

static void test_computed_guards(void)
{
    rs03_layout L, P;
    size_t len, n = (size_t) 300 * RS03_SECTOR_SIZE;
    unsigned char *img, *orig;
    rs03_io io;
    rs03_mem mem;
    fail_io f;

    /* Only a PVD, volume size 253, in 300 sectors: spl 1 would need
     * ndata 255, which set_geometry refuses; spl 2 and the CD-R's
     * 1409 find no codeword. */
    img = (unsigned char *) calloc(n, 1);
    if (!img) { fails++; return; }
    img[16 * RS03_SECTOR_SIZE] = 1;
    memcpy(img + 16 * RS03_SECTOR_SIZE + 1, "CD001", 5);
    put_u32le(img + 16 * RS03_SECTOR_SIZE + 80, 253);
    CHECK(parse_buf(img, n, &P) == -1,
          "a bare volume descriptor yields no layout");
    /* A volume size past the image: nothing to compute from. */
    put_u32le(img + 16 * RS03_SECTOR_SIZE + 80, 0xffffffffUL);
    CHECK(parse_buf(img, n, &P) == -1,
          "a volume size past the image yields no layout");
    free(img);

    /* A read error while the parity is probed is an I/O error, not a
     * refusal. */
    img = headless((size_t) 255 * SPL * RS03_SECTOR_SIZE, &L, &orig, &len);
    if (!img) { fails++; return; }
    rs03_io_mem(&f.inner, &mem, img, len);
    f.from = L.first_ecc_pos;
    io.ctx = &f;
    io.nsec = f.inner.nsec;
    io.read = fail_read;
    io.write = f.inner.write;
    CHECK(rs03_parse(&io, &P) == -2,
          "a read error in a parity probe is an I/O error");
    free(img);
    free(orig);
}

/* ---- #1067: a ddrescue read-error map ------------------------------- */

/* Parse `text` as a mapfile for `total` sectors.  Returns what
 * rs03_map_read returns; *map is malloc'd (caller frees). */
static long map_text(const char *text, unsigned long total,
                     unsigned char **map, char *err)
{
    FILE *f = tmpfile();
    long n;
    *map = (unsigned char *) malloc(RS03_BITMAP_BYTES(total));
    if (!f || !*map) {
        if (f) { fclose(f); }
        return -9;
    }
    fputs(text, f);
    rewind(f);
    n = rs03_map_read(f, total, *map, err);
    fclose(f);
    return n;
}

/* A mapfile as GNU ddrescue 1.30 writes one (ddrescue -b2048 ... ). */
static const char *MAP_DDRESCUE =
    "# Mapfile. Created by GNU ddrescue version 1.30\n"
    "# Command line: ddrescue -b2048 /dev/sr0 disc.iso disc.map\n"
    "# Start time:   2026-12-09 07:42:24\n"
    "# Current time: 2026-12-09 07:42:31\n"
    "# Finished\n"
    "# current_pos  current_status  current_pass\n"
    "0x00002800     +               1\n"
    "#      pos        size  status\n"
    "0x00000000  0x00001000  +\n"
    "0x00001000  0x00000200  -\n"          /* 512 bytes of sector 2 */
    "0x00001200  0x00001000  /\n"          /* sectors 2, 3 and 4 */
    "0x00002200  0x00000600  +\n"
    "0x00002800  0x00000800  *\n"          /* sector 5 */
    "0x00003000  0x00001000  ?\n"          /* sectors 6, 7 */
    "0x00004000  0x00010000  +\n";

static void test_map_parse(void)
{
    char err[RS03_MAP_ERR_MAX];
    unsigned char *map;
    long n;
    unsigned long s;
    int ok = 1;
    static const char *bad[] = {
        "",                                               /* empty */
        "# only comments\n\n",
        "0 +\n",                                          /* no blocks */
        "0 + 1\n0 0x1000\n",                              /* 2 fields */
        "0 + 1\n0 0x1000 + extra\n",                      /* 4 fields */
        "0 + 1\n0 0x1000 x\n",                            /* status */
        "0 + 1\n0 0x1000 ++\n",
        "0 + 1\n0 0x1000 F\n",                            /* status-line only */
        "0 Q 1\n0 0x1000 +\n",                            /* status line */
        "0 + 0\n0 0x1000 +\n",                            /* pass 0 */
        "0 + 0x1\n0 0x1000 +\n",                          /* pass not decimal */
        "0 + 1 2\n0 0x1000 +\n",
        "+\n0 0x1000 +\n",
        "0 + 1\n0x800 0x1000 +\n",                        /* not from 0 */
        "0 + 1\n0 0x1000 +\n0x1800 0x800 -\n",            /* gap */
        "0 + 1\n0 0x1000 +\n0x800 0x800 -\n",             /* overlap */
        "0 + 1\n0 0x1000#c +\n",                          /* '#' in token */
        "0 + 1\n0 -0x1000 +\n",                           /* sign */
        "0 + 1\n0 0x1000u +\n",                           /* suffix */
        "0 + 1\n0 0x +\n",
        "0 + 1\n0 09 +\n",                                /* bad octal */
        "0 + 1\n0 0x8000000000000000 +\n",                /* > 2^63-1 */
        "0 + 1\n0 0x7ffffffffffffff0 +\n"
        "0x7ffffffffffffff0 0x20 -\n",                   /* end overflows */
        "0 + 1\n0x7fffffffffffffff 1 +\n",
        NULL
    };
    int i;

    n = map_text(MAP_DDRESCUE, 100, &map, err);
    CHECK(n == 6, "ddrescue map: 6 unreadable sectors");
    for (s = 0; s < 100; s++) {
        int want = s >= 2 && s <= 7;
        if (rs03_bit(map, s) != want) { ok = 0; }
    }
    CHECK(ok, "ddrescue map: exactly sectors 2..7 (a 512-byte bad "
              "block marks its whole sector)");
    free(map);

    /* As ddrescuelog --create-mapfile writes one: no Current time. */
    n = map_text("# Mapfile. Created by GNU ddrescuelog version 1.30\n"
                 "# current_pos  current_status  current_pass\n"
                 "0x00000000     ?               1\n"
                 "#      pos        size  status\n"
                 "0x00000000  0x00001800  +\n"
                 "0x00001800  0x00001000  -\n"
                 "0x00002800  0x00002800  +\n"
                 "0x00005000  0x00000800  -\n"
                 "0x00005800  0x00004800  +\n", 100, &map, err);
    CHECK(n == 3 && rs03_bit(map, 3) && rs03_bit(map, 4)
          && rs03_bit(map, 10) && !rs03_bit(map, 5),
          "ddrescuelog map: sectors 3, 4 and 10");
    free(map);

    /* Before ddrescue 1.21 there was no pass; decimal and octal numbers,
     * CR-LF line ends, blank lines and trailing comments are fine; a
     * block past the medium is ignored. */
    n = map_text("0 +\r\n\r\n  0 2048 + # comment\r\n"
                 "2048 04000 -\t\r\n"                    /* octal 2048 */
                 "4096 1000000 +\r\n"
                 "1004096 4096 -\r\n", 100, &map, err);
    CHECK(n == 1 && rs03_bit(map, 1) && !rs03_bit(map, 2),
          "old-style map: decimal/octal, CR-LF, comments, past-medium");
    free(map);

    /* The last line need not end in a newline; a zero-size block is a
     * block; an unreadable block that ends inside the medium's last
     * sector is clipped. */
    n = map_text("0 - 1\n0 0 -\n0 0x2000 +\n0x2000 0x7ffffffffffd000 -",
                 5, &map, err);
    CHECK(n == 1 && rs03_bit(map, 4), "no final newline; clipped block");
    free(map);

    for (i = 0; bad[i]; i++) {
        char msg[80];
        n = map_text(bad[i], 100, &map, err);
        sprintf(msg, "malformed map %d is refused with a reason", i);
        CHECK(n == -1 && err[0] != '\0', msg);
        free(map);
    }
    /* A NUL byte (fputs stops at it, so write it by hand) and a line
     * past the length limit. */
    {
        FILE *f = tmpfile();
        int k;
        map = (unsigned char *) malloc(RS03_BITMAP_BYTES(100));
        if (f && map) {
            fputs("0 + 1\n0 0x1000 +", f);
            fputc('\0', f);
            fputs("\n", f);
            rewind(f);
            CHECK(rs03_map_read(f, 100, map, err) == -1,
                  "a NUL byte is refused");
            fclose(f);
        }
        f = tmpfile();
        if (f && map) {
            fputs("0 + 1\n0 0x1000 +", f);
            for (k = 0; k < 1100; k++) {
                fputc(' ', f);
            }
            fputs("\n", f);
            rewind(f);
            CHECK(rs03_map_read(f, 100, map, err) == -1
                  && strstr(err, "line 2") != NULL,
                  "an over-long line is refused, with its number");
            fclose(f);
        }
        free(map);
    }
}

/*
 * The capacity the map buys.  At position 1 of the fixture: 10 data
 * sectors zeroed (the CRC layer flags them) and 85 parity sectors read
 * back as garbage (every byte flipped: nothing flags them, the decoder
 * meets them as unknown errors, two roots each; zeros would be flagged
 * since #1189, test_zero_fill).  10 + 2 * 85 > 170 roots: fix fails
 * without the map.  With the map all 95 are erasures: 95 <= 170,
 * repaired.
 */
static void test_map_capacity(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *bad, *map;
    unsigned long victims[95];
    long ndmg;
    int i, nv = 0;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    map = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    if (!img || !bad || !map) {
        free(img); free(bad); free(map); free(orig); fails++; return;
    }
    for (i = 0; i < 10; i++) {
        victims[nv++] = rs03_sector_index(&L, i, 1);
    }
    for (i = 0; i < 85; i++) {
        victims[nv++] = rs03_sector_index(&L, L.ndata + i, 1);
    }

    memcpy(img, orig, len);
    for (i = 0; i < nv; i++) {
        if (i < 10) {
            zero_sector(img, victims[i]);
        } else {
            flip_sector(img, victims[i]);
        }
    }
    ndmg = mem_verify(img, len, &L, bad);
    CHECK(ndmg == 10, "without the map verify sees the 10 data sectors");
    CHECK(mem_fix(img, len, &L, bad) > 0,
          "without the map the damage is past capacity");

    memcpy(img, orig, len);
    for (i = 0; i < nv; i++) {
        if (i < 10) {
            zero_sector(img, victims[i]);
        } else {
            flip_sector(img, victims[i]);
        }
        rs03_set_bit(map, victims[i], 1);
    }
    {
        rs03_io io;
        rs03_mem mem;
        rs03_io_mem(&io, &mem, img, len);
        ndmg = rs03_verify_map(&io, &L, map, bad);
    }
    CHECK(ndmg == 95, "with the map all 95 sectors are erasures");
    CHECK(mem_fix(img, len, &L, bad) == 0 && memcmp(img, orig, len) == 0,
          "with the map the same damage is repaired byte-identically");

    /* A stale map (sectors since re-read) costs nothing: an intact data
     * sector the CRC layer verifies is good whatever the map says, and
     * an intact CRC sector whose CrcBlock passes is too. */
    memcpy(img, orig, len);
    memset(map, 0, RS03_BITMAP_BYTES(L.total_sectors));
    rs03_set_bit(map, rs03_sector_index(&L, 3, 2), 1);
    rs03_set_bit(map, L.first_crc_pos + 1, 1);
    {
        rs03_io io;
        rs03_mem mem;
        rs03_io_mem(&io, &mem, img, len);
        CHECK(rs03_verify_map(&io, &L, map, bad) == 0,
              "a map of sectors that verify is no damage");
    }
    free(map);
    free(bad);
    free(img);
    free(orig);
}

/* In an image with no CrcBlocks the map tells a zeroed CRC sector from
 * damaged data, and marks the unverified data it covered. */
static void test_map_legacy_crc(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = image_copy(&L, &len, 0);
    unsigned char *img, *bad, *map;
    rs03_io io;
    rs03_mem mem;
    unsigned long crc1, d1, d2;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    map = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    if (!img || !bad || !map) {
        free(img); free(bad); free(map); free(orig); fails++; return;
    }
    memcpy(img, orig, len);
    crc1 = L.first_crc_pos + 1;              /* covers position 2 */
    d1 = rs03_sector_index(&L, 7, 2);
    d2 = rs03_sector_index(&L, 9, 2);
    zero_sector(img, crc1);
    zero_sector(img, d1);
    zero_sector(img, d2);
    rs03_set_bit(map, crc1, 1);
    rs03_set_bit(map, d1, 1);
    rs03_set_bit(map, d2, 1);
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_verify_map(&io, &L, map, bad) == 3
          && rs03_bit(bad, crc1) && rs03_bit(bad, d1) && rs03_bit(bad, d2),
          "legacy image: the map's CRC sector and data are erasures");
    CHECK(mem_fix(img, len, &L, bad) == 0 && memcmp(img, orig, len) == 0,
          "legacy image: repaired with the map");
    free(map);
    free(bad);
    free(img);
    free(orig);
}

/* ---- #1188: a part repair keeps every position it can prove -------- */

/*
 * Position 0 past its parity: its 84 data sectors flipped (the CRC layer
 * flags them) and 87 parity sectors zeroed (flagged since #1189): 171
 * erasures > 170 roots.  Positions 1 and 2 lose one data sector each.
 * The old fix refused to write anything; the repair now rebuilds
 * positions 1 and 2 byte-identically, leaves position 0 exactly as it
 * was, and says which position it could not repair.
 */
static void test_partial_repair(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *damaged, *bad, *failed;
    rs03_repair_report rep;
    rs03_io io;
    rs03_mem mem;
    unsigned long s;
    long n;
    int layer, same = 1, only0 = 1;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    damaged = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    failed = (unsigned char *) malloc(RS03_BITMAP_BYTES(SPL));
    if (!img || !damaged || !bad || !failed) {
        free(img); free(damaged); free(bad); free(failed); free(orig);
        fails++;
        return;
    }
    memcpy(img, orig, len);
    for (layer = 0; layer < L.ndata - 1; layer++) {
        flip_sector(img, rs03_sector_index(&L, layer, 0));
    }
    for (layer = L.ndata; layer < L.ndata + 87; layer++) {
        zero_sector(img, rs03_sector_index(&L, layer, 0));
    }
    flip_sector(img, rs03_sector_index(&L, 3, 1));
    flip_sector(img, rs03_sector_index(&L, 5, 2));
    memcpy(damaged, img, len);

    CHECK(mem_verify(img, len, &L, bad) == 84 + 87 + 2,
          "partial: verify counts every damaged sector");
    rs03_io_mem(&io, &mem, img, len);
    n = rs03_repair(&io, &L, bad, failed, &rep);
    CHECK(n == 1, "partial: one position is left unrepaired");
    CHECK(rs03_bit(failed, 0) && !rs03_bit(failed, 1)
          && !rs03_bit(failed, 2),
          "partial: it is the position past its parity");
    CHECK(rep.positions == 3 && rep.failed == 1 && rep.refuted == 0
          && rep.repaired == 2 && rep.left == 171,
          "partial: the report counts positions and sectors");
    for (s = 0; s < L.total_sectors; s++) {
        const unsigned char *want = s % SPL == 0 ? damaged : orig;
        if (memcmp(img + (size_t) s * RS03_SECTOR_SIZE,
                   want + (size_t) s * RS03_SECTOR_SIZE,
                   RS03_SECTOR_SIZE) != 0) {
            same = 0;
        }
    }
    CHECK(same, "partial: positions 1 and 2 repaired byte-identically, "
                "position 0 exactly as it was");
    CHECK(mem_verify(img, len, &L, bad) == 171,
          "partial: verify then finds only the damage left");
    for (s = 0; s < L.total_sectors; s++) {
        if (rs03_bit(bad, s) && s % SPL != 0) {
            only0 = 0;
        }
    }
    CHECK(only0, "partial: all of it at position 0");

    free(failed);
    free(bad);
    free(damaged);
    free(img);
    free(orig);
}

/*
 * The decoder can return a wrong codeword: here position 2's whole
 * codeword is copied over position 1, which then decodes whatever is
 * erased in it, and a zeroed parity sector there is rebuilt as position
 * 2 holds it.  rs03_fix trusts that and writes it; rs03_repair checks
 * the rebuilt data against their CRC slots (in CRC sector 0), which
 * refute it, and writes nothing (#1188: a sector is written only when
 * it is proven right).
 */
static void test_repair_refutes_miscorrection(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *damaged, *bad, *failed;
    rs03_repair_report rep;
    rs03_io io;
    rs03_mem mem;
    unsigned long victim;
    int layer;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    damaged = (unsigned char *) malloc(len);
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    failed = (unsigned char *) malloc(RS03_BITMAP_BYTES(SPL));
    if (!img || !damaged || !bad || !failed) {
        free(img); free(damaged); free(bad); free(failed); free(orig);
        fails++;
        return;
    }
    memcpy(img, orig, len);
    for (layer = 0; layer < GF_FIELDMAX; layer++) {
        memcpy(img + (size_t) rs03_sector_index(&L, layer, 1)
                     * RS03_SECTOR_SIZE,
               orig + (size_t) rs03_sector_index(&L, layer, 2)
                      * RS03_SECTOR_SIZE,
               RS03_SECTOR_SIZE);
    }
    victim = rs03_sector_index(&L, L.ndata, 1);
    zero_sector(img, victim);
    rs03_set_bit(bad, victim, 1);
    memcpy(damaged, img, len);

    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_repair(&io, &L, bad, failed, &rep) == 1
          && rep.refuted == 1 && rep.repaired == 0 && rs03_bit(failed, 1),
          "a decode the CRC layer refutes is reported, not repaired");
    CHECK(memcmp(img, damaged, len) == 0,
          "a decode the CRC layer refutes writes nothing");

    CHECK(rs03_fix(&io, &L, bad) == 0
          && memcmp(img + (size_t) victim * RS03_SECTOR_SIZE,
                    orig + (size_t) rs03_sector_index(&L, L.ndata, 2)
                           * RS03_SECTOR_SIZE, RS03_SECTOR_SIZE) == 0,
          "rs03_fix, which trusts the decoder, would have written it");

    free(failed);
    free(bad);
    free(damaged);
    free(img);
    free(orig);
}

/* ---- #1189: zero-filled sectors are erasures ------------------------ */

/*
 * dd (conv=noerror,sync) writes zeros for a sector it cannot read.
 *
 * Parity: at position 1, 10 data and 85 parity sectors zeroed, no map.
 * Before #1189 nothing flagged the parity: 10 + 2 * 85 > 170 roots, and
 * fix failed.  Now each is an erasure: 95 <= 170, repaired.
 *
 * A lost CRC sector: CRC sector 1 (it holds the CRCs of position 2)
 * zeroed, 83 data sectors at position 2 zeroed, and 10 parity sectors
 * there.  The syndromes cannot place 83 unknown errors beside 10
 * erasures (10 + 2 * 83 > 170), so verify tries again with the zeroed
 * data as erasures (93 + layer 83 <= 170).  Layer 83 at position 2 is
 * the ECC header's second sector, all zeros in the good image: it is
 * rebuilt as zeros, so it is not damaged.
 */
static void test_zero_fill(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *bad;
    unsigned long hdr2;
    int layer, i;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !bad) { free(img); free(bad); free(orig); fails++; return; }

    memcpy(img, orig, len);
    for (i = 0; i < 10; i++) {
        zero_sector(img, rs03_sector_index(&L, i, 1));
    }
    for (i = 0; i < 85; i++) {
        zero_sector(img, rs03_sector_index(&L, L.ndata + i, 1));
    }
    CHECK(mem_verify(img, len, &L, bad) == 95,
          "zero fill: verify flags the 85 zeroed parity sectors too");
    CHECK(mem_fix(img, len, &L, bad) == 0 && memcmp(img, orig, len) == 0,
          "zero fill: parity zeroed past the error capacity is repaired");

    memcpy(img, orig, len);
    hdr2 = rs03_sector_index(&L, L.ndata - 2, 2);
    CHECK(hdr2 == L.data_sectors + 1, "zero fill: layer 83 at position 2 "
                                      "is the header's second sector");
    zero_sector(img, L.first_crc_pos + 1);
    for (layer = 0; layer < L.ndata - 2; layer++) {
        zero_sector(img, rs03_sector_index(&L, layer, 2));
    }
    for (i = 0; i < 10; i++) {
        zero_sector(img, rs03_sector_index(&L, L.ndata + i, 2));
    }
    CHECK(memcmp(img + (size_t) hdr2 * RS03_SECTOR_SIZE,
                 orig + (size_t) hdr2 * RS03_SECTOR_SIZE,
                 RS03_SECTOR_SIZE) == 0,
          "zero fill: the header's second sector is zeros already");
    CHECK(mem_verify(img, len, &L, bad) == 1 + 83 + 10,
          "zero fill: with its CRC sector lost, zeroed data is found");
    CHECK(!rs03_bit(bad, hdr2),
          "zero fill: a sector of zeros that is right is not damaged");
    CHECK(mem_fix(img, len, &L, bad) == 0 && memcmp(img, orig, len) == 0,
          "zero fill: CRC sector and the data it covered repaired");

    free(bad);
    free(img);
    free(orig);
}

/* ---- #1188 review: a decode nothing outside it confirms ------------- */

/*
 * Position 0 past its parity (84 data sectors flipped, 86 parity
 * sectors zeroed) with its CRC sector zeroed too: CRC sector 0 holds
 * the slots of position 1, and nothing can rebuild it.  At position 1
 * all 170 parity sectors are zeroed and one data sector is damaged
 * (flipped, or zeroed).  170 zeroed parity sectors are exactly nroots
 * erasures: the decode "succeeds" whatever else is wrong, and rebuilds
 * the parity from the damaged data sector.
 *
 * verify has no spare roots to check the data at position 1 with, so
 * the damaged sector stays flagged.  rs03_repair writes nothing at
 * position 1, even given only the erasures its decode cannot check (as
 * the first build of #1188's verify reported them): the CRC sector
 * that holds its slots is lost.  rs03_fix, which trusts the decoder,
 * would write 170 wrong parity sectors there.
 */
static void unchecked_case(const char *name, int crcblocks, int zero_data)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = image_copy(&L, &len, crcblocks);
    unsigned char *img, *damaged, *bad, *failed;
    rs03_repair_report rep;
    rs03_io io;
    rs03_mem mem;
    unsigned long victim, par1;
    int layer;
    char msg[160];

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    damaged = (unsigned char *) malloc(len);
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    failed = (unsigned char *) malloc(RS03_BITMAP_BYTES(SPL));
    if (!img || !damaged || !bad || !failed) {
        free(img); free(damaged); free(bad); free(failed); free(orig);
        fails++;
        return;
    }
    memcpy(img, orig, len);
    zero_sector(img, L.first_crc_pos + 0);
    for (layer = 0; layer < L.ndata - 1; layer++) {
        flip_sector(img, rs03_sector_index(&L, layer, 0));
    }
    for (layer = L.ndata; layer < L.ndata + 86; layer++) {
        zero_sector(img, rs03_sector_index(&L, layer, 0));
    }
    for (layer = L.ndata; layer < GF_FIELDMAX; layer++) {
        zero_sector(img, rs03_sector_index(&L, layer, 1));
    }
    victim = rs03_sector_index(&L, 5, 1);
    par1 = rs03_sector_index(&L, L.ndata, 1);
    if (zero_data) {
        zero_sector(img, victim);
    } else {
        flip_sector(img, victim);
    }
    memcpy(damaged, img, len);

    sprintf(msg, "%s: verify keeps the damaged data sector flagged", name);
    CHECK(mem_verify(img, len, &L, bad) > 0 && rs03_bit(bad, victim), msg);
    rs03_io_mem(&io, &mem, img, len);
    sprintf(msg, "%s: fix leaves positions 0 and 1 as they were", name);
    CHECK(rs03_repair(&io, &L, bad, failed, &rep) >= 2
          && rs03_bit(failed, 0) && rs03_bit(failed, 1)
          && memcmp(img, damaged, len) == 0, msg);

    /* The erasures alone: position 0's (its data, its CRC sector and
     * 86 parity sectors), and the 170 parity sectors at position 1. */
    memset(bad, 0, RS03_BITMAP_BYTES(L.total_sectors));
    for (layer = 0; layer < L.ndata + 86; layer++) {
        rs03_set_bit(bad, rs03_sector_index(&L, layer, 0), 1);
    }
    for (layer = L.ndata; layer < GF_FIELDMAX; layer++) {
        rs03_set_bit(bad, rs03_sector_index(&L, layer, 1), 1);
    }
    sprintf(msg, "%s: a decode with no check left is not written", name);
    CHECK(rs03_repair(&io, &L, bad, failed, &rep) == 2
          && rs03_bit(failed, 0) && rs03_bit(failed, 1)
          && rep.unchecked == 1 && rep.refuted == 0 && rep.repaired == 0
          && memcmp(img, damaged, len) == 0, msg);
    sprintf(msg, "%s: rs03_fix would have written wrong parity", name);
    CHECK(rs03_fix(&io, &L, bad) == 1
          && memcmp(img + (size_t) par1 * RS03_SECTOR_SIZE,
                    orig + (size_t) par1 * RS03_SECTOR_SIZE,
                    RS03_SECTOR_SIZE) != 0, msg);

    free(failed);
    free(bad);
    free(damaged);
    free(img);
    free(orig);
}

static void test_repair_needs_a_check(void)
{
    unchecked_case("unchecked, data flipped", 1, 0);
    unchecked_case("unchecked, data zeroed", 1, 1);
    unchecked_case("unchecked, no CrcBlocks", 0, 0);
}

/*
 * In an image with no CrcBlocks, verify goes by most of a CRC sector's
 * slots, so one it trusts can still hold a wrong slot.  CRC sector 1,
 * slot 7 wrong (verify then flags the data sector (7, 2) it stands
 * for); all 170 parity sectors at position 1 zeroed.  The decode of
 * position 1 "succeeds" (exactly nroots erasures) and keeps the wrong
 * CRC sector, so its parity would be wrong.  rs03_repair checks that
 * CRC sector against the data of position 2, finds slot 7 wrong, and
 * writes nothing; position 2, checked against the same slot, is
 * refuted.
 */
static void test_repair_checks_legacy_crc_sector(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = image_copy(&L, &len, 0);
    unsigned char *img, *damaged, *bad;
    rs03_repair_report rep;
    rs03_io io;
    rs03_mem mem;
    unsigned long d72, par1;
    int layer;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    damaged = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !damaged || !bad) {
        free(img); free(damaged); free(bad); free(orig); fails++; return;
    }
    memcpy(img, orig, len);
    img[(size_t) (L.first_crc_pos + 1) * RS03_SECTOR_SIZE + 7 * 4] ^= 0x01;
    for (layer = L.ndata; layer < GF_FIELDMAX; layer++) {
        zero_sector(img, rs03_sector_index(&L, layer, 1));
    }
    memcpy(damaged, img, len);
    d72 = rs03_sector_index(&L, 7, 2);
    par1 = rs03_sector_index(&L, L.ndata, 1);

    CHECK(mem_verify(img, len, &L, bad) == 170 + 1 && rs03_bit(bad, d72)
          && !rs03_bit(bad, L.first_crc_pos + 1),
          "legacy slot: verify trusts the CRC sector, flags (7, 2)");
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_repair(&io, &L, bad, NULL, &rep) == 2
          && rep.unchecked == 1 && rep.refuted == 1 && rep.repaired == 0
          && memcmp(img, damaged, len) == 0,
          "legacy slot: a CRC sector its next position refutes is not "
          "used to write parity");
    CHECK(rs03_fix(&io, &L, bad) == 0
          && memcmp(img + (size_t) par1 * RS03_SECTOR_SIZE,
                    orig + (size_t) par1 * RS03_SECTOR_SIZE,
                    RS03_SECTOR_SIZE) != 0,
          "legacy slot: rs03_fix would have written wrong parity");

    free(bad);
    free(damaged);
    free(img);
    free(orig);
}

/*
 * The whole CRC layer lost (every CRC sector zeroed) in an image with
 * CrcBlocks, and one data sector at position 1 flipped.  No CRC sector
 * is left to tell that the image has CrcBlocks, or to check any decode
 * against: nothing is written, and every position is reported as not
 * checkable.
 */
static void test_repair_without_crc_layer(void)
{
    rs03_layout L;
    size_t len;
    unsigned char *orig = build_image(&L, &len);
    unsigned char *img, *damaged, *bad;
    rs03_repair_report rep;
    rs03_io io;
    rs03_mem mem;
    unsigned long q;

    if (!orig) { fails++; return; }
    img = (unsigned char *) malloc(len);
    damaged = (unsigned char *) malloc(len);
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!img || !damaged || !bad) {
        free(img); free(damaged); free(bad); free(orig); fails++; return;
    }
    memcpy(img, orig, len);
    for (q = 0; q < SPL; q++) {
        zero_sector(img, L.first_crc_pos + q);
    }
    flip_sector(img, rs03_sector_index(&L, 9, 1));
    memcpy(damaged, img, len);
    CHECK(mem_verify(img, len, &L, bad) == SPL + 1
          && rs03_bit(bad, rs03_sector_index(&L, 9, 1)),
          "no CRC layer: verify flags it and the flipped sector");
    rs03_io_mem(&io, &mem, img, len);
    CHECK(rs03_repair(&io, &L, bad, NULL, &rep) == SPL
          && rep.unchecked == SPL && rep.repaired == 0
          && memcmp(img, damaged, len) == 0,
          "no CRC layer: nothing to check a repair against, nothing "
          "written");

    free(bad);
    free(damaged);
    free(img);
    free(orig);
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
    test_progress();
    test_crc_damage_beyond_capacity();
    test_uncorrectable();
    test_uncorrectable_late_byte();
    test_truncated();
    test_parse_reject();
    test_parse_spl_bound();
    test_parse_pvd();
    test_header_crc();
    test_crcblock_fallback();
    test_crcblock_cross_check();
    test_computed_layout();
    test_computed_refusals();
    test_computed_guards();
    test_map_parse();
    test_map_capacity();
    test_map_legacy_crc();
    test_partial_repair();
    test_repair_refutes_miscorrection();
    test_zero_fill();
    test_repair_needs_a_check();
    test_repair_checks_legacy_crc_sector();
    test_repair_without_crc_layer();

    free(built[0]);
    free(built[1]);
    if (fails == 0) {
        printf("test_ecc: OK\n");
    }
    return fails ? 1 : 0;
}
