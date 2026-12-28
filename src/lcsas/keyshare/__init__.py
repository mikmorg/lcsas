"""SLIP-0039 Shamir Secret Sharing for LCSAS password splits.

Pure-Python, stdlib-only.  Splits a master secret (in LCSAS, a repository's
password) into ``N`` checksummed word-mnemonic shares with a ``K``-of-``N``
threshold; any ``K`` shares reconstruct the secret, ``K-1`` reveal nothing about
it but roughly how long it is (the number of words).

Public API:

- :func:`generate_mnemonics` -- full grouped split.
- :func:`split_secret` / :func:`recover_secret` -- single-group convenience.
- :func:`combine_mnemonics` -- recombine shares.
- :class:`KeyShareError` -- raised on any failure (too few shares, bad
  checksum, integrity/digest failure, mismatched parameters, etc.).
"""

from __future__ import annotations

from .cards import (
    decode_share_text,
    extract_mnemonic,
    is_mistyped_share_line,
    is_mnemonic_line,
    is_number_token,
    is_share_line,
    normalize_share_line,
    read_share_stream,
    split_shares,
)
from .codec import decode_master_secret, encode_master_secret
from .slip39 import (
    KeyShareError,
    check_share,
    combine_mnemonics,
    generate_mnemonics,
    recover_secret,
    share_identifier,
    split_secret,
)

__all__ = [
    "KeyShareError",
    "check_share",
    "combine_mnemonics",
    "decode_master_secret",
    "decode_share_text",
    "read_share_stream",
    "encode_master_secret",
    "extract_mnemonic",
    "generate_mnemonics",
    "is_mistyped_share_line",
    "is_mnemonic_line",
    "is_number_token",
    "is_share_line",
    "normalize_share_line",
    "recover_secret",
    "share_identifier",
    "split_secret",
    "split_shares",
]
