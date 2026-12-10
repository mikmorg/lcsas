/*
 * ecc_make_fixture.c -- write a tiny, UNPADDED RS03-augmented image to a
 * file, for the always-on no-dvdisaster ECC self-repair e2e test [FMT-01].
 *
 * This is a TEST FIXTURE GENERATOR, not shipped tooling.  It mirrors the
 * in-memory build_image() helper in test_ecc.c: lay down deterministic
 * data sectors, write the RS03 ECC header, compute the CRC layer (with a
 * dvdisaster CrcBlock in every CRC sector), then fill the parity layers
 * by treating them as erasures and letting the SHIPPED rs03_fix() solve
 * them (so the parity is exactly what the shipped decoder expects).  The
 * result is a real RS03 image small enough to repair in milliseconds --
 * unlike a dvdisaster-padded full-medium image (~700 MB) -- so the
 * repair path can be gated always-on instead of opt-in.
 *
 * Usage:  ecc_make_fixture <out.img> [--legacy | --legacy-pvd | --big]
 *   --legacy  no CrcBlocks: the CRC layer as lcsas-ecc augment wrote it
 *             before #1066, so old images stay covered.
 *   --legacy-pvd  --legacy, and sector 16 is an ISO primary volume
 *             descriptor whose volume size is the header's sector, as
 *             on a real disc: what lcsas-ecc computes the layout from
 *             when the header and the CrcBlocks are gone (#1121).
 *   --big     a sparse image of 4.7 GB (#1067): ndata 247 / nroots 8,
 *             9000 sectors per layer, so the ECC header (sector
 *             2213998) and the CRC layer lie past 4 GiB.  Sector 16 is
 *             an ISO primary volume descriptor pointing at the header,
 *             and sectors 2199990..2200010 hold data; every other data
 *             sector is zero and left as a hole.  ~170 MB is written.
 * Exit:   0 on success, non-zero on error.
 *
 * Build (the e2e test compiles this on the fly):
 *   cc -std=c89 -D_POSIX_C_SOURCE=200809L -D_FILE_OFFSET_BITS=64 \
 *      -I src/lcsas-ecc tests/ecc_make_fixture.c src/lcsas-ecc/gf256.c \
 *      src/lcsas-ecc/rs03.c -o ecc_make_fixture
 */
#include "rs03.h"
#include "gf256.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Tiny geometry, identical to test_ecc.c. */
#define SPL    3
#define NDATA  85          /* 84 data layers + 1 CRC layer */
#define NROOTS (255 - NDATA)

/* --big geometry. */
#define BIG_SPL       9000UL
#define BIG_NDATA     247
#define BIG_BAND_LO   2199990UL
#define BIG_BAND_HI   2200010UL

static void put_u32le(unsigned char *p, unsigned long v)
{
    p[0] = (unsigned char) (v & 0xff);
    p[1] = (unsigned char) ((v >> 8) & 0xff);
    p[2] = (unsigned char) ((v >> 16) & 0xff);
    p[3] = (unsigned char) ((v >> 24) & 0xff);
}

/* The 4096-byte header at `hdr` (zeroed first), with its self-CRC. */
static void put_header(unsigned char *hdr, unsigned long data_sectors,
                       int ndata, unsigned long spl)
{
    memset(hdr, 0, RS03_HEADER_BYTES);
    memcpy(hdr + 0, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(hdr + 12, "RS03", 4);
    put_u32le(hdr + 68, data_sectors);
    put_u32le(hdr + 76, (unsigned long) ndata);
    put_u32le(hdr + 80, (unsigned long) (255 - ndata));
    put_u32le(hdr + 120, spl);
    rs03_header_seal(hdr);
}

static int write_tiny(const char *path, int legacy, int pvd)
{
    rs03_layout L;
    rs03_io io;
    rs03_mem mem;
    unsigned long spl = SPL;
    unsigned long total = 255UL * spl;
    size_t len = (size_t) total * RS03_SECTOR_SIZE;
    unsigned char *img;
    unsigned long first_crc = (unsigned long) (NDATA - 1) * spl;
    unsigned long data_sectors = first_crc - 2;
    unsigned long pos, sec;
    int layer;
    unsigned char *bad;
    long uncorr;
    FILE *f;

    img = (unsigned char *) calloc(len, 1);
    if (!img) { return 1; }

    for (sec = 0; sec < data_sectors; sec++) {
        unsigned long s;
        for (s = 0; s < RS03_SECTOR_SIZE; s++) {
            img[(size_t) sec * RS03_SECTOR_SIZE + s] =
                (unsigned char) ((sec * 131 + s * 7 + 11) & 0xff);
        }
    }
    if (pvd) {
        unsigned char *v = img + (size_t) 16 * RS03_SECTOR_SIZE;
        memset(v, 0, RS03_SECTOR_SIZE);
        v[0] = 1;
        memcpy(v + 1, "CD001", 5);
        put_u32le(v + 80, data_sectors);      /* volume space size */
    }
    put_header(img + (size_t) data_sectors * RS03_SECTOR_SIZE,
               data_sectors, NDATA, spl);

    rs03_io_mem(&io, &mem, img, len);
    if (rs03_parse(&io, &L) != 0) {
        free(img);
        fprintf(stderr, "rs03_parse failed\n");
        return 1;
    }

    /* CRC layer the dvdisaster way (chain-back): every data-layer sector's
     * CRC at codeword position `pos` is stored in CRC sector (pos-1)%spl,
     * slot `layer` -- matching rs03_verify so verify is clean. */
    for (layer = 0; layer < L.ndata - 1; layer++) {
        for (pos = 0; pos < L.sectors_per_layer; pos++) {
            unsigned long crc;
            unsigned long crc_pos;
            unsigned long crc_sec;
            sec = rs03_sector_index(&L, layer, pos);
            crc = rs03_crc32(
                img + (size_t) sec * RS03_SECTOR_SIZE, RS03_SECTOR_SIZE);
            crc_pos = (pos + L.sectors_per_layer - 1) % L.sectors_per_layer;
            crc_sec = L.first_crc_pos + crc_pos;
            put_u32le(img + (size_t) crc_sec * RS03_SECTOR_SIZE
                          + (size_t) layer * 4, crc);
        }
    }
    if (!legacy) {
        for (pos = 0; pos < L.sectors_per_layer; pos++) {
            rs03_crcblock_write(img + (size_t) (L.first_crc_pos + pos)
                                      * RS03_SECTOR_SIZE, &L, 2048);
        }
    }

    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(total), 1);
    if (!bad) { free(img); return 1; }
    for (layer = L.ndata; layer < 255; layer++) {
        for (pos = 0; pos < L.sectors_per_layer; pos++) {
            rs03_set_bit(bad, rs03_sector_index(&L, layer, pos), 1);
        }
    }
    uncorr = rs03_fix(&io, &L, bad);
    free(bad);
    if (uncorr != 0) {
        free(img);
        fprintf(stderr, "rs03_fix(encode) left %ld uncorrectable\n", uncorr);
        return 1;
    }

    f = fopen(path, "wb");
    if (!f) { free(img); fprintf(stderr, "cannot open %s\n", path); return 1; }
    if (fwrite(img, 1, len, f) != len) {
        fclose(f); free(img); fprintf(stderr, "short write\n"); return 1;
    }
    fclose(f);
    free(img);
    return 0;
}

/* ---- --big ---------------------------------------------------------- */

/* Content of data-region sector `sec` of the big image; 0 if all zero. */
static int big_data(const rs03_layout *L, unsigned long sec,
                    unsigned char *out)
{
    unsigned long s;
    memset(out, 0, RS03_SECTOR_SIZE);
    if (sec == 16) {
        out[0] = 1;
        memcpy(out + 1, "CD001", 5);
        put_u32le(out + 80, L->data_sectors);     /* volume space size */
        return 1;
    }
    if (sec == L->data_sectors) {
        /* The header's second sector is a zero hole. */
        unsigned char hdr[RS03_HEADER_BYTES];
        put_header(hdr, L->data_sectors, L->ndata, L->sectors_per_layer);
        memcpy(out, hdr, RS03_SECTOR_SIZE);
        return 1;
    }
    if (sec >= BIG_BAND_LO && sec <= BIG_BAND_HI) {
        for (s = 0; s < RS03_SECTOR_SIZE; s++) {
            out[s] = (unsigned char) ((sec * 131 + s * 7 + 11) & 0xff);
        }
        return 1;
    }
    return 0;
}

static int big_pos_special(const rs03_layout *L, unsigned long pos)
{
    unsigned char tmp[RS03_SECTOR_SIZE];
    int layer;
    for (layer = 0; layer < L->ndata - 1; layer++) {
        if (big_data(L, rs03_sector_index(L, layer, pos), tmp)) {
            return 1;
        }
    }
    return 0;
}

static int put_sector(FILE *f, unsigned long sec, const unsigned char *buf)
{
    if (fseeko(f, rs03_sector_offset(sec), SEEK_SET) != 0) {
        return -1;
    }
    return fwrite(buf, RS03_SECTOR_SIZE, 1, f) == 1 ? 0 : -1;
}

/*
 * The codeword at `pos` in a one-position image: sector `layer` of
 * `cw` is layer `layer` (with sectors_per_layer 1 the layout maps layer
 * L to sector L).  Fills the data layers and the CRC layer, then solves
 * the parity with rs03_fix.
 */
static int big_codeword(const rs03_layout *L, const rs03_layout *one,
                        unsigned long pos, unsigned char *cw)
{
    rs03_io io;
    rs03_mem mem;
    unsigned char bad[RS03_BITMAP_BYTES(255)];
    unsigned char *crc = cw + (size_t) (L->ndata - 1) * RS03_SECTOR_SIZE;
    unsigned char tmp[RS03_SECTOR_SIZE];
    unsigned long next = (pos + 1) % L->sectors_per_layer;
    int layer;

    memset(cw, 0, (size_t) 255 * RS03_SECTOR_SIZE);
    for (layer = 0; layer < L->ndata - 1; layer++) {
        big_data(L, rs03_sector_index(L, layer, pos),
                 cw + (size_t) layer * RS03_SECTOR_SIZE);
        big_data(L, rs03_sector_index(L, layer, next), tmp);
        put_u32le(crc + (size_t) layer * 4,
                  rs03_crc32(tmp, RS03_SECTOR_SIZE));
    }
    rs03_crcblock_write(crc, L, 2048);

    memset(bad, 0, sizeof(bad));
    for (layer = L->ndata; layer < 255; layer++) {
        rs03_set_bit(bad, (unsigned long) layer, 1);
    }
    rs03_io_mem(&io, &mem, cw, (size_t) 255 * RS03_SECTOR_SIZE);
    return rs03_fix(&io, one, bad) == 0 ? 0 : -1;
}

static int write_big(const char *path)
{
    rs03_layout L, one;
    unsigned char *generic, *cw;
    unsigned long pos, data_sectors;
    int layer, rc = 1;
    FILE *f;

    data_sectors = (unsigned long) (BIG_NDATA - 1) * BIG_SPL - 2;
    L.data_sectors = data_sectors;
    L.ndata = BIG_NDATA;
    L.nroots = 255 - BIG_NDATA;
    L.sectors_per_layer = BIG_SPL;
    L.total_sectors = 255UL * BIG_SPL;
    L.ecc_header_pos = data_sectors;
    L.first_crc_pos = (unsigned long) (BIG_NDATA - 1) * BIG_SPL;
    L.first_ecc_pos = L.first_crc_pos + BIG_SPL;

    one = L;
    one.sectors_per_layer = 1;
    one.total_sectors = 255;
    one.first_crc_pos = (unsigned long) (BIG_NDATA - 1);
    one.first_ecc_pos = one.first_crc_pos + 1;

    generic = (unsigned char *) malloc((size_t) 255 * RS03_SECTOR_SIZE);
    cw = (unsigned char *) malloc((size_t) 255 * RS03_SECTOR_SIZE);
    f = fopen(path, "wb");
    if (!generic || !cw || !f) {
        fprintf(stderr, "cannot set up %s\n", path);
        goto done;
    }
    /* Position 0 is all-zero data with all-zero data after it. */
    if (big_codeword(&L, &one, 0, generic) != 0) {
        fprintf(stderr, "encode failed\n");
        goto done;
    }
    for (pos = 0; pos < BIG_SPL; pos++) {
        const unsigned char *src = generic;
        if (big_pos_special(&L, pos)
            || big_pos_special(&L, (pos + 1) % BIG_SPL)) {
            if (big_codeword(&L, &one, pos, cw) != 0) {
                fprintf(stderr, "encode failed at %lu\n", pos);
                goto done;
            }
            src = cw;
        }
        for (layer = 0; layer < 255; layer++) {
            const unsigned char *sec = src + (size_t) layer * RS03_SECTOR_SIZE;
            if (layer < L.ndata - 1 && src == generic) {
                continue;             /* zero data: leave the hole */
            }
            if (put_sector(f, rs03_sector_index(&L, layer, pos), sec) != 0) {
                fprintf(stderr, "write failed\n");
                goto done;
            }
        }
    }
    rc = 0;
done:
    if (f && fclose(f) != 0) {
        rc = 1;
    }
    free(generic);
    free(cw);
    return rc;
}

int main(int argc, char **argv)
{
    if (argc < 2 || argc > 3
        || (argc == 3 && strcmp(argv[2], "--legacy") != 0
            && strcmp(argv[2], "--legacy-pvd") != 0
            && strcmp(argv[2], "--big") != 0)) {
        fprintf(stderr,
                "usage: %s <out.img> [--legacy | --legacy-pvd | --big]\n",
                argv[0]);
        return 2;
    }

    gf_init();   /* required before any rs03_fix encode/decode */

    if (argc == 3 && strcmp(argv[2], "--big") == 0) {
        return write_big(argv[1]);
    }
    return write_tiny(argv[1], argc == 3,
                      argc == 3 && strcmp(argv[2], "--legacy-pvd") == 0);
}
