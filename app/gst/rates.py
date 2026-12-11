"""GST rate slabs and monetary comparison tolerance helpers."""

from collections.abc import Iterable
from decimal import Decimal

from app.config import get_settings
from app.gst.money import to_money

DEFAULT_ALLOWED_GST_RATES: tuple[Decimal, ...] = (
    Decimal("0"),
    Decimal("0.25"),
    Decimal("3"),
    Decimal("5"),
    Decimal("12"),
    Decimal("18"),
    Decimal("28"),
    Decimal("40"),
)
DEFAULT_LINE_TOLERANCE = Decimal("1.00")
DEFAULT_INVOICE_TOLERANCE = Decimal("1.00")


def get_allowed_gst_rates() -> tuple[Decimal, ...]:
    """Return configured allowed GST rate slabs from application settings."""
    return get_settings().GST_ALLOWED_RATES


def get_line_tolerance() -> Decimal:
    """Return configured per-line monetary comparison tolerance in rupees."""
    return get_settings().GST_LINE_TOLERANCE


def get_invoice_tolerance() -> Decimal:
    """Return configured per-invoice monetary comparison tolerance in rupees."""
    return get_settings().GST_INVOICE_TOLERANCE


def is_allowed_gst_rate(
    rate: Decimal | int | str,
    allowed_rates: Iterable[Decimal] | None = None,
) -> bool:
    """Return True if rate matches one of the configured GST rate slabs."""
    normalized_rate = to_money(rate)
    slabs = allowed_rates if allowed_rates is not None else get_allowed_gst_rates()
    return any(normalized_rate == to_money(slab) for slab in slabs)


def within_tolerance(
    expected: Decimal | int | str,
    actual: Decimal | int | str,
    tolerance: Decimal | int | str | None = None,
) -> bool:
    """Return True if |expected - actual| is less than or equal to tolerance."""
    exp_amt = to_money(expected)
    act_amt = to_money(actual)
    tol_amt = to_money(tolerance if tolerance is not None else get_invoice_tolerance())
    return abs(exp_amt - act_amt) <= tol_amt
