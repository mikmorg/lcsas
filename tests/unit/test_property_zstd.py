"""Property tests of the pure-Python zstd decoder (#1104).

Supplements the fixed corpus and the seeded ``random.Random(792)`` sweep
of ``test_zstd_pure_malformed.py``:

- round trip: whatever ``zstandard`` (the reference encoder, a dev
  dependency) compresses, with or without a checksum and a content
  size, the decoder gives back byte for byte.  Until #1125 is fixed an
  example that fails with exactly its error (Huffman weights that sum to
  a power of two, at any level) is set aside; the frame hypothesis found
  is pinned below as a strict xfail.  When it passes, drop the marker
  and the guard;
- damage: a frame cut short, with bytes changed, or bytes that only
  start with the magic number give bytes or :class:`ZstdError`, the
  decoder's one documented error (the tier-3 restore catches only that
  one as a bad blob, #792).
"""

from __future__ import annotations

import pytest
import zstandard
from hypothesis import assume, given
from hypothesis import strategies as st

from lcsas.restore._zstd_pure import ZstdError, decompress

from .hypothesis_profile import examples

_MAGIC = b"\x28\xb5\x2f\xfd"
#: The decoder's error for a valid frame it cannot read yet (#1125).
_ISSUE_1125 = "invalid Huffman weight distribution"


@st.composite
def _plain(draw: st.DrawFn) -> bytes:
    """Bytes that compress in every way: random, runs, and repeats of a
    short random piece (matches at many offsets)."""
    kind = draw(st.sampled_from(["random", "runs", "repeats"]))
    if kind == "random":
        return draw(st.binary(max_size=4096))
    if kind == "runs":
        parts = draw(st.lists(
            st.tuples(st.integers(0, 255), st.integers(1, 2000)), max_size=8))
        return b"".join(bytes([b]) * n for b, n in parts)
    piece = draw(st.binary(min_size=1, max_size=64))
    return b"".join(
        piece[: draw(st.integers(1, len(piece)))]
        for _ in range(draw(st.integers(1, 200)))
    )


def _compress(data: bytes, level: int, checksum: bool, size: bool) -> bytes:
    return zstandard.ZstdCompressor(
        level=level, write_checksum=checksum, write_content_size=size,
    ).compress(data)


@examples(150)
@given(_plain(), st.integers(1, 19), st.booleans(), st.booleans())
def test_what_zstandard_compresses_decodes_byte_for_byte(
    data: bytes, level: int, checksum: bool, size: bool,
) -> None:
    frame = _compress(data, level, checksum, size)
    try:
        out = decompress(frame, max_output_size=max(len(data), 1))
    except ZstdError as exc:
        # #1125, and nothing else: remove with the xfail below.
        assume(str(exc) != _ISSUE_1125)
        raise
    assert out == data


@pytest.mark.xfail(strict=True, raises=ZstdError,
                   reason="#1125: Huffman weights that sum to a power of two")
def test_huffman_weights_summing_to_a_power_of_two_decode() -> None:
    """A frame hypothesis found (zstd 1.5.7, level 13): one direct
    weight of 1, so two symbols of weight 1 (RFC 8878 4.2.1.3)."""
    data = b"\x00" * 11 + b"\x01\x00\x01\x00\x01"
    frame = bytes.fromhex("28b52ffd00004d0000024101801015000100")
    assert decompress(frame, max_output_size=len(data)) == data


@st.composite
def _damaged(draw: st.DrawFn) -> bytes:
    frame = bytearray(_compress(
        draw(_plain()), draw(st.integers(1, 9)), draw(st.booleans()), True))
    how = draw(st.sampled_from(["cut", "change", "both", "magic"]))
    if how == "magic":
        return _MAGIC + draw(st.binary(max_size=512))
    if how in ("change", "both"):
        for _ in range(draw(st.integers(1, 6))):
            frame[draw(st.integers(0, len(frame) - 1))] = draw(st.integers(0, 255))
    if how in ("cut", "both"):
        del frame[draw(st.integers(0, len(frame) - 1)):]
    return bytes(frame)


@given(_damaged())
def test_a_damaged_frame_gives_bytes_or_zstd_error(frame: bytes) -> None:
    try:
        out = decompress(frame, max_output_size=1 << 20)
    except ZstdError:
        return
    assert isinstance(out, bytes)
    assert len(out) <= 1 << 20


@given(st.binary(max_size=2048))
def test_any_bytes_give_bytes_or_zstd_error(data: bytes) -> None:
    try:
        out = decompress(data, max_output_size=1 << 16)
    except ZstdError:
        return
    assert isinstance(out, bytes)
