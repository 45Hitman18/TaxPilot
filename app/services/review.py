"""Review, editing, approval, rejection, and queue navigation services for invoices."""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.extraction.pipeline import normalize_invoice_number, resolve_financial_year
from app.gst.gstin import is_valid_format
from app.gst.money import to_money
from app.gst.state_codes import GST_STATE_CODES, resolve_state_code
from app.models import (
    AuditAction,
    AuditLog,
    Document,
    DocumentStatus,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    User,
    ValidationResult,
    ValidationSeverity,
)
from app.validation.duplicates import (
    capture_duplicate_scope,
    recheck_duplicates_after_edit,
    revalidate_invoice,
)
from app.web.auth import get_scoped_invoice

logger = logging.getLogger(__name__)

_QTY_QUANT = Decimal("0.001")
_MIN_OVERRIDE_REASON_LEN = 10

_HEADER_MONEY_FIELDS: frozenset[str] = frozenset(
    {"taxable_value", "cgst", "sgst", "igst", "cess", "round_off", "total_amount"}
)
_HEADER_GSTIN_FIELDS: frozenset[str] = frozenset({"supplier_gstin", "buyer_gstin"})
_HEADER_STATE_FIELDS: frozenset[str] = frozenset({"supplier_state_code", "place_of_supply_code"})
_HEADER_TEXT_FIELDS: frozenset[str] = frozenset(
    {"supplier_name", "buyer_name", "invoice_number", "review_note"}
)
_EDITABLE_HEADER_FIELDS: frozenset[str] = (
    _HEADER_MONEY_FIELDS
    | _HEADER_GSTIN_FIELDS
    | _HEADER_STATE_FIELDS
    | _HEADER_TEXT_FIELDS
    | {"invoice_date", "reverse_charge"}
)

_LINE_MONEY_FIELDS: frozenset[str] = frozenset(
    {"rate", "taxable_value", "gst_rate", "cgst", "sgst", "igst", "amount"}
)
_LINE_TEXT_FIELDS: frozenset[str] = frozenset({"description", "hsn_sac", "unit"})
_EDITABLE_LINE_FIELDS: frozenset[str] = _LINE_MONEY_FIELDS | _LINE_TEXT_FIELDS | {"quantity"}


class ConflictError(Exception):
    """Raised when an optimistic-concurrency version check fails on an invoice."""


class ReviewValidationError(ValueError):
    """Raised when a review action or field edit violates workflow or type rules."""


@dataclass(frozen=True)
class BulkApproveItemResult:
    """Outcome for a single invoice in a bulk-approve batch."""

    invoice_id: int
    approved: bool
    reason: str


def _stringify(value: object) -> str | None:
    """Format a scalar field value for AuditLog storage."""
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _ensure_editable(invoice: Invoice) -> None:
    """Reject edits on approved invoices until they are reopened."""
    if invoice.status == InvoiceStatus.APPROVED or (
        invoice.document is not None and invoice.document.status == DocumentStatus.APPROVED
    ):
        raise ReviewValidationError(
            f"Invoice {invoice.id} is approved and locked: expected status other than "
            "approved (reopen the invoice before editing), got approved."
        )


def _check_version(invoice: Invoice, expected_version: int) -> None:
    """Verify optimistic-concurrency version matches expected_version."""
    if invoice.version != expected_version:
        raise ConflictError(
            f"Version conflict on invoice {invoice.id}: expected version "
            f"{expected_version}, found version {invoice.version}. Refresh and retry."
        )


def _parse_decimal(raw: object, *, field: str, quant: Decimal | None = None) -> Decimal | None:
    """Parse and quantize a Decimal value without ever using float."""
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ReviewValidationError(
            f"Invalid numeric value for '{field}': expected a decimal number, got {raw!r}."
        ) from exc
    if quant is not None:
        return dec.quantize(quant)
    return to_money(dec)


def _parse_date(raw: object) -> date | None:
    """Parse ISO or Indian DD-MM-YYYY / DD/MM/YYYY date strings."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ReviewValidationError(
        f"Invalid date for 'invoice_date': expected YYYY-MM-DD or DD-MM-YYYY, got {raw!r}."
    )


def _parse_bool(raw: object) -> bool:
    """Parse boolean values from Python bools or form strings."""
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off", ""}:
        return False
    raise ReviewValidationError(
        f"Invalid boolean for 'reverse_charge': expected true/false, got {raw!r}."
    )


def _parse_gstin(raw: object, *, field: str) -> str | None:
    """Trim, uppercase, and format-check a GSTIN value."""
    if raw is None:
        return None
    cleaned = re.sub(r"\s+", "", str(raw)).upper()
    if not cleaned:
        return None
    if not is_valid_format(cleaned):
        raise ReviewValidationError(
            f"Invalid GSTIN format for '{field}': expected 15-character GSTIN "
            f"(e.g. 24AABCT1234F1ZW), got {cleaned!r}."
        )
    return cleaned


def _parse_state_code(raw: object, *, field: str) -> str | None:
    """Resolve and validate a 2-digit Indian GST state code or state name."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    code = resolve_state_code(text)
    if code is None or code not in GST_STATE_CODES:
        raise ReviewValidationError(
            f"Invalid state code for '{field}': expected a valid 2-digit GST state code "
            f"or state name, got {raw!r}."
        )
    return code


def _record_human_edit(
    invoice: Invoice,
    *,
    field: str,
    new_value_str: str | None,
) -> None:
    """Increment version, append to edited_fields, and mark confidence 1.0 (human)."""
    invoice.version += 1
    edited = list(invoice.edited_fields or [])
    if field not in edited:
        edited.append(field)
    invoice.edited_fields = edited

    confidence = dict(invoice.field_confidence or {})
    confidence[field] = {
        "value": new_value_str,
        "confidence": "1.0",
        "source": "human",
    }
    invoice.field_confidence = confidence


def _find_line(invoice: Invoice, line_id: int) -> InvoiceLine:
    """Return the InvoiceLine belonging to invoice, or raise ReviewValidationError."""
    for line in invoice.lines:
        if line.id == line_id:
            return line
    raise ReviewValidationError(
        f"Invoice line not found: expected an existing line on invoice {invoice.id}, "
        f"got line_id={line_id}."
    )


def _convert_header_field(field: str, new_value: object) -> object:
    """Validate and convert an editable Invoice header field value."""
    if field not in _EDITABLE_HEADER_FIELDS:
        raise ReviewValidationError(
            f"Unsupported invoice field '{field}': expected one of "
            f"{sorted(_EDITABLE_HEADER_FIELDS)}, got {field!r}."
        )
    if field in _HEADER_GSTIN_FIELDS:
        return _parse_gstin(new_value, field=field)
    if field in _HEADER_STATE_FIELDS:
        return _parse_state_code(new_value, field=field)
    if field in _HEADER_MONEY_FIELDS:
        return _parse_decimal(new_value, field=field)
    if field == "invoice_date":
        return _parse_date(new_value)
    if field == "reverse_charge":
        return _parse_bool(new_value)
    if new_value is None:
        return None
    stripped = str(new_value).strip()
    return stripped or None


def _convert_line_field(field: str, value: object) -> object:
    """Validate and convert an editable InvoiceLine field value."""
    if field not in _EDITABLE_LINE_FIELDS:
        raise ReviewValidationError(
            f"Unsupported invoice line field '{field}': expected one of "
            f"{sorted(_EDITABLE_LINE_FIELDS)}, got {field!r}."
        )
    if field == "quantity":
        parsed = _parse_decimal(value, field=field, quant=_QTY_QUANT)
        if parsed is None:
            raise ReviewValidationError(
                "Missing quantity: expected a decimal quantity, got empty value."
            )
        return parsed
    if field in _LINE_MONEY_FIELDS:
        parsed = _parse_decimal(value, field=field)
        if parsed is None:
            raise ReviewValidationError(
                f"Missing '{field}': expected a decimal amount, got empty value."
            )
        return parsed
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def update_invoice_field(
    db: Session,
    invoice_id: int,
    field: str,
    new_value: object,
    expected_version: int,
    user: User,
    *,
    settings: Settings | None = None,
) -> Invoice:
    """Edit one header field on an invoice, log an audit row, and re-run validation."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    _ensure_editable(invoice)
    _check_version(invoice, expected_version)

    converted = _convert_header_field(field, new_value)
    previous_scope = capture_duplicate_scope(invoice)

    old_value = getattr(invoice, field)
    old_str = _stringify(old_value)
    new_str = _stringify(converted)

    setattr(invoice, field, converted)
    if field == "invoice_number":
        invoice.invoice_number_normalized = normalize_invoice_number(
            converted if isinstance(converted, str) else None
        )
    elif field == "supplier_gstin" and isinstance(converted, str):
        invoice.supplier_state_code = converted[:2]
    elif field == "invoice_date":
        fy = resolve_financial_year(
            db, invoice.client_id, converted if isinstance(converted, date) else None
        )
        invoice.financial_year_id = fy.id if fy else None
        if invoice.document is not None:
            invoice.document.financial_year_id = fy.id if fy else None

    _record_human_edit(invoice, field=field, new_value_str=new_str)

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice",
            entity_id=str(invoice.id),
            action=AuditAction.UPDATE,
            field=field,
            old_value=old_str,
            new_value=new_str,
        )
    )
    db.flush()

    recheck_duplicates_after_edit(
        db,
        invoice,
        previous_scope=previous_scope,
        settings=settings,
        user_id=user.id,
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def update_line(
    db: Session,
    invoice_id: int,
    line_id: int,
    field: str,
    value: object,
    expected_version: int,
    user: User,
    *,
    settings: Settings | None = None,
) -> InvoiceLine:
    """Edit one field on an invoice line item, audit it, and re-run validation."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    _ensure_editable(invoice)
    _check_version(invoice, expected_version)

    line = _find_line(invoice, line_id)
    converted = _convert_line_field(field, value)
    old_str = _stringify(getattr(line, field))
    new_str = _stringify(converted)

    setattr(line, field, converted)
    _record_human_edit(invoice, field="lines", new_value_str=str(len(invoice.lines)))

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice_line",
            entity_id=str(line.id),
            action=AuditAction.UPDATE,
            field=field,
            old_value=old_str,
            new_value=new_str,
        )
    )
    db.flush()

    revalidate_invoice(db, invoice, settings=settings, user_id=user.id)
    db.commit()
    db.refresh(line)
    return line


def add_line(
    db: Session,
    invoice_id: int,
    line_data: dict[str, object],
    expected_version: int,
    user: User,
    *,
    settings: Settings | None = None,
) -> InvoiceLine:
    """Append a new line item to an invoice, audit it, and re-run validation."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    _ensure_editable(invoice)
    _check_version(invoice, expected_version)

    next_line_no = max((ln.line_no for ln in invoice.lines), default=0) + 1
    qty = _convert_line_field("quantity", line_data.get("quantity", "1.000"))
    rate = _convert_line_field("rate", line_data.get("rate", "0.00"))
    taxable_value = _convert_line_field("taxable_value", line_data.get("taxable_value", "0.00"))
    gst_rate = _convert_line_field("gst_rate", line_data.get("gst_rate", "0.00"))
    cgst = _convert_line_field("cgst", line_data.get("cgst", "0.00"))
    sgst = _convert_line_field("sgst", line_data.get("sgst", "0.00"))
    igst = _convert_line_field("igst", line_data.get("igst", "0.00"))
    amount = _convert_line_field("amount", line_data.get("amount", "0.00"))

    line = InvoiceLine(
        invoice_id=invoice.id,
        line_no=next_line_no,
        description=_convert_line_field("description", line_data.get("description")),
        hsn_sac=_convert_line_field("hsn_sac", line_data.get("hsn_sac")),
        quantity=qty,  # type: ignore[arg-type]
        unit=_convert_line_field("unit", line_data.get("unit")),
        rate=rate,  # type: ignore[arg-type]
        taxable_value=taxable_value,  # type: ignore[arg-type]
        gst_rate=gst_rate,  # type: ignore[arg-type]
        cgst=cgst,  # type: ignore[arg-type]
        sgst=sgst,  # type: ignore[arg-type]
        igst=igst,  # type: ignore[arg-type]
        amount=amount,  # type: ignore[arg-type]
    )
    db.add(line)
    db.flush()
    db.refresh(invoice, ["lines"])

    _record_human_edit(invoice, field="lines", new_value_str=str(len(invoice.lines)))

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice_line",
            entity_id=str(line.id),
            action=AuditAction.CREATE,
            field=None,
            old_value=None,
            new_value=f"line_no={line.line_no} taxable={line.taxable_value} amount={line.amount}",
        )
    )
    db.flush()

    revalidate_invoice(db, invoice, settings=settings, user_id=user.id)
    db.commit()
    db.refresh(line)
    return line


def delete_line(
    db: Session,
    invoice_id: int,
    line_id: int,
    expected_version: int,
    user: User,
    *,
    settings: Settings | None = None,
) -> None:
    """Delete an invoice line item, audit it, and re-run validation."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    _ensure_editable(invoice)
    _check_version(invoice, expected_version)

    line = _find_line(invoice, line_id)
    old_summary = (
        f"line_no={line.line_no} description={line.description!r} "
        f"taxable={line.taxable_value} amount={line.amount}"
    )

    invoice.lines.remove(line)
    db.delete(line)
    db.flush()

    for idx, remaining in enumerate(sorted(invoice.lines, key=lambda ln: ln.line_no), start=1):
        remaining.line_no = idx

    _record_human_edit(invoice, field="lines", new_value_str=str(len(invoice.lines)))

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice_line",
            entity_id=str(line_id),
            action=AuditAction.UPDATE,
            field="deleted",
            old_value=old_summary,
            new_value=None,
        )
    )
    db.flush()

    revalidate_invoice(db, invoice, settings=settings, user_id=user.id)
    db.commit()


def approve_invoice(
    db: Session,
    invoice_id: int,
    expected_version: int,
    user: User,
    override_reason: str | None = None,
) -> Invoice:
    """Approve an invoice if clean, or with a >=10-char override_reason if errors remain."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    _check_version(invoice, expected_version)

    if invoice.status == InvoiceStatus.APPROVED:
        raise ReviewValidationError(
            f"Invoice {invoice.id} is already approved: expected status extracted or "
            "needs_review, got approved."
        )
    if invoice.status == InvoiceStatus.REJECTED:
        raise ReviewValidationError(
            f"Invoice {invoice.id} is rejected: reopen the invoice before approving."
        )

    open_errors = list(
        db.scalars(
            select(ValidationResult).where(
                ValidationResult.invoice_id == invoice.id,
                ValidationResult.severity == ValidationSeverity.ERROR,
            )
        ).all()
    )

    reason_clean = override_reason.strip() if override_reason else ""
    if open_errors:
        if len(reason_clean) < _MIN_OVERRIDE_REASON_LEN:
            codes = ", ".join(sorted({err.rule_code for err in open_errors}))
            raise ReviewValidationError(
                f"Cannot approve invoice {invoice.id} with open validation error(s) [{codes}]: "
                f"expected override_reason of at least {_MIN_OVERRIDE_REASON_LEN} characters, "
                f"got {len(reason_clean)} character(s)."
            )
        invoice.override_reason = reason_clean
        overridden_codes = [err.rule_code for err in open_errors]
        audit_new = f"approved (override rules: {', '.join(overridden_codes)}): {reason_clean}"
    else:
        invoice.override_reason = reason_clean or None
        audit_new = "approved"

    old_status = invoice.status.value
    invoice.status = InvoiceStatus.APPROVED
    if invoice.document is not None:
        invoice.document.status = DocumentStatus.APPROVED
    invoice.approved_by = user.id
    invoice.approved_at = datetime.now(UTC)
    invoice.version += 1

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice",
            entity_id=str(invoice.id),
            action=AuditAction.APPROVE,
            field="status",
            old_value=old_status,
            new_value=audit_new,
        )
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def reject_invoice(
    db: Session,
    invoice_id: int,
    reason: str,
    user: User,
    expected_version: int | None = None,
) -> Invoice:
    """Reject an invoice with a mandatory non-empty reason."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    if expected_version is not None:
        _check_version(invoice, expected_version)

    reason_clean = reason.strip() if reason else ""
    if not reason_clean:
        raise ReviewValidationError(
            "Rejection reason is required: expected a non-empty reason, got empty text."
        )

    old_status = invoice.status.value
    invoice.status = InvoiceStatus.REJECTED
    if invoice.document is not None:
        invoice.document.status = DocumentStatus.REJECTED
    invoice.rejected_reason = reason_clean
    invoice.approved_by = None
    invoice.approved_at = None
    invoice.version += 1

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice",
            entity_id=str(invoice.id),
            action=AuditAction.REJECT,
            field="rejected_reason",
            old_value=old_status,
            new_value=reason_clean,
        )
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def reopen_invoice(
    db: Session,
    invoice_id: int,
    reason: str,
    user: User,
    expected_version: int | None = None,
) -> Invoice:
    """Move an approved or rejected invoice back to needs_review and audit the action."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    if expected_version is not None:
        _check_version(invoice, expected_version)

    if invoice.status not in {InvoiceStatus.APPROVED, InvoiceStatus.REJECTED}:
        raise ReviewValidationError(
            f"Cannot reopen invoice {invoice.id}: expected status approved or rejected, "
            f"got {invoice.status.value}."
        )

    reason_clean = reason.strip() if reason else ""
    if not reason_clean:
        raise ReviewValidationError(
            "Reopen reason is required: expected a non-empty reason, got empty text."
        )

    old_status = invoice.status.value
    invoice.status = InvoiceStatus.NEEDS_REVIEW
    if invoice.document is not None:
        invoice.document.status = DocumentStatus.NEEDS_REVIEW
    invoice.approved_by = None
    invoice.approved_at = None
    invoice.rejected_reason = None
    invoice.version += 1

    if invoice.exported_at is None:
        invoice.exported_at = None
    else:
        existing_reexport = db.scalar(
            select(ValidationResult).where(
                ValidationResult.invoice_id == invoice.id,
                ValidationResult.rule_code == "REEXPORT_NEEDED",
            )
        )
        if existing_reexport is None:
            db.add(
                ValidationResult(
                    invoice_id=invoice.id,
                    run_id=f"reopen-{invoice.version}",
                    rule_code="REEXPORT_NEEDED",
                    severity=ValidationSeverity.WARNING,
                    field="exported_at",
                    message=(
                        "Invoice was reopened after export; a re-export is needed "
                        "to keep accounting records in sync."
                    ),
                    expected="re-exported after edits/re-approval",
                    actual=f"exported_at={invoice.exported_at.isoformat()}",
                )
            )

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice",
            entity_id=str(invoice.id),
            action=AuditAction.UPDATE,
            field="status",
            old_value=old_status,
            new_value=f"needs_review: {reason_clean}",
        )
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def bulk_approve(
    db: Session,
    invoice_ids: Sequence[int],
    user: User,
) -> list[BulkApproveItemResult]:
    """Approve only invoices with zero errors and zero warnings; report skips per invoice."""
    results: list[BulkApproveItemResult] = []
    now = datetime.now(UTC)

    for inv_id in invoice_ids:
        invoice = get_scoped_invoice(db, user, inv_id)
        if invoice.status == InvoiceStatus.APPROVED:
            results.append(
                BulkApproveItemResult(
                    invoice_id=inv_id,
                    approved=False,
                    reason="Skipped: invoice is already approved.",
                )
            )
            continue
        if invoice.status == InvoiceStatus.REJECTED:
            results.append(
                BulkApproveItemResult(
                    invoice_id=inv_id,
                    approved=False,
                    reason="Skipped: invoice is rejected; reopen before approving.",
                )
            )
            continue

        findings = list(
            db.scalars(
                select(ValidationResult).where(ValidationResult.invoice_id == invoice.id)
            ).all()
        )
        error_count = sum(1 for f in findings if f.severity == ValidationSeverity.ERROR)
        warning_count = sum(1 for f in findings if f.severity == ValidationSeverity.WARNING)
        if error_count > 0 or warning_count > 0:
            results.append(
                BulkApproveItemResult(
                    invoice_id=inv_id,
                    approved=False,
                    reason=(
                        f"Skipped: {error_count} error(s) and {warning_count} warning(s) "
                        "require individual review."
                    ),
                )
            )
            continue

        old_status = invoice.status.value
        invoice.status = InvoiceStatus.APPROVED
        if invoice.document is not None:
            invoice.document.status = DocumentStatus.APPROVED
        invoice.approved_by = user.id
        invoice.approved_at = now
        invoice.override_reason = None
        invoice.version += 1

        db.add(
            AuditLog(
                user_id=user.id,
                client_id=invoice.client_id,
                entity_type="invoice",
                entity_id=str(invoice.id),
                action=AuditAction.APPROVE,
                field="status",
                old_value=old_status,
                new_value="approved (bulk)",
            )
        )
        results.append(
            BulkApproveItemResult(
                invoice_id=inv_id,
                approved=True,
                reason="Approved cleanly with zero errors and zero warnings.",
            )
        )

    db.commit()
    return results


def next_in_queue(db: Session, invoice_id: int, user: User) -> Invoice | None:
    """Return the next needs_review invoice for the same client (errors desc, upload asc)."""
    current = get_scoped_invoice(db, user, invoice_id)
    error_count_expr = func.coalesce(
        func.sum(
            case(
                (ValidationResult.severity == ValidationSeverity.ERROR, 1),
                else_=0,
            )
        ),
        0,
    )
    stmt = (
        select(Invoice)
        .join(Document, Invoice.document_id == Document.id)
        .outerjoin(ValidationResult, ValidationResult.invoice_id == Invoice.id)
        .where(
            Invoice.client_id == current.client_id,
            Invoice.status == InvoiceStatus.NEEDS_REVIEW,
            Invoice.id != current.id,
        )
        .group_by(Invoice.id, Document.created_at)
        .order_by(error_count_expr.desc(), Document.created_at.asc(), Invoice.id.asc())
    )
    return db.scalar(stmt)
