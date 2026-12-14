"""Property-based tests using Hypothesis for GSTINs, money, splitting, formatting, and numbers."""

import random
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from app.extraction.pipeline import normalize_invoice_number
from app.gst.gstin import generate_fake_gstin, is_valid_gstin, state_code_of, validate_gstin
from app.gst.money import to_money
from app.gst.state_codes import GST_STATE_CODES
from app.validation.rules import _fmt_inr

_VALID_STATE_CODES = sorted(GST_STATE_CODES.keys())


@given(
    state_code=st.sampled_from(_VALID_STATE_CODES),
    seed=st.integers(min_value=0, max_value=2**32 - 1),
)
@settings(max_examples=150)
def test_gstin_generate_validate_round_trip(state_code: str, seed: int) -> None:
    """Generated GSTINs always pass format, checksum, and state-code validation."""
    rng = random.Random(seed)
    gstin = generate_fake_gstin(state_code, rng=rng)
    assert is_valid_gstin(gstin)
    assert validate_gstin(gstin) == []
    assert state_code_of(gstin) == state_code


@given(
    amounts=st.lists(
        st.decimals(min_value="0.01", max_value="99999.99", places=2, allow_nan=False),
        min_size=1,
        max_size=40,
    )
)
@settings(max_examples=150)
def test_decimal_money_sums_never_drift(amounts: list[Decimal]) -> None:
    """Summing quantized Decimal money values is associative and exact to 2 decimal places."""
    quantized = [to_money(a) for a in amounts]
    forward_sum = sum(quantized, Decimal("0.00"))
    reverse_sum = sum(reversed(quantized), Decimal("0.00"))
    assert forward_sum == reverse_sum
    assert to_money(forward_sum) == forward_sum


@given(
    taxable=st.decimals(min_value="0.01", max_value="500000.00", places=2, allow_nan=False),
    rate=st.sampled_from([Decimal("0"), Decimal("5"), Decimal("12"), Decimal("18"), Decimal("28")]),
)
@settings(max_examples=150)
def test_cgst_sgst_split_with_odd_paise(taxable: Decimal, rate: Decimal) -> None:
    """Intra-state CGST and SGST halves are equal and never drift from half-rate rounding."""
    half_rate = rate / Decimal("200")
    cgst = to_money(taxable * half_rate)
    sgst = to_money(taxable * half_rate)
    assert cgst == sgst
    full_tax = to_money(taxable * (rate / Decimal("100")))
    # At most 1 paisa difference between 2 * round(x/2) and round(x) on odd paise
    assert abs((cgst + sgst) - full_tax) <= Decimal("0.01")


@given(
    value=st.decimals(min_value="0.00", max_value="99999999.99", places=2, allow_nan=False)
)
@settings(max_examples=150)
def test_indian_number_formatting_round_trip(value: Decimal) -> None:
    """Formatting to Indian INR grouping and stripping ₹ + commas recovers the exact Decimal."""
    formatted = _fmt_inr(value)
    assert formatted.startswith("₹")
    parsed = to_money(formatted.replace("₹", "").replace(",", "").strip())
    assert parsed == to_money(value)


@given(raw=st.text(min_size=0, max_size=40))
@settings(max_examples=150)
def test_invoice_number_normalization_is_idempotent(raw: str) -> None:
    """Normalizing an already-normalized invoice number produces the exact same string."""
    once = normalize_invoice_number(raw)
    twice = normalize_invoice_number(once)
    assert once == twice
    if once is not None:
        assert once == once.upper()
        assert " " not in once and "-" not in once and "/" not in once
