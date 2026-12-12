"""Decimal-only monetary rounding and invoice round-off helpers."""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MONEY_QUANT = Decimal("0.01")
RUPEE_QUANT = Decimal("1")
MAX_ROUND_OFF = Decimal("0.50")

_WORD_UNITS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_WORD_SCALES: dict[str, int] = {
    "hundred": 100,
    "thousand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "million": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}


def _to_decimal(value: Decimal | int | str, *, field_label: str = "amount") -> Decimal:
    """Convert Decimal, int, or numeric string to a finite Decimal; forbid float and bool."""
    if isinstance(value, bool):
        raise ValueError(
            f"Invalid {field_label}: expected Decimal, int, or numeric string, "
            f"got bool ({value!r})."
        )
    if isinstance(value, float):
        raise ValueError(
            f"Invalid {field_label}: float values are forbidden for monetary precision; "
            f"expected Decimal, int, or numeric string, got float ({value!r})."
        )
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(
                f"Invalid {field_label}: expected a numeric string, got empty string."
            )
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(
                f"Invalid {field_label}: expected a valid decimal number, got '{value}'."
            ) from exc
    else:
        raise ValueError(
            f"Invalid {field_label}: expected Decimal, int, or numeric string, "
            f"got {type(value).__name__} ({value!r})."
        )

    if not parsed.is_finite():
        raise ValueError(
            f"Invalid {field_label}: expected a finite decimal number, got {parsed!r}."
        )
    return parsed


def to_money(value: Decimal | int | str) -> Decimal:
    """Round a monetary value to 2 decimal places using ROUND_HALF_UP."""
    return _to_decimal(value, field_label="monetary amount").quantize(
        MONEY_QUANT,
        rounding=ROUND_HALF_UP,
    )


def round_to_nearest_rupee(value: Decimal | int | str) -> Decimal:
    """Round a monetary value to the nearest rupee (with .00 scale) using ROUND_HALF_UP."""
    amount = to_money(value)
    return amount.quantize(RUPEE_QUANT, rounding=ROUND_HALF_UP).quantize(MONEY_QUANT)


def calculate_round_off(pre_round_total: Decimal | int | str) -> tuple[Decimal, Decimal]:
    """Compute (round_off, rounded_total) to the nearest rupee.

    The returned round_off is guaranteed to lie within [-0.50, +0.50].
    """
    amount = to_money(pre_round_total)
    rounded_total = round_to_nearest_rupee(amount)
    round_off = to_money(rounded_total - amount)
    return round_off, rounded_total


def is_valid_round_off(round_off: Decimal | int | str) -> bool:
    """Return True if round_off is within the allowed +-0.50 rupee window."""
    amount = to_money(round_off)
    return -MAX_ROUND_OFF <= amount <= MAX_ROUND_OFF


def _words_clause_to_int(words_clause: str) -> int | None:
    """Convert an Indian/English number words clause into an integer."""
    tokens = re.findall(r"[a-z]+", words_clause.lower())
    filtered = [
        tok
        for tok in tokens
        if tok not in {"and", "only", "rupees", "rupee", "inr", "rs", "indian", "paise", "paisa"}
    ]
    if not filtered:
        return None

    total = 0
    current = 0
    matched_any = False

    for tok in filtered:
        if tok in _WORD_UNITS:
            current += _WORD_UNITS[tok]
            matched_any = True
        elif tok == "hundred":
            current = (current or 1) * 100
            matched_any = True
        elif tok in _WORD_SCALES:
            scale = _WORD_SCALES[tok]
            total += (current or 1) * scale
            current = 0
            matched_any = True
        else:
            # Unknown non-numeric word prevents parsing arbitrary prose
            return None

    if not matched_any:
        return None
    return total + current


def parse_amount_in_words(text: str | None) -> Decimal | None:
    """Parse printed Indian/English 'Amount in words' from invoice text into Decimal."""
    if not text:
        return None

    lines = text.splitlines()
    captured: str | None = None
    label_re = re.compile(
        r"Amount\s+(?:Chargeable\s*\(in\s*words\)|in\s*words)\s*[:\-]?\s*(.*)$",
        flags=re.IGNORECASE,
    )
    for idx, line in enumerate(lines):
        match = label_re.search(line)
        if not match:
            continue
        first_part = re.sub(r"\bTaxable\s+Total\b.*$", "", match.group(1), flags=re.I).strip()
        if first_part:
            captured = first_part
            break
        if idx + 1 < len(lines):
            next_part = lines[idx + 1].strip()
            if next_part:
                captured = next_part
                break

    if not captured:
        return None

    # Handle optional 'and N paise' clause cleanly
    paise_val = 0
    rupees_part = captured
    paise_match = re.search(
        r"\b(?:and\s+)?([a-z\s-]+?)\s+pais(?:e|a)\b",
        captured,
        flags=re.IGNORECASE,
    )
    if paise_match:
        parsed_paise = _words_clause_to_int(paise_match.group(1))
        if parsed_paise is not None and 0 <= parsed_paise < 100:
            paise_val = parsed_paise
        rupees_part = captured[: paise_match.start()].strip()

    rupees_int = _words_clause_to_int(rupees_part)
    if rupees_int is None:
        return None
    return (Decimal(rupees_int) + Decimal(paise_val) / Decimal(100)).quantize(MONEY_QUANT)
