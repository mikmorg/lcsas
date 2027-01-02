# dvdisaster RS03 Error Correction Format

> Bundled on every LCSAS META disc for long-term survivability.
> This document specifies the RS03 format that LCSAS's OWN in-house
> ECC tool — `lcsas-ecc` (a C89 RS03 verify/repair decoder, cross-built
> for all six approved targets and bundled on every META disc, see
> `recovery/src/lcsas-ecc/`) — implements.  It also lets any future
> programmer re-implement RS03 verification/repair from scratch should
> both `lcsas-ecc` and the abandoned upstream `dvdisaster` binary be
> unavailable.  At restore time the heir does NOT need this document or
> dvdisaster: `restore.sh --check-disc <image>` drives the bundled
> `lcsas-ecc` directly.
>
> Source of record: the pinned dvdisaster source tarball
> (`dvdisaster/src/dvdisaster-0.79.10-pl6.tar.gz`, pinned in
> `recovery/UPSTREAM.sha256`, GPL v3), which LCSAS ships and audits on
> every META disc under `tools/src/` — not a third-party download.
> The corresponding public mirror of that source is
> [github.com/speed47/dvdisaster](https://github.com/speed47/dvdisaster).
> (Upstream dvdisaster is abandoned — last release 2020 — so no
> external download or fan-maintained mirror is part of the recovery
> path.)
>
> **This spec is definitive for dvdisaster 0.79.x as pinned in
> `recovery/UPSTREAM.sha256`** (`dvdisaster/src/dvdisaster-0.79.10-pl6.tar.gz`).
> Every offset, field width, byte order, and layout formula below is
> transcribed from that exact source (`src/dvdisaster.h`,
> `src/rs03-common.c`, `src/endian.c`) and verified against the real
> binary's `dvdisaster -t` output (see
> `tests/integration/test_rs03_doc_conformance.py`). The source tarball
> itself is bundled on every META disc under `tools/src/`, so a future
> engineer holding only a META disc has both this spec and the code it
> describes.
>
> Last updated: 2026-12-08

---

## 1. Overview

dvdisaster adds **Reed-Solomon** error correction data to ISO 9660
disc images.  If sectors on the optical disc become unreadable due
to physical damage (scratches, dye degradation, delamination), the
ECC data enables mathematical recovery of the lost sectors.

LCSAS uses **RS03** — the most recent dvdisaster codec, designed for
augmented images where the ECC data is appended directly to the ISO
file.

---

## 2. How RS03 Works

### 2.1 Conceptual Model

The ISO image is divided into fixed-size sectors (2048 bytes each,
per ISO 9660).  RS03 organizes these sectors into an error correction
matrix:

1. The image sectors form the "data" portion of a Reed-Solomon
   codeword.
2. Additional "parity" sectors are computed and appended after the
   ISO data.
3. The resulting Reed-Solomon code can correct up to `t` erased
   sectors per codeword (where `t` equals the number of parity
   sectors per codeword).

### 2.2 Redundancy

In augmented-image mode (what LCSAS uses) the redundancy is **not
configurable** — per the dvdisaster manual, "Setting the redundancy is
not possible due to constraints in the format. The codec will
automatically choose the size of the smallest fitting medium." The
image is padded up to a medium on the ladder
CD → DVD → DVD9 → BD25 → BD50 → BDXL100 and the padding is filled with
parity, so the *effective* redundancy is `(padded − data) / data`
(LCSAS logs it after each augmentation).

Which medium? The smallest one that still leaves at least 8 parity
roots (§4.1). So an image moves up a rung once it fills about 96.5 % of
the smaller medium, not when it stops fitting. The medium sizes, in
2048-byte sectors (`src/dvdisaster.h`):

| Medium | Sectors | Augmented image (bytes) |
|--------|---------|-------------------------|
| CD | 359,424 | 735,836,160 |
| DVD | 2,295,104 | 4,700,160,000 |
| DVD9 | 4,171,712 | 8,543,324,160 |
| BD | 11,826,176 | 24,219,924,480 |
| BD dual layer | 23,652,352 | 48,439,848,960 |
| BDXL triple layer | 47,305,728 | 96,881,786,880 |

The augmented image is `255 × floor(sectors / 255)` sectors. The BD
sizes are the BD-R sizes with defect management. The installed
dvdisaster 0.79.10 has only these (its binary holds 11,826,176 and not
the 12,219,392 no-defect-management size); newer patch-level builds add
`--no-bdr-defect-management` for the larger size, which LCSAS does not
pass. The CD and DVD rows were measured; the others follow from the
same formula and the sizes in the binary.

Measured with dvdisaster 0.79.10 (#732), at the CD → DVD edge
(`dataSectors + 2 > 246 × 1409`):

- a 346,612-sector ISO stays on the CD rung: 735,836,160 bytes,
  8 roots (3.7 % effective redundancy);
- a 346,613-sector ISO moves to the DVD rung: 4,700,160,000 bytes.

**Thin band and padding (#732).** Just under the 8-root edge an image
gets as few as 8 roots (3.7 % parity). A full Blu-ray volume gets 30,
so a part-filled last volume that would get fewer than 30 is mastered
again (`RS03_PAD_BELOW_ROOTS`, #1224) with zero padding inside the ISO
volume (xorriso `-padding`), just enough to cross the edge; dvdisaster then puts it on the next rung with ample parity. The
padding must be *inside* the ISO volume: dvdisaster looks for its ECC
header right after the volume size in the ISO's primary volume
descriptor (`FindRS03HeaderInImage`, `src/rs03-recognize.c`), so zeros
appended after the volume would hide the header. The padded image
verifies and repairs like any other
(`tests/integration/test_ecc_repair.py`).

- More slack between the data size and the next medium size = more
  parity = more tolerance for unreadable sectors
- The ECC data is appended to the end of the ISO, so the ISO
  remains a valid (readable) ISO 9660 image
- (Only the separate *error-correction-file* mode accepts `-n`; there
  a bare number means Reed-Solomon roots, and `%` means percent.
  dvdisaster 0.79.10 also takes `--debug -n <sectors>` to force the
  medium size of an augmented image; LCSAS does not use it, because
  `lcsas-ecc augment` has no such option and dvdisaster itself warns
  that a forced size can make a damaged image harder to recover.)

### 2.3 Interleaving

RS03 interleaves the error correction across the entire disc surface.
This means that a large scratch affecting consecutive sectors does
not concentrate errors in a single codeword — instead, the errors
are spread across many codewords, each of which can correct a few
errors.  This is far more robust than non-interleaved approaches.

---

## 3. Binary Format

### 3.1 Layout

An RS03-augmented ISO has this structure:

```
┌─────────────────────────────────────────────────┐
│ Original ISO 9660 image                         │
│ (data sectors 0 .. N-1)                         │
├─────────────────────────────────────────────────┤
│ RS03 ECC Header (2 sectors = 4096 bytes)        │
├─────────────────────────────────────────────────┤
│ CRC sectors                                     │
│ (one CrcBlock per codeword position, §3.3)      │
├─────────────────────────────────────────────────┤
│ RS03 Parity sectors                             │
│ (Reed-Solomon parity data)                      │
└─────────────────────────────────────────────────┘
```

### 3.2 ECC Header

The RS03 ECC header is the `EccHeader` C struct (`src/dvdisaster.h`,
`typedef struct _EccHeader`).  It is 4096 bytes and occupies **two
2048-byte sectors**, `dataSectors` and `dataSectors+1` — i.e. immediately
after the last ISO 9660 data sector (see §4 for the formula).  All its
fields are in the first one.  The second one is the rest of the struct's
padding (`lcsas-ecc` writes zeros there); `selfCRC` covers both.

**This is the definitive, byte-exact layout** for the pinned 0.79.x
source.  Offsets account for the natural C alignment of the two
8-byte-aligned `guint64` fields (`__attribute__((aligned(8)))` in
`dvdisaster.h`); they were confirmed with `offsetof()` on the real
struct and by parsing a real augmented image (§4.1 worked example).

| Offset | Size | Field | Type | Description |
|--------|------|-------|------|-------------|
| 0 | 12 | cookie | `gint8[12]` | Magic bytes `"*dvdisaster*"` (exactly 12 bytes, **not** NUL-terminated) |
| 12 | 4 | method | `gint8[4]` | Method tag, ASCII `"RS03"` |
| 16 | 4 | methodFlags | `gint8[4]` | Per-method flag bytes (byte 3 reserved) |
| 20 | 16 | mediumFP | `guint8[16]` | MD5 fingerprint of the fingerprint sector |
| 36 | 16 | mediumSum | `guint8[16]` | MD5 of the whole medium |
| 52 | 16 | eccSum | `guint8[16]` | MD5 of the ecc section (ecc-file mode) |
| 68 | 8 | sectors | `guint8[8]` | Medium sectors without ecc (raw 8-byte LE integer, **not** aligned) |
| 76 | 4 | dataBytes | `gint32` | Data symbols per RS codeword = **ndata** |
| 80 | 4 | eccBytes | `gint32` | Parity symbols per RS codeword = **nroots** |
| 84 | 4 | creatorVersion | `gint32` | dvdisaster version that wrote it (e.g. 7910) |
| 88 | 4 | neededVersion | `gint32` | Oldest version that can decode it |
| 92 | 4 | fpSector | `gint32` | Sector used to compute `mediumFP` |
| 96 | 4 | selfCRC | `guint32` | CRC-32 (§3.3) of the 4096-byte header, computed with this field holding `0x004c5047` |
| 100 | 16 | crcSum | `guint8[16]` | MD5 of the RS02 crc section (RS02 only) |
| 116 | 4 | inLast | `gint32` | Valid bytes in the last data sector |
| 120 | 8 | sectorsPerLayer | `guint64` | Sectors per RS layer (8-byte aligned) |
| 128 | 8 | sectorsAddedByEcc | `guint64` | Sectors added by ecc (8-byte aligned) |
| 136 | 3960 | padding | `gint8[3960]` | Pads the struct to 4096 bytes |

**Byte order.** All multi-byte integer fields are stored
**little-endian** on disc.  dvdisaster only byte-swaps when running on a
big-endian host (`src/endian.c` `SwapEccHeaderBytes`, guarded by
`#ifdef HAVE_BIG_ENDIAN`), and it swaps exactly these fields: `dataBytes`,
`eccBytes`, `creatorVersion`, `neededVersion`, `fpSector`, `inLast`
(32-bit) and `sectorsPerLayer`, `sectorsAddedByEcc` (64-bit).  The
byte-array fields (`cookie`, `method`, `mediumFP`, `mediumSum`, `eccSum`,
`sectors`, `crcSum`) are never swapped — `sectors` is read as raw
little-endian bytes.

**`nroots`/`ndata`.** RS03 always uses a 255-symbol Reed-Solomon code,
so `dataBytes` (ndata) + `eccBytes` (nroots) = 255.  Those two header
fields are the parity specification; the per-layer/per-image sector
counts are *derived* from `sectors`, `sectorsPerLayer`, `ndata`, and
`nroots` via the formulas in §4.

**Cookie semantics.** The 12-byte cookie `"*dvdisaster*"` (bytes
`2a 64 76 64 69 73 61 73 74 65 72 2a`) identifies any dvdisaster ECC
header.  A tool scanning for RS03 ECC data searches for this cookie on a
2048-byte sector boundary at or after the ISO 9660 filesystem size; the
adjacent `method` field (`"RS03"`) distinguishes RS03 from RS01/RS02.

**Header self-check.** dvdisaster takes a header only when its
`selfCRC` holds (`rs03-recognize.c` `valid_header`), and so does
`lcsas-ecc` (#1070): a bit-rotted header must not hand the decoder a
wrong geometry.  RS03 keeps no second copy of the header (the "-150"
probe in `FindRS03HeaderInImage` is for drives that pad the image, not
a copy).  The redundant copies of the geometry are the CrcBlocks of
§3.3, one in every CRC sector, and that is where both tools rebuild a
damaged header from — see §5.4.

### 3.3 CRC Sectors

The CRC layer (§4.1) holds a CRC-32 for every data sector.  These
provide a fast way to detect which sectors are damaged before
attempting RS correction.

**The CRC.**  dvdisaster's `Crc32` (`src/crc32.c`) is the reflected
CRC-32 (polynomial `0xEDB88320`, initial value `0xffffffff`) *without*
the usual final inversion: a 2048-byte zero sector gives `0x0e174561`.

**Slots and chain-back.**  Each CRC sector is 512 little-endian
`uint32` slots.  The CRC of the data sector at layer `L`, position `n`
(§4.2) is in slot `L` of the CRC sector at position `n - 1`; the last
CRC sector (position `sectorsPerLayer - 1`) holds the CRCs of position 0.

**CrcBlock.**  From slot 256 (byte 1024) on, every CRC sector carries a
`CrcBlock` (`src/dvdisaster.h`, `struct _CrcBlock`), so a damaged CRC
sector can be told from damaged data.  Byte offsets within the sector
(from `offsetof()` on the struct, and read back from an image the real
dvdisaster augmented):

```
1024  12  cookie           "*dvdisaster*"
1036   4  method           "RS03"
1040   4  methodFlags
1044   4  creatorVersion   gint32
1048   4  neededVersion    gint32
1052   4  fpSector         gint32
1056  16  mediumFP
1072  16  mediumSum
1088   8  dataSectors      guint64, 8-byte aligned
1096   4  inLast           gint32
1100   4  dataBytes        gint32 (ndata)
1104   4  eccBytes         gint32 (nroots)
1112   8  sectorsPerLayer  guint64, 8-byte aligned
1120   4  selfCRC          guint32
```

`selfCRC` is the CRC-32 of the whole 2048-byte sector computed with
`0x004c5047` in the `selfCRC` field (`rs03-create.c` `prepare_crc_block`,
`rs03-recognize.c` `valid_crc_block`).  A CRC sector whose block fails
this check is damaged: it is an erasure in its own codeword, and the
data sectors whose CRCs it held are *unverified*, not damaged.
`lcsas-ecc` confirms those through the Reed-Solomon syndromes of their
codeword: a sector the decoder must change is damaged, the rest are
good.  Images written by older versions of `lcsas-ecc augment` carry no
CrcBlock; for them a CRC sector is taken as damaged when its CRCs
mismatch most of the data sectors they cover.

### 3.4 Parity Sectors

The parity sectors contain the Reed-Solomon parity symbols computed
over the data sectors (including the CRC sectors).  The RS code used
is GF(2^8) — operations in the Galois Field of order 256.

---

## 4. Image Layout and Interleaving (augmented image)

Everything here is for the augmented-image case (`target = ECC_IMAGE`),
which is what LCSAS produces.  The formulas are transcribed from
`CalcRS03Layout` and `RS03SectorIndex` in `src/rs03-common.c`.

### 4.1 Layout formula

Let `GF_FIELDMAX = 255`.  Given the original image data-sector count
`dataSectors` (from the header `sectors` field) and the selected medium
capacity `mediumCapacity` (the smallest medium on the ladder
CD → DVD → DVD9 → BD25 → BD50 → BDXL whose layout yields ≥ 8 roots; see
§2.2), dvdisaster computes:

```
sectorsPerLayer = mediumCapacity / 255          # integer division
totalSectors    = 255 * sectorsPerLayer

ndata = ceil((dataSectors + 2) / sectorsPerLayer)   # data layers
if ndata < 84: ndata = 84                            # clip redundancy at 170 roots
dataPadding = ndata * sectorsPerLayer - dataSectors - 2
ndata  = ndata + 1        # the CRC layer is protected too → counts as data
nroots = 255 - ndata

eccHeaderPos = dataSectors                       # the first header sector
firstCrcPos  = (ndata - 1) * sectorsPerLayer     # first CRC sector
firstEccPos  = firstCrcPos + sectorsPerLayer     # first parity sector
```

The `+2` accounts for the two ECC header sectors (§3.2).  Note `sectorsPerLayer` and `ndata`/`nroots` from the
header (`sectorsPerLayer`, `dataBytes`, `eccBytes`) are authoritative;
the equations above let you re-derive them and the layer positions.

**Image structure** (sectors, in order):

```
0                         .. dataSectors-1     : ISO 9660 data
dataSectors   .. dataSectors+1                 : ECC header (2 sectors)
dataSectors+2 .. firstCrcPos-1                 : data padding
firstCrcPos   .. firstCrcPos+sectorsPerLayer-1 : CRC layer
firstEccPos   .. totalSectors-1                : nroots parity layers
```

### 4.2 Codeword interleaving

A Reed-Solomon codeword has 255 symbols (one per layer).  The image is
divided into 255 *layers*, each `sectorsPerLayer` sectors long.  For a
given layer index `L` (0-based) and a position `n` within the layer
(`0 ≤ n < sectorsPerLayer`), the absolute image sector is:

```
RS03SectorIndex(L, n) =
    L * sectorsPerLayer + n                              if L <  ndata-1   (data layers)
    firstCrcPos + n                                      if L == ndata-1   (CRC layer)
    firstEccPos + (L - ndata) * sectorsPerLayer + n      if L >= ndata     (parity layers)
```

The first `ndata-1` layers are the contiguous data region; layer
`ndata-1` is the CRC layer; layers `ndata .. 254` are the `nroots`
parity layers.

**Codeword assembly.** Fix a layer position `n` and a byte offset
`b` within a sector (`0 ≤ b < 2048`).  The 255-symbol codeword
`C(n, b)` is:

```
C(n, b)[L] = image[ 2048 * RS03SectorIndex(L, n) + b ]   for L = 0 .. 254
```

i.e. symbol `L` of the codeword is byte `b` of the layer-`L` sector at
position `n`.  Symbols `0 .. ndata-1` are the data+CRC payload; symbols
`ndata .. 254` are parity.  There are `sectorsPerLayer * 2048` such
codewords, and because consecutive image sectors live in the *same*
layer (not consecutive codewords), a physical scratch spanning many
sectors hits one symbol in each of many codewords — that is the
interleaving (§2.3).

### 4.3 Worked example (verify by hand)

A 3 000 000-byte payload masters to a **1648-sector** ISO.  Augmented to
the smallest fitting medium it lands on the CD rung with these
header values (parsed from a real augmented image — see the conformance
test):

```
dataSectors      = 1648
sectorsPerLayer  = 1409
dataBytes  (ndata)  = 85
eccBytes   (nroots) = 170     # 85 + 170 = 255  ✓
```

Re-derive the layout:

```
totalSectors = 255 * 1409          = 359295
ndata-1      = 84                   (84 data layers)
firstCrcPos  = 84 * 1409           = 118356
firstEccPos  = 118356 + 1409       = 119765
eccHeaderPos = dataSectors         = 1648
```

`dvdisaster -t -v` on the same image prints `total sectors = 359295`,
`first ECC sector = 119765`, `nroots = 170 (200.0%)` — matching every
derived value.  The ECC header cookie is found at byte
`2048 * 1648 = 3375104`.

### 4.4 Reed-Solomon parameters

- **Field:** GF(2^8) with the generator (primitive) polynomial
  `0x187` = x^8 + x^7 + x^2 + x + 1
  (`RS_GENERATOR_POLY` in `src/dvdisaster.h`; `GF_FIELDSIZE = 256`,
  `GF_FIELDMAX = 255`).  This is **not** the common 0x11D primitive —
  dvdisaster uses 0x187, so a decoder must build its log/exp tables from
  0x187 to match the parity.
- **Code:** RS(255, ndata) — 255 symbols per codeword, `ndata` data
  symbols, `nroots = 255 - ndata` parity symbols.
- **nroots:** From the header `eccBytes`; equals the redundancy chosen by
  padding to the smallest fitting medium (clipped to ≤ 170 roots).
- **Erasure correction:** Corrects up to `nroots` known-bad sectors per
  codeword (erasure channel — the drive reports which sectors are
  unreadable, so positions are known).
- **Interleaving factor:** `sectorsPerLayer` — codeword symbols are one
  layer apart in the image (§4.2).

---

## 5. Operations

These are the operations the in-house `lcsas-ecc` binary
(`recovery/src/lcsas-ecc/`) implements; it is the tool the recovery
scripts actually drive (`restore.sh --check-disc <image>`), and it
reads/writes the exact RS03 layout specified above.  The abandoned
upstream `dvdisaster` equivalents are noted for reference — its output
remains byte-compatible — but no `dvdisaster` binary is on the recovery
path.

### 5.1 Verify (non-destructive)

```
lcsas-ecc verify <image> [--map M]   # dvdisaster equivalent: dvdisaster -i image.iso -t
```

Reads all sectors, computes CRC-32, compares against stored CRCs.
Reports the number of damaged sectors, by kind (data, CRC, parity).
A parity sector of zeros counts as damaged (#1189): `dd
conv=noerror,sync` and ddrescue write zeros for a sector the drive
could not read, and no CRC covers parity, so without this each one
met the decoder as an unknown error at two roots.  A data sector whose
CRC sector is damaged is checked through its codeword's syndromes; when
they cannot place the damage, the all-zero data sectors are tried as
erasures, and one counts as damaged only if the decoder rebuilds it
differently (a sector of zeros can be right).  The syndromes are
believed only with two roots spare over the erasures: with none, the
decoder "succeeds" whatever is wrong and changes nothing it was not
told about; with two, it finds any one damaged sector nothing flagged.
With fewer spare, every data sector the damaged CRC sector covered
stays counted as damaged.  `fix` takes the sectors counted here as
erasures, but writes nothing on this verdict alone (§5.2).

`lcsas-ecc` exit codes (see `main.c`):

| Exit | Meaning |
|------|---------|
| 0 | clean (`verify`); fully repaired (`fix`) |
| 1 | damage found (`verify`); damage left that it cannot repair or check (`fix`: every position it could repair and check is written, perhaps none) |
| 2 | no RS03 layout it can trust: not an augmented image, or RS03 data it found but refused (§5) |
| 3 | usage or I/O error; `fix`: a repaired copy that does not verify outside the positions it left alone (nothing written) |

These are `lcsas-ecc`'s own codes; `restore.sh --check-disc` and
`restore.bat --check-disc` report its 2 as their exit 5, since 2 is
their usage error (#887).  An image with no RS03 data and one whose RS03
data was refused end the same way, so the scripts' words cover both
(#1139): no ECC data it can use, the image unchanged, another disc with
the same label next.

### 5.2 Repair

```
lcsas-ecc fix <image> [--map M] [--out F]   # dvdisaster equivalent: dvdisaster -i image.iso -f
```

Reads all sectors (including damaged ones), applies Reed-Solomon
erasure correction to reconstruct missing/bad sectors, and writes the
repaired image back in place (or to `--out F`).

A codeword position with more damage than its parity can repair does
not stop the repair of the others (#1188).  Past its parity the decoder
can return another codeword and report success; with exactly `nroots`
erasures it always does.  So a decoded position is written only when
checks the decode did not produce confirm it:

- **(D)** every data sector matches its CRC-32 slot in the CRC sector of
  the position before (the chain-back, §3.3), and that CRC sector is
  trusted: repaired in this run, or else carrying a valid CrcBlock (in
  an image with none, found good by verify);
- **(C)** the rebuilt CRC sector is the right one: it carries a valid
  CrcBlock.  In an image where no CRC sector carries one (augmented by
  `lcsas-ecc` before #1066, or with its whole CRC layer damaged), every
  slot must be the CRC-32 of the data sector it stands for at the next
  position (as the image holds it, or as that position's own decode
  rebuilds it where one is flagged), and the rest of the sector zeros or
  a valid CrcBlock.

(D) and (C) confirm `ndata` layers of the codeword, each against a
CRC-32 this decode did not produce.  Two different codewords agree in
at most `ndata - 1` layers (they differ in at least `nroots + 1`), so a
confirmed codeword is the true one, short of a CRC-32 matching a sector
it does not belong to.  The proof assumes the drive returns each sector
from its own address.  A position that cannot be checked yet waits;
when a pass repairs anything, the waiting positions are tried again
(the last CRC sector holds the slots of position 0).  A position that
fails, or is never checked, is left exactly as the image held it: fewer
repairs, never a wrong byte.  When nothing can anchor (D), every CRC
sector lost say, nothing is written.

The repaired copy is then verified again, as a consistency check (it
cannot see a wrong decode, which is a valid codeword): a sector it
flags outside the positions left alone stops the whole repair, nothing
is written, and `fix` exits 3.

When some positions failed and others were repaired, `fix` repairs
again with what this second look found, until a round repairs nothing
(#1354).  While a CRC sector is damaged, all the data sectors it covers
can count as damaged, at the next position, more than the parity there
can repair; once the CRC sector is repaired, only those that are really
damaged do.  The read-error map still counts at the positions left
alone.  Each round leaves fewer positions than the one before.

When some positions failed in the end, `fix` prints
`PARTLY REPAIRED: <image> -- N sector(s) reconstructed, M still
damaged`, replaces the image as a full repair does (every sector it
changed is confirmed, every other byte is as it was), and exits 1.
When no position could be repaired it writes nothing, prints
`NOT REPAIRED: <image> -- 0 sector(s) reconstructed, M still damaged`,
and exits 1.  On stderr it says how many of the failed positions were
past the parity, could not be checked, or were refuted by the CRCs.

The repaired image is written to `<image>.part` (or `F.part`), flushed
to disk and only then renamed over the target, so it needs free space
for one more copy of the image; if writing fails, the original image
is left as it was (exit 3).  `lcsas-ecc` streams the image a few
codeword positions at a time with 64-bit file offsets, so it handles
images of any medium on every target, 32-bit ones included.

**Read-error map (`--map M`, #1067).**  An image made with GNU
ddrescue comes with a mapfile listing the byte ranges the drive could
not read.  Given it, `verify` and `fix` treat every sector overlapping
a block that is not finished (`?` non-tried, `*` non-trimmed, `/`
non-scraped, `-` bad sector) as an erasure: a known position costs one
parity root, where an unknown error costs two.  The gain is in the
sectors nothing else checks — parity sectors, and data sectors whose
CRC sector is damaged; a data sector the CRC layer verifies, or a CRC
sector whose CrcBlock passes, is good whatever the map says (so a
stale map costs nothing).  Since #1189 a sector of zeros, which is
what dd and ddrescue write for one they could not read, is an erasure
there without a map as well, so the map adds most where the drive
returned garbage rather than an error.  The mapfile is parsed strictly to the
format in ddrescue's manual ("Mapfile structure"): comments, the
status line (the pass is optional, as before ddrescue 1.21), then
blocks that start at 0 and are contiguous, numbers as C integer
constants.  A file that does not parse is refused with the line and the
reason (exit 3), never partly used.  The restore scripts do not pass a
map; it is an advanced step for someone who imaged the disc with
ddrescue (`recovery/docs/RESTORE.txt`).

### 5.3 Augment (create ECC)

```
lcsas-ecc augment <image> [--out F]   # dvdisaster equivalent: dvdisaster -i image.iso -mRS03 -c
```

Computes RS03 parity data and appends it to the ISO file, padding the
image up to the smallest medium that leaves at least 8 roots (no
redundancy knob: augmented-image redundancy is not settable — see §2.2).
`lcsas stage` does not use it: it runs `dvdisaster` itself
(`src/lcsas/ecc/dvdisaster.py`, #1098), whose images have the same format.

### 5.4 Geometry

```
lcsas-ecc info <image>
```

Prints the parsed RS03 geometry (ndata/nroots/sectorsPerLayer and the
derived layer positions of §4) without reading the whole image.

Every command finds the geometry the same way (`rs03_parse`):

1. The header right after the ISO volume (the volume size in the
   primary volume descriptor), then the first header found at its own
   position by a scan of every sector.  A header is taken as it stands
   only when its `selfCRC` holds (§3.2).
2. A header that fails its `selfCRC` is not trusted (#1070).  Its
   fields are a guess, taken only when a CrcBlock in the CRC layer they
   describe records the same geometry, or — for images that carry no
   CrcBlocks, which older `lcsas-ecc augment` wrote — when the parity
   confirms them: at some codeword position the 255 sectors form a
   codeword exactly, and the CRC layer's slots match the data sectors.
3. Otherwise the scan takes the first CrcBlock that passes its own
   `selfCRC`, lies inside the CRC layer it describes, and is confirmed
   by a second CrcBlock (dvdisaster's own cross-check before it
   rebuilds a header, `rs03-recognize.c`) or by the parity.
4. Otherwise — the header zeroed or its geometry damaged, and no
   CrcBlock left — the layout is computed the way dvdisaster computes
   it for an augmented image (#1121; `RS03RecognizeImage` in
   `rs03-recognize.c`, `CalcRS03Layout` in `rs03-common.c`):
   `dataSectors` is the volume size in the primary volume descriptor
   (sector 16), and `sectorsPerLayer` comes from the medium size —
   first that of the smallest medium on the ladder (§2.2) the image is
   shorter than, then the image size / 255 and one either side.
   `ndata` follows from the two (§4.1).  A candidate is taken only when
   the parity confirms it, by the same test as in step 2.

A rebuilt geometry is reported on stderr.  The damaged header sector
then fails its own data CRC, so `verify` counts it and `fix` rewrites
it.  When none of these yields a confirmed layout — no volume
descriptor, a medium size that does not match the image (a grown or
cut image), or an image cut short of its CRC layer — `lcsas-ecc`
reports "no RS03 ECC header" (exit 2) rather than decode under a
guessed layout.  Exit 2 therefore means "no layout it can trust", not
only "never augmented": a header zeroed outright with no CrcBlock left
cannot be told from a plain ISO (#1139).

---

## 6. Re-implementing RS03

If dvdisaster is no longer available, a replacement tool needs to:

1. **Find the ECC header** — scan for the 12-byte `"*dvdisaster*"`
   cookie on a 2048-byte boundary at or after the ISO 9660 size; confirm
   the adjacent `method` field is `"RS03"` (§3.2).
2. **Parse the header** — read `dataBytes` (ndata), `eccBytes` (nroots),
   `sectors` (dataSectors), and `sectorsPerLayer` at the offsets in §3.2;
   re-derive `firstCrcPos`/`firstEccPos`/`totalSectors` per §4.1.
3. **Read CRC sectors** — the CRC layer starts at `firstCrcPos`. CRC
   sector `i` holds the CRC-32 of the data sectors at position `i + 1` of
   each layer, one slot per layer, and a CrcBlock from slot 256 on (§3.3).
4. **Identify bad sectors** — compute each data sector's CRC-32 and
   compare against the stored value, OR take the drive's read-error
   reports directly as erasures.
5. **Apply RS correction** — for each codeword `C(n, b)` (§4.2), gather
   the 255 interleaved symbols, mark known-bad positions as erasures, and
   solve the RS(255, ndata) erasure system over GF(2^8) with generator
   polynomial 0x187.
6. **Write repaired sectors** — write the recovered symbols back to the
   bad sectors in the image.

### Required Math

- **GF(2^8) arithmetic** — addition (XOR), multiplication / division via
  log/exp tables built from the primitive polynomial **0x187** (§4.4).
- **Reed-Solomon decoder** — Berlekamp-Massey or Euclidean algorithm for
  the error-locator polynomial; Forney for error values.  For pure
  erasure correction (positions known) the math reduces to solving a
  linear system, which is what dvdisaster does.
- **Interleaving order** — `RS03SectorIndex` (§4.2) is the exact mapping
  from `(layer, position)` to image sector; matching it is the whole
  "challenge" the older revisions of this doc hand-waved.

### Reference Sources

The authoritative reference is the pinned dvdisaster source itself,
**bundled on this META disc** at
`tools/src/dvdisaster-0.79.10-pl6.tar.gz` (GPLv3) and pinned by SHA-256
in `recovery/UPSTREAM.sha256`.  The load-bearing files are:

- `src/dvdisaster.h` — the `EccHeader` struct (§3.2) and the RS field
  constants (`GF_FIELDSIZE`, `RS_GENERATOR_POLY`).
- `src/rs03-common.c` — `CalcRS03Layout` (§4.1) and `RS03SectorIndex`
  (§4.2).
- `src/galois.c` — the GF(2^8) log/exp table construction.
- `src/endian.c` — `SwapEccHeaderBytes` (byte order, §3.2).

The LCSAS in-house RS03 decoder (FMT-01) lives at
`recovery/src/lcsas-ecc/` (`gf256.c`, `rs03.c`, `main.c`) and is a
second, audited reference implementation built against this spec — it
augments, verifies, and repairs RS03 images itself, so the recovery
path no longer depends on the abandoned upstream binary.  General-purpose
RS GF(2^8)
codecs (e.g. Phil Karn's `libfec` in C, or `reed-solomon-erasure` in
Rust) can supply the field/decoder primitives, but the decoder must be
parameterised to 0x187 and wrapped in the §4.2 interleaving to match
dvdisaster's parity.

---

## 7. Practical Notes for LCSAS

- LCSAS uses RS03 augmented images; the redundancy is whatever padding
  the chosen medium leaves (not configurable — see §2.2). A volume that
  would get fewer than 30 roots of 255, what a full Blu-ray volume gets,
  is padded up one rung when that still fits the disc (#732, #1224). One
  that gets less than 5 % and cannot be padded is refused
- ECC is applied at the ISO level, AFTER all data is packed
- The augmented ISO is still a valid ISO 9660 filesystem — the ECC
  data appears after the filesystem boundary
- Pack files inside the ISO are also protected by SHA-256 content
  hashing, providing an additional integrity layer
- If a pack file's SHA-256 doesn't match its pack ID after extraction,
  the disc may be damaged — repair with `lcsas-ecc fix <image>` (or the
  upstream `dvdisaster -f`) first, then re-extract
