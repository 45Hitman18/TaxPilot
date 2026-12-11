"""Indian GSTIN format validation, mod-36 checksum verification, and test generators."""

import random
import re
import string

from app.gst.state_codes import GST_STATE_CODES, resolve_state_code

GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

_PAN_ENTITY_CHARS = "ABCFGHLJPT"
_ENTITY_NUMBERS = "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

_POSITION_RULES: tuple[tuple[str, str], ...] = (
    ("0123456789", "a digit 0-9 (state code)"),
    ("0123456789", "a digit 0-9 (state code)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    ("0123456789", "a digit 0-9 (PAN)"),
    ("0123456789", "a digit 0-9 (PAN)"),
    ("0123456789", "a digit 0-9 (PAN)"),
    ("0123456789", "a digit 0-9 (PAN)"),
    (string.ascii_uppercase, "an uppercase letter A-Z (PAN)"),
    (_ENTITY_NUMBERS, "a non-zero alphanumeric character 1-9 or A-Z (entity number)"),
    ("Z", "literal uppercase 'Z'"),
    (GSTIN_CHARSET, "an alphanumeric checksum character 0-9 or A-Z"),
)


def compute_checksum(first14: str) -> str:
    """Compute the 15th GSTIN check character for a 14-character uppercase prefix."""
    if not isinstance(first14, str) or len(first14) != 14:
        actual_len = len(first14) if isinstance(first14, str) else type(first14).__name__
        raise ValueError(
            "Invalid GSTIN prefix length: expected 14 uppercase alphanumeric characters, "
            f"got {actual_len!r}."
        )
    if any(ch not in GSTIN_CHARSET for ch in first14):
        raise ValueError(
            "Invalid GSTIN prefix characters: expected only 0-9 and uppercase A-Z, "
            f"got '{first14}'."
        )

    total = 0
    for i, ch in enumerate(first14):
        factor = 1 if i % 2 == 0 else 2
        product = GSTIN_CHARSET.index(ch) * factor
        total += product // 36 + product % 36

    check_index = (36 - total % 36) % 36
    return GSTIN_CHARSET[check_index]


def is_valid_format(gstin: str) -> bool:
    """Return True if gstin strictly matches the 15-character uppercase GSTIN regex."""
    return isinstance(gstin, str) and bool(GSTIN_REGEX.fullmatch(gstin))


def is_valid_checksum(gstin: str) -> bool:
    """Return True if gstin is 15 valid charset characters with a matching check digit."""
    if not isinstance(gstin, str) or len(gstin) != 15:
        return False
    if any(ch not in GSTIN_CHARSET for ch in gstin):
        return False
    return gstin[14] == compute_checksum(gstin[:14])


def state_code_of(gstin: str) -> str:
    """Extract the 2-digit state code prefix from a GSTIN string."""
    if not isinstance(gstin, str) or len(gstin) < 2 or not gstin[:2].isdigit():
        raise ValueError(
            "Cannot extract GSTIN state code: expected at least 2 leading digits, "
            f"got {gstin!r}."
        )
    return gstin[:2]


def validate_gstin(gstin: str) -> list[str]:
    """Validate GSTIN length, positional format, state code, and checksum.

    Returns an empty list when valid, or a list of explicit problem descriptions.
    """
    if not isinstance(gstin, str) or not gstin:
        return [
            "Invalid GSTIN: expected a 15-character GSTIN string, "
            f"got {gstin!r}."
        ]

    problems: list[str] = []
    if len(gstin) != 15:
        problems.append(
            f"Wrong GSTIN length: expected 15 characters, got {len(gstin)} ('{gstin}')."
        )
        if len(gstin) >= 2 and gstin[:2].isdigit() and gstin[:2] not in GST_STATE_CODES:
            problems.append(
                "Unknown GST state code: expected a valid Indian GST state code, "
                f"got '{gstin[:2]}'."
            )
        return problems

    for idx, ch in enumerate(gstin):
        allowed_chars, expected_desc = _POSITION_RULES[idx]
        if ch not in allowed_chars:
            problems.append(
                f"Bad GSTIN format at position {idx + 1}: expected {expected_desc}, got '{ch}'."
            )

    if gstin[:2].isdigit() and gstin[:2] not in GST_STATE_CODES:
        problems.append(
            "Unknown GST state code: expected a valid Indian GST state code, "
            f"got '{gstin[:2]}'."
        )

    if all(ch in GSTIN_CHARSET for ch in gstin):
        expected_check = compute_checksum(gstin[:14])
        if gstin[14] != expected_check:
            problems.append(
                f"GSTIN checksum mismatch: expected '{expected_check}', found '{gstin[14]}'."
            )

    return problems


def is_valid_gstin(gstin: str) -> bool:
    """Return True if gstin passes format, state code, and checksum validation."""
    return len(validate_gstin(gstin)) == 0


def generate_fake_gstin(state_code: str, rng: random.Random | None = None) -> str:
    """Generate a format-valid, checksum-valid synthetic GSTIN for the given state."""
    resolved_state = resolve_state_code(state_code)
    generator = rng if rng is not None else random.Random()

    pan_prefix = "".join(generator.choices(string.ascii_uppercase, k=3))
    pan_entity = generator.choice(_PAN_ENTITY_CHARS)
    pan_fifth = generator.choice(string.ascii_uppercase)
    pan_digits = "".join(generator.choices(string.digits, k=4))
    pan_last = generator.choice(string.ascii_uppercase)
    entity_num = generator.choice(_ENTITY_NUMBERS)

    first14 = (
        f"{resolved_state}{pan_prefix}{pan_entity}{pan_fifth}"
        f"{pan_digits}{pan_last}{entity_num}Z"
    )
    return f"{first14}{compute_checksum(first14)}"


def corrupt_checksum(gstin: str) -> str:
    """Return a format-valid GSTIN whose 15th checksum character is guaranteed wrong."""
    if not is_valid_format(gstin):
        raise ValueError(
            "Cannot corrupt GSTIN checksum: expected a format-valid 15-character GSTIN, "
            f"got {gstin!r}."
        )

    valid_check = compute_checksum(gstin[:14])
    current_check = gstin[14]
    valid_idx = GSTIN_CHARSET.index(valid_check)

    candidate = GSTIN_CHARSET[(valid_idx + 1) % len(GSTIN_CHARSET)]
    if candidate == current_check:
        candidate = GSTIN_CHARSET[(valid_idx + 2) % len(GSTIN_CHARSET)]

    return f"{gstin[:14]}{candidate}"
