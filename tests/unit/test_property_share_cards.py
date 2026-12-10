"""Property tests of the share-card text and the share check (#1104).

The heir types share cards, or feeds the combiner card files.  The
parsing in ``lcsas.keyshare`` (``check_share``, ``extract_mnemonic``,
``split_shares``, ``combine_mnemonics``) must never crash on what it is
given, and must read back what the encoder wrote:

- round trip: a password, split k-of-n, comes back from any k shares in
  any order; each share checks clean, and comes back out of its printed
  card text (and out of k cards run together), whatever the case,
  spacing, 4-letter prefixes and card numbers it is typed with;
- one changed word is caught by the share's own check (RS1024);
- any text or bytes: the documented results only (a reason string or
  ``None``; a share or :class:`KeyShareError`), never another exception.
"""

from __future__ import annotations

import functools
import re

from hypothesis import given
from hypothesis import strategies as st

from lcsas.cli.main import _share_card_text
from lcsas.keyshare import (
    KeyShareError,
    check_share,
    combine_mnemonics,
    decode_master_secret,
    decode_share_text,
    encode_master_secret,
    extract_mnemonic,
    split_secret,
    split_shares,
)
from lcsas.keyshare.wordlist import WORDLIST

from .hypothesis_profile import examples


@functools.cache
def _shares(password: bytes, threshold: int, count: int) -> tuple[str, ...]:
    """One split, the same every time it is asked for (a split is random,
    and hypothesis replays an example: it must see the same shares).
    Iteration exponent 0 keeps it cheap; the share format is the same."""
    return tuple(split_secret(encode_master_secret(password), threshold, count,
                              iteration_exponent=0))


@st.composite
def _split(draw: st.DrawFn) -> tuple[bytes, int, list[str]]:
    """(password, threshold, shares) of one split: 1-of-1, or k-of-n with
    k >= 2 (SLIP-0039 refuses 1-of-n for n > 1)."""
    password = draw(st.binary(min_size=1, max_size=80))
    count = draw(st.integers(1, 5))
    threshold = 1 if count == 1 else draw(st.integers(2, count))
    return password, threshold, list(_shares(password, threshold, count))


@examples(60)
@given(_split(), st.randoms(use_true_random=False))
def test_any_k_shares_give_the_password_back(
    case: tuple[bytes, int, list[str]], rnd: object,
) -> None:
    password, threshold, shares = case
    for share in shares:
        assert check_share(share) is None
    picked = rnd.sample(shares, threshold)  # type: ignore[attr-defined]
    assert decode_master_secret(combine_mnemonics(picked)) == password


def _typed(share: str, draw: st.DrawFn) -> str:
    """*share* as a person might type it: any case, 4-letter prefixes,
    card numbers beside the words, spaces and tabs, rows of words."""
    words = []
    for n, word in enumerate(share.split(), start=1):
        if len(word) > 4 and draw(st.booleans()):
            word = word[:4]
        word = "".join(c.upper() if draw(st.booleans()) else c for c in word)
        if draw(st.booleans()):
            word = f"{n}{draw(st.sampled_from(['', '.', ')']))} {word}"
        words.append(word)
    out = []
    row = draw(st.integers(1, 8))
    for i in range(0, len(words), row):
        sep = draw(st.sampled_from([" ", "  ", "\t", " \t "]))
        out.append(sep.join(words[i:i + row]))
    return "\n".join(out)


@examples(60)
@given(_split(), st.data())
def test_a_share_comes_back_out_of_its_card_and_its_typing(
    case: tuple[bytes, int, list[str]], data: st.DataObject,
) -> None:
    _password, threshold, shares = case
    share = shares[0]
    card = _share_card_text("Family documents", 1, threshold, len(shares),
                            share, "2026-12-09", 1234)
    assert extract_mnemonic(card) == share
    assert extract_mnemonic(_typed(share, data.draw)) == share


@examples(60)
@given(_split(), st.data())
def test_cards_run_together_give_each_share_once(
    case: tuple[bytes, int, list[str]], data: st.DataObject,
) -> None:
    password, threshold, shares = case
    text = "\n\n".join(
        _share_card_text("Family documents", i, threshold, len(shares), s,
                         "2026-12-09", 1234)
        for i, s in enumerate(shares, start=1))
    if data.draw(st.booleans()):
        text = text.replace("\n", "\r\n")
    found, _skipped = split_shares(text)
    assert [m for _line, m in found] == shares
    assert decode_master_secret(
        combine_mnemonics([m for _line, m in found][:threshold])) == password


@examples(60)
@given(_split(), st.data())
def test_one_changed_word_is_named_by_the_check(
    case: tuple[bytes, int, list[str]], data: st.DataObject,
) -> None:
    words = case[2][0].split()
    at = data.draw(st.integers(0, len(words) - 1))
    other = data.draw(st.sampled_from(WORDLIST).filter(lambda w: w != words[at]))
    words[at] = other
    reason = check_share(" ".join(words))
    assert reason is not None and reason.strip()


_WORDISH = st.one_of(
    st.sampled_from(WORDLIST[:64]),
    st.from_regex(re.compile(r"[a-z]{1,9}"), fullmatch=True),
    st.from_regex(re.compile(r"[0-9]{1,3}[.)]?"), fullmatch=True),
    st.text(max_size=6),
)
_TEXT = st.one_of(
    st.text(max_size=300),
    st.lists(st.lists(_WORDISH, max_size=24).map(" ".join), max_size=8)
    .map("\n".join),
)


@given(_TEXT)
def test_check_share_answers_none_or_a_reason(text: str) -> None:
    reason = check_share(text)
    assert reason is None or (isinstance(reason, str) and reason)


@given(_TEXT)
def test_extract_mnemonic_gives_a_share_or_key_share_error(text: str) -> None:
    try:
        out = extract_mnemonic(text, "card.txt")
    except KeyShareError:
        return
    assert isinstance(out, str) and out


@given(_TEXT)
def test_split_shares_reads_any_text(text: str) -> None:
    found, skipped = split_shares(text)
    assert skipped >= 0
    for line, share in found:
        assert line >= 1 and share == share.strip()


@examples(100)
@given(st.lists(_TEXT, max_size=4))
def test_combine_gives_bytes_or_key_share_error(texts: list[str]) -> None:
    try:
        out = combine_mnemonics(texts)
    except KeyShareError:
        return
    assert isinstance(out, bytes)


@given(st.one_of(
    st.binary(max_size=200),
    st.binary(max_size=200).map(lambda b: b"\xff\xfe" + b),
    st.binary(max_size=200).map(lambda b: b"\xfe\xff" + b),
    st.binary(max_size=200).map(lambda b: b"\xef\xbb\xbf" + b),
))
def test_any_share_file_bytes_decode_to_text(data: bytes) -> None:
    assert isinstance(decode_share_text(data), str)
