zstd v1.5.6 amalgamation: BSD-3-Clause
Source: https://github.com/facebook/zstd/releases/download/v1.5.6/zstd-1.5.6.tar.gz
SHA-256: 8c29e06cf42aacc1eafc4077ae2ec6c6fcb96a626157e0593d5e82a34fd403c1

zstd.h is lib/zstd.h of that archive, and LICENSE its LICENSE, unchanged.
zstddeclib.c is the decompressor in one file, made by the archive's own
script, run in its build/single_file_libs folder:

  python3 combine.py -r ../../lib -x legacy/zstd_legacy.h \
      -o zstddeclib.c zstddeclib-in.c

In the LCSAS repository, recovery/scripts/check_vendored.sh downloads the
archive, runs this and compares the result.
