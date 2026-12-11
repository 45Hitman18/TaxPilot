"""Decimal-only monetary rounding and invoice round-off helpers."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MONEY_QUANT = Decimal("0.01")
RUPEE_QUANT = Decimal("1")
MAX_ROUND_OFF = Decimal("0.50")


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
