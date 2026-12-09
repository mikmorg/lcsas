/*
 * main.c -- lcsas-ecc CLI: in-house dvdisaster RS03 verify/repair.
 *
 * Usage:
 *   lcsas-ecc info    <image>            print RS03 geometry
 *   lcsas-ecc verify  <image>            scan CRC layer, report damage
 *   lcsas-ecc fix     <image> [--out F]  erasure-repair (in place or to F)
 *   lcsas-ecc augment <image> [--out F]  write RS03-augmented full-medium
 *                                        image (encode; in place or to F)
 *
 * Exit codes:
 *   0  success (verify: no damage; fix: fully repaired)
 *   1  damage found (verify) / uncorrectable codewords remain (fix)
 *   2  no RS03 ECC header / not an augmented image
 *   3  usage / I/O error
 *
 * The repaired image replaces the input by default so that the recovery
 * scripts can simply re-mount and re-extract.  --out writes a repaired
 * copy and leaves the input untouched.  Either way the new image is
 * written to "<target>.part", flushed to disk, and only then renamed
 * over the target (#1071): a full disk or an I/O error part-way leaves
 * the original image -- perhaps the heir's only readable copy of the
 * disc -- exactly as it was.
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
         * its data CRC too, so verify counts it and fix rewrites it. */
        fprintf(stderr,
                "lcsas-ecc: the RS03 header in %s is damaged; using the "
                "layout %s\n", path,
                L->source == RS03_SRC_CRCBLOCK
                    ? "recorded in its CRC blocks"
                    : "its parity confirms");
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

static int cmd_verify(const char *path)
{
    rs03_io io;
    rs03_layout L;
    unsigned char *bad;
    long ndamaged;
    int rc = 0;
    FILE *f = open_parsed(path, &io, &L, &rc);

    if (!f) {
        return rc;
    }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    if (!bad) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        fclose(f);
        return 3;
    }
    ndamaged = rs03_verify(&io, &L, bad);
    free(bad);
    fclose(f);
    if (ndamaged == -2) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        return 3;
    }
    if (ndamaged < 0) {
        fprintf(stderr, "lcsas-ecc: structural error verifying %s\n", path);
        return 3;
    }
    if (ndamaged == 0) {
        printf("OK: %s -- no damaged data sectors\n", path);
        return 0;
    }
    printf("DAMAGE: %s -- %ld damaged data sector(s); "
           "run 'lcsas-ecc fix %s' to repair\n", path, ndamaged, path);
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
    free(buf);
    return 0;
}

static int cmd_fix(const char *path, const char *out)
{
    rs03_io io, pio;
    rs03_layout L;
    unsigned char *bad;
    long ndamaged, uncorrectable, recheck;
    const char *target = out ? out : path;
    char *part;
    FILE *f, *pf;
    int rc = 0;

    f = open_parsed(path, &io, &L, &rc);
    if (!f) {
        return rc;
    }
    bad = (unsigned char *) malloc(RS03_BITMAP_BYTES(L.total_sectors));
    part = part_name(target);
    if (!bad || !part) {
        fprintf(stderr, "lcsas-ecc: out of memory\n");
        free(bad);
        free(part);
        fclose(f);
        return 3;
    }
    ndamaged = rs03_verify(&io, &L, bad);
    if (ndamaged < 0) {
        if (ndamaged == -2) {
            fprintf(stderr, "lcsas-ecc: out of memory\n");
        } else {
            fprintf(stderr, "lcsas-ecc: structural error verifying %s\n",
                    path);
        }
        free(bad);
        free(part);
        fclose(f);
        return 3;
    }
    if (ndamaged == 0) {
        printf("OK: %s -- no repair needed\n", path);
        free(bad);
        free(part);
        fclose(f);
        return 0;
    }

    /* Work on a full-medium copy: a short/truncated image is
     * zero-extended to total_sectors (the missing tail is all erasures
     * already flagged by verify). */
    pf = fopen(part, "wb+");
    if (!pf) {
        fclose(f);
        rc = write_failed(NULL, part, target);
        free(bad);
        free(part);
        return rc;
    }
    if (copy_image(&io, pf, L.total_sectors) != 0) {
        fclose(f);
        rc = write_failed(pf, part, target);
        free(bad);
        free(part);
        return rc;
    }
    fclose(f);          /* Windows cannot replace a file that is open */

    pio.ctx = pf;
    pio.nsec = L.total_sectors;
    pio.read = file_read;
    pio.write = file_write;
    uncorrectable = rs03_fix(&pio, &L, bad);
    if (uncorrectable < 0) {
        if (uncorrectable == -2) {
            fprintf(stderr, "lcsas-ecc: out of memory\n");
        } else {
            fprintf(stderr, "lcsas-ecc: structural error repairing %s\n",
                    path);
        }
        rc = write_failed(pf, part, target);
        free(bad);
        free(part);
        return rc;
    }

    /* Re-verify the repaired copy. */
    recheck = rs03_verify(&pio, &L, bad);
    free(bad);
    if (recheck < 0) {
        rc = write_failed(pf, part, target);
        free(part);
        return rc;
    }

    if (uncorrectable > 0 || recheck != 0) {
        fprintf(stderr,
                "lcsas-ecc: %s -- %ld uncorrectable codeword(s); "
                "damage exceeds RS03 capacity, NOT writing a partial repair\n",
                path, uncorrectable > 0 ? uncorrectable : recheck);
        fclose(pf);
        remove(part);
        free(part);
        return 1;
    }

    if (sync_close(pf) != 0) {
        rc = write_failed(NULL, part, target);
        free(part);
        return rc;
    }
    if (replace_file(part, target) != 0) {
        /* The repair is complete and on disk; keep it for the heir. */
        fprintf(stderr,
                "lcsas-ecc: cannot replace %s; it is unchanged, and the "
                "repaired image is %s\n", target, part);
        free(part);
        return 3;
    }
    free(part);
    printf("REPAIRED: %s -- %ld sector(s) reconstructed -> %s\n",
           path, ndamaged, target);
    return 0;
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

int main(int argc, char **argv)
{
    gf_init();

    if (argc < 3) {
        fprintf(stderr,
            "usage: lcsas-ecc info|verify|fix|augment <image> "
            "[--out FILE]\n");
        return 3;
    }

    if (strcmp(argv[1], "info") == 0) {
        return cmd_info(argv[2]);
    }
    if (strcmp(argv[1], "verify") == 0) {
        return cmd_verify(argv[2]);
    }
    if (strcmp(argv[1], "fix") == 0) {
        const char *out = NULL;
        if (argc >= 5 && strcmp(argv[3], "--out") == 0) {
            out = argv[4];
        }
        return cmd_fix(argv[2], out);
    }
    if (strcmp(argv[1], "augment") == 0) {
        const char *out = NULL;
        if (argc >= 5 && strcmp(argv[3], "--out") == 0) {
            out = argv[4];
        }
        return cmd_augment(argv[2], out);
    }

    fprintf(stderr, "lcsas-ecc: unknown command '%s'\n", argv[1]);
    return 3;
}
