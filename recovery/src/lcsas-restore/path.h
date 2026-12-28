/*
 * path.h -- the names of restored items.
 *
 * The tree walk (tree.c) decodes each stored name (lcsas_unescape_name)
 * and restores the item only when lcsas_name_refusal, and in the Windows
 * and macOS builds the extra check for that system, accepts it: a name is
 * then one plain entry of its folder and cannot lead anywhere else.
 *
 * A link's target is not checked: every link is restored as stored, as
 * rustic does (#782), and nothing is ever written through one (#784,
 * tree.c).
 */
#ifndef LCSAS_PATH_H
#define LCSAS_PATH_H

#include <stddef.h>

/*
 * Issue #781 -- undo the escaping of a tree node's "name".
 *
 * rustic (and restic) store a name as Go strconv.Quote text without
 * the outer quotes when the name holds '"', '\', a control character
 * or a byte that is not valid UTF-8: `quo"te` is stored as `quo\"te`,
 * a tab as `\t`, the Latin-1 byte 0xE9 as `\xe9`.  This is rustic's
 * unescape_filename: the escapes \\ \" \' \` \a \b \f \n \r \t \v,
 * \xHH (one raw byte), \uHHHH and \UHHHHHHHH (a code point, written
 * as UTF-8).  Every other character is copied as is.
 *
 * `in` is the JSON-decoded name (`in_len` bytes).  Writes the raw name
 * plus a terminating NUL to `out` (`cap` bytes); the result is never
 * longer than `in`, so cap >= in_len + 1 always fits.  Returns the
 * raw length (the name may hold NUL bytes: check it with
 * lcsas_name_refusal), or -1 when the text cannot be decoded (unknown
 * escape, trailing '\', short or non-hex digits, a surrogate or a code
 * point above U+10FFFF) or `out` is too small.  rustic would use such
 * a name literally; we refuse it, so it is never restored under a
 * name nobody chose.
 */
long lcsas_unescape_name(const char *in, size_t in_len,
                         char *out, size_t cap);

/*
 * Path-safety check on a DECODED name (`len` raw bytes).  Returns NULL
 * when the name can be created as one directory entry, or a short
 * reason when it is empty, ".", "..", or holds '/' or a NUL byte.
 */
const char *lcsas_name_refusal(const char *name, size_t len);

/*
 * The extra rule on Windows: NULL when NTFS can store the decoded name,
 * else a short reason: the name holds \ : * ? " < > | or a control
 * character, is not valid UTF-8, ends in a dot or a space (#619:
 * Windows would drop it), is a device name (CON, PRN, AUX, NUL,
 * COM1-9, LPT1-9, alone or with an extension, in any case), or is
 * longer than 255 UTF-16 units.  Compiled on every platform so it
 * can be tested anywhere; tree.c calls it only in the Windows build.
 */
const char *lcsas_name_windows_refusal(const char *name, size_t len);

/*
 * 1 when the `len` bytes are valid UTF-8 (no overlong forms, no
 * surrogates, nothing above U+10FFFF), else 0.  macOS file systems
 * (APFS, HFS+) refuse any other name, so tree.c refuses it up front
 * in the macOS build rather than fail the whole walk on the create.
 */
int lcsas_name_is_utf8(const char *name, size_t len);

#endif
