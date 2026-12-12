"""Validation engine runner converting findings into ValidationResult ORM rows."""

import uuid
from dataclasses import replace

from sqlalchemy.orm import Session

import app.validation.duplicates  # noqa: F401 - ensure duplicate rules are registered
import app.validation.rules  # noqa: F401 - ensure all rules are registered
from app.models import Invoice, ValidationResult, ValidationSeverity
from app.validation.registry import RULE_REGISTRY, ValidationContext


def run_validation(
    invoice: Invoice,
    context: ValidationContext,
    *,
    db: Session | None = None,
    run_id: str | None = None,
) -> list[ValidationResult]:
    """Execute all registered GST rules against invoice and return ValidationResult rows."""
    effective_run_id = run_id or uuid.uuid4().hex
    effective_context = (
        replace(context, db=db) if db is not None and context.db is None else context
    )
    results: list[ValidationResult] = []

    for spec in RULE_REGISTRY.values():
        findings = spec.fn(invoice, effective_context)
        for finding in findings:
            results.append(
                ValidationResult(
                    invoice_id=invoice.id,
                    run_id=effective_run_id,
                    rule_code=finding.rule_code,
                    severity=finding.severity,
                    field=finding.field,
                    message=finding.message,
                    expected=finding.expected,
                    actual=finding.actual,
                )
            )
    return results


def should_route_to_review(results: list[ValidationResult]) -> bool:
    """Return True if validation produced any error or any LOW_CONFIDENCE warning."""
    return any(
        r.severity == ValidationSeverity.ERROR or r.rule_code == "LOW_CONFIDENCE"
        for r in results
    )
