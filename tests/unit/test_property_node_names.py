"""Property tests of ``unescape_node_name`` (#1104).

A stored node name is escaped text (issue #781).  The reader decodes it
to the bytes it creates; text no encoder writes raises
:class:`NameDecodeError`, the function's one documented error.

- round trip: any bytes, escaped by a test-side encoder that picks at
  random among the spellings the escape rules allow for each character
  (literal, its short escape, ``\\xHH`` per byte, ``\\uHHHH``,
  ``\\UHHHHHHHH``), decode to the same bytes;
- any text: bytes or ``NameDecodeError``, nothing else;
- ``node_name_refusal`` takes any bytes, on every host rule, and
  answers ``None`` or a reason string.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from lcsas.restore.restic_fallback import (
    NameDecodeError,
    node_name_refusal,
    unescape_node_name,
)

# The short escapes (restic_fallback._NAME_ESCAPES), by the byte they mean.
_SHORT = {
    ord("\\"): "\\\\", ord('"'): '\\"', ord("'"): "\\'", ord("`"): "\\`",
    0x07: "\\a", 0x08: "\\b", 0x0C: "\\f", 0x0A: "\\n",
    0x0D: "\\r", 0x09: "\\t", 0x0B: "\\v",
}


def _pieces(raw: bytes) -> list[tuple[str, bytes]]:
    """*raw* cut into characters (valid UTF-8) and stray bytes."""
    out: list[tuple[str, bytes]] = []
    i = 0
    while i < len(raw):
        for width in (1, 2, 3, 4):
            chunk = raw[i:i + width]
            try:
                ch = chunk.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1:
                out.append((ch, chunk))
                i += width
                break
        else:
            out.append(("", raw[i:i + 1]))
            i += 1
    return out


def escape_name(raw: bytes, draw: st.DrawFn) -> str:
    """One valid escaped spelling of the name *raw*, chosen by *draw*
    among those the escape rules allow for each character."""
    text: list[str] = []
    for ch, chunk in _pieces(raw):
        ways = ["bytes"]
        if ch:
            cp = ord(ch)
            surrogate = 0xD800 <= cp <= 0xDFFF
            if ch != "\\" and not surrogate:
                ways.append("literal")
            if not surrogate:
                ways.append("U")
                if cp <= 0xFFFF:
                    ways.append("u")
            if len(chunk) == 1 and chunk[0] in _SHORT:
                ways.append("short")
        how = draw(st.sampled_from(ways))
        if how == "literal":
            text.append(ch)
        elif how == "short":
            text.append(_SHORT[chunk[0]])
        elif how == "u":
            text.append(f"\\u{ord(ch):04{draw(st.sampled_from('xX'))}}")
        elif how == "U":
            text.append(f"\\U{ord(ch):08x}")
        else:
            text.extend(f"\\x{b:02{draw(st.sampled_from('xX'))}}" for b in chunk)
    return "".join(text)


@st.composite
def _escaped(draw: st.DrawFn) -> tuple[bytes, str]:
    """(raw name bytes, one valid escaped spelling of them)."""
    raw = draw(st.one_of(
        st.binary(max_size=40),
        st.text(max_size=20).map(lambda t: t.encode("utf-8", "surrogatepass")),
        st.lists(st.sampled_from([b"\\", b'"', b"'", b"`", b"\n", b"\t",
                                  b"\x07", b"\xff", b"\xc3\xa9", b"x", b"\x00"]),
                 max_size=12).map(b"".join),
    ))
    return raw, escape_name(raw, draw)


@given(_escaped())
def test_any_name_round_trips_through_its_escapes(case: tuple[bytes, str]) -> None:
    raw, stored = case
    assert unescape_node_name(stored) == raw


_ESCAPE_ALPHABET = st.sampled_from(
    list("\\xuU0123456789abcdefABCDEFgnrtv\"'`") + ["\ud800", "é", "\x00", "/"])


@given(st.one_of(st.text(max_size=40),
                 st.lists(_ESCAPE_ALPHABET, max_size=24).map("".join)))
def test_any_text_gives_bytes_or_name_decode_error(stored: str) -> None:
    try:
        out = unescape_node_name(stored)
    except NameDecodeError:
        return
    assert isinstance(out, bytes)


@given(st.binary(max_size=600), st.booleans(), st.booleans())
def test_any_bytes_get_none_or_a_reason(raw: bytes, windows: bool, macos: bool) -> None:
    why = node_name_refusal(raw, windows=windows, macos=macos)
    assert why is None or (isinstance(why, str) and why)
    if raw in (b"", b".", b"..") or b"/" in raw or b"\0" in raw:
        assert why is not None
