"""Byte counts in words for the owner."""

from __future__ import annotations


def size_text(n: int) -> str:
    """A size for owner output (#1009, #1227): GB from 0.1 GB up, else MB
    (or KB, or bytes), so a small volume does not read "0.0 GB".

    Decimal units: 1 GB is 1,000,000,000 bytes, as on the disc's box."""
    if n >= 10**8:
        return f"{n / 1e9:.1f} GB"
    if n >= 10**5:
        return f"{n / 1e6:.1f} MB"
    if n >= 1000:
        return f"{n / 1e3:.1f} KB"
    return f"{n:,} bytes"
