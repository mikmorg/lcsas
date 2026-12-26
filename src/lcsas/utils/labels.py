"""Volume label, UUID generation, and input sanitization utilities."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from lcsas.exceptions import InputError

_MAX_NAME_LENGTH = 128
_UNSAFE_PATTERN = re.compile(r'[/\\]|\.\.|[\x00]')


def sanitize_name(value: str, field: str = "name") -> str:
    """Sanitize an owner-provided name for use in filenames or catalog fields.

    Rejects:
      - Null bytes
      - Path separators (``/``, ``\\``)
      - Parent-directory traversals (``..``)
      - Empty strings
      - Strings exceeding 128 characters

    Args:
        value: The raw input as typed.
        field: Field name for error messages (e.g. ``"location"``).

    Returns:
        The stripped, validated string.

    Raises:
        InputError: If the value is invalid (a ValueError, #968).
    """
    from lcsas.exceptions import InputError

    value = value.strip()
    if not value:
        raise InputError(f"{field} must not be empty.")
    if len(value) > _MAX_NAME_LENGTH:
        raise InputError(
            f"{field} exceeds maximum length of {_MAX_NAME_LENGTH} characters."
        )
    if _UNSAFE_PATTERN.search(value):
        raise InputError(
            f"{field} contains unsafe characters "
            f"(path separators, '..', or null bytes): {value!r}"
        )
    return value


def file_name_part(value: str) -> str:
    """*value* made safe as part of one file name (#1086).

    Receipt files are named after the volume label and the location.  A
    name that :func:`sanitize_name` accepts is returned unchanged, so
    receipt names stay what they always were; in a location recorded
    before names were checked, each path separator, ``..`` or NUL becomes
    ``-``.
    """
    return _UNSAFE_PATTERN.sub("-", value)


_ISO9660_LABEL_MAX_LEN = 32


def generate_volume_label(
    prefix: str = "LCSAS",
    media_type: str = "BD",
    seq_num: int = 1,
) -> str:
    """Generate a human-readable volume label.

    Format: {PREFIX}_{MEDIA}_{YYYY}_{SEQ:04d}, where MEDIA is the media
    type's ``label_name`` with MDISC shortened to MD and BDXL to BX.
    Examples: LCSAS_BD25_2026_0001 (BD25), LCSAS_MD100_2026_0003 (MDISC100)

    Sequence numbers use 4 digits (up to 9999) and grow automatically
    beyond that if needed.

    Raises:
        ValueError: If the generated label exceeds the ISO 9660 maximum of
            32 characters.
    """
    year = datetime.now(UTC).strftime("%Y")
    media_short = media_type.replace("MDISC", "MD").replace("BDXL", "BX")
    width = max(4, len(str(seq_num)))
    label = f"{prefix}_{media_short}_{year}_{seq_num:0{width}d}"
    if len(label) > _ISO9660_LABEL_MAX_LEN:
        raise InputError(
            f"Generated volume label '{label}' exceeds ISO 9660 maximum "
            f"of {_ISO9660_LABEL_MAX_LEN} characters ({len(label)} chars). "
            f"Shorten label_prefix or use a shorter media type name."
        )
    return label


def generate_uuid() -> str:
    """Generate a new UUID v4 string for volume identification."""
    return str(uuid.uuid4())


def generate_session_id() -> str:
    """Generate a collision-safe burn session ID.

    Format: ISO timestamp (microseconds) + short UUID suffix.
    """
    ts = datetime.now(UTC).isoformat(timespec="microseconds")
    short_uuid = uuid.uuid4().hex[:8]
    return f"{ts}-{short_uuid}"


def next_seq_num(existing_labels: list[str], prefix: str = "LCSAS") -> int:
    """Determine the next sequence number based on existing volume labels.

    Parses labels matching the format PREFIX_*_YYYY_SEQ and returns max + 1.
    Returns 1 if no matching labels exist.  A prefix may itself hold
    ``_`` (``MY_ARCH``, #1094), so the prefix is matched as a whole.

    The catalog numbers labels across every prefix instead
    (:func:`lcsas.db.label_mark.next_label_seq`).
    """
    max_seq = 0
    for label in existing_labels:
        if not label.startswith(prefix + "_"):
            continue
        parts = label[len(prefix) + 1:].split("_")
        if len(parts) >= 3:
            try:
                seq = int(parts[-1])
                max_seq = max(max_seq, seq)
            except ValueError:
                continue
    return max_seq + 1
