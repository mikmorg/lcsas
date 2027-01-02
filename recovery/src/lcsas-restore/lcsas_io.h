/*
 * io.h -- POSIX I/O wrappers (EINTR-safe; portable to any UNIX).
 */
#ifndef LCSAS_IO_H
#define LCSAS_IO_H

#include <errno.h>
#include <stddef.h>

/* EDQUOT is POSIX but absent on some hosted libcs (notably MinGW-w64
 * on Windows).  Alias to ENOSPC there so callers can classify both
 * the same way ("target out of space" UX) without per-call-site
 * #ifdef guards.  EDQUOT is the per-user/group quota equivalent of
 * ENOSPC; the fix is the same. */
#ifndef EDQUOT
#  define EDQUOT ENOSPC
#endif

/* --verbose (main.c sets it): details that are of no use to an heir. */
extern int lcsas_verbose;

/*
 * Read exactly `len` bytes from `path` into a newly malloc'd buffer.
 * Returns 0 on success and stores buffer+length in *buf and *len_out
 * (caller frees with `free`).  Returns non-zero on error.
 */
int lcsas_read_file(const char *path, unsigned char **buf, size_t *len_out);

/*
 * Read exactly `len` bytes starting at `off` from open fd `fd` into
 * `buf`.  Loops on short reads and EINTR.  Returns 0 on success.
 */
int lcsas_pread_exact(int fd, void *buf, size_t len, long long off);

/*
 * Write exactly `len` bytes to fd, looping on EINTR / short writes.
 */
int lcsas_write_exact(int fd, const void *buf, size_t len);

/*
 * Issue #1354 -- wait until what was written to fd is on the disk, so
 * that a power cut cannot take it away.  A file system that cannot do
 * this (some network and virtual ones) counts as success: nothing more
 * can be done there.  Returns 0, or -1 with errno set: a late ENOSPC or
 * EDQUOT, or EIO for a disk that fails.
 */
int lcsas_flush_fd(int fd);

/*
 * Create (or overwrite) a regular file for writing.  On POSIX the
 * file is created 0600 and `mode` is ignored: the caller applies the
 * node's final mode after the content is written (#655), so a file
 * left part-written stays reopenable by a resume.  On Windows `mode`
 * is passed to open().  Returns fd or -1 on error (errno set).
 * The intermediate directories must already exist.  On POSIX the open
 * never follows a symlink at `path` (O_NOFOLLOW, #784): it fails
 * instead, so file data is never written through a link.
 */
int lcsas_create_file(const char *path, unsigned int mode);

/*
 * Issue #909 -- move the finished file `from` (its partial file in the
 * same folder, #1058) onto `to`, replacing a file an earlier restore left there in one
 * step, so the older copy is never lost if the move fails.  On Windows
 * the partial file is created writable (so a failed one can be
 * removed), and the file is made read-only here when `mode` has no
 * owner-write bit; POSIX ignores `mode` (the caller has set it).  On
 * Windows a read-only file at `to` is replaced too (#1068), and the
 * errors about the name (ENAMETOOLONG, EINVAL) and a full disk (ENOSPC)
 * keep their errno (#1059); any other failure is EACCES.
 * Returns 0, or -1 with errno set.
 */
int lcsas_replace_file(const char *from, const char *to, unsigned int mode);

/*
 * Issue #784 -- what is at `path` now, without following a symlink in
 * its last component: LCSAS_ENTRY_NONE (nothing, or it cannot be
 * looked at), _DIR (a real folder), _LINK (a symlink; on Windows a
 * symlink, junction or mount point, see lcsas_reparse_is_link), _FILE
 * (a regular file) or _OTHER (a pipe, socket or device).
 */
#define LCSAS_ENTRY_NONE  0
#define LCSAS_ENTRY_DIR   1
#define LCSAS_ENTRY_LINK  2
#define LCSAS_ENTRY_FILE  3
#define LCSAS_ENTRY_OTHER 4
int lcsas_entry_kind(const char *path);

/*
 * Issue #1354 -- is a Windows reparse point with this tag a link?  Yes
 * when the tag says "name surrogate" (bit 0x20000000: it stands for
 * another place, as a symlink, a junction and a mount point do), or
 * when the tag is not known (0).  OneDrive marks its own files and
 * folders with reparse points that are not links: what is in them is
 * really there.  Portable, and tested on any system.
 */
int lcsas_reparse_is_link(unsigned long tag);

/*
 * Issue #1354 -- LCSAS_PATH_START on Windows (posix_compat.h): the index
 * in `p` of the first name that mkdir can make.  That is past a drive
 * ("C:" or "C:\"), past "\\server\share\", and 1 for any other path.
 * Portable, and tested on any system.
 */
size_t lcsas_win_path_start(const char *p);

/*
 * Create directory `path` and all parents (mode 0700).  Returns 0 on
 * success or if the directory already exists.
 */
int lcsas_mkdir_p(const char *path);

/*
 * Parse a restic-style RFC 3339 / ISO 8601 timestamp into a POSIX
 * seconds/nanoseconds pair (UTC epoch).  Accepts:
 *
 *   YYYY-MM-DDTHH:MM:SS[.fraction]<tz>
 *
 * where <tz> is one of `Z`, `+HH:MM`, or `-HH:MM`.  Rustic emits
 * `+00:00` (not `Z`) by default; we MUST accept both or every restore
 * silently loses mtime (see issue #188).
 *
 * Returns 0 on success and writes the result to *out_sec / *out_nsec.
 * Returns -1 on any parse error; *out_sec / *out_nsec are left
 * unchanged in that case.
 *
 * Implementation note: uses Howard Hinnant's days-from-civil algorithm
 * (pure integer arithmetic) — does NOT depend on timegm/mktime/tzdata,
 * so it is portable to musl, mingw-w64, and macOS without surprise.
 */
int lcsas_parse_iso8601_utc(const char *s,
                            long long *out_sec,
                            long *out_nsec);

/*
 * Issue #1079 -- a POSIX time (seconds and nanoseconds since 1970) as a
 * Windows FILETIME count: 100-nanosecond steps since 1601-01-01 UTC.  A
 * time before 1601 gives 0.  Portable (and tested on any system).
 */
unsigned long long lcsas_filetime_from_unix(long long sec, long nsec);

#ifdef _WIN32
/*
 * Issue #1079 -- set the last-write and last-access times of the open
 * file `fd`, or (fd < 0) of the file or folder at `path`, with
 * SetFileTime.  Returns 0, or -1.  Windows only: POSIX uses futimens.
 */
int lcsas_set_file_time(int fd, const char *path, long long sec, long nsec);
#endif

/*
 * Issue #1079 -- the test seam for lcsas_read_file's size limit: a file
 * of this many bytes or more is refused (EFBIG).  It is SIZE_MAX, so a
 * file of 4 GiB or more is refused on a 32-bit system, where size_t
 * cannot hold its size (it was read short).
 */
extern unsigned long long lcsas_read_file_max;

#endif
