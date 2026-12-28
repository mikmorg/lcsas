/*
 * rs03.h -- dvdisaster RS03 augmented-image layout, CRC verification,
 *           and Reed-Solomon erasure decoding.
 *
 * This is an independent, audited re-implementation of the read/repair
 * half of dvdisaster's RS03 codec, written against
 * docs/DVDISASTER_RS03_FORMAT.md (the definitive spec extracted from
 * the pinned dvdisaster 0.79.x source).  It does NOT depend on the
 * dvdisaster binary; it reads the parity bytes already burned on the
 * disc and spends them at restore time.
 *
 * The image is never held in memory (#1067): every pass streams it
 * through an rs03_io, a pair of sector read/write callbacks, a few
 * codeword positions at a time.  The CLI (main.c) backs rs03_io with a
 * file and 64-bit offsets; the tests, the fixture generator, the fuzz
 * harness and the augment encoder back it with a memory buffer
 * (rs03_io_mem).
 *
 * C89; depends only on gf256 and the standard library.
 */
#ifndef LCSAS_ECC_RS03_H
#define LCSAS_ECC_RS03_H

#include <stddef.h>
#include <stdio.h>

#ifdef _WIN32
typedef long long rs03_off;      /* _fseeki64 takes an __int64 */
#else
#include <sys/types.h>
typedef off_t rs03_off;
#endif
/* Refuse to compile with a 32-bit file offset: build with
 * -D_FILE_OFFSET_BITS=64 (the recovery Makefile does). */
typedef char rs03_off_must_be_64_bit[sizeof(rs03_off) >= 8 ? 1 : -1];

#define RS03_SECTOR_SIZE 2048
#define RS03_COOKIE      "*dvdisaster*"   /* 12 bytes, NOT NUL-terminated */
#define RS03_COOKIE_LEN  12
#define RS03_HEADER_BYTES 4096            /* the EccHeader spans 2 sectors */

/*
 * The largest sectors_per_layer any medium on dvdisaster's ladder gives
 * (quad-layer BDXL, 60403712 sectors / 255).  rs03_parse refuses a
 * header that claims more (#1070): the bound keeps 255 * spl, and every
 * sector index, inside 32 bits on every target.
 */
#define RS03_MAX_SPL     236877UL

/* Bytes of a bitmap holding one bit per sector for n sectors. */
#define RS03_BITMAP_BYTES(n) (((size_t) (n) + 7) / 8)

/*
 * Parsed + derived RS03 geometry for an augmented image.  All sector
 * counts are absolute image-sector indices.  Field names mirror the
 * spec (DVDISASTER_RS03_FORMAT.md sec 4.1).
 */
typedef struct {
    /* From the ECC header. */
    unsigned long data_sectors;     /* original ISO data sectors (= header pos) */
    int           ndata;            /* data symbols per codeword (incl CRC layer) */
    int           nroots;           /* parity symbols per codeword; ndata+nroots=255 */
    unsigned long sectors_per_layer;

    /* Derived. */
    unsigned long total_sectors;    /* 255 * sectors_per_layer */
    unsigned long ecc_header_pos;   /* = data_sectors */
    unsigned long first_crc_pos;    /* (ndata-1) * sectors_per_layer */
    unsigned long first_ecc_pos;    /* first_crc_pos + sectors_per_layer */

    /* Where rs03_parse got the geometry (RS03_SRC_*). */
    int           source;
} rs03_layout;

/*
 * rs03_layout.source.  The ECC header carries a self-CRC; a header that
 * fails it is never trusted as it stands (#1070).  RS03 keeps no second
 * copy of the header: the redundant copies of the geometry are the
 * CrcBlocks at the end of every CRC sector, which is where dvdisaster
 * itself rebuilds a damaged header from (rs03-recognize.c).
 */
#define RS03_SRC_HEADER   0   /* the header, its self-CRC good */
#define RS03_SRC_CRCBLOCK 1   /* header damaged; rebuilt from the CrcBlocks */
#define RS03_SRC_PARITY   2   /* header damaged, its geometry fields
                               * confirmed by the Reed-Solomon parity
                               * (an image with no CrcBlocks) */
#define RS03_SRC_LAYOUT   3   /* header gone, no CrcBlock: the layout
                               * computed from the ISO volume size and
                               * the medium size, as dvdisaster does,
                               * confirmed by the parity (#1121) */

/*
 * Sector I/O.  `nsec` is the number of whole sectors the image holds; a
 * sector at or past it is missing (an erasure).  read() and write()
 * move `count` consecutive sectors starting at `first`; they return 0
 * on success, non-zero on an I/O error.  read() is only called for
 * sectors below nsec; write() may extend the image.
 */
typedef struct rs03_io {
    void *ctx;
    unsigned long nsec;
    int (*read)(void *ctx, unsigned long first, unsigned long count,
                unsigned char *buf);
    int (*write)(void *ctx, unsigned long first, unsigned long count,
                 const unsigned char *buf);
} rs03_io;

/* Memory backend: `buf` holds `len` bytes; writes past len fail. */
typedef struct {
    unsigned char *buf;
    size_t len;
} rs03_mem;

void rs03_io_mem(rs03_io *io, rs03_mem *m, unsigned char *buf, size_t len);

/*
 * Byte offset of `sector` as a 64-bit file offset (sector * 2048).  An
 * augmented BD image is far past 4 GiB, and `long` and `size_t` are 32
 * bits on armv7 and `long` is 32 bits on Windows, so every file offset
 * goes through this (#1067).
 */
rs03_off rs03_sector_offset(unsigned long sector);

/*
 * #1219: how far verify and repair have got; on a full disc they run for
 * hours.  `fn` is called at the start of each piece of the work and at
 * its end, with done growing to total: once through for each stage of a
 * run (RS03_STAGE_DAMAGE after RS03_STAGE_CHECK).  NULL, the start
 * state: nothing is called.  For the whole program; not for threads.
 */
enum { RS03_STAGE_CHECK = 1,    /* verify: every sector is read */
       RS03_STAGE_DAMAGE = 2,   /* verify: the places a CRC sector lost */
       RS03_STAGE_REPAIR = 3 }; /* the repair's first pass */
typedef void (*rs03_progress)(int stage, unsigned long done,
                              unsigned long total);
void rs03_set_progress(rs03_progress fn);

/* Bit i of a sector bitmap. */
int  rs03_bit(const unsigned char *bm, unsigned long i);
void rs03_set_bit(unsigned char *bm, unsigned long i, int v);

/*
 * Map a (layer, position) pair to an absolute image sector index.
 * Implements RS03SectorIndex (spec sec 4.2).  `layer` is 0..254.
 */
unsigned long rs03_sector_index(const rs03_layout *L,
                                int layer, unsigned long pos);

/*
 * Locate the RS03 geometry and fill *out.  Looks first right after the
 * ISO volume (the volume size in the primary volume descriptor, where
 * dvdisaster puts the header), then scans every sector.  A header is
 * taken as it stands only when its self-CRC is good (out->source
 * RS03_SRC_HEADER).  Otherwise the geometry comes from a CrcBlock whose
 * own sector lies in the CRC layer it describes, confirmed by a second
 * CrcBlock or by the parity (RS03_SRC_CRCBLOCK), or from the damaged
 * header's fields once the parity confirms them (RS03_SRC_PARITY, for
 * images that carry no CrcBlocks).  Failing all of these -- the header
 * zeroed outright and no CrcBlock left -- the layout dvdisaster would
 * compute from the volume size and the medium size (the ladder medium
 * the image is shorter than, or the image size / 255 and one either
 * side) is taken once the parity confirms it (RS03_SRC_LAYOUT, #1121);
 * a layout the parity does not confirm is refused, never guessed.  The
 * damaged header sector then fails its own data CRC, so verify flags
 * it and fix rewrites it.
 * Returns 0 on success, -1 if no RS03 geometry can be established, -2
 * on an I/O error or when out of memory.
 */
int rs03_parse(rs03_io *io, rs03_layout *out);

/*
 * The 4096-byte EccHeader at `hdr`: rs03_header_valid returns 1 if it
 * carries the cookie, the "RS03" method and a good self-CRC (Crc32 over
 * the 4096 bytes with dvdisaster's placeholder in the selfCRC field,
 * rs03-recognize.c valid_header).  rs03_header_seal computes and
 * stores that self-CRC over the bytes already there.
 */
int  rs03_header_valid(const unsigned char *hdr);
void rs03_header_seal(unsigned char *hdr);

/*
 * dvdisaster-compatible CRC-32 (src/crc32.c Crc32): reflected CRC-32 with
 * polynomial 0xEDB88320, init 0xffffffff, and NO final inversion (returns
 * the raw running register, unlike the conventional zlib CRC-32 which XORs
 * 0xffffffff at the end).  Exposed for unit tests; rs03_verify uses it
 * internally.  A 2048-byte zero sector hashes to 0x0E174561.
 */
unsigned long rs03_crc32(const unsigned char *data, size_t len);

/*
 * The CrcBlock dvdisaster lays over the end of every CRC sector (uint32
 * slot 256 on, src/dvdisaster.h struct _CrcBlock): the cookie, method,
 * geometry, and a self-CRC over the whole 2048-byte sector.
 * rs03_crcblock_valid returns 1 if `sec` carries a CrcBlock that passes
 * its self-check.  rs03_crcblock_write writes one into `sec` (whose data
 * CRC slots must already be filled: the self-CRC covers them).
 */
int  rs03_crcblock_valid(const unsigned char *sec);
void rs03_crcblock_write(unsigned char *sec, const rs03_layout *L,
                         unsigned int in_last);
/* Recompute the self-CRC of the CrcBlock already in `sec`. */
void rs03_crcblock_seal(unsigned char *sec);

/*
 * Verify the image.  `bad` must hold RS03_BITMAP_BYTES(total_sectors)
 * bytes; on return bit s is set for each sector found damaged:
 *
 *   - a data sector whose CRC mismatches a trusted CRC sector, or that
 *     is past the end of the image;
 *   - a CRC sector that fails its CrcBlock self-check (or, in an image
 *     with no CrcBlocks, whose stored CRCs mismatch most of the data
 *     sectors they cover), or that is past the end of the image (#1066).
 *     The data sectors such a CRC sector covers are unverified, not
 *     damaged: they are confirmed through the Reed-Solomon syndromes of
 *     their codeword, and only a sector the decoder must change is
 *     marked (a parity sector it must change is marked too).  The
 *     syndromes are believed only with two roots spare over the
 *     erasures; with fewer, every data sector the CRC sector covered
 *     stays marked;
 *   - a parity sector past the end of the image, or all zeros: dd and
 *     ddrescue zero-fill a sector the drive could not read, and no CRC
 *     covers parity (#1189).  A data sector a damaged CRC sector
 *     vouched for that is all zeros is an erasure too, when the
 *     syndromes cannot place the damage without it; it is marked only
 *     if the decoder rebuilds it differently.
 *
 * Returns the number of damaged sectors, -1 on an I/O error, -2 when
 * out of memory.
 */
long rs03_verify(rs03_io *io, const rs03_layout *L, unsigned char *bad);

/*
 * rs03_verify with a read-error map (#1067): `map` (RS03_BITMAP_BYTES(
 * total_sectors), or NULL for none) has bit s set for each sector the
 * drive could not read.  Such a sector is an erasure -- one root to
 * rebuild where an unknown error costs two -- unless a check of its own
 * vouches for it: a data sector whose CRC matches a trusted CRC sector,
 * or a CRC sector whose CrcBlock passes, is good whatever the map says.
 * The gain is in the sectors nothing else checks: the parity sectors,
 * and the data a damaged CRC sector vouched for.
 */
long rs03_verify_map(rs03_io *io, const rs03_layout *L,
                     const unsigned char *map, unsigned char *bad);

/*
 * Read a GNU ddrescue mapfile (#1067) from `f` into `map` (bit s set
 * for sector s of `total_sectors`; cleared first).  Every sector that
 * overlaps a block not marked finished ('+') -- non-tried '?',
 * non-trimmed '*', non-scraped '/', bad-sector '-' -- is unreadable.
 * Blocks past the medium are ignored.
 *
 * The format is parsed strictly (ddrescue manual, "Mapfile
 * structure"): '#' at the start of a line or after whitespace starts a
 * comment; the first other line is the status line (position, status
 * among ?*%/-FG+, and the pass, a positive decimal integer, which
 * ddrescue before 1.21 did not write); every later line is a block
 * (position, size, status).  Numbers are C integer constants (decimal,
 * 0x hex, 0 octal) within a 63-bit file offset.  Blocks must start at 0
 * and be contiguous.  Anything else is refused, never partly used.
 *
 * Returns the number of unreadable sectors within the medium (>= 0),
 * -1 for a malformed map (a reason, with the line number, in `err`),
 * -2 when `f` cannot be read.
 */
#define RS03_MAP_ERR_MAX 160
long rs03_map_read(FILE *f, unsigned long total_sectors, unsigned char *map,
                   char err[RS03_MAP_ERR_MAX]);

/*
 * Compute the RS03 augmented-image layout for a plain data image of
 * `data_sectors` 2048-byte sectors, choosing the smallest fitting medium
 * from dvdisaster's ladder (CD -> DVD -> DVD9 -> BD25 -> BD50 -> BDXL) such
 * that the codec yields >= 8 parity roots.  This is a faithful port of
 * dvdisaster's CalcRS03Layout (ECC_IMAGE target, src/rs03-common.c) and is
 * the layout the encoder pads to so real dvdisaster recognises the result.
 *
 * Fills *out (ndata, nroots, sectors_per_layer, and all derived positions).
 * Returns 0 on success, -1 if `data_sectors` is 0 or exceeds the largest
 * medium (would yield < 8 roots even on a quad-layer BDXL).
 */
int rs03_calc_layout(unsigned long data_sectors, rs03_layout *out);

/*
 * Encode an RS03-augmented image (the "augment" / burn side).
 *
 * `data` is the plain data image (an ISO) of `data_len` bytes; `in_last`
 * is the number of valid bytes in its final 2048-byte sector (2048 when
 * the image is a whole number of sectors).  On success *out points to a
 * freshly malloc'd full-medium image of *out_len bytes (caller frees) that
 * contains: the data sectors (zero-padded to a sector boundary), the RS03
 * ECC header at sector data_sectors (byte-for-byte what dvdisaster writes,
 * so `dvdisaster -t` recognises it), data padding, the CRC layer (with a
 * CrcBlock in every CRC sector), and the Reed-Solomon parity layers.  The
 * output is bidirectionally conformant: both real dvdisaster and
 * rs03_verify/rs03_fix accept and repair it.
 *
 * Returns 0 on success; -1 on a layout/size error; -2 on out-of-memory; a
 * positive count if the internal parity solve left codewords uncorrected
 * (should never happen for a well-formed full medium -- treated as error).
 *
 * gf_init() must have been called first.
 */
int rs03_augment(const unsigned char *data, size_t data_len,
                 unsigned int in_last,
                 unsigned char **out, size_t *out_len);

/*
 * Repair the image in place through `io`, which must be writable and
 * cover the full medium (sectors 0 .. total_sectors-1; the caller
 * zero-extends a short image first).  `bad` is the erasure bitmap from
 * rs03_verify.  Each codeword is decoded with the flagged sectors as
 * erasures; the decoder also corrects unflagged errors within capacity,
 * and every sector it changes is written back.
 *
 * Returns 0 if every codeword was fully corrected, a positive count of
 * codeword positions it could not correct (more erasures than nroots,
 * or a decode failure at any byte of the position: such a position is
 * not written, and every other position still is), -1 on an I/O error,
 * -2 when out of memory.
 *
 * rs03_fix trusts the decoder: the encoders use it to solve the parity
 * of data they just wrote.  A damaged image is repaired with
 * rs03_repair.
 */
long rs03_fix(rs03_io *io, const rs03_layout *L, const unsigned char *bad);

/* What rs03_repair did (#1188). */
typedef struct {
    unsigned long positions;  /* codeword positions with a flagged sector */
    unsigned long failed;     /* of them, left as the image held them */
    unsigned long refuted;    /* of the failed, decoded to a codeword the
                               * CRCs on the disc refute */
    unsigned long unchecked;  /* of the failed, decoded but not checkable:
                               * the CRC sector that vouches for them is
                               * lost, and could not be rebuilt */
    unsigned long repaired;   /* sectors the repair changed, all at
                               * positions confirmed as below */
    unsigned long left;       /* flagged sectors at the failed positions */
} rs03_repair_report;

/*
 * rs03_fix for a damaged image (#1188).  A position is written back only
 * when its codeword decodes AND the result is confirmed by checks the
 * decode did not produce: every data sector matches its CRC-32 in the
 * CRC sector of the position before, which must be trusted (repaired
 * in this run, or with a valid CrcBlock; in an image with none, found
 * good by verify), and the rebuilt CRC sector is right (a valid
 * CrcBlock; in an image with none, zeros past slots that match the
 * data of the next position).  Together these confirm ndata layers of
 * the codeword, which fixes it (rs03.c, "repair").  A position that
 * fails is left exactly as the image holds it; every other position is
 * still repaired, so one position past its parity does not cost the
 * rest.
 *
 * `failed` (RS03_BITMAP_BYTES(sectors_per_layer) bytes, or NULL) gets
 * bit p set for each position left unrepaired; `rep` (or NULL) gets the
 * counts.  Returns the number of positions left unrepaired (>= 0), -1
 * on an I/O error, -2 when out of memory.
 */
long rs03_repair(rs03_io *io, const rs03_layout *L, const unsigned char *bad,
                 unsigned char *failed, rs03_repair_report *rep);

#endif /* LCSAS_ECC_RS03_H */
