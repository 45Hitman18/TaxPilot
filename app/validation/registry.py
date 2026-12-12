"""Validation rule registry, context, and finding types."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.gst.rates import (
    DEFAULT_ALLOWED_GST_RATES,
    DEFAULT_INVOICE_TOLERANCE,
    DEFAULT_LINE_TOLERANCE,
)
from app.models import Invoice, ValidationSeverity


@dataclass(frozen=True)
class ValidationContext:
    """Client, financial year, and tolerance context supplied to validation rules."""

    client_gstin: str
    client_state_code: str
    financial_year_start: date | None = None
    financial_year_end: date | None = None
    today: date = field(default_factory=date.today)
    allowed_gst_rates: tuple[Decimal, ...] = DEFAULT_ALLOWED_GST_RATES
    line_tolerance: Decimal = DEFAULT_LINE_TOLERANCE
    invoice_tolerance: Decimal = DEFAULT_INVOICE_TOLERANCE
    confidence_threshold: Decimal = Decimal("0.80")
    db: Session | None = None


@dataclass(frozen=True)
class ValidationFinding:
    """Single validation rule violation produced during an invoice check."""

    rule_code: str
    severity: ValidationSeverity
    field: str
    message: str
    expected: str | None = None
    actual: str | None = None


RuleFunc = Callable[[Invoice, ValidationContext], list[ValidationFinding]]


@dataclass(frozen=True)
class RuleSpec:
    """Metadata and callable registered for a GST validation rule."""

    code: str
    severity: ValidationSeverity
    field: str
    description: str
    example_message: str
    fn: RuleFunc


RULE_REGISTRY: dict[str, RuleSpec] = {}


def register_rule(
    *,
    code: str,
    severity: ValidationSeverity,
    field: str,
    description: str,
    example_message: str,
) -> Callable[[RuleFunc], RuleFunc]:
    """Decorator registering a validation rule function in RULE_REGISTRY."""

    def _decorator(fn: RuleFunc) -> RuleFunc:
        if code in RULE_REGISTRY:
            raise ValueError(f"Duplicate validation rule code '{code}' in registry.")
        RULE_REGISTRY[code] = RuleSpec(
            code=code,
            severity=severity,
            field=field,
            description=description,
            example_message=example_message,
            fn=fn,
        )
        return fn

    return _decorator
