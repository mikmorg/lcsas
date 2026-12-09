/*
 * replay_main.c -- run a LibFuzzer harness over the files named on the
 * command line, once each, without libFuzzer.
 *
 * For a build where the libFuzzer runtime is not available: the i386
 * rs03 corpus run in the audit gate (fuzz-rs03-32-smoke, #1070).  Ubuntu
 * ships no i386 libFuzzer or clang ASan runtime, but gcc -m32 with
 * g++-multilib has i386 ASan and UBSan, and a sanitizer report aborts
 * the run, so a defect any corpus input reaches fails the gate.
 *
 *   replay_main FILE...   exit 0 when every input ran; 2 if one cannot
 *                         be read
 */
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size);

int main(int argc, char **argv)
{
    int i;
    for (i = 1; i < argc; i++) {
        FILE *f = fopen(argv[i], "rb");
        unsigned char *buf = NULL;
        size_t len = 0, cap = 0, n;

        if (!f) {
            fprintf(stderr, "replay: cannot open %s\n", argv[i]);
            return 2;
        }
        do {
            if (len == cap) {
                unsigned char *nb;
                cap = cap ? cap * 2 : 65536;
                nb = (unsigned char *) realloc(buf, cap);
                if (!nb) {
                    fprintf(stderr, "replay: out of memory\n");
                    free(buf);
                    fclose(f);
                    return 2;
                }
                buf = nb;
            }
            n = fread(buf + len, 1, cap - len, f);
            len += n;
        } while (n > 0);
        if (ferror(f)) {
            fprintf(stderr, "replay: cannot read %s\n", argv[i]);
            free(buf);
            fclose(f);
            return 2;
        }
        fclose(f);
        LLVMFuzzerTestOneInput(buf, len);
        free(buf);
    }
    printf("replay: %d input(s), 0 crashes\n", argc - 1);
    return 0;
}
