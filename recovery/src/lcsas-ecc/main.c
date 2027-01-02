/*
 * main.c -- lcsas-ecc CLI: in-house dvdisaster RS03 verify/repair.
 *
 * Usage:
 *   lcsas-ecc info    <image>            print RS03 geometry
 *   lcsas-ecc verify  <image> [--map M]  scan CRC layer, report damage
 *   lcsas-ecc fix     <image> [--map M] [--out F]
 *                                        erasure-repair (in place or to F)
 *   lcsas-ecc augment <image> [--out F]  write RS03-augmented full-medium
 *                                        image (encode; in place or to F)
 *
 * --map M is the mapfile GNU ddrescue wrote while imaging the disc
 * (#1067): the sectors it could not read become erasures, which cost one
 * parity root each where an unknown error costs two.  Advanced and
 * optional; the restore scripts do not use it.
 *
 * Exit codes:
 *   0  success (verify: no damage; fix: fully repaired)
 *   1  damage found (verify) / damage remains (fix: every position it
 *      could repair and check is written, the rest are left as they
 *      were; when there is none, nothing is written)
 *   2  no RS03 ECC header / not an augmented image
 *   3  usage / I/O error; fix: also a repaired copy that does not
 *      verify where it was repaired (nothing is written)
 *
 * The repaired image replaces the input by default so that the recovery
 * scripts can simply re-mount and re-extract.  --out writes a repaired
 * copy and leaves the input untouched.  Either way the new image is
 * written to "<target>.part", flushed to disk, and only then renamed
 * over the target (#1071): a full disk or an I/O error part-way leaves
 * the original image -- perhaps the heir's only readable copy of the
 * disc -- exactly as it was.  So does a run stopped with Ctrl-C, which
 * leaves the .part file: it can be deleted.
 *
 * verify and fix say on stderr how far they have got, at most every ten
 * seconds (#1219).
 *
 * Damage past the parity at some codeword positions does not stop the
 * repair of the others (#1188).  fix writes a position only when its
 * codeword decodes and CRC-32s the decode did not produce confirm it
 * (rs03.c, "repair"); a position it cannot confirm is left as the image
 * held it.  A repaired CRC sector can show that a position left alone
 * has less damage than it seemed, so fix looks again and goes on until
 * a round repairs nothing (#1354).  So a part-repaired image holds
 * every byte of the input that the repair did not confirm as wrong, and
 * replaces the input like a full repair does; fix then says how many
 * sectors it repaired and how many are still damaged, and exits 1.
 *
 * verify and fix stream the image (#1067): a BD image is tens of GB,
 * far more than memory, and past 2 GiB a `long` file offset (Windows,
 * armv7) no longer reaches it.  Offsets are 64-bit on every target
 * (fseeko with _FILE_OFFSET_BITS=64, _fseeki64 on Windows).  augment
 * still builds the image in memory: it runs on the owner's computer,
 * off the restore path.
 *
 * C89; self-contained (stdio/stdlib/string plus fsync/rename).  Built
 * and cross-built exactly like lcsas-shares.
 */
#ifndef _WIN32
/* The recovery Makefile passes both; a bare `cc -std=c89` build still
 * needs fseeko/fsync declared and a 64-bit off_t. */
#  ifndef _POSIX_C_SOURCE
#    define _POSIX_C_SOURCE 200809L
#  endif
#  ifndef _FILE_OFFSET_BITS
#    define _FILE_OFFSET_BITS 64
#  endif
#endif
#ifdef _WIN32
#  define WIN32_LEAN_AND_MEAN
#  include <windows.h>
#  include <io.h>
#else
#  include <fcntl.h>
#  include <unistd.h>
#endif

#include "rs03.h"
#include "gf256.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* ---- progress (#1219) ----------------------------------------------- */

#define STAGE_COPY  0            /* copy_image; the rest: RS03_STAGE_* */
#define TICK_SECONDS 10

/* A line on stderr at most every TICK_SECONDS, so a run of hours does
 * not look hung; a stage that takes less prints nothing. */
static void tick(int stage, unsigned long done, unsigned long total)
{
    static const char *const names[] = {
        "making the repaired copy", "checking",
        "checking the damaged places", "repairing"
    };
    static time_t last;
    static int said;
    time_t now = time(NULL);

    if (done == 0) {
        last = now;
        said = 0;
        return;
    }
    if (difftime(now, last) < TICK_SECONDS && !(said && done >= total)) {
        return;
    }
    fprintf(stderr, "lcsas-ecc: %s: %d %%\n", names[stage],
            total ? (int) (100.0 * (double) done / (double) total) : 100);
    fflush(stderr);
    last = now;
    said = 1;
}

/* ---- 64-bit file I/O ------------------------------------------------ */

static int seek64(FILE *f, rs03_off off, int whence)
{
#ifdef _WIN32
    return _fseeki64(f, off, whence);
#else
    return fseeko(f, off, whence);
#endif
}

static rs03_off tell64(FILE *f)
{
#ifdef _WIN32
    return _ftelli64(f);
#else
    return ftello(f);
#endif
}

static int file_read(void *ctx, unsigned long first, unsigned long count,
                     unsigned char *buf)
{
    FILE *f = (FILE *) ctx;
    if (seek64(f, rs03_sector_offset(first), SEEK_SET) != 0) {
        return -1;
    }
    return fread(buf, RS03_SECTOR_SIZE, count, f) == count ? 0 : -1;
}

static int file_write(void *ctx, unsigned long first, unsigned long count,
                      const unsigned char *buf)
{
    FILE *f = (FILE *) ctx;
    if (seek64(f, rs03_sector_offset(first), SEEK_SET) != 0) {
        return -1;
    }
    return fwrite(buf, RS03_SECTOR_SIZE, count, f) == count ? 0 : -1;
}

/* Open `path` as an rs03_io; *size gets its length in bytes. */
static FILE *open_image(const char *path, rs03_io *io, rs03_off *size)
{
    FILE *f = fopen(path, "rb");
    rs03_off sz, nsec;

    if (!f) {
        fprintf(stderr, "lcsas-ecc: cannot open %s\n", path);
        return NULL;
    }
    if (seek64(f, 0, SEEK_END) != 0 || (sz = tell64(f)) < 0
        || seek64(f, 0, SEEK_SET) != 0) {
        fprintf(stderr, "lcsas-ecc: cannot size %s\n", path);
        fclose(f);
        return NULL;
    }
    nsec = sz / RS03_SECTOR_SIZE;
    io->ctx = f;
    /* No medium has 2^32 sectors (8 TiB); past that is all the same. */
    io->nsec = nsec > (rs03_off) 0xffffffffUL
             ? 0xffffffffUL : (unsigned long) nsec;
    io->read = file_read;
    io->write = file_write;
    *size = sz;
    return f;
}

/* ---- safe replace: <target>.part, flush, sync, rename (#1071) ------- */

static char *part_name(const char *target)
{
    size_t n = strlen(target);
    char *p = (char *) malloc(n + 6);
    if (p) {
        memcpy(p, target, n);
        memcpy(p + n, ".part", 6);
    }
    return p;
}

/* fflush, then push the file to the disk, then close.  0 on success. */
static int sync_close(FILE *f)
{
    int rc = 0;
    if (fflush(f) != 0) {
        rc = -1;
    }
#ifdef _WIN32
    if (rc == 0 && _commit(_fileno(f)) != 0) {
        rc = -1;
    }
#else
    if (rc == 0 && fsync(fileno(f)) != 0) {
        rc = -1;
    }
#endif
    if (fclose(f) != 0) {
        rc = -1;
    }
    return rc;
}

/* Rename `part` over `target` (which may exist).  0 on success. */
static int replace_file(const char *part, const char *target)
{
#ifdef _WIN32
    /* rename() will not replace an existing file on Windows. */
    return MoveFileExA(part, target,
                       MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)
           ? 0 : -1;
#else
    const char *slash;
    char *dir;
    int fd;
    if (rename(part, target) != 0) {
        return -1;
    }
    /* Best effort: make the rename itself durable. */
    slash = strrchr(target, '/');
    if (!slash) {
        dir = (char *) malloc(2);
        if (dir) {
            memcpy(dir, ".", 2);
        }
    } else {
        size_t n = slash == target ? 1 : (size_t) (slash - target);
        dir = (char *) malloc(n + 1);
        if (dir) {
            memcpy(dir, target, n);
            dir[n] = '\0';
        }
    }
    if (dir) {
        fd = open(dir, O_RDONLY);
        if (fd >= 0) {
            (void) fsync(fd);
            (void) close(fd);
        }
        free(dir);
    }
    return 0;
#endif
}

/* A failed write: drop the half-written copy, say the target is as it
 * was.  Always returns 3. */
static int write_failed(FILE *pf, const char *part, const char *target)
{
    if (pf) {
        fclose(pf);
    }
    remove(part);
    fprintf(stderr, "lcsas-ecc: could not write %s; %s is unchanged\n",
            part, target);
    return 3;
}

/* ---- commands ------------------------------------------------------- */

static void print_info(const rs03_layout *L)
{
    printf("RS03 augmented image\n");
    printf("  data sectors      : %lu\n", L->data_sectors);
    printf("  ndata             : %d\n", L->ndata);
    printf("  nroots            : %d\n", L->nroots);
    printf("  sectors per layer : %lu\n", L->sectors_per_layer);
    printf("  total sectors     : %lu\n", L->total_sectors);
    printf("  ecc header pos    : %lu\n", L->ecc_header_pos);
    printf("  first CRC sector  : %lu\n", L->first_crc_pos);
    printf("  first ECC sector  : %lu\n", L->first_ecc_pos);
    printf("  redundancy        : %.1f%%\n",
           100.0 * (double) L->nroots / (double) L->ndata);
}

/*
 * Read the ddrescue mapfile `path` into a bitmap of the medium's
 * `total` sectors.  Returns it (caller frees), or NULL with a message
 * (exit 3: a map that is not exactly a ddrescue mapfile is refused, not
 * partly used).
 */
static unsigned char *read_map(const char *path, unsigned long total)
{
    char err[RS03_MAP_ERR_MAX];
    unsigned char *map;
    long n;
    FILE *f = fopen(path, "rb");

    if (!f) {
        fprintf(stderr, "lcsas-ecc: cannot open the map %s\n", path);
        return NULL;
    }
    map = (unsigned char *) malloc(RS03_BITMAP_BYTES(total));
    if (!map) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        fclose(f);
        return NULL;
    }
    n = rs03_map_read(f, total, map, err);
    fclose(f);
    if (n < 0) {
        fprintf(stderr, "lcsas-ecc: %s is not a ddrescue mapfile we can "
                "use: %s\n", path, err);
        free(map);
        return NULL;
    }
    fprintf(stderr, "lcsas-ecc: map %s: %ld unreadable sector(s), "
            "treated as erasures\n", path, n);
    return map;
}

/* Open + parse.  Returns the open FILE, or NULL with *rc set (2/3). */
static FILE *open_parsed(const char *path, rs03_io *io, rs03_layout *L,
                         int *rc)
{
    rs03_off size;
    FILE *f = open_image(path, io, &size);
    int prc;
    if (!f) {
        *rc = 3;
        return NULL;
    }
    prc = rs03_parse(io, L);
    if (prc == -2) {
        fprintf(stderr, "lcsas-ecc: cannot read %s\n", path);
        fclose(f);
        *rc = 3;
        return NULL;
    }
    if (prc != 0) {
        fprintf(stderr, "lcsas-ecc: no RS03 ECC header in %s\n", path);
        fclose(f);
        *rc = 2;
        return NULL;
    }
    if (L->source != RS03_SRC_HEADER) {
        /* #1070: the header failed its self-CRC.  Its sector then fails
         * its data CRC too, so verify counts it and fix rewrites it.
         * #1121: with no CrcBlock either, the layout is computed. */
        fprintf(stderr,
                "lcsas-ecc: the RS03 header in %s is damaged; using the "
                "layout %s\n", path,
                L->source == RS03_SRC_CRCBLOCK
                    ? "recorded in its CRC blocks"
                    : L->source == RS03_SRC_PARITY
                    ? "its parity confirms"
                    : "computed from its ISO volume size and medium size, "
                      "which its parity confirms");
    }
    return f;
}

static int cmd_info(const char *path)
{
    rs03_io io;
    rs03_layout L;
    int rc = 0;
    FILE *f = open_parsed(path, &io, &L, &rc);
    if (!f) {
        return rc;
    }
    print_info(&L);
    fclose(f);
    return 0;
}

/* Set bits of `bm` in [lo, hi). */
static unsigned long count_range(const unsigned char *bm, unsigned long lo,
                                 unsigned long hi)
{
    unsigned long s, n = 0;
    for (s = lo; s < hi; s++) {
        n += (unsigned long) rs03_bit(bm, s);
    }
    return n;
}

static int cmd_verify(const char *path, const char *mapfile)
{
    rs03_io io;
    rs03_layout L;
    unsigned char *bad, *map = NULL;
    long ndamaged;
    int rc = 0;
    FILE *f = open_parsed(path, &io, &L, &rc);

    if (!f) {
        return rc;
    }
    if (mapfile && !(map = read_map(mapfile, L.total_sectors))) {
        fclose(f);
        return 3;
    }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!bad) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        free(map);
        fclose(f);
        return 3;
    }
    ndamaged = rs03_verify_map(&io, &L, map, bad);
    free(map);
    fclose(f);
    if (ndamaged == -2) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        free(bad);
        return 3;
    }
    if (ndamaged < 0) {
        fprintf(stderr, "lcsas-ecc: structural error verifying %s\n", path);
        free(bad);
        return 3;
    }
    if (ndamaged == 0) {
        printf("OK: %s -- no damaged sectors\n", path);
        free(bad);
        return 0;
    }
    /* #1189: say which kind; the data sectors hold the files. */
    printf("DAMAGE: %s -- %ld damaged sector(s): %lu data, %lu CRC, "
           "%lu parity; run 'lcsas-ecc fix %s' to repair\n", path,
           ndamaged, count_range(bad, 0, L.first_crc_pos),
           count_range(bad, L.first_crc_pos, L.first_ecc_pos),
           count_range(bad, L.first_ecc_pos, L.total_sectors), path);
    free(bad);
    return 1;
}

/* Copy sectors [0, total) of `src` to `dst`, zero past src's end. */
static int copy_image(rs03_io *src, FILE *dst, unsigned long total)
{
    enum { BATCH = 64 };
    unsigned char *buf = (unsigned char *) malloc(
        (size_t) BATCH * RS03_SECTOR_SIZE);
    unsigned long s, n, avail;

    if (!buf) {
        return -1;
    }
    for (s = 0; s < total; s += n) {
        tick(STAGE_COPY, s, total);
        n = total - s < BATCH ? total - s : BATCH;
        avail = 0;
        if (s < src->nsec) {
            avail = src->nsec - s < n ? src->nsec - s : n;
            if (src->read(src->ctx, s, avail, buf) != 0) {
                free(buf);
                return -1;
            }
        }
        if (avail < n) {
            memset(buf + (size_t) avail * RS03_SECTOR_SIZE, 0,
                   (size_t) (n - avail) * RS03_SECTOR_SIZE);
        }
        if (fwrite(buf, RS03_SECTOR_SIZE, n, dst) != n) {
            free(buf);
            return -1;
        }
    }
    tick(STAGE_COPY, total, total);
    free(buf);
    return 0;
}

/* Why fix left positions as they were (#1188), on stderr. */
static void print_failed(const rs03_repair_report *rep)
{
    unsigned long over = rep->failed - rep->refuted - rep->unchecked;
    const char *sep = "";
    fprintf(stderr, "lcsas-ecc: at %lu of %lu damaged codeword position(s) "
            "nothing was repaired (", rep->failed, rep->positions);
    if (over > 0) {
        fprintf(stderr, "at %lu the damage is more than the RS03 parity "
                "there can repair", over);
        sep = "; ";
    }
    if (rep->unchecked > 0) {
        fprintf(stderr, "%sat %lu the repair could not be checked: a CRC "
                "sector it needs is damaged too", sep, rep->unchecked);
        sep = "; ";
    }
    if (rep->refuted > 0) {
        fprintf(stderr, "%sat %lu the parity decoded to data the CRCs on "
                "the disc refute", sep, rep->refuted);
    }
    fprintf(stderr, ").  A position is written only when every data "
            "sector rebuilt there matches its CRC-32 on the disc and its "
            "CRC sector passes its own check.\n");
}

static int cmd_fix(const char *path, const char *out, const char *mapfile)
{
    rs03_io io, pio;
    rs03_layout L;
    rs03_repair_report rep;
    unsigned char *bad, *failed, *map = NULL;
    long ndamaged, recheck = 0;
    unsigned long s, stray = 0, positions = 0, repaired = 0;
    const char *target = out ? out : path;
    char *part;
    FILE *f, *pf;
    int rc = 0;

    f = open_parsed(path, &io, &L, &rc);
    if (!f) {
        return rc;
    }
    if (mapfile && !(map = read_map(mapfile, L.total_sectors))) {
        fclose(f);
        return 3;
    }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    failed = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.sectors_per_layer));
    part = part_name(target);
    if (!bad || !failed || !part) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        fclose(f);
        rc = 3;
        goto done;
    }
    ndamaged = rs03_verify_map(&io, &L, map, bad);
    if (ndamaged < 0) {
        if (ndamaged == -2) {
            fprintf(stderr, "lcsas-ecc: out of memory\n");
        } else {
            fprintf(stderr, "lcsas-ecc: structural error verifying %s\n",
                    path);
        }
        fclose(f);
        rc = 3;
        goto done;
    }
    if (ndamaged == 0) {
        printf("OK: %s -- no repair needed\n", path);
        fclose(f);
        goto done;
    }

    /* Work on a full-medium copy: a short/truncated image is
     * zero-extended to total_sectors (the missing tail is all erasures
     * already flagged by verify). */
    pf = fopen(part, "wb+");
    if (!pf) {
        fclose(f);
        rc = write_failed(NULL, part, target);
        goto done;
    }
    if (copy_image(&io, pf, L.total_sectors) != 0) {
        fclose(f);
        rc = write_failed(pf, part, target);
        goto done;
    }
    fclose(f);          /* Windows cannot replace a file that is open */

    pio.ctx = pf;
    pio.nsec = L.total_sectors;
    pio.read = file_read;
    pio.write = file_write;

    /* #1354: repair again for as long as it helps.  A CRC sector that
     * was repaired tells which of the data sectors it covers are
     * damaged, so the position after it, which had too many suspects,
     * may have few enough now.  Each round leaves fewer positions than
     * the one before, or is the last. */
    do {
        long left = rs03_repair(&pio, &L, bad, failed, &rep);
        if (left < 0) {
            if (left == -2) {
                fprintf(stderr, "lcsas-ecc: out of memory\n");
            } else {
                fprintf(stderr, "lcsas-ecc: structural error repairing %s\n",
                        path);
            }
            rc = write_failed(pf, part, target);
            goto done;
        }
        if (positions == 0) {
            positions = rep.positions;
        }
        repaired += rep.repaired;
        if (rep.failed > 0 && repaired == 0) {
            /* No position could be repaired: there is nothing to write. */
            fclose(pf);
            remove(part);
            printf("NOT REPAIRED: %s -- 0 sector(s) reconstructed, %ld still "
                   "damaged; %s is unchanged\n", path, ndamaged, path);
            print_failed(&rep);
            rc = 1;
            goto done;
        }
        if (repaired > 0 && rep.repaired == 0) {
            break;      /* nothing new: the last check still holds */
        }

        /* A consistency check, not a second proof: the repaired copy
         * must verify clean except at the positions the repair left
         * alone.  Each position written was confirmed by the CRCs
         * already (rs03_repair); this catches a write that went astray.
         * It cannot catch a wrong decode, which verify would see as a
         * valid codeword.  The map still tells which sectors were not
         * read at the positions left alone; elsewhere every sector is
         * good now. */
        for (s = 0; map && s < L.total_sectors; s++) {
            if (!rs03_bit(failed, s % L.sectors_per_layer)) {
                rs03_set_bit(map, s, 0);
            }
        }
        recheck = rs03_verify_map(&pio, &L, map, bad);
        if (recheck < 0) {
            rc = write_failed(pf, part, target);
            goto done;
        }
        for (s = 0; s < L.total_sectors; s++) {
            if (rs03_bit(bad, s)
                && !rs03_bit(failed, s % L.sectors_per_layer)) {
                stray++;
            }
        }
        if (stray > 0) {
            fprintf(stderr,
                    "lcsas-ecc: %s -- the repaired copy does not verify at "
                    "%lu sector(s) outside the positions it left alone; NOT "
                    "writing it, %s is unchanged\n",
                    path, stray, path);
            fclose(pf);
            remove(part);
            rc = 3;
            goto done;
        }
    } while (rep.failed > 0);

    if (sync_close(pf) != 0) {
        rc = write_failed(NULL, part, target);
        goto done;
    }
    if (replace_file(part, target) != 0) {
        /* The repair is on disk; keep it for the heir. */
        fprintf(stderr,
                "lcsas-ecc: cannot replace %s; it is unchanged, and the "
                "repaired image is %s\n", target, part);
        rc = 3;
        goto done;
    }
    if (rep.failed == 0) {
        printf("REPAIRED: %s -- %lu sector(s) reconstructed -> %s\n",
               path, repaired, target);
        goto done;
    }
    /* #1188: a part repair is kept, and said to be one. */
    printf("PARTLY REPAIRED: %s -- %lu sector(s) reconstructed, %ld still "
           "damaged -> %s\n", path, repaired, recheck, target);
    rep.positions = positions;
    print_failed(&rep);
    rc = 1;

done:
    free(bad);
    free(failed);
    free(part);
    free(map);
    return rc;
}

static int cmd_augment(const char *path, const char *out)
{
    unsigned char *data, *aug;
    size_t data_len, aug_len;
    unsigned int in_last;
    const char *target = out ? out : path;
    char *part;
    rs03_io io;
    rs03_off size;
    FILE *f, *pf;
    int rc;

    f = open_image(path, &io, &size);
    if (!f) {
        return 3;
    }
    if (size == 0) {
        fprintf(stderr, "lcsas-ecc: %s is empty, cannot augment\n", path);
        fclose(f);
        return 3;
    }
    data_len = (size_t) size;
    if ((rs03_off) data_len != size) {
        fprintf(stderr, "lcsas-ecc: out of memory augmenting %s\n", path);
        fclose(f);
        return 3;
    }
    data = (unsigned char *) malloc(data_len);
    if (!data) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        fclose(f);
        return 3;
    }
    if (fread(data, 1, data_len, f) != data_len) {
        fprintf(stderr, "lcsas-ecc: short read on %s\n", path);
        free(data);
        fclose(f);
        return 3;
    }
    fclose(f);

    /* Bytes in the last data sector (2048 if the image is whole sectors). */
    in_last = (unsigned int) (data_len % RS03_SECTOR_SIZE);
    if (in_last == 0) {
        in_last = RS03_SECTOR_SIZE;
    }

    rc = rs03_augment(data, data_len, in_last, &aug, &aug_len);
    free(data);
    if (rc == -2) {
        fprintf(stderr, "lcsas-ecc: out of memory augmenting %s\n", path);
        return 3;
    }
    if (rc != 0) {
        fprintf(stderr,
            "lcsas-ecc: cannot augment %s (image too large for the RS03 "
            "medium ladder, or internal encode error)\n", path);
        return 3;
    }

    part = part_name(target);
    if (!part) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        free(aug);
        return 3;
    }
    pf = fopen(part, "wb");
    if (!pf || fwrite(aug, 1, aug_len, pf) != aug_len) {
        free(aug);
        rc = write_failed(pf, part, target);
        free(part);
        return rc;
    }
    free(aug);
    if (sync_close(pf) != 0) {
        rc = write_failed(NULL, part, target);
        free(part);
        return rc;
    }
    if (replace_file(part, target) != 0) {
        remove(part);
        fprintf(stderr, "lcsas-ecc: cannot replace %s; it is unchanged\n",
                target);
        free(part);
        return 3;
    }
    free(part);
    printf("AUGMENTED: %s -- RS03 ECC written (%lu sectors total) -> %s\n",
           path, (unsigned long) (aug_len / RS03_SECTOR_SIZE), target);
    return 0;
}

static int usage(void)
{
    fprintf(stderr,
        "usage: lcsas-ecc info    <image>\n"
        "       lcsas-ecc verify  <image> [--map MAPFILE]\n"
        "       lcsas-ecc fix     <image> [--map MAPFILE] [--out FILE]\n"
        "       lcsas-ecc augment <image> [--out FILE]\n"
        "  --out FILE     write the result to FILE; <image> is left as it is\n"
        "  --map MAPFILE  the mapfile GNU ddrescue wrote while imaging the\n"
        "                 disc: the sectors it could not read are treated\n"
        "                 as erasures, so more of them can be repaired\n");
    return 3;
}

int main(int argc, char **argv)
{
    const char *out = NULL, *map = NULL;
    int i, info, verify, fix, augment;

    gf_init();

    if (argc < 3) {
        return usage();
    }
    info = strcmp(argv[1], "info") == 0;
    verify = strcmp(argv[1], "verify") == 0;
    fix = strcmp(argv[1], "fix") == 0;
    augment = strcmp(argv[1], "augment") == 0;
    if (!info && !verify && !fix && !augment) {
        fprintf(stderr, "lcsas-ecc: unknown command '%s'\n", argv[1]);
        return usage();
    }
    /* Options after the image, in any order, each at most once.  An
     * option the command does not take, or anything else, is refused
     * rather than ignored. */
    for (i = 3; i < argc; i++) {
        if (strcmp(argv[i], "--out") == 0 && (fix || augment) && !out
            && i + 1 < argc) {
            out = argv[++i];
        } else if (strcmp(argv[i], "--map") == 0 && (verify || fix) && !map
                   && i + 1 < argc) {
            map = argv[++i];
        } else {
            fprintf(stderr, "lcsas-ecc: %s: unexpected '%s'\n",
                    argv[1], argv[i]);
            return usage();
        }
    }

    if (info) {
        return cmd_info(argv[2]);
    }
    if (!augment) {
        rs03_set_progress(tick);
    }
    if (verify) {
        return cmd_verify(argv[2], map);
    }
    if (fix) {
        return cmd_fix(argv[2], out, map);
    }
    return cmd_augment(argv[2], out);
}
