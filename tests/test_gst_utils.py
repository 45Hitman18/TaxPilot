"""Unit tests for GST state codes, Decimal money rounding, and rate slabs."""

from decimal import Decimal

import pytest

from app.config import Settings
from app.gst.money import (
    calculate_round_off,
    is_valid_round_off,
    round_to_nearest_rupee,
    to_money,
)
from app.gst.rates import (
    DEFAULT_ALLOWED_GST_RATES,
    get_allowed_gst_rates,
    get_invoice_tolerance,
    get_line_tolerance,
    is_allowed_gst_rate,
    within_tolerance,
)
from app.gst.state_codes import (
    GST_STATE_CODES,
    is_valid_state_code,
    resolve_state_code,
    state_name_of,
)


def test_state_code_lookup_and_resolution() -> None:
    """Verify state codes map accurately and resolve both names and numeric codes."""
    assert len(GST_STATE_CODES) == 37
    assert state_name_of("24") == "Gujarat"
    assert state_name_of("27") == "Maharashtra"
    assert state_name_of("29") == "Karnataka"
    assert state_name_of("97") == "Other Territory"
    assert state_name_of("99") is None

    assert is_valid_state_code("24") is True
    assert is_valid_state_code("25") is False

    assert resolve_state_code("24") == "24"
    assert resolve_state_code("7") == "07"
    assert resolve_state_code("  gujarat ") == "24"
    assert resolve_state_code("Dadra & Nagar Haveli and Daman & Diu") == "26"
    assert resolve_state_code("Jammu & Kashmir") == "01"

    with pytest.raises(ValueError, match="Unknown GST state"):
        resolve_state_code("Atlantis")

    with pytest.raises(ValueError, match="Unknown GST state code"):
        resolve_state_code("25")


def test_to_money_round_half_up_and_forbids_float() -> None:
    """Verify to_money rounds HALF_UP to 2 decimals and rejects float/bool."""
    assert to_money(Decimal("10.005")) == Decimal("10.01")
    assert to_money(Decimal("10.004")) == Decimal("10.00")
    assert to_money("99.995") == Decimal("100.00")
    assert to_money(42) == Decimal("42.00")

    with pytest.raises(ValueError, match="float"):
        to_money(10.5)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="bool"):
        to_money(True)  # type: ignore[arg-type]


def test_invoice_round_off_helper() -> None:
    """Verify nearest-rupee round-off stays within [-0.50, +0.50]."""
    assert round_to_nearest_rupee(Decimal("1180.49")) == Decimal("1180.00")
    assert round_to_nearest_rupee(Decimal("1180.50")) == Decimal("1181.00")

    round_off_down, total_down = calculate_round_off(Decimal("1180.49"))
    assert round_off_down == Decimal("-0.49")
    assert total_down == Decimal("1180.00")
    assert is_valid_round_off(round_off_down) is True

    round_off_up, total_up = calculate_round_off(Decimal("1180.50"))
    assert round_off_up == Decimal("0.50")
    assert total_up == Decimal("1181.00")
    assert is_valid_round_off(round_off_up) is True

    assert is_valid_round_off(Decimal("-0.50")) is True
    assert is_valid_round_off(Decimal("0.51")) is False
    assert is_valid_round_off(Decimal("-0.51")) is False


def test_gst_rate_slabs_and_tolerances() -> None:
    """Verify default GST rate slabs, tolerances, and Settings parsing."""
    expected_slabs = (
        Decimal("0"),
        Decimal("0.25"),
        Decimal("3"),
        Decimal("5"),
        Decimal("12"),
        Decimal("18"),
        Decimal("28"),
        Decimal("40"),
    )
    assert DEFAULT_ALLOWED_GST_RATES == expected_slabs
    assert get_allowed_gst_rates() == expected_slabs
    assert get_line_tolerance() == Decimal("1.00")
    assert get_invoice_tolerance() == Decimal("1.00")

    for slab in expected_slabs:
        assert is_allowed_gst_rate(slab) is True
    assert is_allowed_gst_rate(Decimal("14")) is False

    assert within_tolerance(Decimal("100.00"), Decimal("101.00")) is True
    assert within_tolerance(Decimal("100.00"), Decimal("101.01")) is False

    custom = Settings(_env_file=None, GST_ALLOWED_RATES="0,5,18,40", GST_LINE_TOLERANCE="0.50")
    assert custom.GST_ALLOWED_RATES == (
        Decimal("0"),
        Decimal("5"),
        Decimal("18"),
        Decimal("40"),
    )
    assert custom.GST_LINE_TOLERANCE == Decimal("0.50")
