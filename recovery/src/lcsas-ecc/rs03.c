/*
 * rs03.c -- RS03 augmented-image parse / verify / erasure-repair.
 *
 * Implements the read+repair half of dvdisaster's RS03 codec against
 * docs/DVDISASTER_RS03_FORMAT.md, plus the augment (encode) side used
 * when the burn pipeline runs without dvdisaster.  lcsas-ecc's own test
 * encoder (recovery/tests/test_ecc.c) produces the small unpadded
 * fixtures the always-on gate uses.
 *
 * Reed-Solomon erasure decoding.  Because the optical drive (or our CRC
 * layer) reports WHICH sectors are unreadable, every damaged symbol is
 * an *erasure* (known position, unknown value).  The decoder is
 * dvdisaster's error+erasure decoder: the erasure positions seed the
 * locator and Berlekamp-Massey finds any further errors within
 * capacity, which is how sectors that no CRC vouches for are checked.
 *
 * The image is streamed (#1067): every pass reads RS03_CHUNK_POS codeword
 * positions at a time, one contiguous run per layer, so memory is a
 * fixed ~16 MiB plus one bit per sector, whatever the medium.
 */
#if !defined(_WIN32) && !defined(_FILE_OFFSET_BITS)
#  define _FILE_OFFSET_BITS 64      /* rs03_off is off_t: see rs03.h */
#endif
#include "rs03.h"
#include "gf256.h"

#include <stdlib.h>
#include <string.h>

/* Codeword positions per streamed chunk: 255 layers x 32 x 2 KiB =
 * 16.7 MB of buffer, one 64 KiB read per layer per chunk. */
#define RS03_CHUNK_POS 32UL

/* ---- little-endian field readers ------------------------------------ */

static unsigned long rd_u32le(const unsigned char *p)
{
    return (unsigned long) p[0]
         | ((unsigned long) p[1] << 8)
         | ((unsigned long) p[2] << 16)
         | ((unsigned long) p[3] << 24);
}

/* ---- header field offsets (spec sec 3.2) ---------------------------- */

#define OFF_COOKIE            0
#define OFF_METHOD            12
#define OFF_SECTORS           68
#define OFF_SELFCRC           96
#define OFF_DATABYTES         76   /* ndata  */
#define OFF_ECCBYTES          80   /* nroots */
#define OFF_SECTORSPERLAYER   120

/* ---- CrcBlock field offsets ----------------------------------------- */
/*
 * struct _CrcBlock (src/dvdisaster.h of the pinned 0.79.10 source, in
 * recovery/UPSTREAM.sha256), laid over each CRC sector: 256 uint32 CRC
 * slots, then the block.  Offsets from offsetof() on that struct (the
 * two guint64 fields are 8-byte aligned) and confirmed on the CRC
 * sectors of an image real dvdisaster augmented.
 */
#define CB_COOKIE             1024
#define CB_METHOD             1036
#define CB_CREATOR            1044
#define CB_NEEDED             1048
#define CB_FPSECTOR           1052
#define CB_DATASECTORS        1088
#define CB_INLAST             1096
#define CB_DATABYTES          1100
#define CB_ECCBYTES           1104
#define CB_SECTORSPERLAYER    1112
#define CB_SELFCRC            1120

/* dvdisaster's selfCRC placeholder on little-endian: the bytes of the CRC
 * field hold 0x004c5047 ("PLG") while the header CRC (and the CrcBlock
 * CRC) is computed (src/rs03-create.c prepare_header, prepare_crc_block). */
#define RS03_SELFCRC_PLACEHOLDER 0x004c5047UL

#define RS03_CREATOR_VERSION 7910   /* dvdisaster 0.79.10 (Closure->version) */
#define RS03_NEEDED_VERSION  7900   /* NEEDED_VERSION (src/rs03-create.c) */
#define RS03_FINGERPRINT_SECTOR 16  /* FINGERPRINT_SECTOR (src/dvdisaster.h) */

static void wr_u32le(unsigned char *p, unsigned long v)
{
    p[0] = (unsigned char) (v & 0xff);
    p[1] = (unsigned char) ((v >> 8) & 0xff);
    p[2] = (unsigned char) ((v >> 16) & 0xff);
    p[3] = (unsigned char) ((v >> 24) & 0xff);
}

static void wr_u64le(unsigned char *p, unsigned long v)
{
    wr_u32le(p, v);
    wr_u32le(p + 4, 0);   /* every medium fits in 32 bits (BDXL ~ 6e7) */
}

/* ---- CRC-32 (dvdisaster RS03 conformant) ---------------------------- */
/*
 * dvdisaster's per-sector RS03 CRC (src/crc32.c Crc32) is the standard
 * reflected CRC-32 (polynomial 0xEDB88320, table-driven, init 0xffffffff)
 * but it does NOT apply the conventional final XOR with 0xffffffff -- it
 * returns the raw running register.  Conformance proof: a 2048-byte zero
 * sector's stored RS03 CRC is 0x0e174561, which equals the running CRC of
 * zeros with no final inversion (i.e. zlib.crc32(zeros) ^ 0xffffffff).
 * We therefore omit the final inversion here so verify reads dvdisaster's
 * parity correctly; lcsas-ecc's own test encoder uses this same function
 * on both sides, so its self round-trip stays valid.
 */

static unsigned long crc_table[256];
static int crc_ready = 0;

static void crc_init(void)
{
    unsigned long c;
    int n, k;
    if (crc_ready) {
        return;
    }
    for (n = 0; n < 256; n++) {
        c = (unsigned long) n;
        for (k = 0; k < 8; k++) {
            if (c & 1UL) {
                c = 0xedb88320UL ^ (c >> 1);
            } else {
                c = c >> 1;
            }
        }
        crc_table[n] = c & 0xffffffffUL;
    }
    crc_ready = 1;
}

static unsigned long crc_update(unsigned long c,
                                const unsigned char *data, size_t len)
{
    size_t i;
    crc_init();
    for (i = 0; i < len; i++) {
        c = crc_table[(c ^ data[i]) & 0xff] ^ (c >> 8);
    }
    return c & 0xffffffffUL;
}

unsigned long rs03_crc32(const unsigned char *data, size_t len)
{
    /* No final inversion: dvdisaster's Crc32() returns the raw running
     * register (see header note). */
    return crc_update(0xffffffffUL, data, len);
}

/*
 * The self-CRC dvdisaster gives the EccHeader and each CrcBlock: Crc32
 * over the `len`-byte structure at `p` with the placeholder standing in
 * the 4-byte CRC field at `field` (rs03-recognize.c valid_header and
 * valid_crc_block).
 */
static unsigned long self_crc(const unsigned char *p, size_t len,
                              size_t field)
{
    unsigned char ph[4];
    unsigned long c;
    wr_u32le(ph, RS03_SELFCRC_PLACEHOLDER);
    c = crc_update(0xffffffffUL, p, field);
    c = crc_update(c, ph, 4);
    return crc_update(c, p + field + 4, len - field - 4);
}

/* The cookie and the "RS03" method, at the start of a header or of a
 * CrcBlock (the same 16 bytes). */
static int has_rs03_cookie(const unsigned char *p)
{
    return memcmp(p, RS03_COOKIE, RS03_COOKIE_LEN) == 0
        && memcmp(p + RS03_COOKIE_LEN, "RS03", 4) == 0;
}

int rs03_header_valid(const unsigned char *hdr)
{
    return has_rs03_cookie(hdr + OFF_COOKIE)
        && self_crc(hdr, RS03_HEADER_BYTES, OFF_SELFCRC)
           == rd_u32le(hdr + OFF_SELFCRC);
}

void rs03_header_seal(unsigned char *hdr)
{
    wr_u32le(hdr + OFF_SELFCRC,
             self_crc(hdr, RS03_HEADER_BYTES, OFF_SELFCRC));
}

/* ---- offsets, bitmaps, memory backend ------------------------------- */

rs03_off rs03_sector_offset(unsigned long sector)
{
    return (rs03_off) sector * (rs03_off) RS03_SECTOR_SIZE;
}

int rs03_bit(const unsigned char *bm, unsigned long i)
{
    return (bm[i >> 3] >> (i & 7)) & 1;
}

void rs03_set_bit(unsigned char *bm, unsigned long i, int v)
{
    if (v) {
        bm[i >> 3] = (unsigned char) (bm[i >> 3] | (1u << (i & 7)));
    } else {
        bm[i >> 3] = (unsigned char) (bm[i >> 3] & ~(1u << (i & 7)));
    }
}

static int mem_read(void *ctx, unsigned long first, unsigned long count,
                    unsigned char *buf)
{
    rs03_mem *m = (rs03_mem *) ctx;
    size_t off = (size_t) first * RS03_SECTOR_SIZE;
    size_t n = (size_t) count * RS03_SECTOR_SIZE;
    if (off > m->len || n > m->len - off) {
        return -1;
    }
    memcpy(buf, m->buf + off, n);
    return 0;
}

static int mem_write(void *ctx, unsigned long first, unsigned long count,
                     const unsigned char *buf)
{
    rs03_mem *m = (rs03_mem *) ctx;
    size_t off = (size_t) first * RS03_SECTOR_SIZE;
    size_t n = (size_t) count * RS03_SECTOR_SIZE;
    if (off > m->len || n > m->len - off) {
        return -1;
    }
    memcpy(m->buf + off, buf, n);
    return 0;
}

void rs03_io_mem(rs03_io *io, rs03_mem *m, unsigned char *buf, size_t len)
{
    m->buf = buf;
    m->len = len;
    io->ctx = m;
    io->nsec = (unsigned long) (len / RS03_SECTOR_SIZE);
    io->read = mem_read;
    io->write = mem_write;
}

/* ---- layout --------------------------------------------------------- */

unsigned long rs03_sector_index(const rs03_layout *L,
                                int layer, unsigned long pos)
{
    if (layer < L->ndata - 1) {
        return (unsigned long) layer * L->sectors_per_layer + pos;
    }
    if (layer == L->ndata - 1) {
        return L->first_crc_pos + pos;
    }
    return L->first_ecc_pos
         + (unsigned long) (layer - L->ndata) * L->sectors_per_layer + pos;
}

/* ---- CrcBlock ------------------------------------------------------- */

int rs03_crcblock_valid(const unsigned char *sec)
{
    /* selfCRC = Crc32 over the whole 2048-byte sector with the
     * placeholder in the selfCRC field (rs03-recognize.c valid_crc_block). */
    return has_rs03_cookie(sec + CB_COOKIE)
        && self_crc(sec, RS03_SECTOR_SIZE, CB_SELFCRC)
           == rd_u32le(sec + CB_SELFCRC);
}

void rs03_crcblock_seal(unsigned char *sec)
{
    wr_u32le(sec + CB_SELFCRC, self_crc(sec, RS03_SECTOR_SIZE, CB_SELFCRC));
}

void rs03_crcblock_write(unsigned char *sec, const rs03_layout *L,
                         unsigned int in_last)
{
    /* rs03-create.c prepare_crc_block.  methodFlags, mediumFP and
     * mediumSum stay zero, as in the header write_ecc_header writes. */
    memset(sec + CB_COOKIE, 0, RS03_SECTOR_SIZE - CB_COOKIE);
    memcpy(sec + CB_COOKIE, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(sec + CB_METHOD, "RS03", 4);
    wr_u32le(sec + CB_CREATOR, RS03_CREATOR_VERSION);
    wr_u32le(sec + CB_NEEDED, RS03_NEEDED_VERSION);
    wr_u32le(sec + CB_FPSECTOR, RS03_FINGERPRINT_SECTOR);
    wr_u64le(sec + CB_DATASECTORS, L->data_sectors);
    wr_u32le(sec + CB_INLAST, in_last);
    wr_u32le(sec + CB_DATABYTES, (unsigned long) L->ndata);
    wr_u32le(sec + CB_ECCBYTES, (unsigned long) L->nroots);
    wr_u64le(sec + CB_SECTORSPERLAYER, L->sectors_per_layer);
    rs03_crcblock_seal(sec);
}

/* ---- geometry ------------------------------------------------------- */

/*
 * dvdisaster's medium-size ladder (src/dvdisaster.h), in 2048-byte
 * sectors, smallest first: CD-R, DVD, DVD9, then BD-R single/dual and
 * BDXL triple/quad layer at their sizes with defect management on
 * (dvdisaster's default).
 */
#define RS03_LADDER_N 7
static const unsigned long rs03_ladder[RS03_LADDER_N] = {
    351UL * 1024UL, 2295104UL, 4171712UL,
    11826176UL, 23652352UL, 47305728UL, 60403712UL
};

/*
 * CalcRS03Layout's ndata for an augmented image (src/rs03-common.c):
 * the layers the `ds` data sectors and the 2-sector header fill on
 * layers of `spl` sectors, at least 84 (redundancy is clipped at 170
 * roots), plus the CRC layer.  spl > 0, and ds + spl must not wrap.
 */
static unsigned long calc_ndata(unsigned long ds, unsigned long spl)
{
    unsigned long nd = (ds + 2 + spl - 1) / spl;
    return (nd < 84 ? 84 : nd) + 1;
}

/*
 * Fill *out from untrusted geometry fields (a header's or a CrcBlock's).
 * Every field is bounded BEFORE any arithmetic: ndata and nroots are
 * each in (0, GF_FIELDSIZE-1) and sum to 255 (#402), and
 * sectors_per_layer is at most the largest medium's (#1070) -- so
 * 255 * spl stays below 2^26 and nothing below can wrap, even where
 * unsigned long is 32 bits.  The data region (header + payload) must
 * fit before the CRC layer.
 */
static int set_geometry(unsigned long ds, unsigned long nd,
                        unsigned long nr, unsigned long spl, int source,
                        rs03_layout *out)
{
    if (nd == 0 || nd >= GF_FIELDSIZE - 1
        || nr == 0 || nr >= GF_FIELDSIZE - 1
        || nd + nr != GF_FIELDSIZE - 1
        || spl == 0 || spl > RS03_MAX_SPL
        || ds >= (nd - 1) * spl) {
        return -1;
    }
    out->data_sectors      = ds;
    out->ndata             = (int) nd;
    out->nroots            = (int) nr;
    out->sectors_per_layer = spl;
    out->total_sectors     = (unsigned long) GF_FIELDMAX * spl;
    out->ecc_header_pos    = ds;
    out->first_crc_pos     = (nd - 1) * spl;
    out->first_ecc_pos     = out->first_crc_pos + spl;
    out->source            = source;
    return 0;
}

/*
 * The geometry fields of the header `h` found at image sector `pos`; its
 * self-CRC is NOT checked here.  The header sits AT data_sectors (spec
 * sec 4.1): if the stored sectors field disagrees with where the cookie
 * was found the sector is not this image's header.  The two 64-bit
 * fields: every medium on the ladder fits the low word, so a set high
 * word is corruption.
 */
static int header_geometry(const unsigned char *h, unsigned long pos,
                           int source, rs03_layout *out)
{
    if (!has_rs03_cookie(h + OFF_COOKIE)
        || rd_u32le(h + OFF_SECTORS + 4) != 0
        || rd_u32le(h + OFF_SECTORSPERLAYER + 4) != 0
        || rd_u32le(h + OFF_SECTORS) != pos) {
        return -1;
    }
    return set_geometry(pos, rd_u32le(h + OFF_DATABYTES),
                        rd_u32le(h + OFF_ECCBYTES),
                        rd_u32le(h + OFF_SECTORSPERLAYER), source, out);
}

/* The geometry a CrcBlock records (ReconstructRS03Header). */
static int crcblock_geometry(const unsigned char *sec, rs03_layout *out)
{
    if (rd_u32le(sec + CB_DATASECTORS + 4) != 0
        || rd_u32le(sec + CB_SECTORSPERLAYER + 4) != 0) {
        return -1;
    }
    return set_geometry(rd_u32le(sec + CB_DATASECTORS),
                        rd_u32le(sec + CB_DATABYTES),
                        rd_u32le(sec + CB_ECCBYTES),
                        rd_u32le(sec + CB_SECTORSPERLAYER),
                        RS03_SRC_CRCBLOCK, out);
}

static int same_geometry(const rs03_layout *a, const rs03_layout *b)
{
    return a->data_sectors == b->data_sectors && a->ndata == b->ndata
        && a->sectors_per_layer == b->sectors_per_layer;
}

#define NO_SECTOR      ((unsigned long) -1)
#define CONFIRM_PROBES 8UL

static int parity_confirms(rs03_io *io, const rs03_layout *L,
                           unsigned long pos);

/*
 * Does the parity confirm `L` at one of a few codeword positions
 * spread over the layer (parity_confirms)?  1 yes, 0 no, -1 on an I/O
 * error or when out of memory.
 */
static int parity_confirmed(rs03_io *io, const rs03_layout *L)
{
    unsigned long i, pos, prev = NO_SECTOR;
    int rc;

    for (i = 0; i < CONFIRM_PROBES; i++) {
        pos = i * L->sectors_per_layer / CONFIRM_PROBES;
        if (pos == prev) {
            continue;
        }
        prev = pos;
        rc = parity_confirms(io, L, pos);
        if (rc != 0) {
            return rc;
        }
    }
    return 0;
}

/*
 * Is `L`, read from an untrusted source, this image's geometry?  Yes
 * when a CrcBlock that passes its self-check, in L's own CRC layer and
 * at a sector other than `skip`, records the same geometry (the
 * cross-check dvdisaster makes before it rebuilds a header from a
 * CrcBlock, rs03-recognize.c); else when the parity confirms it
 * (parity_confirmed).  Returns RS03_SRC_CRCBLOCK or RS03_SRC_PARITY, 0
 * if neither, -2 on an I/O error or when out of memory.
 */
static int confirm_geometry(rs03_io *io, const rs03_layout *L,
                            unsigned long skip)
{
    unsigned char sec[RS03_SECTOR_SIZE];
    rs03_layout cb;
    unsigned long i, pos, prev = NO_SECTOR, s;
    int rc;

    for (i = 0; i < CONFIRM_PROBES; i++) {
        pos = i * L->sectors_per_layer / CONFIRM_PROBES;
        s = L->first_crc_pos + pos;
        if (pos == prev || s == skip || s >= io->nsec) {
            continue;
        }
        prev = pos;
        if (io->read(io->ctx, s, 1, sec) != 0) {
            return -2;
        }
        if (rs03_crcblock_valid(sec) && crcblock_geometry(sec, &cb) == 0
            && same_geometry(&cb, L)) {
            return RS03_SRC_CRCBLOCK;
        }
    }
    rc = parity_confirmed(io, L);
    return rc < 0 ? -2 : (rc ? RS03_SRC_PARITY : 0);
}

/* Read the two header sectors at `pos` (< nsec) into `hdr`; a second
 * sector past the end of the image reads as zeros.  0, or -2. */
static int read_header(rs03_io *io, unsigned long pos, unsigned char *hdr)
{
    unsigned long n = pos + 1 < io->nsec ? 2 : 1;
    memset(hdr + RS03_SECTOR_SIZE, 0, RS03_SECTOR_SIZE);
    return io->read(io->ctx, pos, n, hdr) == 0 ? 0 : -2;
}

/*
 * The geometry from the header `hdr` read at `pos`.  A header whose
 * self-CRC is good is taken as it stands.  One whose self-CRC fails is
 * not trusted (#1070): its fields are a guess, taken only once a
 * CrcBlock or the parity confirms them -- which keeps a disc whose
 * header rotted in a byte that is not geometry repairable even when it
 * carries no CrcBlocks.  Returns 0, -1 (no geometry here) or -2.
 */
static int try_header(rs03_io *io, unsigned long pos,
                      const unsigned char *hdr, rs03_layout *out)
{
    rs03_layout cand;
    int rc;

    if (rs03_header_valid(hdr)) {
        return header_geometry(hdr, pos, RS03_SRC_HEADER, out);
    }
    if (header_geometry(hdr, pos, RS03_SRC_PARITY, &cand) != 0) {
        return -1;
    }
    rc = confirm_geometry(io, &cand, NO_SECTOR);
    if (rc <= 0) {
        return rc < 0 ? -2 : -1;
    }
    *out = cand;
    out->source = rc;
    return 0;
}

/*
 * The geometry from the CrcBlock in `sec`, image sector `pos`: it must
 * pass its self-check, lie inside the CRC layer it describes, and be
 * confirmed by a second CrcBlock or by the parity.  The scan is a cross
 * check of its own: a CrcBlock left unconfirmed is kept in *pending,
 * and a later one that records the same geometry confirms it without
 * more probes.  0, -1 or -2.
 */
static int try_crcblock(rs03_io *io, unsigned long pos,
                        const unsigned char *sec, rs03_layout *out,
                        rs03_layout *pending)
{
    rs03_layout cand;
    int rc;

    if (!rs03_crcblock_valid(sec) || crcblock_geometry(sec, &cand) != 0
        || pos < cand.first_crc_pos || pos >= cand.first_ecc_pos) {
        return -1;
    }
    if (pending->sectors_per_layer != 0 && same_geometry(&cand, pending)) {
        *out = cand;
        return 0;
    }
    rc = confirm_geometry(io, &cand, pos);
    if (rc <= 0) {
        *pending = cand;
        return rc < 0 ? -2 : -1;
    }
    *out = cand;
    return 0;
}

/*
 * The last fallback (#1121), for an image whose header is gone and
 * that carries no CrcBlock to rebuild it from: compute the layout the
 * way dvdisaster does for an augmented image (rs03-recognize.c
 * RS03RecognizeImage, rs03-common.c CalcRS03Layout).  The header sits
 * right after the ISO volume, so `ds`, the PVD's volume size, is
 * dataSectors.  The layer size comes from the medium size: first that
 * of the smallest medium on the ladder the image is shorter than, then
 * the image size / 255 and one either side (an image augmented for a
 * medium off the ladder).  ndata follows from the two.  A candidate is
 * taken only when the parity confirms it (parity_confirmed: exact
 * codewords with roots to spare, and most CRC slots matching), so a
 * wrong medium size, or an image cut short of its CRC layer, is
 * refused, never guessed.  Returns 0, -1 (none confirmed) or -2.
 */
static int try_computed(rs03_io *io, unsigned long ds, rs03_layout *out)
{
    unsigned long spl[4], nd;
    rs03_layout cand;
    int i, rc;

    i = 0;
    while (i < RS03_LADDER_N - 1 && io->nsec >= rs03_ladder[i]) {
        i++;
    }
    spl[0] = rs03_ladder[i] / GF_FIELDMAX;
    spl[1] = io->nsec / GF_FIELDMAX - 1;      /* wraps at 0: skipped */
    spl[2] = io->nsec / GF_FIELDMAX;
    spl[3] = io->nsec / GF_FIELDMAX + 1;
    for (i = 0; i < 4; i++) {
        /* spl and ds are bounded first, so calc_ndata cannot wrap. */
        if (spl[i] == 0 || spl[i] > RS03_MAX_SPL
            || (i > 0 && spl[i] == spl[0])
            || ds >= (unsigned long) GF_FIELDMAX * spl[i]) {
            continue;
        }
        nd = calc_ndata(ds, spl[i]);
        if (set_geometry(ds, nd, nd < GF_FIELDMAX ? GF_FIELDMAX - nd : 0,
                         spl[i], RS03_SRC_LAYOUT, &cand) != 0) {
            continue;
        }
        rc = parity_confirmed(io, &cand);
        if (rc < 0) {
            return -2;
        }
        if (rc > 0) {
            *out = cand;
            return 0;
        }
    }
    return -1;
}

#define PARSE_SCAN_SECTORS 32UL

int rs03_parse(rs03_io *io, rs03_layout *out)
{
    unsigned char hdr[RS03_HEADER_BYTES];
    unsigned char *buf, *sec;
    unsigned long s, n, i, tried = NO_SECTOR;
    rs03_layout pending;
    int rc;

    if (io->nsec == 0) {
        return -1;
    }
    pending.sectors_per_layer = 0;        /* none yet */

    /* dvdisaster puts the header right after the ISO volume: try the
     * volume size from the primary volume descriptor first (sector 16,
     * "\1CD001", LE volume space size at byte 80).  This finds the
     * header of a 25 GB image without reading the 25 GB in front of it,
     * and is not fooled by an augmented image stored as a file inside. */
    if (io->nsec > 16) {
        if (io->read(io->ctx, 16, 1, hdr) != 0) {
            return -2;
        }
        if (hdr[0] == 1 && memcmp(hdr + 1, "CD001", 5) == 0) {
            unsigned long h = rd_u32le(hdr + 80);
            if (h < io->nsec) {
                if (read_header(io, h, hdr) != 0) {
                    return -2;
                }
                rc = try_header(io, h, hdr, out);
                if (rc != -1) {
                    return rc;
                }
                tried = h;
            }
        }
    }

    /* Otherwise scan every 2048-byte boundary: the first header at its
     * own position that holds up, or else the first CrcBlock that does.
     * The header lies in front of the CRC layer, so a good one is found
     * before any CrcBlock. */
    buf = (unsigned char *) malloc(PARSE_SCAN_SECTORS * RS03_SECTOR_SIZE);
    if (!buf) {
        return -2;
    }
    rc = -1;
    for (s = 0; s < io->nsec && rc == -1; s += n) {
        n = io->nsec - s;
        if (n > PARSE_SCAN_SECTORS) {
            n = PARSE_SCAN_SECTORS;
        }
        if (io->read(io->ctx, s, n, buf) != 0) {
            rc = -2;
            break;
        }
        for (i = 0; i < n && rc == -1; i++) {
            sec = buf + i * RS03_SECTOR_SIZE;
            if (s + i != tried && has_rs03_cookie(sec + OFF_COOKIE)) {
                rc = read_header(io, s + i, hdr);
                if (rc == 0) {
                    rc = try_header(io, s + i, hdr, out);
                }
            }
            if (rc == -1 && has_rs03_cookie(sec + CB_COOKIE)) {
                rc = try_crcblock(io, s + i, sec, out, &pending);
            }
        }
    }
    free(buf);
    if (rc == -1 && tried != NO_SECTOR) {
        rc = try_computed(io, tried, out);
    }
    return rc;
}

/* ---- Reed-Solomon error+erasure decode ------------------------------ */
/*
 * One codeword has 255 symbols, one per layer, at a fixed (pos, byte)
 * coordinate (spec sec 4.2).  This is a faithful port of dvdisaster's
 * decoder (src/rs03-fix.c, the per-byte error+erasure loop) and uses the
 * SAME Reed-Solomon parameters as dvdisaster:
 *
 *   - GF(2^8) over primitive polynomial 0x187 (gf256);
 *   - first consecutive root  RS_FIRST_ROOT  = 112  (CCSDS choice);
 *   - primitive element       RS_PRIM_ELEM   = 11;
 *   - prim-th root of unity   RS_PRIMTH_ROOT = 116  (used by Chien search);
 *   - codeword polynomial position of layer L is GF_FIELDMAX-1-L (254-L),
 *     i.e. sym[0] (layer 0) is the highest-degree coefficient.
 *
 * These parameters were extracted from the pinned dvdisaster 0.79.x source
 * (src/dvdisaster.h, src/galois.c, src/rs03-fix.c) and verified against a
 * real augmented image: with FCR=112/PRIM=11 and the 254-L position map,
 * the syndromes of every undamaged codeword vanish.  (The previous
 * RS_FIRST_ROOT=0 / consecutive-power formulation did NOT match
 * dvdisaster's parity -- it made every codeword look uncorrectable.)
 *
 * Berlekamp-Massey + Chien + Forney over the full 255-symbol codeword;
 * the erasure positions seed the locator polynomial, and further errors
 * are located within the remaining capacity.  Corrections are applied
 * (XOR) in place to `sym`.  Returns 0 if the codeword was corrected (or
 * was already a codeword), -1 otherwise (uncorrectable).
 */

#define MAXSYM        255
#define RS_FIRST_ROOT 112
#define RS_PRIM_ELEM  11
#define RS_PRIMTH     116           /* RS_PRIMTH_ROOT */

#define MIN2(a, b)    ((a) < (b) ? (a) : (b))

/* x mod GF_FIELDMAX for x >= 0 (x below GF_FIELDMAX is returned as is).
 * A division, not a subtraction loop: Forney's exponents reach ~28000,
 * and the loop made a 170-root fix spend most of its time here. */
static int mod_fm(int x)
{
    if (x >= GF_FIELDMAX) {
        x %= GF_FIELDMAX;
    }
    return x;
}

static int decode_codeword(unsigned char *sym,        /* 255 symbols, in/out */
                           const int *erased_pos,     /* layer indices, asc  */
                           int nerased,
                           int nroots)
{
    int syn[MAXSYM];
    int lambda[MAXSYM + 1];
    int b[MAXSYM + 1];
    int t[MAXSYM + 1];
    int omega[MAXSYM + 1];
    int root[MAXSYM];
    int reg[MAXSYM + 1];
    int loc[MAXSYM];
    int i, j, k, r, el, deg_lambda, deg_omega, count;
    int discr_r, tmp, num1, num2, den, syn_error;

    /* No early return when nothing is erased: a codeword whose sectors
     * no CRC vouches for is checked through its syndromes (#1066). */
    if (nerased > nroots) {
        return -1;              /* uncorrectable */
    }

    /* Form the syndromes by Horner's rule over all 255 symbols, sym[0]
     * being the highest-degree coefficient (rs03-fix.c:549-559). */
    for (i = 0; i < nroots; i++) {
        syn[i] = sym[0];
    }
    for (j = 1; j < GF_FIELDMAX; j++) {
        int data = sym[j];
        for (i = 0; i < nroots; i++) {
            if (syn[i] == 0) {
                syn[i] = data;
            } else {
                syn[i] = data ^ gf_alpha_to(
                    mod_fm(gf_index_of((unsigned char) syn[i])
                           + (RS_FIRST_ROOT + i) * RS_PRIM_ELEM));
            }
        }
    }

    /* Convert syndromes to index form; check for a nonzero condition. */
    syn_error = 0;
    for (i = 0; i < nroots; i++) {
        syn_error |= syn[i];
        syn[i] = gf_index_of((unsigned char) syn[i]);
    }
    if (!syn_error) {
        return 0;               /* already correct */
    }

    /* Initialise lambda to the erasure locator polynomial. */
    for (i = 1; i <= nroots; i++) {
        lambda[i] = 0;
    }
    lambda[0] = 1;
    if (nerased > 0) {
        lambda[1] = gf_alpha_to(
            mod_fm(RS_PRIM_ELEM * (GF_FIELDMAX - 1 - erased_pos[0])));
        for (i = 1; i < nerased; i++) {
            int u = mod_fm(RS_PRIM_ELEM * (GF_FIELDMAX - 1 - erased_pos[i]));
            for (j = i + 1; j > 0; j--) {
                tmp = gf_index_of((unsigned char) lambda[j - 1]);
                if (tmp != GF_ALPHA0) {
                    lambda[j] ^= gf_alpha_to(mod_fm(u + tmp));
                }
            }
        }
    }

    for (i = 0; i < nroots + 1; i++) {
        b[i] = gf_index_of((unsigned char) lambda[i]);
    }

    /* Berlekamp-Massey: extend the erasure locator to an error+erasure
     * locator (rs03-fix.c:597-639). */
    r = nerased;
    el = nerased;
    while (++r <= nroots) {
        discr_r = 0;
        for (i = 0; i < r; i++) {
            if ((lambda[i] != 0) && (syn[r - i - 1] != GF_ALPHA0)) {
                discr_r ^= gf_alpha_to(
                    mod_fm(gf_index_of((unsigned char) lambda[i])
                           + syn[r - i - 1]));
            }
        }
        discr_r = gf_index_of((unsigned char) discr_r);

        if (discr_r == GF_ALPHA0) {
            /* B(x) = x*B(x) */
            for (i = nroots; i >= 1; i--) {
                b[i] = b[i - 1];
            }
            b[0] = GF_ALPHA0;
        } else {
            t[0] = lambda[0];
            for (i = 0; i < nroots; i++) {
                if (b[i] != GF_ALPHA0) {
                    t[i + 1] = lambda[i + 1]
                             ^ gf_alpha_to(mod_fm(discr_r + b[i]));
                } else {
                    t[i + 1] = lambda[i + 1];
                }
            }
            if (2 * el <= r + nerased - 1) {
                el = r + nerased - el;
                for (i = 0; i <= nroots; i++) {
                    b[i] = (lambda[i] == 0) ? GF_ALPHA0
                        : mod_fm(gf_index_of((unsigned char) lambda[i])
                                 - discr_r + GF_FIELDMAX);
                }
            } else {
                for (i = nroots; i >= 1; i--) {
                    b[i] = b[i - 1];
                }
                b[0] = GF_ALPHA0;
            }
            for (i = 0; i <= nroots; i++) {
                lambda[i] = t[i];
            }
        }
    }

    /* Convert lambda to index form and compute its degree. */
    deg_lambda = 0;
    for (i = 0; i < nroots + 1; i++) {
        lambda[i] = gf_index_of((unsigned char) lambda[i]);
        if (lambda[i] != GF_ALPHA0) {
            deg_lambda = i;
        }
    }

    /* Chien search for the roots of lambda(x). */
    for (i = 1; i < nroots + 1; i++) {
        reg[i] = lambda[i];
    }
    count = 0;
    k = RS_PRIMTH - 1;
    for (i = 1; i <= GF_FIELDMAX; i++, k = mod_fm(k + RS_PRIMTH)) {
        int q = 1;          /* lambda[0] is always 0 in index form path */
        for (j = deg_lambda; j > 0; j--) {
            if (reg[j] != GF_ALPHA0) {
                reg[j] = mod_fm(reg[j] + j);
                q ^= gf_alpha_to(reg[j]);
            }
        }
        if (q != 0) {
            continue;       /* not a root */
        }
        root[count] = i;
        loc[count] = k;
        if (++count == deg_lambda) {
            break;
        }
    }

    /* deg(lambda) != #roots => uncorrectable. */
    if (deg_lambda != count) {
        return -1;
    }

    /* Evaluator omega(x) = syn(x)*lambda(x) mod x^nroots (index form). */
    deg_omega = deg_lambda - 1;
    for (i = 0; i <= deg_omega; i++) {
        tmp = 0;
        for (j = i; j >= 0; j--) {
            if ((syn[i - j] != GF_ALPHA0) && (lambda[j] != GF_ALPHA0)) {
                tmp ^= gf_alpha_to(mod_fm(syn[i - j] + lambda[j]));
            }
        }
        omega[i] = gf_index_of((unsigned char) tmp);
    }

    /* Forney: compute and apply each error/erasure value. */
    for (j = count - 1; j >= 0; j--) {
        num1 = 0;
        for (i = deg_omega; i >= 0; i--) {
            if (omega[i] != GF_ALPHA0) {
                num1 ^= gf_alpha_to(mod_fm(omega[i] + i * root[j]));
            }
        }
        num2 = gf_alpha_to(
            mod_fm(root[j] * (RS_FIRST_ROOT - 1) + GF_FIELDMAX));
        den = 0;
        /* lambda[i+1] for i even is the formal derivative of lambda. */
        for (i = MIN2(deg_lambda, nroots - 1) & ~1; i >= 0; i -= 2) {
            if (lambda[i + 1] != GF_ALPHA0) {
                den ^= gf_alpha_to(mod_fm(lambda[i + 1] + i * root[j]));
            }
        }
        if (num1 != 0) {
            int location = loc[j];
            if (location < 0 || location >= MAXSYM || den == 0) {
                return -1;
            }
            sym[location] ^= gf_alpha_to(
                mod_fm(gf_index_of((unsigned char) num1)
                       + gf_index_of((unsigned char) num2)
                       + GF_FIELDMAX
                       - gf_index_of((unsigned char) den)));
        }
    }

    return 0;
}

/* ---- streamed chunks of codeword positions -------------------------- */
/*
 * A chunk holds `k` consecutive codeword positions p0 .. p0+k-1 of every
 * layer.  Within one layer those are consecutive image sectors (spec
 * sec 4.2), so loading a layer is one contiguous read.  Sectors past
 * the end of the image read as zeros; rs03_io.nsec says which they are.
 */
typedef struct {
    const rs03_layout *L;
    rs03_io *io;
    unsigned long kmax;
    unsigned char *buf;           /* GF_FIELDMAX * kmax sectors */
} rs03_chunk;

static int chunk_init(rs03_chunk *c, const rs03_layout *L, rs03_io *io)
{
    c->L = L;
    c->io = io;
    c->kmax = L->sectors_per_layer < RS03_CHUNK_POS
            ? L->sectors_per_layer : RS03_CHUNK_POS;
    c->buf = (unsigned char *) malloc((size_t) GF_FIELDMAX * c->kmax
                                      * RS03_SECTOR_SIZE);
    return c->buf ? 0 : -2;
}

static unsigned char *chunk_sec(const rs03_chunk *c, int layer,
                                unsigned long i)
{
    return c->buf + ((size_t) layer * c->kmax + i) * RS03_SECTOR_SIZE;
}

/* Load layers [lo, hi) at positions p0 .. p0+k-1. */
static int chunk_load(rs03_chunk *c, unsigned long p0, unsigned long k,
                      int lo, int hi)
{
    int layer;
    for (layer = lo; layer < hi; layer++) {
        unsigned long first = rs03_sector_index(c->L, layer, p0);
        unsigned long avail = 0;
        unsigned char *dst = chunk_sec(c, layer, 0);
        if (first < c->io->nsec) {
            avail = c->io->nsec - first;
            if (avail > k) {
                avail = k;
            }
            if (c->io->read(c->io->ctx, first, avail, dst) != 0) {
                return -1;
            }
        }
        if (avail < k) {
            memset(dst + (size_t) avail * RS03_SECTOR_SIZE, 0,
                   (size_t) (k - avail) * RS03_SECTOR_SIZE);
        }
    }
    return 0;
}

static unsigned long count_bits(const unsigned char *bm, unsigned long n)
{
    unsigned long i, total = 0;
    for (i = 0; i < n; i++) {
        total += (unsigned long) rs03_bit(bm, i);
    }
    return total;
}

/*
 * Check the codeword at position `pos` (chunk slot `i`) through its
 * Reed-Solomon syndromes.  `erased[layer]` marks known erasures,
 * `trusted[layer]` sectors vouched for by a check of their own (a CRC
 * sector with a valid CrcBlock).  On success sets changed[layer] for
 * every non-erased sector the decoder must change and returns 0; and,
 * when `filled` is not NULL, filled[layer] for every erased sector whose
 * rebuilt content differs from what the image holds (an erased sector
 * left as it is was right all along: #1189).  Returns -1 when the
 * codeword cannot be decoded, or when the decoder would change a
 * trusted sector (a miscorrection): then nothing is known about the
 * unverified sectors.
 */
static int syndrome_check(const rs03_chunk *c, unsigned long i,
                          const unsigned char *erased,
                          const unsigned char *trusted,
                          unsigned char *changed,
                          unsigned char *filled)
{
    int erased_pos[MAXSYM];
    int nerased = 0, layer, b;
    unsigned char sym[MAXSYM], orig[MAXSYM];

    memset(changed, 0, GF_FIELDMAX);
    if (filled) {
        memset(filled, 0, GF_FIELDMAX);
    }
    for (layer = 0; layer < GF_FIELDMAX; layer++) {
        if (erased[layer]) {
            erased_pos[nerased++] = layer;
        }
    }
    if (nerased > c->L->nroots) {
        return -1;
    }
    for (b = 0; b < RS03_SECTOR_SIZE; b++) {
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            sym[layer] = chunk_sec(c, layer, i)[b];
        }
        memcpy(orig, sym, GF_FIELDMAX);
        if (decode_codeword(sym, erased_pos, nerased, c->L->nroots) != 0) {
            return -1;
        }
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            if (sym[layer] == orig[layer]) {
                continue;
            }
            if (erased[layer]) {
                if (filled) {
                    filled[layer] = 1;
                }
            } else if (trusted[layer]) {
                return -1;
            } else {
                changed[layer] = 1;
            }
        }
    }
    return 0;
}

/*
 * Does the parity confirm the geometry `L` (from a header that failed
 * its self-CRC) at codeword position `pos`?  Under the right geometry
 * the 255 sectors at `pos` form a Reed-Solomon codeword; under a wrong
 * one they are unrelated sectors.  Confirmed only when, with at least 8
 * roots to spare beyond the sectors missing from the image, every one
 * of the 2048 byte-codewords holds exactly (the decoder changes nothing
 * outside the missing sectors), and a present sector is non-zero: the
 * all-zero word is a codeword under any geometry, so it proves nothing.
 * A wrong spl passes with odds below 2^-64.  The codeword does not pin
 * ndata, though: with the same spl every ndata maps layer L to sector
 * L * spl + pos, and the syndromes of fewer roots are a subset of the
 * syndromes of more.  So the CRC layer must agree as well: most of the
 * present data sectors at `pos` match their slots in the CRC sector of
 * position pos-1.  A damaged position does not confirm; the caller
 * tries another.  Returns 1 confirmed, 0 not, -1 on an I/O error or
 * when out of memory.
 */
static int parity_confirms(rs03_io *io, const rs03_layout *L,
                           unsigned long pos)
{
    rs03_chunk c;
    unsigned char erased[MAXSYM], trusted[MAXSYM], changed[MAXSYM];
    unsigned char slots[RS03_SECTOR_SIZE];
    unsigned long spl = L->sectors_per_layer;
    unsigned long slot_sec = L->first_crc_pos + (pos + spl - 1) % spl;
    int layer, nerased = 0, nonzero = 0, rc = 0, present = 0, match = 0;
    size_t b;

    if (slot_sec >= io->nsec) {
        return 0;
    }
    c.L = L;
    c.io = io;
    c.kmax = 1;
    c.buf = (unsigned char *) malloc((size_t) GF_FIELDMAX * RS03_SECTOR_SIZE);
    if (!c.buf) {
        return -1;
    }
    if (chunk_load(&c, pos, 1, 0, GF_FIELDMAX) != 0) {
        free(c.buf);
        return -1;
    }
    memset(trusted, 0, sizeof(trusted));
    for (layer = 0; layer < GF_FIELDMAX; layer++) {
        erased[layer] = (unsigned char)
            (rs03_sector_index(L, layer, pos) >= io->nsec);
        nerased += erased[layer];
        for (b = 0; !erased[layer] && !nonzero && b < RS03_SECTOR_SIZE;
             b++) {
            nonzero = chunk_sec(&c, layer, 0)[b] != 0;
        }
    }
    /* The CRC slots first: they are cheap, and a wrong spl or ndata
     * fails them at once, where the 2048 syndromes of the right spl
     * would all hold. */
    if (nonzero && nerased + 8 <= L->nroots) {
        if (io->read(io->ctx, slot_sec, 1, slots) != 0) {
            free(c.buf);
            return -1;
        }
        for (layer = 0; layer < L->ndata - 1; layer++) {
            if (!erased[layer]) {
                present++;
                match += rd_u32le(slots + (size_t) layer * 4)
                         == rs03_crc32(chunk_sec(&c, layer, 0),
                                       RS03_SECTOR_SIZE);
            }
        }
    }
    if (2 * match > present
        && syndrome_check(&c, 0, erased, trusted, changed, NULL) == 0) {
        rc = 1;
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            if (changed[layer]) {
                rc = 0;
            }
        }
    }
    free(c.buf);
    return rc;
}

/* ---- verification --------------------------------------------------- */
/*
 * CRC layer storage -- dvdisaster RS03 conformant (src/rs03-create.c,
 * read_next_chunk + the encoder thread, flush_crc).  The CRC layer is
 * `sectors_per_layer` sectors, each a 2048-byte sector holding 512
 * little-endian uint32 slots.  dvdisaster writes the CRC layer with a
 * one-position "chain-back": the CRC of the data sector at codeword
 * position `pos`, data layer `layer` (0..ndata-2), is stored NOT in CRC
 * sector `pos` but in CRC sector `pos-1` (the PREVIOUS position), slot
 * `layer`.  Equivalently, CRC sector at position `i` holds, in slot
 * `layer`, the CRC of the data sector at (layer, i+1); the last CRC
 * sector (i = spl-1) wraps around and holds the CRCs of position 0
 * (dvdisaster's ec->firstCrc cache).  So the slot that verifies
 * (layer, pos) lives at CRC position (pos - 1 + spl) % spl.
 *
 * (lcsas-ecc's own test encoder mirrors this chain-back so the C
 * self round-trip stays self-consistent; see recovery/tests/test_ecc.c.)
 *
 * The CrcBlock (cookie/method/geometry/self-CRC) that dvdisaster overlays
 * at the END of each CRC sector (uint32 slots 256+) never collides with a
 * data slot, since ndata-1 <= 254 < 256.  It lets a damaged CRC sector be
 * told from damaged data (#1066): a CRC sector whose block fails its
 * self-check is an erasure in its own codeword (position i), and the
 * data sectors it vouches for (position i+1) are unverified, not bad.
 * Images lcsas-ecc augmented before CrcBlocks were written carry none;
 * there a CRC sector is suspect when its CRCs mismatch most of the data
 * sectors they cover, since a damaged data sector hits one slot and a
 * damaged CRC sector all of them.
 *
 * A read-error map (#1067) adds what the drive knows: a sector it could
 * not read is an erasure where no check of its own says otherwise --
 * every parity sector, a CRC sector in an image with no CrcBlocks, and a
 * data sector whose CRC sector is damaged.  A data sector the CRC layer
 * verifies is good whatever the map says (its zero fill may even be the
 * right content).
 */
long rs03_verify(rs03_io *io, const rs03_layout *L, unsigned char *bad)
{
    return rs03_verify_map(io, L, NULL, bad);
}

/* Is the 2048-byte sector at `p` all zeros?  That is what dd
 * (conv=noerror,sync) and ddrescue leave for a sector the drive could
 * not read (#1189). */
static int all_zero(const unsigned char *p)
{
    size_t b;
    for (b = 0; b < RS03_SECTOR_SIZE; b++) {
        if (p[b] != 0) {
            return 0;
        }
    }
    return 1;
}

/* The roots pass 2 of verify keeps spare over the erasures before it
 * believes a decode (see there). */
#define PASS2_SPARE 2

/* Bit s of the read-error map, 0 without one. */
static int unreadable(const unsigned char *map, unsigned long s)
{
    return map != NULL && rs03_bit(map, s);
}

static rs03_progress progress_fn = NULL;

void rs03_set_progress(rs03_progress fn)
{
    progress_fn = fn;
}

static void report(int stage, unsigned long done, unsigned long total)
{
    if (progress_fn) {
        progress_fn(stage, done, total);
    }
}

long rs03_verify_map(rs03_io *io, const rs03_layout *L,
                     const unsigned char *map, unsigned char *bad)
{
    rs03_chunk c;
    unsigned long spl = L->sectors_per_layer;
    int ndl = L->ndata - 1;           /* data layers; also the CRC layer */
    unsigned long p0, k, i, pos, nblocks = 0;
    unsigned char *crc_ok = NULL, *suspect = NULL;
    unsigned char prev[RS03_SECTOR_SIZE];
    int prev_missing, layer;
    long result = -2;

    memset(bad, 0, RS03_BITMAP_BYTES(L->total_sectors));
    if (chunk_init(&c, L, io) != 0) {
        return -2;
    }
    crc_ok = (unsigned char *) calloc(RS03_BITMAP_BYTES(spl), 1);
    suspect = (unsigned char *) calloc(RS03_BITMAP_BYTES(spl), 1);
    if (!crc_ok || !suspect) {
        goto done;
    }
    result = -1;

    /* Pass 1: every data sector against the CRC slot that covers it,
     * every CRC sector's own CrcBlock, and every parity sector for the
     * zeros of an unreadable one.  The slots for position 0 are in the
     * last CRC sector. */
    prev_missing = L->first_crc_pos + spl - 1 >= io->nsec;
    memset(prev, 0, sizeof(prev));
    if (!prev_missing
        && io->read(io->ctx, L->first_crc_pos + spl - 1, 1, prev) != 0) {
        goto done;
    }
    for (p0 = 0; p0 < spl; p0 += k) {
        report(RS03_STAGE_CHECK, p0, spl);
        k = spl - p0 < c.kmax ? spl - p0 : c.kmax;
        if (chunk_load(&c, p0, k, 0, GF_FIELDMAX) != 0) {
            goto done;
        }
        for (i = 0; i < k; i++) {
            const unsigned char *slots;
            int slots_missing;
            pos = p0 + i;
            /* #1189: an all-zero parity sector is an erasure.  dd and
             * ddrescue zero-fill what the drive could not read, and no
             * CRC covers parity, so without this each one cost the
             * decoder two roots as an unknown error.  Parity of a real
             * codeword is all zero only by a chance far below 2^-1000
             * (every CRC sector carries non-zero slots), and an erased
             * good sector costs one root, never a wrong byte. */
            for (layer = ndl + 1; layer < GF_FIELDMAX; layer++) {
                unsigned long sec = rs03_sector_index(L, layer, pos);
                if (sec < io->nsec && all_zero(chunk_sec(&c, layer, i))) {
                    rs03_set_bit(bad, sec, 1);
                }
            }
            if (L->first_crc_pos + pos < io->nsec
                && rs03_crcblock_valid(chunk_sec(&c, ndl, i))) {
                rs03_set_bit(crc_ok, pos, 1);
                nblocks++;
            }
            if (i == 0) {
                slots = prev;
                slots_missing = prev_missing;
            } else {
                slots = chunk_sec(&c, ndl, i - 1);
                slots_missing = L->first_crc_pos + pos - 1 >= io->nsec;
            }
            for (layer = 0; layer < ndl; layer++) {
                unsigned long sec = rs03_sector_index(L, layer, pos);
                if (sec >= io->nsec || slots_missing
                    || rd_u32le(slots + (size_t) layer * 4)
                       != rs03_crc32(chunk_sec(&c, layer, i),
                                     RS03_SECTOR_SIZE)) {
                    rs03_set_bit(bad, sec, 1);
                }
            }
        }
        memcpy(prev, chunk_sec(&c, ndl, k - 1), RS03_SECTOR_SIZE);
        prev_missing = L->first_crc_pos + p0 + k - 1 >= io->nsec;
    }
    report(RS03_STAGE_CHECK, spl, spl);

    /* A parity sector past the end of a short image is an erasure too:
     * fix must rebuild it, or the repaired image would carry zeros. */
    for (pos = L->first_ecc_pos > io->nsec ? L->first_ecc_pos : io->nsec;
         pos < L->total_sectors; pos++) {
        rs03_set_bit(bad, pos, 1);
    }
    /* So is one the drive could not read: nothing else checks parity. */
    for (pos = L->first_ecc_pos; map && pos < L->total_sectors; pos++) {
        if (rs03_bit(map, pos)) {
            rs03_set_bit(bad, pos, 1);
        }
    }

    /* Which CRC sectors are damaged.  A missing one always is. */
    for (pos = 0; pos < spl; pos++) {
        int s;
        if (L->first_crc_pos + pos >= io->nsec) {
            s = 1;
        } else if (nblocks > 0) {
            s = !rs03_bit(crc_ok, pos);
        } else {
            unsigned long q = (pos + 1) % spl;
            int present = 0, mism = 0;
            for (layer = 0; layer < ndl; layer++) {
                unsigned long sec = rs03_sector_index(L, layer, q);
                if (sec < io->nsec) {
                    present++;
                    mism += rs03_bit(bad, sec);
                }
            }
            s = (present > 0 && 2 * mism > present)
                || unreadable(map, L->first_crc_pos + pos);
        }
        rs03_set_bit(suspect, pos, s);
        rs03_set_bit(bad, L->first_crc_pos + pos, s);
    }

    /* Pass 2: the data sectors a damaged CRC sector vouched for are
     * unverified.  Decode their codeword with only the known erasures
     * (missing sectors, the map's, the damaged CRC sector, and the
     * parity sectors flagged above): a sector the decoder must change
     * is damaged, the rest are good.  If that fails, try again with the
     * all-zero data sectors as erasures as well (#1189): dd zero-fills
     * an unreadable sector, and as an unknown error each costs two
     * roots.  Of those, only one the decoder rebuilds differently is
     * damaged: a sector of zeros may be right (an ISO holds many).  If
     * the codeword still cannot be decoded, keep the CRC verdict above.
     *
     * The decode is believed only with PASS2_SPARE roots left over the
     * erasures.  With none left it always "succeeds" and changes no
     * sector it was not told about, whatever is wrong there; with two,
     * it finds any one such sector.  A sector it calls good is then
     * wrong only if more of them than the spare roots can place are
     * damaged, and the decoder still finds a codeword.  Nothing is
     * written on this verdict: fix takes the marked sectors as erasures
     * and checks every position it writes against the CRCs
     * (rs03_repair).  When it has repaired the CRC sector it verifies
     * and repairs again (#1354), so the marks kept here for want of
     * roots do not stay. */
    for (p0 = 0; p0 < spl; p0 += k) {
        int any = 0;
        report(RS03_STAGE_DAMAGE, p0, spl);
        k = spl - p0 < c.kmax ? spl - p0 : c.kmax;
        for (i = 0; i < k; i++) {
            if (rs03_bit(suspect, (p0 + i + spl - 1) % spl)) {
                any = 1;
            }
        }
        if (!any) {
            continue;
        }
        if (chunk_load(&c, p0, k, 0, GF_FIELDMAX) != 0) {
            goto done;
        }
        for (i = 0; i < k; i++) {
            unsigned char erased[MAXSYM], trusted[MAXSYM], changed[MAXSYM];
            unsigned char guessed[MAXSYM], filled[MAXSYM];
            int nguessed = 0, nerased = 0, ok;
            memset(filled, 0, sizeof(filled));
            pos = p0 + i;
            if (!rs03_bit(suspect, (pos + spl - 1) % spl)) {
                continue;
            }
            for (layer = 0; layer < GF_FIELDMAX; layer++) {
                unsigned long sec = rs03_sector_index(L, layer, pos);
                erased[layer] = (unsigned char) (sec >= io->nsec
                    || (layer == ndl ? rs03_bit(suspect, pos)
                        : layer > ndl ? rs03_bit(bad, sec)
                        : unreadable(map, sec)));
                trusted[layer] = (unsigned char) (layer == ndl
                    && nblocks > 0 && rs03_bit(crc_ok, pos));
                guessed[layer] = 0;
                if (erased[layer]) {
                    rs03_set_bit(bad, sec, 1);
                    nerased++;
                }
            }
            ok = nerased + PASS2_SPARE <= L->nroots
                 && syndrome_check(&c, i, erased, trusted, changed,
                                   NULL) == 0;
            if (!ok) {
                for (layer = 0; layer < ndl; layer++) {
                    if (!erased[layer]
                        && all_zero(chunk_sec(&c, layer, i))) {
                        guessed[layer] = 1;
                        erased[layer] = 1;
                        nguessed++;
                    }
                }
                ok = nguessed > 0
                     && nerased + nguessed + PASS2_SPARE <= L->nroots
                     && syndrome_check(&c, i, erased, trusted, changed,
                                       filled) == 0;
            }
            if (!ok) {
                continue;
            }
            for (layer = 0; layer < GF_FIELDMAX; layer++) {
                unsigned long sec = rs03_sector_index(L, layer, pos);
                if (guessed[layer]) {
                    rs03_set_bit(bad, sec, filled[layer]);
                } else if (!erased[layer]) {
                    rs03_set_bit(bad, sec, changed[layer]);
                }
            }
        }
    }

    report(RS03_STAGE_DAMAGE, spl, spl);

    result = (long) count_bits(bad, L->total_sectors);

done:
    free(c.buf);
    free(crc_ok);
    free(suspect);
    return result;
}

/* ---- read-error map (GNU ddrescue mapfile, #1067) ------------------- */

#define MAP_LINE_MAX 1024          /* ddrescue writes lines under 80 */

static int map_space(int ch)
{
    return ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n'
        || ch == '\v' || ch == '\f';
}

/*
 * One line of `f` into `line` (NUL-terminated, newline dropped).
 * Returns 1 for a line, 0 at the end of the file, -1 for a line longer
 * than MAP_LINE_MAX or holding a NUL byte (not a text mapfile), -2 on
 * a read error.
 */
static int map_getline(FILE *f, char *line)
{
    size_t n = 0;
    int ch;
    while ((ch = getc(f)) != EOF && ch != '\n') {
        if (ch == '\0' || n == MAP_LINE_MAX) {
            return -1;
        }
        line[n++] = (char) ch;
    }
    line[n] = '\0';
    if (ch == EOF && ferror(f)) {
        return -2;
    }
    return ch == EOF && n == 0 ? 0 : 1;
}

/*
 * Split `line` in place into whitespace-separated tokens.  A '#' at the
 * start of the line or after whitespace starts a comment that runs to
 * the end of the line; a '#' inside a token is part of it (and makes it
 * invalid).  Returns the number of tokens, at most 4 (4 = too many).
 */
static int map_tokens(char *line, char **tok)
{
    int n = 0;
    char *p = line;
    for (;;) {
        while (map_space((unsigned char) *p)) {
            p++;
        }
        if (*p == '\0' || *p == '#' || n == 4) {
            return n;
        }
        tok[n++] = p;
        while (*p != '\0' && !map_space((unsigned char) *p)) {
            p++;
        }
        if (*p != '\0') {
            *p++ = '\0';
        }
    }
}

/* The largest file offset: 2^63 - 1, written without overflow. */
#define MAP_OFF_MAX ((((rs03_off) 1 << 62) - 1) * 2 + 1)

/*
 * A non-negative C integer constant, the whole token: decimal, 0x/0X
 * hexadecimal or 0-prefixed octal (no sign, no suffix).  0 ok, -1 not a
 * number, -2 too large for a file offset.
 */
static int map_number(const char *t, rs03_off *out)
{
    const char *digits = "0123456789abcdef";
    rs03_off v = 0;
    int base = 10, d;
    const char *p = t, *q;

    if (p[0] == '0' && (p[1] == 'x' || p[1] == 'X')) {
        base = 16;
        p += 2;
    } else if (p[0] == '0' && p[1] != '\0') {
        base = 8;
        p += 1;
    }
    if (*p == '\0') {
        return -1;
    }
    for (; *p != '\0'; p++) {
        int ch = *p >= 'A' && *p <= 'F' ? *p - 'A' + 'a' : *p;
        q = strchr(digits, ch);
        if (ch == '\0' || q == NULL || (d = (int) (q - digits)) >= base) {
            return -1;
        }
        if (v > (MAP_OFF_MAX - d) / base) {
            return -2;
        }
        v = v * base + d;
    }
    *out = v;
    return 0;
}

/* The pass of the status line: a positive decimal integer. */
static int map_pass(const char *t)
{
    rs03_off v;
    return t[0] >= '1' && t[0] <= '9' && map_number(t, &v) == 0;
}

static long map_error(char *err, unsigned long line, const char *why)
{
    if (line > 0) {
        sprintf(err, "line %lu: %s", line, why);
    } else {
        sprintf(err, "%s", why);
    }
    return -1;
}

long rs03_map_read(FILE *f, unsigned long total_sectors, unsigned char *map,
                   char err[RS03_MAP_ERR_MAX])
{
    char line[MAP_LINE_MAX + 1];
    char *tok[4];
    unsigned long lineno = 0, s, last;
    rs03_off pos, size, end = 0;
    long marked = 0;
    int rc, ntok, have_status = 0, nblocks = 0;

    memset(map, 0, RS03_BITMAP_BYTES(total_sectors));
    while ((rc = map_getline(f, line)) == 1) {
        lineno++;
        ntok = map_tokens(line, tok);
        if (ntok == 0) {
            continue;
        }
        if (!have_status) {
            if (ntok < 2 || ntok > 3 || map_number(tok[0], &pos) != 0
                || strlen(tok[1]) != 1 || strchr("?*%/-FG+", tok[1][0]) == NULL
                || (ntok == 3 && !map_pass(tok[2]))) {
                return map_error(err, lineno, "not a ddrescue status line "
                                 "(position, status, pass)");
            }
            have_status = 1;
            continue;
        }
        if (ntok != 3) {
            return map_error(err, lineno, "a block line needs a position, "
                             "a size and a status");
        }
        if (map_number(tok[0], &pos) != 0 || map_number(tok[1], &size) != 0) {
            return map_error(err, lineno, "a position or size is not a "
                             "number, or is too large");
        }
        if (strlen(tok[2]) != 1 || strchr("?*/-+", tok[2][0]) == NULL) {
            return map_error(err, lineno, "unknown block status");
        }
        if (pos != end) {
            return map_error(err, lineno, nblocks == 0
                             ? "the first block does not start at 0"
                             : "the block does not start where the one "
                               "before it ended");
        }
        if (size > MAP_OFF_MAX - pos) {
            return map_error(err, lineno, "the block ends past the largest "
                             "file offset");
        }
        end = pos + size;
        nblocks++;
        if (tok[2][0] == '+' || size == 0
            || pos / RS03_SECTOR_SIZE >= (rs03_off) total_sectors) {
            continue;
        }
        s = (unsigned long) (pos / RS03_SECTOR_SIZE);
        last = (end - 1) / RS03_SECTOR_SIZE >= (rs03_off) total_sectors
             ? total_sectors - 1
             : (unsigned long) ((end - 1) / RS03_SECTOR_SIZE);
        for (; s <= last; s++) {
            if (!rs03_bit(map, s)) {
                rs03_set_bit(map, s, 1);
                marked++;
            }
        }
    }
    if (rc == -1) {
        return map_error(err, lineno + 1, "too long, or not text");
    }
    if (rc == -2) {
        map_error(err, 0, "cannot read the map");
        return -2;
    }
    if (!have_status) {
        return map_error(err, 0, "no status line: not a ddrescue mapfile");
    }
    if (nblocks == 0) {
        return map_error(err, 0, "no blocks: not a ddrescue mapfile");
    }
    return marked;
}

/* ---- repair --------------------------------------------------------- */
/*
 * Repair streams the image a chunk of codeword positions at a time, as
 * verify does.  Each position with a flagged sector is decoded into a
 * scratch codeword; only when every one of its 2048 byte-codewords
 * decodes -- and, for rs03_repair, the result is confirmed as below --
 * are the sectors it changed copied back and written.  A position that
 * fails is left exactly as the image holds it, and every other position
 * is still repaired (#1188): one position past its parity must not cost
 * the heir every sector the parity can rebuild.
 *
 * Why a decode needs confirming.  Within the parity a decode is right;
 * past it the decoder can land on another codeword and report success.
 * With exactly nroots erasures it always "succeeds": no root is left
 * over to notice that a sector it was not told about is wrong, and the
 * codeword it returns is the one that sector implies.
 *
 * The rule (rs03_repair).  A position p is written only when the
 * codeword C rebuilt there passes two checks, neither of which this
 * decode produced:
 *
 *   (D) every data sector of C has the CRC-32 its slot holds in the CRC
 *       sector of position p-1 (the chain-back above), and that CRC
 *       sector is trusted: repaired in this run, or else, in an image
 *       with CrcBlocks, carrying a valid one, and in an image with
 *       none, found good by verify;
 *   (C) the CRC sector of C is the right one.  In an image with
 *       CrcBlocks: it carries a valid CrcBlock (a cookie and a CRC-32
 *       over the whole sector).  In one where no CRC sector carries
 *       one -- augmented by lcsas-ecc before #1066, which wrote the
 *       slots and zeros, or with its whole CRC layer damaged -- every
 *       slot is the CRC-32 of the data sector it stands for at position
 *       p+1, and the rest of the sector is zeros or a valid CrcBlock.
 *       The data of position p+1 are taken as the image holds them,
 *       or, where one of them is flagged and position p+1 is not
 *       repaired yet, as a separate decode of position p+1 rebuilds
 *       them.
 *
 * A position that cannot be checked yet (the CRC sector of p-1 is lost
 * and p-1 not yet repaired, or position p+1 cannot be decoded) waits;
 * when a pass repairs anything, the waiting positions are tried again
 * (the CRC sector of the last position, for one, holds the slots of
 * position 0).  One that is never checked is left as it was.
 *
 * Why a confirmed C is right.  (D) confirms the ndata - 1 data layers of
 * C and (C) its CRC layer, each against a CRC-32 this decode did not
 * produce: a slot in another position's CRC sector, the data of
 * another position (read, or from that position's own decode), or the
 * self-CRC a valid CrcBlock must carry, which a wrong sector matches
 * only by chance.  So C agrees with the true codeword T in ndata
 * layers, short of a CRC-32 that matches a sector it does not belong to
 * (a chance near 2^-32 for each check).  Two different RS codewords of
 * length 255 with nroots = 255 - ndata roots differ in at least
 * nroots + 1 = 256 - ndata layers, so agree in at most ndata - 1:
 * C = T, parity sectors included.  The proof assumes the drive returns
 * each sector it reads from its own address (damage changes or loses
 * sectors, it does not move them): a whole CRC sector read from another
 * position would carry a valid CrcBlock.
 *
 * When nothing can anchor (D) -- every CRC sector lost, say -- nothing
 * is written: fewer repairs, never a wrong byte.
 */

/* What checking a decoded position found. */
#define CONFIRMED  1
#define WAITS      0             /* cannot be checked yet */
#define REFUTED   -1             /* a check failed */
#define CHECK_IO  -2             /* a read failed */

typedef struct {
    rs03_io *io;
    const rs03_layout *L;
    const unsigned char *bad;
    int blocks;                  /* the image has CrcBlocks */
    unsigned char *todo;         /* positions still to repair */
    unsigned char *done;         /* positions repaired in this run */
    rs03_chunk near;             /* one position, outside the chunk */
    unsigned char *cand2;        /* a decode of position p+1 */
} repair_state;

/* Decode codeword position `i` of chunk `c`, with the erasures
 * `erased_pos`, into `cand` (255 sectors, layer by layer).  0 if every
 * one of the 2048 byte-codewords decodes, else -1: a failure at any byte
 * fails the position (#1071). */
static int decode_position(const rs03_chunk *c, unsigned long i,
                           const int *erased_pos, int nerased,
                           unsigned char *cand)
{
    unsigned char sym[MAXSYM];
    int layer, b;
    if (nerased > c->L->nroots) {
        return -1;
    }
    for (b = 0; b < RS03_SECTOR_SIZE; b++) {
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            sym[layer] = chunk_sec(c, layer, i)[b];
        }
        if (decode_codeword(sym, erased_pos, nerased, c->L->nroots) != 0) {
            return -1;
        }
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            cand[(size_t) layer * RS03_SECTOR_SIZE + b] = sym[layer];
        }
    }
    return 0;
}

/* The layers flagged in `bad` at position `pos`, in ascending order;
 * returns how many. */
static int position_erasures(const rs03_layout *L, const unsigned char *bad,
                             unsigned long pos, int *erased_pos)
{
    int layer, n = 0;
    for (layer = 0; layer < GF_FIELDMAX; layer++) {
        if (rs03_bit(bad, rs03_sector_index(L, layer, pos))) {
            erased_pos[n++] = layer;
        }
    }
    return n;
}

/* Does the image carry CrcBlocks?  Any valid one in its CRC layer says
 * so (an image lcsas-ecc augmented before #1066 has none at all); taken
 * from the whole layer, so a damaged run of CRC sectors cannot hide
 * them.  1, 0, or -1 on a read error. */
static int has_crcblocks(rs03_io *io, const rs03_layout *L,
                         unsigned char *buf)
{
    unsigned long q;
    for (q = 0; q < L->sectors_per_layer; q++) {
        if (io->read(io->ctx, L->first_crc_pos + q, 1, buf) != 0) {
            return -1;
        }
        if (rs03_crcblock_valid(buf)) {
            return 1;
        }
    }
    return 0;
}

/* (D)'s trust in the CRC sector of position q, `sec` as the image will
 * hold it. */
static int slots_trusted(const repair_state *R, unsigned long q,
                         const unsigned char *sec)
{
    if (rs03_bit(R->done, q)) {
        return 1;
    }
    if (R->blocks) {
        return rs03_crcblock_valid(sec);
    }
    return !rs03_bit(R->bad, R->L->first_crc_pos + q);
}

/* (C) for `crc`, the CRC sector rebuilt at position `pos` (index `i`
 * of chunk `c`, which holds positions p0 .. p0+k-1). */
static int crc_sector_right(repair_state *R, const rs03_chunk *c,
                            unsigned long p0, unsigned long k,
                            unsigned long pos, const unsigned char *crc)
{
    const rs03_layout *L = R->L;
    int ndl = L->ndata - 1, layer, open;
    unsigned long q = (pos + 1) % L->sectors_per_layer, idx;
    const rs03_chunk *src;
    size_t b;

    if (R->blocks) {
        return rs03_crcblock_valid(crc) ? CONFIRMED : REFUTED;
    }
    if (!rs03_crcblock_valid(crc)) {
        for (b = (size_t) ndl * 4; b < RS03_SECTOR_SIZE; b++) {
            if (crc[b] != 0) {
                return REFUTED;
            }
        }
    }
    /* Position q as the image will hold it: the chunk's copy when the
     * chunk holds it (positions repaired in this pass are not written
     * back yet), else the image's. */
    if (q >= p0 && q < p0 + k) {
        src = c;
        idx = q - p0;
    } else {
        if (chunk_load(&R->near, q, 1, 0, GF_FIELDMAX) != 0) {
            return CHECK_IO;
        }
        src = &R->near;
        idx = 0;
    }
    /* Where a data sector there is flagged, its decode stands in for
     * it.  The image's own data serve otherwise: the check needs only a
     * reference this decode did not produce, and a wrong sector there
     * can only fail it. */
    open = 0;
    for (layer = 0; layer < ndl && rs03_bit(R->todo, q); layer++) {
        if (rs03_bit(R->bad, rs03_sector_index(L, layer, q))) {
            open = 1;
            break;
        }
    }
    if (open) {
        int erased_pos[MAXSYM];
        int n = position_erasures(L, R->bad, q, erased_pos);
        if (decode_position(src, idx, erased_pos, n, R->cand2) != 0) {
            return WAITS;
        }
    }
    for (layer = 0; layer < ndl; layer++) {
        const unsigned char *d = open
            ? R->cand2 + (size_t) layer * RS03_SECTOR_SIZE
            : chunk_sec(src, layer, idx);
        if (rd_u32le(crc + (size_t) layer * 4)
            != rs03_crc32(d, RS03_SECTOR_SIZE)) {
            return rs03_bit(R->todo, q) ? WAITS : REFUTED;
        }
    }
    return CONFIRMED;
}

/* The rule above for the codeword `cand` rebuilt at position `pos`;
 * `slots` is the CRC sector of position pos-1 as the image will hold
 * it. */
static int confirm(repair_state *R, const rs03_chunk *c, unsigned long p0,
                   unsigned long k, unsigned long pos,
                   const unsigned char *cand, const unsigned char *slots)
{
    const rs03_layout *L = R->L;
    unsigned long spl = L->sectors_per_layer;
    int layer, ndl = L->ndata - 1;

    /* With one position the CRC sector vouches for its own codeword:
     * nothing outside the decode checks it. */
    if (spl < 2 || !slots_trusted(R, (pos + spl - 1) % spl, slots)) {
        return WAITS;
    }
    for (layer = 0; layer < ndl; layer++) {
        if (rd_u32le(slots + (size_t) layer * 4)
            != rs03_crc32(cand + (size_t) layer * RS03_SECTOR_SIZE,
                          RS03_SECTOR_SIZE)) {
            return REFUTED;
        }
    }
    return crc_sector_right(R, c, p0, k, pos,
                            cand + (size_t) ndl * RS03_SECTOR_SIZE);
}

/* rs03_fix (prove 0) and rs03_repair (prove 1). */
static long fix_core(rs03_io *io, const rs03_layout *L,
                     const unsigned char *bad, int prove,
                     unsigned char *failed, rs03_repair_report *rep)
{
    rs03_chunk c;
    repair_state R;
    rs03_repair_report r;
    unsigned long spl = L->sectors_per_layer, p0, k, i, q;
    size_t bm = RS03_BITMAP_BYTES(L->sectors_per_layer);
    int ndl = L->ndata - 1, layer, progress, again, first_pass = 1;
    unsigned char *changed = NULL, *cand = NULL, *pending = NULL;
    unsigned char *waits = NULL, *refuted = NULL;
    unsigned char prev[RS03_SECTOR_SIZE];
    long result = -2;

    memset(&r, 0, sizeof(r));
    memset(&R, 0, sizeof(R));
    if (rep) {
        *rep = r;
    }
    if (failed) {
        memset(failed, 0, bm);
    }
    if (io->nsec < L->total_sectors) {
        return -1;
    }
    if (chunk_init(&c, L, io) != 0) {
        return -2;
    }
    R.io = io;
    R.L = L;
    R.bad = bad;
    R.near.L = L;
    R.near.io = io;
    R.near.kmax = 1;
    changed = (unsigned char *) malloc((size_t) GF_FIELDMAX * c.kmax);
    cand = (unsigned char *) malloc((size_t) GF_FIELDMAX * RS03_SECTOR_SIZE);
    pending = (unsigned char *) calloc(bm, 1);
    waits = (unsigned char *) calloc(bm, 1);
    refuted = (unsigned char *) calloc(bm, 1);
    R.todo = (unsigned char *) calloc(bm, 1);
    R.done = (unsigned char *) calloc(bm, 1);
    if (!changed || !cand || !pending || !waits || !refuted || !R.todo
        || !R.done) {
        goto done;
    }
    if (prove) {
        R.near.buf = (unsigned char *)
            malloc((size_t) GF_FIELDMAX * RS03_SECTOR_SIZE);
        R.cand2 = (unsigned char *)
            malloc((size_t) GF_FIELDMAX * RS03_SECTOR_SIZE);
        if (!R.near.buf || !R.cand2) {
            goto done;
        }
    }
    result = -1;

    for (q = 0; q < spl; q++) {
        for (layer = 0; layer < GF_FIELDMAX; layer++) {
            if (rs03_bit(bad, rs03_sector_index(L, layer, q))) {
                rs03_set_bit(R.todo, q, 1);
                rs03_set_bit(pending, q, 1);
                r.positions++;
                break;
            }
        }
    }
    if (prove) {
        R.blocks = has_crcblocks(io, L, prev);
        if (R.blocks < 0) {
            goto done;
        }
    }

    do {
        progress = 0;
        for (p0 = 0; p0 < spl; p0 += k) {
            int any = 0;
            if (first_pass) {
                report(RS03_STAGE_REPAIR, p0, spl);
            }
            k = spl - p0 < c.kmax ? spl - p0 : c.kmax;
            for (i = 0; i < k && !any; i++) {
                any = rs03_bit(pending, p0 + i);
            }
            if (!any) {
                continue;
            }
            if (chunk_load(&c, p0, k, 0, GF_FIELDMAX) != 0) {
                goto done;
            }
            if (prove) {
                /* The CRC sector of the position before the chunk: the
                 * chunks before are written back already. */
                q = L->first_crc_pos + (p0 + spl - 1) % spl;
                if (io->read(io->ctx, q, 1, prev) != 0) {
                    goto done;
                }
            }
            memset(changed, 0, (size_t) GF_FIELDMAX * c.kmax);

            for (i = 0; i < k; i++) {
                int erased_pos[MAXSYM];
                int nerased, v = CONFIRMED;
                unsigned long pos = p0 + i;

                if (!rs03_bit(pending, pos)) {
                    continue;
                }
                rs03_set_bit(pending, pos, 0);
                rs03_set_bit(waits, pos, 0);
                rs03_set_bit(refuted, pos, 0);
                nerased = position_erasures(L, bad, pos, erased_pos);
                /* Like dvdisaster, the decoder starts from the erased
                 * bytes as they are and applies corrections; any sector
                 * it changes -- erased, or an error it located -- is
                 * written back. */
                if (decode_position(&c, i, erased_pos, nerased, cand) != 0) {
                    continue;
                }
                if (prove) {
                    v = confirm(&R, &c, p0, k, pos, cand,
                                i == 0 ? prev : chunk_sec(&c, ndl, i - 1));
                    if (v == CHECK_IO) {
                        goto done;
                    }
                }
                if (v == WAITS) {
                    rs03_set_bit(waits, pos, 1);
                    continue;
                }
                if (v == REFUTED) {
                    rs03_set_bit(refuted, pos, 1);
                    continue;
                }
                for (layer = 0; layer < GF_FIELDMAX; layer++) {
                    unsigned char *sec = chunk_sec(&c, layer, i);
                    const unsigned char *now =
                        cand + (size_t) layer * RS03_SECTOR_SIZE;
                    if (memcmp(sec, now, RS03_SECTOR_SIZE) != 0) {
                        memcpy(sec, now, RS03_SECTOR_SIZE);
                        changed[(size_t) layer * c.kmax + i] = 1;
                        r.repaired++;
                    }
                }
                rs03_set_bit(R.todo, pos, 0);
                rs03_set_bit(R.done, pos, 1);
                progress = 1;
            }

            /* Write back each run of changed sectors of each layer. */
            for (layer = 0; layer < GF_FIELDMAX; layer++) {
                unsigned long first = rs03_sector_index(L, layer, p0);
                i = 0;
                while (i < k) {
                    unsigned long run = 0;
                    if (!changed[(size_t) layer * c.kmax + i]) {
                        i++;
                        continue;
                    }
                    while (i + run < k
                           && changed[(size_t) layer * c.kmax + i + run]) {
                        run++;
                    }
                    if (io->write(io->ctx, first + i, run,
                                  chunk_sec(&c, layer, i)) != 0) {
                        goto done;
                    }
                    i += run;
                }
            }
        }
        if (first_pass) {
            report(RS03_STAGE_REPAIR, spl, spl);
            first_pass = 0;
        }
        /* A pass that repaired anything may let a waiting position be
         * checked: try those again. */
        again = 0;
        for (q = 0; progress && q < spl; q++) {
            if (rs03_bit(waits, q)) {
                rs03_set_bit(pending, q, 1);
                again = 1;
            }
        }
    } while (again);

    for (q = 0; q < spl; q++) {
        int erased_pos[MAXSYM];
        if (!rs03_bit(R.todo, q)) {
            continue;
        }
        r.failed++;
        r.refuted += (unsigned long) rs03_bit(refuted, q);
        r.unchecked += (unsigned long) rs03_bit(waits, q);
        r.left += (unsigned long) position_erasures(L, bad, q, erased_pos);
        if (failed) {
            rs03_set_bit(failed, q, 1);
        }
    }
    result = (long) r.failed;

done:
    if (rep) {
        *rep = r;
    }
    free(changed);
    free(cand);
    free(pending);
    free(waits);
    free(refuted);
    free(R.todo);
    free(R.done);
    free(R.near.buf);
    free(R.cand2);
    free(c.buf);
    return result;
}

long rs03_fix(rs03_io *io, const rs03_layout *L, const unsigned char *bad)
{
    return fix_core(io, L, bad, 0, NULL, NULL);
}

long rs03_repair(rs03_io *io, const rs03_layout *L, const unsigned char *bad,
                 unsigned char *failed, rs03_repair_report *rep)
{
    return fix_core(io, L, bad, 1, failed, rep);
}

/* ---- encode / augment ----------------------------------------------- */
/*
 * The augment (burn) side: take a plain data image (an ISO) and write a
 * dvdisaster-compatible RS03-augmented full-medium image.  This makes the
 * burn pipeline dvdisaster-free (FMT-01 phase 2).  The output is recognised
 * AND repaired by real dvdisaster as well as by rs03_verify/rs03_fix.
 *
 * Approach: port dvdisaster's CalcRS03Layout (ECC_IMAGE) to select the
 * medium + ndata/nroots/sectorsPerLayer, then lay down exactly what
 * dvdisaster's expand_image()/encoder writes -- the data sectors, the
 * 4096-byte EccHeader at sector dataSectors (with selfCRC computed the
 * dvdisaster way), the data-padding sectors, the CRC layer (chain-back
 * ordering), and the parity layers (solved by treating them as erasures
 * and reusing the conformant rs03_fix decoder -- the same proven trick the
 * test fixture uses, so no separate RS encoder is needed).
 */

/*
 * roots(data_sectors, medium_capacity): dvdisaster's get_roots
 * (src/rs03-common.c).  Number of parity roots the codec would use if the
 * image were padded to `medium_capacity` sectors.
 */
static int rs03_get_roots(unsigned long data_sectors,
                          unsigned long medium_capacity)
{
    unsigned long spl = medium_capacity / GF_FIELDMAX;
    long ndata;
    if (spl == 0) {
        return -1;
    }
    ndata = (long) ((data_sectors + 2 + spl - 1) / spl);
    return GF_FIELDMAX - (int) ndata - 1;
}

int rs03_calc_layout(unsigned long data_sectors, rs03_layout *out)
{
    int ndata, i = 0;

    if (data_sectors == 0) {
        return -1;
    }

    /* Smallest fitting medium yielding >= 8 roots (CalcRS03Layout,
     * ECC_IMAGE; defect-management defaults on, so the plain BD/BDXL
     * sizes are used). */
    while (i < RS03_LADDER_N
           && rs03_get_roots(data_sectors, rs03_ladder[i]) < 8) {
        i++;
    }
    if (i == RS03_LADDER_N) {
        return -1;   /* too big even for a quad-layer BDXL */
    }

    out->sectors_per_layer = rs03_ladder[i] / GF_FIELDMAX;
    ndata = (int) calc_ndata(data_sectors, out->sectors_per_layer);
    out->ndata  = ndata;
    out->nroots = GF_FIELDMAX - ndata;

    out->data_sectors  = data_sectors;
    out->total_sectors = (unsigned long) GF_FIELDMAX * out->sectors_per_layer;
    out->ecc_header_pos = data_sectors;
    out->first_crc_pos  = (unsigned long) (ndata - 1) * out->sectors_per_layer;
    out->first_ecc_pos  = out->first_crc_pos + out->sectors_per_layer;
    out->source         = RS03_SRC_HEADER;

    if (out->nroots < 8 || out->data_sectors >= out->first_crc_pos) {
        return -1;
    }
    return 0;
}

/*
 * Write the 4096-byte EccHeader at *hdr, byte-for-byte as dvdisaster does
 * (src/rs03-create.c prepare_header).  The two header sectors are real
 * data so they verify SECTOR_PRESENT; the selfCRC over the 4096 bytes
 * (with the placeholder in the CRC field) is what dvdisaster's
 * FindRS03HeaderInImage/valid_header validates to recognise the ECC.
 *
 * mediumFP/mediumSum/eccSum/crcSum are left zero and MFLAG_DATA_MD5 is NOT
 * set: dvdisaster only compares/prints those when that flag is present
 * (rs03-verify.c), and the fingerprint match for augmented images is
 * compiled out (#if 0 in rs03-recognize.c valid_header).  selfCRC covers
 * exactly the bytes we write, so any consistent values pass.
 */
static void write_ecc_header(unsigned char *hdr, const rs03_layout *L,
                             unsigned int in_last)
{
    memset(hdr, 0, 4096);
    memcpy(hdr + OFF_COOKIE, RS03_COOKIE, RS03_COOKIE_LEN);
    memcpy(hdr + OFF_METHOD, "RS03", 4);
    /* methodFlags all zero: augmented image, no MFLAG_ECC_FILE, no DATA_MD5,
     * release flags 0 (regtest-equivalent -- not validated on read). */
    wr_u64le(hdr + OFF_SECTORS, L->data_sectors);   /* sectors[8] LE */
    wr_u32le(hdr + OFF_DATABYTES, (unsigned long) L->ndata);
    wr_u32le(hdr + OFF_ECCBYTES, (unsigned long) L->nroots);
    wr_u32le(hdr + 84, RS03_CREATOR_VERSION);
    wr_u32le(hdr + 88, RS03_NEEDED_VERSION);
    wr_u32le(hdr + 92, RS03_FINGERPRINT_SECTOR);    /* fpSector */
    wr_u32le(hdr + 96, RS03_SELFCRC_PLACEHOLDER);   /* selfCRC placeholder */
    wr_u32le(hdr + 116, in_last);                   /* inLast */
    wr_u64le(hdr + OFF_SECTORSPERLAYER, L->sectors_per_layer);
    wr_u64le(hdr + 128, (unsigned long) L->nroots * L->sectors_per_layer
                        + L->sectors_per_layer + 2);  /* sectorsAddedByEcc */

    /* selfCRC = Crc32 over the 4096-byte header with the placeholder in
     * the CRC field. */
    rs03_header_seal(hdr);
}

/*
 * dvdisaster padding sector for the data region (src/ds-marker.c
 * CreatePaddingSector, dsmVersion=1).  The exact bytes only need to be
 * self-consistent with the CRC we then store, but we match dvdisaster so
 * the augmented image is byte-comparable.  `fingerprint` may be NULL.
 */
static void create_padding_sector(unsigned char *out, unsigned long sector)
{
    char *buf = (char *) out;
    const char *hist =
        "dvdisaster padding sector       "
        "This is a padding sector needed for augmenting the image "
        "with error correction data.";
    const char *end_marker = "dvdisaster padding sector end marker";
    size_t end_len = strlen(end_marker);
    char num[32];
    size_t i;

    memset(buf, 0, RS03_SECTOR_SIZE);
    memcpy(buf, hist, strlen(hist));
    memcpy(buf + 2047 - end_len, end_marker, end_len);

    memcpy(buf + 0x100, "Padding sector marker version", 29);
    memcpy(buf + 0x120, "1.00", 4);
    memcpy(buf + 0x140, "Padding sector number", 21);
    /* decimal sector number at 0x160 */
    {
        unsigned long v = sector;
        int n = 0;
        char tmp[32];
        if (v == 0) {
            num[0] = '0';
            num[1] = '\0';
        } else {
            while (v > 0 && n < 31) {
                tmp[n++] = (char) ('0' + (int) (v % 10));
                v /= 10;
            }
            for (i = 0; i < (size_t) n; i++) {
                num[i] = tmp[n - 1 - i];
            }
            num[n] = '\0';
        }
    }
    memcpy(buf + 0x160, num, strlen(num));
    memcpy(buf + 0x180, "Medium fingerprint", 18);
    memcpy(buf + 0x1b0, "none", 4);               /* fingerprint not embedded */
    memcpy(buf + 0x1c0, "Medium fingerprint sector", 25);
    memcpy(buf + 0x1e0, "16", 2);
}

int rs03_augment(const unsigned char *data, size_t data_len,
                 unsigned int in_last,
                 unsigned char **out, size_t *out_len)
{
    rs03_layout L;
    unsigned long data_sectors;
    size_t need;
    unsigned char *img;
    unsigned char *bad;
    unsigned long pos, sec;
    int layer;
    long uncorr;
    rs03_io io;
    rs03_mem mem;

    /* ceil(data_len / 2048); a zero-length image is rejected. */
    data_sectors = (unsigned long) ((data_len + RS03_SECTOR_SIZE - 1)
                                    / RS03_SECTOR_SIZE);
    if (rs03_calc_layout(data_sectors, &L) != 0) {
        return -1;
    }
    if (in_last == 0) {
        in_last = RS03_SECTOR_SIZE;
    }

    need = (size_t) L.total_sectors * RS03_SECTOR_SIZE;
    if (need / RS03_SECTOR_SIZE != (size_t) L.total_sectors) {
        return -2;                   /* does not fit this address space */
    }
    img = (unsigned char *) calloc(need, 1);
    if (!img) {
        return -2;
    }

    /* Data region: copy the ISO, zero-padding the final partial sector. */
    memcpy(img, data, data_len);

    /* ECC header (2 sectors) at data_sectors. */
    write_ecc_header(img + (size_t) data_sectors * RS03_SECTOR_SIZE,
                     &L, in_last);

    /* Data-padding sectors: from data_sectors+2 up to firstCrcPos. */
    for (sec = data_sectors + 2; sec < L.first_crc_pos; sec++) {
        create_padding_sector(img + (size_t) sec * RS03_SECTOR_SIZE, sec);
    }

    /* CRC layer (chain-back ordering, matching rs03_verify): the CRC
     * of data-layer (layer, pos) is stored in CRC sector (pos-1)%spl. */
    for (layer = 0; layer < L.ndata - 1; layer++) {
        for (pos = 0; pos < L.sectors_per_layer; pos++) {
            unsigned long crc, crc_pos, crc_sec;
            sec = rs03_sector_index(&L, layer, pos);
            crc = rs03_crc32(img + (size_t) sec * RS03_SECTOR_SIZE,
                             RS03_SECTOR_SIZE);
            crc_pos = (pos + L.sectors_per_layer - 1) % L.sectors_per_layer;
            crc_sec = L.first_crc_pos + crc_pos;
            wr_u32le(img + (size_t) crc_sec * RS03_SECTOR_SIZE
                         + (size_t) layer * 4, crc);
        }
    }
    /* Then the CrcBlock of every CRC sector, as dvdisaster writes it
     * (prepare_crc_block), so a damaged CRC sector is recognised as such
     * by lcsas-ecc and by dvdisaster (#1066).  Its self-CRC covers the
     * slots, so it comes after them; the parity covers the CRC layer, so
     * it comes before the parity. */
    for (pos = 0; pos < L.sectors_per_layer; pos++) {
        rs03_crcblock_write(img + (size_t) (L.first_crc_pos + pos)
                                  * RS03_SECTOR_SIZE, &L, in_last);
    }

    /* Parity layers: flag every parity sector as an erasure and let the
     * conformant decoder solve them.  This computes exactly the parity
     * dvdisaster would, because rs03_fix uses dvdisaster's RS parameters
     * and interleaving. */
    bad = (unsigned char *) calloc(RS03_BITMAP_BYTES(L.total_sectors), 1);
    if (!bad) {
        free(img);
        return -2;
    }
    for (layer = L.ndata; layer < GF_FIELDMAX; layer++) {
        for (pos = 0; pos < L.sectors_per_layer; pos++) {
            rs03_set_bit(bad, rs03_sector_index(&L, layer, pos), 1);
        }
    }
    rs03_io_mem(&io, &mem, img, need);
    uncorr = rs03_fix(&io, &L, bad);
    free(bad);
    if (uncorr != 0) {
        free(img);
        return uncorr == -2 ? -2 : (uncorr > 0 ? (int) uncorr : -1);
    }

    *out = img;
    *out_len = need;
    return 0;
}
