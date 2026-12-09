"""Tests for the stdlib-only SLIP-0039 key-share primitive.

Covers the official SLIP-0039 test vectors (known-answer fixtures), property
round-trips for every K-of-N subset, threshold-failure detection, single-word /
single-share corruption detection, and every error branch the vectors do not
themselves reach (to keep the module at 100% line coverage).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.keyshare import (
    KeyShareError,
    check_share,
    combine_mnemonics,
    generate_mnemonics,
    recover_secret,
    slip39,
    split_secret,
)

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "keyshare"
_VECTORS = json.loads((_FIXTURES / "vectors.json").read_text())

# The official SLIP-0039 vectors are all encrypted with this passphrase.
_VECTOR_PASSPHRASE = b"TREZOR"

# A canonical 16-byte (128-bit) master secret used by the property tests.
_MS = bytes.fromhex("000102030405060708090a0b0c0d0e0f")


# --------------------------------------------------------------------------- #
# Official SLIP-0039 test vectors.
# --------------------------------------------------------------------------- #


def _split_vectors() -> tuple[list, list]:
    valid = [v for v in _VECTORS if v[2]]
    invalid = [v for v in _VECTORS if not v[2]]
    return valid, invalid


def test_vector_fixture_shape() -> None:
    """The committed fixture is the full official set (15 valid + 30 invalid)."""
    valid, invalid = _split_vectors()
    assert len(_VECTORS) == 45
    assert len(valid) == 15
    assert len(invalid) == 30


@pytest.mark.parametrize(
    "description, mnemonics, secret_hex",
    [(v[0], v[1], v[2]) for v in _VECTORS if v[2]],
    ids=[v[0] for v in _VECTORS if v[2]],
)
def test_official_valid_vectors(
    description: str, mnemonics: list[str], secret_hex: str
) -> None:
    assert combine_mnemonics(mnemonics, _VECTOR_PASSPHRASE).hex() == secret_hex


@pytest.mark.parametrize(
    "description, mnemonics",
    [(v[0], v[1]) for v in _VECTORS if not v[2]],
    ids=[v[0] for v in _VECTORS if not v[2]],
)
def test_official_invalid_vectors(description: str, mnemonics: list[str]) -> None:
    with pytest.raises(KeyShareError):
        combine_mnemonics(mnemonics, _VECTOR_PASSPHRASE)


def test_all_official_vectors_accounted_for() -> None:
    """Belt-and-braces: 15 decode to the expected secret, 30 raise."""
    decoded = raised = 0
    for _desc, mnemonics, secret_hex, _xprv in _VECTORS:
        if secret_hex:
            assert combine_mnemonics(mnemonics, _VECTOR_PASSPHRASE).hex() == secret_hex
            decoded += 1
        else:
            with pytest.raises(KeyShareError):
                combine_mnemonics(mnemonics, _VECTOR_PASSPHRASE)
            raised += 1
    assert (decoded, raised) == (15, 30)


# --------------------------------------------------------------------------- #
# Round-trip / property tests.
# --------------------------------------------------------------------------- #


def test_single_group_round_trip_no_passphrase() -> None:
    mnemonics = split_secret(_MS, threshold=2, count=3)
    assert recover_secret(mnemonics[:2]) == _MS


def test_single_group_round_trip_with_passphrase() -> None:
    mnemonics = split_secret(_MS, threshold=3, count=5, passphrase=b"hunter2")
    assert recover_secret(mnemonics[:3], b"hunter2") == _MS


def test_wrong_passphrase_yields_different_secret() -> None:
    """SLIP-0039 has no wrong-passphrase error; it just decrypts to junk."""
    mnemonics = split_secret(_MS, threshold=2, count=3, passphrase=b"right")
    assert recover_secret(mnemonics[:2], b"wrong") != _MS


@pytest.mark.parametrize("iteration_exponent", [0, 1, 2])
def test_iteration_exponents_round_trip(iteration_exponent: int) -> None:
    mnemonics = split_secret(
        _MS, threshold=2, count=3, passphrase=b"x", iteration_exponent=iteration_exponent
    )
    assert recover_secret(mnemonics[:2], b"x") == _MS


def test_every_k_of_n_subset_reconstructs() -> None:
    from itertools import combinations

    k, n = 3, 5
    mnemonics = split_secret(_MS, threshold=k, count=n, passphrase=b"pp")
    for subset in combinations(mnemonics, k):
        assert recover_secret(list(subset), b"pp") == _MS


def test_any_k_minus_one_subset_fails() -> None:
    from itertools import combinations

    k, n = 3, 5
    mnemonics = split_secret(_MS, threshold=k, count=n, passphrase=b"pp")
    for subset in combinations(mnemonics, k - 1):
        # k-1 shares either decode to the wrong secret or fail integrity.
        result: bytes | None
        try:
            result = recover_secret(list(subset), b"pp")
        except KeyShareError:
            result = None
        assert result != _MS


def test_threshold_one_round_trip() -> None:
    """threshold==1 takes the digest-free short-circuit in split and recover."""
    mnemonics = split_secret(_MS, threshold=1, count=1)
    assert recover_secret(mnemonics) == _MS
    assert len(mnemonics) == 1


def test_256_bit_secret_round_trip() -> None:
    secret = bytes(range(32))
    mnemonics = split_secret(secret, threshold=2, count=3)
    assert recover_secret(mnemonics[:2]) == secret
    assert len(mnemonics[0].split()) == 33


@pytest.mark.parametrize("extendable", [True, False])
def test_both_extendable_flags_round_trip(extendable: bool) -> None:
    mnemonics = generate_mnemonics(
        1, [(2, 3)], _MS, b"pw", 1, extendable=extendable
    )[0]
    assert combine_mnemonics(mnemonics[:2], b"pw") == _MS
    share = slip39.Share.from_mnemonic(mnemonics[0])
    assert share.extendable is extendable


def test_grouped_round_trip() -> None:
    """2-of-3 groups, each with its own member threshold."""
    groups = generate_mnemonics(
        2, [(2, 3), (3, 5), (1, 1)], _MS, b"pw"
    )
    # Take group 0 (any 2 of 3) and group 1 (any 3 of 5).
    subset = groups[0][:2] + groups[1][:3]
    assert combine_mnemonics(subset, b"pw") == _MS


# --------------------------------------------------------------------------- #
# Corruption detection.
# --------------------------------------------------------------------------- #


def test_single_corrupted_word_is_detected() -> None:
    """Flipping one word must fail (checksum), never silently mis-decode."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    words = mnemonics[0].split()
    # Replace a value word with a different valid word.
    swap = "academic" if words[8] != "academic" else "acid"
    words[8] = swap
    mnemonics[0] = " ".join(words)
    with pytest.raises(KeyShareError):
        recover_secret(mnemonics[:2])


def test_unknown_word_is_rejected() -> None:
    mnemonics = split_secret(_MS, threshold=2, count=3)
    bad = mnemonics[0].replace(mnemonics[0].split()[-1], "notaword", 1)
    with pytest.raises(KeyShareError, match="Unknown word"):
        recover_secret([bad] + mnemonics[1:2])


def test_foreign_share_is_rejected() -> None:
    """A share from a different secret is rejected, not silently combined.

    The two shares carry different random identifiers, so the mismatch is
    caught by the common-parameter check before interpolation. (The pure
    digest-mismatch path is covered by official vectors 13 and 32.)
    """
    a = split_secret(_MS, threshold=2, count=3, passphrase=b"p")
    b_secret = bytes(range(16, 32))
    b = split_secret(b_secret, threshold=2, count=3, passphrase=b"p")
    with pytest.raises(KeyShareError):
        recover_secret([a[0], b[0]], b"p")


# --------------------------------------------------------------------------- #
# Input-validation / error branches not reached by the official vectors.
# --------------------------------------------------------------------------- #


def test_short_secret_raises() -> None:
    with pytest.raises(KeyShareError, match="at least"):
        split_secret(b"too short", threshold=2, count=3)


def test_odd_length_secret_raises() -> None:
    with pytest.raises(KeyShareError, match="even number"):
        split_secret(bytes(17), threshold=2, count=3)


def test_non_ascii_passphrase_raises() -> None:
    with pytest.raises(KeyShareError, match="printable ASCII"):
        split_secret(_MS, threshold=2, count=3, passphrase=b"\xff")


def test_group_threshold_below_one_raises() -> None:
    with pytest.raises(KeyShareError, match="positive integer"):
        generate_mnemonics(0, [(2, 3)], _MS)


def test_group_threshold_exceeds_group_count_raises() -> None:
    with pytest.raises(KeyShareError, match="exceed the number of groups"):
        generate_mnemonics(2, [(2, 3)], _MS)


def test_member_threshold_one_with_multiple_shares_raises() -> None:
    with pytest.raises(KeyShareError, match="member threshold 1"):
        generate_mnemonics(1, [(1, 3)], _MS)


def test_split_secret_threshold_zero_raises() -> None:
    with pytest.raises(ValueError, match="positive integer"):
        slip39._split_secret(0, 3, _MS)


def test_split_secret_threshold_exceeds_count_raises() -> None:
    with pytest.raises(ValueError, match="must not exceed the number of shares"):
        slip39._split_secret(4, 3, _MS)


def test_split_secret_too_many_shares_raises() -> None:
    with pytest.raises(ValueError, match="must not exceed 16"):
        slip39._split_secret(2, 17, _MS)


def test_empty_mnemonic_list_raises() -> None:
    with pytest.raises(KeyShareError, match="empty"):
        combine_mnemonics([])


def test_empty_group_set_raises() -> None:
    with pytest.raises(KeyShareError, match="empty"):
        slip39._recover_ems({})


def test_insufficient_groups_raises() -> None:
    """Two groups required, only one supplied."""
    groups = generate_mnemonics(2, [(1, 1), (1, 1)], _MS)
    with pytest.raises(KeyShareError, match="Insufficient number"):
        combine_mnemonics(groups[0])


def test_wrong_number_of_groups_raises() -> None:
    """group_threshold == 2 but 3 distinct groups supplied."""
    groups = generate_mnemonics(2, [(1, 1), (1, 1), (1, 1)], _MS)
    supplied = [groups[0][0], groups[1][0], groups[2][0]]
    with pytest.raises(KeyShareError, match="Wrong number of mnemonic groups"):
        combine_mnemonics(supplied)


def test_wrong_member_count_in_group_raises() -> None:
    """A group needs 3 members but only 2 are supplied."""
    mnemonics = split_secret(_MS, threshold=3, count=5)
    with pytest.raises(KeyShareError, match="Wrong number of mnemonics"):
        combine_mnemonics(mnemonics[:2])


def test_mismatched_common_parameters_raises() -> None:
    """Two shares in *different* groups but with mismatched common parameters.

    A different group_index sidesteps the per-group parameter check, so the
    top-level "all mnemonics share the same common parameters" guard fires.
    """
    groups = generate_mnemonics(2, [(1, 1), (1, 1)], _MS)
    g0 = slip39.Share.from_mnemonic(groups[0][0])
    g1 = slip39.Share.from_mnemonic(groups[1][0])
    # Tamper g1's iteration exponent (a common parameter) and re-encode.
    forged = g1._replace(iteration_exponent=g1.iteration_exponent + 1)
    with pytest.raises(KeyShareError, match="must begin with the same"):
        combine_mnemonics([g0.mnemonic(), forged.mnemonic()])


def test_mismatched_group_parameters_raises() -> None:
    """Same common params, but member thresholds differ within a group index.

    We forge two shares that share common parameters but differ on a
    group-level parameter by re-encoding one share with a tweaked member
    threshold while keeping identifier/group params identical.
    """
    mnemonics = split_secret(_MS, threshold=2, count=3)
    s0 = slip39.Share.from_mnemonic(mnemonics[0])
    # A share in the same group index but with a different member_threshold.
    forged = s0._replace(member_threshold=s0.member_threshold + 1)
    with pytest.raises(KeyShareError, match="parameters don't match"):
        combine_mnemonics([mnemonics[0], forged.mnemonic()])


def test_more_than_threshold_shares_recover() -> None:
    """rc6 (#476 drill): the cards say "any K of N"; giving more than K
    (here 4 of a 2-of-5, plus one card twice) must still recover.  The C
    combiner does the same (recovery/tests/test_keyshare.c)."""
    mnemonics = split_secret(_MS, threshold=2, count=5)
    assert combine_mnemonics(mnemonics[:4]) == _MS
    assert combine_mnemonics([mnemonics[3], mnemonics[3], mnemonics[1]]) == _MS
    assert combine_mnemonics(list(reversed(mnemonics))) == _MS


def test_conflicting_shares_with_one_member_index_raise() -> None:
    """Two DIFFERENT shares claiming one member index cannot both be right."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    s0 = slip39.Share.from_mnemonic(mnemonics[0])
    s1 = slip39.Share.from_mnemonic(mnemonics[1])
    clash = s1._replace(member_index=s0.member_index)
    with pytest.raises(KeyShareError, match="indices must be unique"):
        combine_mnemonics([mnemonics[0], clash.mnemonic(), mnemonics[2]])


def test_duplicate_share_indices_raise() -> None:
    """Interpolation rejects a repeated x-coordinate."""
    shares = [slip39._RawShare(0, bytes(16)), slip39._RawShare(0, bytes(16))]
    with pytest.raises(KeyShareError, match="indices must be unique"):
        slip39._interpolate(shares, slip39.SECRET_INDEX)


def test_unequal_share_value_lengths_raise() -> None:
    shares = [slip39._RawShare(0, bytes(16)), slip39._RawShare(1, bytes(8))]
    with pytest.raises(KeyShareError, match="same length"):
        slip39._interpolate(shares, slip39.SECRET_INDEX)


def test_interpolate_at_known_x_returns_share_data() -> None:
    """Interpolating at an x that is already a share returns it verbatim."""
    data = bytes(range(16))
    shares = [slip39._RawShare(3, data), slip39._RawShare(7, bytes(16))]
    assert slip39._interpolate(shares, 3) == data


def test_short_mnemonic_raises() -> None:
    with pytest.raises(KeyShareError, match="at least"):
        slip39.Share.from_mnemonic("academic academic academic")


def test_too_long_mnemonic_padding_raises() -> None:
    """A mnemonic whose word count implies >8 padding bits is rejected."""
    valid = next(v for v in _VECTORS if v[2])[1][0]
    words = valid.split()
    # Append one extra word: 21 words -> padding_len = (10*(21-7))%16 = 12 > 8.
    bad = " ".join([*words, "academic"])
    with pytest.raises(KeyShareError, match="Invalid mnemonic length"):
        slip39.Share.from_mnemonic(bad)


def test_recover_secret_alias_matches_combine() -> None:
    mnemonics = split_secret(_MS, threshold=2, count=3, passphrase=b"z")
    assert recover_secret(mnemonics[:2], b"z") == combine_mnemonics(
        mnemonics[:2], b"z"
    )


# --------------------------------------------------------------------------- #
# 4-letter-prefix entry + per-share diagnostics (KEY-07).
# --------------------------------------------------------------------------- #


def _prefix4(mnemonic: str) -> str:
    """Return *mnemonic* with every word truncated to its first 4 letters."""
    return " ".join(w[:4] for w in mnemonic.split())


def test_prefix_words_accepted() -> None:
    """Every word typed as its 4-letter prefix recovers byte-identically."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    full = recover_secret(mnemonics[:2])
    prefixed = recover_secret([_prefix4(m) for m in mnemonics[:2]])
    assert prefixed == full == _MS


def test_prefix_words_accepted_mixed_full_and_prefix() -> None:
    """A mix of full words and 4-letter prefixes in one share still works."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    words = mnemonics[0].split()
    mixed = " ".join(w if i % 2 else w[:4] for i, w in enumerate(words))
    assert recover_secret([mixed, mnemonics[1]]) == _MS


def test_three_letter_token_rejected() -> None:
    """A 3-letter token is below the unique-prefix length and is rejected."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    words = mnemonics[0].split()
    bad = " ".join([words[0][:3], *words[1:]])
    assert check_share(bad) is not None
    with pytest.raises(KeyShareError, match="Unknown word"):
        recover_secret([bad, mnemonics[1]])


def test_full_word_wins_over_prefix() -> None:
    """An exact full word always resolves to itself.

    'academic' (index 0) and e.g. 'academy'-like neighbours share no exact
    collision, but the contract is that a full word never degrades to prefix
    logic; assert the index is the exact-match one.
    """
    assert slip39._word_index("academic") == slip39._WORD_TO_INDEX["academic"]


def test_check_share_names_word_position() -> None:
    """A mistyped word is reported with its 1-based position and the token."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    words = mnemonics[0].split()
    words[6] = "buidling"  # word 7: not a wordlist word, not a unique prefix
    reason = check_share(" ".join(words))
    assert reason is not None
    assert "word 7" in reason
    assert "buidling" in reason


def test_check_share_valid_returns_none() -> None:
    """A valid share passes the per-share check with no message."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    assert check_share(mnemonics[0]) is None
    assert check_share(_prefix4(mnemonics[0])) is None


#: Said by the per-share check when the words fail the share's checksum:
#: the word count, not "checksum FAILED" (#1008).
_WRONG_OR_MISSING = (
    "it has {} words, and a word is wrong or missing: "
    "compare the number of words with the card, then each word"
)


def test_check_share_bad_checksum() -> None:
    """A share whose checksum fails is reported by its word count (#1008)."""
    mnemonics = split_secret(_MS, threshold=2, count=3)
    words = mnemonics[0].split()
    # Disturb the RS1024 checksum: swap the last word with the nearest
    # different one (two changed words are always detected).  Swapping
    # the last two failed when the random share ended in a repeated word.
    i = next(i for i in range(len(words) - 2, -1, -1) if words[i] != words[-1])
    words[-1], words[i] = words[i], words[-1]
    assert check_share(" ".join(words)) == _WRONG_OR_MISSING.format(20)


def test_check_share_too_few_words() -> None:
    """A truncated share names the word count and the minimum."""
    assert (check_share("academic academic academic")
            == "it has 3 words, and a share card has at least 20")


def test_check_share_one_word_short_names_the_count() -> None:
    """#1008: a card typed one word short said "checksum FAILED".  A
    28-word share less one word has 27, a length a share may have, so
    only the checksum catches it: the count is named, and the card's
    heading ("THE SHARE WORDS (28 words; ...)") gives the right one."""
    share = split_secret(bytes(range(26)), threshold=2, count=3)[0].split()
    assert len(share) == 28
    del share[10]
    assert check_share(" ".join(share)) == _WRONG_OR_MISSING.format(27)


def test_check_share_a_word_typed_twice_names_the_count() -> None:
    """#1008: 29 words is a length no share has (its padding would be 12
    bits), so a word typed twice is named as missing or doubled."""
    share = split_secret(bytes(range(26)), threshold=2, count=3)[0].split()
    share.insert(5, share[5])
    assert check_share(" ".join(share)) == (
        "it has 29 words, and no share card has that many: "
        "a word is missing or typed twice")
