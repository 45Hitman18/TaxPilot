"""Strict Pydantic v2 schemas for structured invoice extraction output."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
STATE_CODE_PATTERN = re.compile(r"^[0-9]{2}$")


def _parse_strict_decimal(value: Any, *, field_label: str) -> Decimal:
    """Parse a finite Decimal while rejecting Python float and bool values."""
    if isinstance(value, bool):
        raise ValueError(
            f"Invalid {field_label}: expected Decimal or numeric string, got bool ({value!r})."
        )
    if isinstance(value, float):
        raise ValueError(
            f"Invalid {field_label}: float values are forbidden for precision fields; "
            f"expected Decimal or numeric string, got float ({value!r})."
        )
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, (int, str)):
        raw = value.strip() if isinstance(value, str) else str(value)
        if not raw:
            raise ValueError(
                f"Invalid {field_label}: expected a numeric value, got empty string."
            )
        try:
            parsed = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(
                f"Invalid {field_label}: expected a valid decimal number, got {value!r}."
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


def _validate_money(value: Any) -> Decimal:
    """Validate a 2-decimal-place monetary amount."""
    parsed = _parse_strict_decimal(value, field_label="monetary amount")
    return parsed.quantize(Decimal("0.01"))


def _validate_non_negative_money(value: Any) -> Decimal:
    """Validate a non-negative 2-decimal-place monetary amount."""
    parsed = _validate_money(value)
    if parsed < Decimal("0.00"):
        raise ValueError(
            f"Invalid monetary amount: expected value >= 0.00, got {parsed}."
        )
    return parsed


def _validate_quantity(value: Any) -> Decimal:
    """Validate a non-negative 3-decimal-place line-item quantity."""
    parsed = _parse_strict_decimal(value, field_label="quantity").quantize(Decimal("0.001"))
    if parsed < Decimal("0.000"):
        raise ValueError(f"Invalid quantity: expected value >= 0.000, got {parsed}.")
    return parsed


def _validate_gst_rate(value: Any) -> Decimal:
    """Validate a GST rate percentage between 0.00 and 100.00."""
    parsed = _parse_strict_decimal(value, field_label="gst_rate").quantize(Decimal("0.01"))
    if parsed < Decimal("0.00") or parsed > Decimal("100.00"):
        raise ValueError(
            f"Invalid gst_rate: expected percentage between 0.00 and 100.00, got {parsed}."
        )
    return parsed


def _validate_confidence(value: Any) -> Decimal:
    """Validate an extraction confidence score between 0.00 and 1.00."""
    parsed = _parse_strict_decimal(value, field_label="confidence").quantize(Decimal("0.01"))
    if parsed < Decimal("0.00") or parsed > Decimal("1.00"):
        raise ValueError(
            f"Invalid confidence score: expected value between 0.00 and 1.00, got {parsed}."
        )
    return parsed


def _validate_gstin(value: Any) -> str | None:
    """Validate an optional 15-character Indian GSTIN format."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid GSTIN: expected 15-character string, got {type(value).__name__} ({value!r})."
        )
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if not GSTIN_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "Invalid GSTIN format: expected 15-character pattern "
            "^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$, "
            f"got '{cleaned}'."
        )
    return cleaned


def _validate_state_code(value: Any) -> str | None:
    """Validate an optional 2-digit Indian GST state code."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid state code: expected 2-digit string, got {type(value).__name__} ({value!r})."
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if not STATE_CODE_PATTERN.fullmatch(cleaned):
        raise ValueError(
            f"Invalid state code: expected 2 numeric digits (e.g. '24', '27'), got '{cleaned}'."
        )
    return cleaned


NonNegativeMoney = Annotated[Decimal, BeforeValidator(_validate_non_negative_money)]
SignedMoney = Annotated[Decimal, BeforeValidator(_validate_money)]
QuantityDecimal = Annotated[Decimal, BeforeValidator(_validate_quantity)]
GstRateDecimal = Annotated[Decimal, BeforeValidator(_validate_gst_rate)]
ConfidenceDecimal = Annotated[Decimal, BeforeValidator(_validate_confidence)]
OptionalGstin = Annotated[str | None, BeforeValidator(_validate_gstin)]
OptionalStateCode = Annotated[str | None, BeforeValidator(_validate_state_code)]


class FieldConfidenceEntry(BaseModel):
    """Per-field confidence metadata including OCR cleanup or hybrid disagreement."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    value: str | None = None
    confidence: ConfidenceDecimal
    ocr_corrected_from: str | None = None
    llm_value: str | None = None
    rule_value: str | None = None


class InvoiceLineExtraction(BaseModel):
    """Structured schema for a single line item extracted from a purchase invoice."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    line_no: int = Field(ge=1)
    description: str = Field(min_length=1, max_length=500)
    hsn_sac: str | None = Field(default=None, max_length=16)
    quantity: QuantityDecimal = Decimal("1.000")
    unit: str | None = Field(default=None, max_length=32)
    rate: NonNegativeMoney = Decimal("0.00")
    taxable_value: NonNegativeMoney
    gst_rate: GstRateDecimal = Decimal("0.00")
    cgst: NonNegativeMoney = Decimal("0.00")
    sgst: NonNegativeMoney = Decimal("0.00")
    igst: NonNegativeMoney = Decimal("0.00")
    amount: NonNegativeMoney


class InvoiceExtraction(BaseModel):
    """Strict structured output contract returned by all invoice extractors."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    supplier_name: str | None = Field(default=None, max_length=255)
    supplier_gstin: OptionalGstin = None
    supplier_state_code: OptionalStateCode = None
    buyer_name: str | None = Field(default=None, max_length=255)
    buyer_gstin: OptionalGstin = None
    invoice_number: str | None = Field(default=None, max_length=128)
    invoice_date: date | None = None
    place_of_supply_code: OptionalStateCode = None
    reverse_charge: bool = False

    taxable_value: NonNegativeMoney | None = None
    cgst: NonNegativeMoney | None = None
    sgst: NonNegativeMoney | None = None
    igst: NonNegativeMoney | None = None
    cess: NonNegativeMoney | None = None
    round_off: SignedMoney | None = None
    total_amount: NonNegativeMoney | None = None

    lines: list[InvoiceLineExtraction] = Field(default_factory=list)
    field_confidence: dict[str, ConfidenceDecimal | FieldConfidenceEntry] = Field(
        default_factory=dict
    )

    @field_validator("invoice_date", mode="before")
    @classmethod
    def reject_bool_or_int_date(cls, value: Any) -> Any:
        """Reject non-date numeric/boolean values before Pydantic parses invoice_date."""
        if isinstance(value, (bool, int, float)):
            raise ValueError(
                "Invalid invoice_date: expected date or ISO-8601 YYYY-MM-DD string, "
                f"got {type(value).__name__} ({value!r})."
            )
        return value
