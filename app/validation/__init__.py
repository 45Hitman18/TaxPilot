"""GST purchase-invoice validation rule engine."""

from app.validation.duplicates import (
    DuplicateScopeSnapshot,
    capture_duplicate_scope,
    recheck_duplicates_after_delete,
    recheck_duplicates_after_edit,
    recheck_related_duplicates,
    revalidate_invoice,
)
from app.validation.engine import run_validation, should_route_to_review
from app.validation.registry import (
    RULE_REGISTRY,
    RuleSpec,
    ValidationContext,
    ValidationFinding,
    register_rule,
)

__all__ = [
    "RULE_REGISTRY",
    "DuplicateScopeSnapshot",
    "RuleSpec",
    "ValidationContext",
    "ValidationFinding",
    "capture_duplicate_scope",
    "recheck_duplicates_after_delete",
    "recheck_duplicates_after_edit",
    "recheck_related_duplicates",
    "register_rule",
    "revalidate_invoice",
    "run_validation",
    "should_route_to_review",
]
