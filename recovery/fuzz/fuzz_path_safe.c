/*
 * fuzz_path_safe.c -- LibFuzzer harness for the names of restored items.
 *
 * Feeds the whole input to the node-name decoder lcsas_unescape_name
 * (issue #781) and the decoded name to lcsas_name_refusal and
 * lcsas_name_windows_refusal.  The goal is to find a name the checks
 * accept that is not one plain directory entry, or an input that makes
 * them read or write out of bounds.
 *
 * Compile:
 *   make -C recovery fuzz-path-smoke
 */
#include "path.h"
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdlib.h>

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    if (size == 0) return 0;

    /* Issue #781: decode the whole input as an escaped node name.  The
     * decoded name is never longer than the text and is NUL-terminated;
     * a name the checks accept is one plain directory entry. */
    {
        char *dec = (char *)malloc(size + 1);
        long n;
        if (dec == NULL) return 0;
        n = lcsas_unescape_name((const char *)data, size, dec, size + 1);
        if (n >= 0) {
            if ((size_t)n > size || dec[n] != '\0') abort();
            if (lcsas_name_refusal(dec, (size_t)n) == NULL) {
                if (n == 0 || memchr(dec, '/', (size_t)n)
                        || memchr(dec, '\0', (size_t)n)
                        || strcmp(dec, ".") == 0
                        || strcmp(dec, "..") == 0) {
                    abort();
                }
                if (lcsas_name_windows_refusal(dec, (size_t)n) == NULL
                        && (memchr(dec, '\\', (size_t)n)
                            || memchr(dec, ':', (size_t)n)
                            || dec[n - 1] == '.' || dec[n - 1] == ' ')) {
                    abort();
                }
            }
        }
        free(dec);
        /* A buffer one byte short of the worst case must never be
         * overrun (ASan catches a write past this exact-size block). */
        dec = (char *)malloc(size);
        if (dec != NULL) {
            (void)lcsas_unescape_name((const char *)data, size, dec, size);
            free(dec);
        }
    }

    return 0;
}
