/*
 * tree.h -- recursive tree-blob walker.
 *
 * Reads a tree blob, iterates its nodes, and materializes files,
 * directories, symlinks and special files under `target_dir`.
 */
#ifndef LCSAS_TREE_H
#define LCSAS_TREE_H

#include <time.h>
#include "repo.h"

struct lcsas_disc_locator;

/*
 * T1C-04: hard cap on tree-walk recursion depth.  Defaults to 1000
 * (~6 MB of the default 8 MB stack).  A tree deeper than this fails
 * loud with a named error instead of a SIGSEGV.  main.c lets
 * LCSAS_MAX_TREE_DEPTH override it (escape hatch, paired with
 * `ulimit -s unlimited`).  Also a test seam.
 */
extern int lcsas_tree_max_depth;

/*
 * Progress counter shared across recursive lcsas_tree_restore calls.
 *
 * Counters are accumulated as blobs flow through restore_file_node.
 * A progress line is emitted to stderr at the start and at the end, and
 * between them by time (#1303): once 5 seconds have passed, then every
 * 30 seconds, as in the Python reader (_PROGRESS_SECONDS).
 *
 * A line counts the files made and the MB written (#1008).  The total
 * of each is the snapshot's own count (its summary, which rustic
 * writes): files_total and bytes_total, -1 when the snapshot has none,
 * and the line then has no total.  (#966 dropped the size of the
 * index as a total: it is not the snapshot's, so a finished restore
 * ended below 100 %.)  A file an earlier run finished, or a hardlink
 * to a file made before, counts its size too, so a finished restore
 * ends at its total.  This exists to reassure the heir that work is
 * happening, not to be an ETA.
 *
 * "Files" are what the summary counts: every item that is not a
 * folder (files, links, special files).  lcsas_tree_restore also
 * leaves here how many items it did not restore (the rows of
 * RESTORE_FAILURES.txt): items_failed errors, items_missing of them
 * "pack not found" (data on a disc that was not in a drive), and
 * items_listed special files and links not made (not errors).
 *
 * Zero-init via {0} disables progress reporting.  Field `enabled` must
 * be set to 1 explicitly to turn output on.  The counts are kept
 * either way.
 */
typedef struct {
    int enabled;
    unsigned long long blobs_done;
    unsigned long long bytes_done;
    time_t last_line;                   /* when the last line was due */
    int timed;                          /* 1 after the first timed line */
    unsigned long long files_done;      /* #1008: items made, not folders */
    long long files_total;              /* the snapshot's, or -1 */
    long long bytes_total;              /* the snapshot's, or -1 */
    unsigned long long files_kept;      /* #787: an earlier run's */
    unsigned long items_failed;         /* set by lcsas_tree_restore */
    unsigned long items_missing;
    unsigned long items_listed;
} lcsas_progress;

void lcsas_progress_init(lcsas_progress *p);

/*
 * Record one decrypted/decompressed blob (`blob_len` bytes) towards
 * progress and emit a `[lcsas-restore] progress: ...` stderr line if one
 * is due.  Safe to call with p == NULL (no-op)
 * or p->enabled == 0 (counted, no line).
 */
void lcsas_progress_tick(lcsas_progress *p, unsigned long long blob_len);

/* #1008: print the first line, at 0.  Safe with NULL / disabled. */
void lcsas_progress_start(const lcsas_progress *p);

/* Emit a final summary line.  Safe with NULL / disabled. */
void lcsas_progress_finish(const lcsas_progress *p);

/*
 * Returns 0 when every node was restored, -1 when the walk stopped on
 * an error, LCSAS_TREE_DISK_FULL when it stopped because the target
 * file system is full (the "out of space" line names the path), or
 * LCSAS_TREE_INCOMPLETE when the walk finished but one or
 * more nodes were not restored because of an error (issues #781,
 * #783): a name that cannot be decoded or that this system cannot
 * hold, a link target that cannot be used, an unknown node type, a
 * folder where the snapshot has another kind of item (#784), or data
 * that cannot be read (#909): a file whose blob is not in the index or
 * whose pack is not found, damaged or unreadable ("pack not found:
 * <pack id>" and so on, the reasons tier 3 gives), or a folder whose
 * listing cannot be read (the folder is left empty; for the root tree,
 * the target itself is listed).  'q' at the disc prompt (the locator's
 * reader_quit) still stops the walk with -1, and main exits 75.
 *
 * Each file is written to a partial file in its folder (see
 * lcsas_partial_name) and moved onto its name once complete, so a file
 * that fails leaves nothing behind and an older copy from an earlier
 * restore is kept (#909).  A "<name>.lcsas-partial" file an earlier
 * release left is removed (#1058).
 *
 * A special file (FIFO, socket, device) this system will not create,
 * and a symlink the target file system cannot hold, are not errors:
 * they are listed, and the return value is not affected.
 *
 * Every node not restored has a "NOT RESTORED: <path> (<reason>)" line
 * on stderr and a row in `target_root`/RESTORE_FAILURES.txt (the same
 * file tier 3 writes).  A folder's row has a path that ends in "/"
 * (#1008).  Data on a disc the reader answered 's' for gets the row
 * only: the end of the restore counts those (#1008), so the screen is
 * not a page of ids.  With nothing to list after a finished walk, a
 * RESTORE_FAILURES.txt an earlier run left there is removed; a walk
 * that stopped early leaves it.
 */
#define LCSAS_TREE_INCOMPLETE 1
#define LCSAS_TREE_DISK_FULL  2

/*
 * #1058: the name of the partial file a file named `name` (`len` bytes,
 * as restored) is written under until it is complete, into `out`
 * (NUL-terminated): ".lcsas-" + the first 16 lowercase hex digits of
 * the SHA-256 of the name + ".partial", 31 bytes.  Tier 3 uses the same
 * name (restic_fallback.py, _partial_name).
 */
void lcsas_partial_name(const char *name, size_t len, char out[32]);

/*
 * #1059: the NOT RESTORED reason for an error `err` (an errno) the
 * target file system gave for one item, or NULL when it is not one of
 * these.  ENAMETOOLONG, EINVAL and EILSEQ (a name a FAT32 or exFAT
 * target cannot hold: ':' '?' '*' '"' '<' '>' '|', or too long) and
 * EFBIG (a file over 4 GiB on FAT32).  `writing`: the error came
 * while the data was written (write, ftruncate), where EINVAL means a
 * size the file system cannot hold.  Tier 3 gives the same reasons
 * (restic_fallback.py, _target_error_reason).  #1187: any other error
 * lists the item too, with the system's words for it ("the file could
 * not be written: Permission denied"); the walk goes on (exit 4).
 * ENOSPC and EDQUOT are the exception: a full disk stops the walk
 * (LCSAS_TREE_DISK_FULL).
 */
const char *lcsas_target_error_reason(int err, int writing);

/*
 * #1191: write the `n` bytes at `s` to `o` so that they cannot move the
 * cursor, hide text or split a line: a control character, DEL, or a
 * byte that is not part of valid UTF-8 as \xNN, as in the NOT RESTORED
 * lines (tier 3: _visible).
 */
void lcsas_fput_visible(FILE *o, const char *s, size_t n);

int lcsas_tree_restore(const char *repo_path,
                       const lcsas_master_key *mk,
                       const lcsas_blob_index *ix,
                       const char *tree_id_hex,
                       const char *target_dir,
                       const char *target_root, /* RESTORE_FAILURES.txt */
                       struct lcsas_disc_locator *locator,
                       lcsas_progress *progress);

#endif
