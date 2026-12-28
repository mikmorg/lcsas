/*
 * fuzz_zstd_decode.c -- LibFuzzer harness for lcsas_zstd_decode.
 *
 * Exercises both the probe path (out=NULL → return decompressed size) and
 * the decompress path.  Has a cap, as repo.c does
 * (LCSAS_PLAIN_MAX: 256 MiB with 32-bit addresses, 1 GiB with 64),
 * so the fuzzer will OOM-abort rather than silently allocate unbounded memory.
 *
 * Compile:
 *   make -C recovery fuzz-zstd-smoke
 */
#include "zstd_dec.h"
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>

#define MAX_DECOMP_CAP (256 * 1024 * 1024)

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    long probed;
    void *buf;
    long got;

    /* Probe path: returns size without writing. */
    probed = lcsas_zstd_decode(data, size, NULL, 0);
    if (probed <= 0 || probed > (long)MAX_DECOMP_CAP) return 0;

    buf = malloc((size_t)probed);
    if (buf == NULL) return 0;

    /* Decompress path. */
    got = lcsas_zstd_decode(data, size, buf, (size_t)probed);
    (void)got;

    free(buf);
    return 0;
}
