"""Duplicate invoice, duplicate file, and possible-duplicate validation rules."""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings, get_settings
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentStatus,
    ExtractionMethod,
    FinancialYear,
    Invoice,
    InvoiceStatus,
    ValidationSeverity,
)
from app.validation.registry import ValidationContext, ValidationFinding, register_rule

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DuplicateScopeSnapshot:
    """Keys used to locate invoices sharing any duplicate-detection axis."""

    client_id: int
    financial_year_id: int | None
    supplier_gstin: str | None
    invoice_number_normalized: str | None
    invoice_date: date | None
    total_amount: Decimal | None
    file_sha256: str | None


def _clean_upper(value: str | None) -> str | None:
    """Normalize optional string code to stripped uppercase, returning None if blank."""
    if value is None:
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _naive_utc(dt: datetime | None) -> datetime:
    """Convert optional datetime to naive UTC for safe sorting across timestamps."""
    if dt is None:
        return datetime.max
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _invoice_upload_dt(invoice: Invoice) -> datetime:
    """Return document upload timestamp (falling back to invoice creation timestamp)."""
    doc = invoice.document
    if doc is not None and doc.created_at is not None:
        return _naive_utc(doc.created_at)
    return _naive_utc(invoice.created_at)


def _format_dt(dt: datetime | None) -> str:
    """Format a timestamp cleanly as 'DD Mon YYYY' (or 'unknown date')."""
    if dt is None or dt == datetime.max:
        return "unknown date"
    return _naive_utc(dt).strftime("%d %b %Y")


def _sort_key_invoice_dup(invoice: Invoice) -> tuple[date, datetime, int]:
    """Order matching invoices earliest-first by invoice_date, upload time, then id."""
    inv_date = invoice.invoice_date if invoice.invoice_date is not None else date.max
    inv_id = invoice.id if invoice.id is not None else 2**62
    return (inv_date, _invoice_upload_dt(invoice), inv_id)


def _sort_key_upload_order(invoice: Invoice) -> tuple[datetime, int]:
    """Order invoices earliest-first by upload time then id."""
    inv_id = invoice.id if invoice.id is not None else 2**62
    return (_invoice_upload_dt(invoice), inv_id)


def _fold_ocr_homoglyphs(norm: str) -> str:
    """Fold classic OCR homoglyphs ('1'->'I', '0'->'O', '$'->'S') for OCR duplicate matching."""
    return norm.replace("1", "I").replace("0", "O").replace("$", "S")


def _trailing_digits_group(invoice_number: str | None) -> str | None:
    """Return the final multi-digit sequence block of an invoice number, if any."""
    if not invoice_number:
        return None
    groups = re.findall(r"\d+", invoice_number)
    return groups[-1] if groups else None


def _invoice_numbers_duplicate_match(a: Invoice, b: Invoice) -> bool:
    """Return True if two invoices share an exact or safe OCR-homoglyph normalized number."""
    norm_a = _clean_upper(a.invoice_number_normalized)
    norm_b = _clean_upper(b.invoice_number_normalized)
    if norm_a is None or norm_b is None:
        return False
    if norm_a == norm_b:
        return True

    # Allow 1-2 OCR homoglyph slips ONLY when at least one side came from OCR
    # and trailing sequence digits match identically (e.g. SI26/0075 vs S126 0075).
    is_ocr = (
        a.extraction_method == ExtractionMethod.OCR
        or b.extraction_method == ExtractionMethod.OCR
    )
    if not is_ocr or len(norm_a) != len(norm_b) or len(norm_a) < 4:
        return False
    if _fold_ocr_homoglyphs(norm_a) != _fold_ocr_homoglyphs(norm_b):
        return False
    diffs = sum(1 for ch_a, ch_b in zip(norm_a, norm_b, strict=True) if ch_a != ch_b)
    if diffs > 2:
        return False
    tail_a = _trailing_digits_group(a.invoice_number)
    tail_b = _trailing_digits_group(b.invoice_number)
    return tail_a is not None and tail_a == tail_b


def capture_duplicate_scope(invoice: Invoice) -> DuplicateScopeSnapshot:
    """Capture a snapshot of an invoice's duplicate-matching keys before mutation/deletion."""
    file_sha256 = invoice.document.sha256 if invoice.document is not None else None
    return DuplicateScopeSnapshot(
        client_id=invoice.client_id,
        financial_year_id=invoice.financial_year_id,
        supplier_gstin=_clean_upper(invoice.supplier_gstin),
        invoice_number_normalized=_clean_upper(invoice.invoice_number_normalized),
        invoice_date=invoice.invoice_date,
        total_amount=invoice.total_amount,
        file_sha256=file_sha256,
    )


@register_rule(
    code="DUPLICATE_INVOICE",
    severity=ValidationSeverity.ERROR,
    field="invoice_number",
    description=(
        "Checks whether another invoice for the same client and financial year shares "
        "the same supplier GSTIN and normalized invoice number, flagging the later one."
    ),
    example_message=(
        "Duplicate of invoice INV/26-27/0045 from Shree Traders (invoice #12), "
        "uploaded 12 Dec 2026."
    ),
)
def check_duplicate_invoice(
    invoice: Invoice,
    context: ValidationContext,
) -> list[ValidationFinding]:
    """Flag later duplicates sharing client, FY, supplier GSTIN, and normalized invoice number."""
    db = context.db
    if db is None:
        return []

    supplier_gstin = _clean_upper(invoice.supplier_gstin)
    inv_num_norm = _clean_upper(invoice.invoice_number_normalized)
    if (
        invoice.financial_year_id is None
        or supplier_gstin is None
        or inv_num_norm is None
    ):
        return []

    same_supplier_candidates = list(
        db.scalars(
            select(Invoice)
            .options(selectinload(Invoice.document))
            .where(
                Invoice.client_id == invoice.client_id,
                Invoice.financial_year_id == invoice.financial_year_id,
                Invoice.supplier_gstin == supplier_gstin,
            )
        ).all()
    )
    candidates = [
        cand
        for cand in same_supplier_candidates
        if _invoice_numbers_duplicate_match(invoice, cand)
    ]
    if invoice.id is not None and not any(c.id == invoice.id for c in candidates):
        candidates.append(invoice)
    elif invoice.id is None:
        candidates.append(invoice)

    if len(candidates) < 2:
        return []

    ordered = sorted(candidates, key=_sort_key_invoice_dup)
    original = ordered[0]
    if original is invoice or (invoice.id is not None and original.id == invoice.id):
        return []

    inv_label = original.invoice_number or original.invoice_number_normalized or inv_num_norm
    supplier_label = original.supplier_name or original.supplier_gstin or supplier_gstin
    upload_str = _format_dt(_invoice_upload_dt(original))

    return [
        ValidationFinding(
            rule_code="DUPLICATE_INVOICE",
            severity=ValidationSeverity.ERROR,
            field="invoice_number",
            message=(
                f"Duplicate of invoice {inv_label} from {supplier_label} "
                f"(invoice #{original.id}), uploaded {upload_str}."
            ),
            expected=(
                "Unique (supplier_gstin, invoice_number_normalized) within client "
                f"financial year (original invoice #{original.id})"
            ),
            actual=(
                f"supplier_gstin={supplier_gstin}, "
                f"invoice_number={invoice.invoice_number or inv_num_norm}"
            ),
        )
    ]


@register_rule(
    code="DUPLICATE_FILE",
    severity=ValidationSeverity.ERROR,
    field="document_id",
    description=(
        "Checks whether an identical file (SHA-256) was already uploaded for the same client."
    ),
    example_message=(
        "Duplicate file: identical SHA-256 already uploaded as 'inv_0045.pdf' "
        "(document #4, invoice #4), uploaded 12 Dec 2026."
    ),
)
def check_duplicate_file(
    invoice: Invoice,
    context: ValidationContext,
) -> list[ValidationFinding]:
    """Flag invoices whose underlying document SHA-256 matches an earlier client upload."""
    db = context.db
    if db is None:
        return []

    doc = invoice.document
    if doc is None and invoice.document_id is not None:
        doc = db.get(Document, invoice.document_id)
    if doc is None or not doc.sha256:
        return []

    docs = list(
        db.scalars(
            select(Document)
            .where(
                Document.client_id == invoice.client_id,
                Document.sha256 == doc.sha256,
            )
        ).all()
    )
    if len(docs) < 2:
        return []

    ordered_docs = sorted(
        docs,
        key=lambda d: (_naive_utc(d.created_at), d.id if d.id is not None else 2**62),
    )
    earliest = ordered_docs[0]
    if earliest.id == doc.id:
        return []

    orig_invoice_id = db.scalar(
        select(Invoice.id).where(Invoice.document_id == earliest.id)
    )
    inv_suffix = f", invoice #{orig_invoice_id}" if orig_invoice_id is not None else ""
    upload_str = _format_dt(earliest.created_at)

    return [
        ValidationFinding(
            rule_code="DUPLICATE_FILE",
            severity=ValidationSeverity.ERROR,
            field="document_id",
            message=(
                f"Duplicate file: identical SHA-256 already uploaded as "
                f"'{earliest.original_filename}' (document #{earliest.id}{inv_suffix}), "
                f"uploaded {upload_str}."
            ),
            expected=f"Unique uploaded file per client (original document #{earliest.id})",
            actual=f"sha256={doc.sha256[:12]}... (document #{doc.id})",
        )
    ]


@register_rule(
    code="POSSIBLE_DUPLICATE",
    severity=ValidationSeverity.WARNING,
    field="invoice_number",
    description=(
        "Warns when another invoice for the same client has the same supplier GSTIN, "
        "invoice date, and total amount, but a different invoice number."
    ),
    example_message=(
        "Possible duplicate of invoice INV-0045 (invoice #12) from Shree Traders: "
        "same supplier GSTIN, date 2026-06-15, and total Rs. 11800.00, uploaded 12 Dec 2026."
    ),
)
def check_possible_duplicate(
    invoice: Invoice,
    context: ValidationContext,
) -> list[ValidationFinding]:
    """Warn on same client, supplier GSTIN, date, and total with a different invoice number."""
    db = context.db
    if db is None:
        return []

    supplier_gstin = _clean_upper(invoice.supplier_gstin)
    inv_num_norm = _clean_upper(invoice.invoice_number_normalized)
    if (
        supplier_gstin is None
        or invoice.invoice_date is None
        or invoice.total_amount is None
    ):
        return []

    candidates = list(
        db.scalars(
            select(Invoice)
            .options(selectinload(Invoice.document))
            .where(
                Invoice.client_id == invoice.client_id,
                Invoice.supplier_gstin == supplier_gstin,
                Invoice.invoice_date == invoice.invoice_date,
                Invoice.total_amount == invoice.total_amount,
            )
        ).all()
    )

    different_number_peers = [
        cand
        for cand in candidates
        if cand.id != invoice.id
        and _clean_upper(cand.invoice_number_normalized) != inv_num_norm
    ]
    if not different_number_peers:
        return []

    current_key = _sort_key_upload_order(invoice)
    earlier_peers = [
        cand for cand in different_number_peers if _sort_key_upload_order(cand) < current_key
    ]
    if not earlier_peers:
        return []

    original = sorted(earlier_peers, key=_sort_key_upload_order)[0]
    inv_label = original.invoice_number or original.invoice_number_normalized or "(unknown)"
    supplier_label = original.supplier_name or supplier_gstin
    upload_str = _format_dt(_invoice_upload_dt(original))

    return [
        ValidationFinding(
            rule_code="POSSIBLE_DUPLICATE",
            severity=ValidationSeverity.WARNING,
            field="invoice_number",
            message=(
                f"Possible duplicate of invoice {inv_label} (invoice #{original.id}) from "
                f"{supplier_label}: same supplier GSTIN, date {invoice.invoice_date.isoformat()}, "
                f"and total Rs. {invoice.total_amount:.2f}, uploaded {upload_str}."
            ),
            expected=(
                f"Distinct invoice details (differs from invoice #{original.id} only by number)"
            ),
            actual=(
                f"invoice_number={invoice.invoice_number or '(missing)'}, "
                f"date={invoice.invoice_date.isoformat()}, total={invoice.total_amount:.2f}"
            ),
        )
    ]


def revalidate_invoice(
    db: Session,
    invoice: Invoice,
    *,
    settings: Settings | None = None,
    user_id: int | None = None,
) -> None:
    """Re-run all validation rules for invoice and update results and document status."""
    from app.models import ValidationResult
    from app.validation.engine import run_validation, should_route_to_review

    app_settings = settings or get_settings()
    client = db.get(Client, invoice.client_id)

    fy: FinancialYear | None = None
    if invoice.financial_year_id is not None:
        fy = db.get(FinancialYear, invoice.financial_year_id)
    if fy is None:
        fy = db.scalar(
            select(FinancialYear)
            .where(FinancialYear.client_id == invoice.client_id)
            .order_by(FinancialYear.end_date.desc())
        )

    context = ValidationContext(
        client_gstin=client.gstin if client else "",
        client_state_code=client.state_code if client else "",
        financial_year_start=fy.start_date if fy else None,
        financial_year_end=fy.end_date if fy else None,
        allowed_gst_rates=app_settings.GST_ALLOWED_RATES,
        line_tolerance=app_settings.GST_LINE_TOLERANCE,
        invoice_tolerance=app_settings.GST_INVOICE_TOLERANCE,
        confidence_threshold=app_settings.CONFIDENCE_THRESHOLD,
        db=db,
    )

    db.execute(delete(ValidationResult).where(ValidationResult.invoice_id == invoice.id))
    results = run_validation(invoice, context, db=db)
    db.add_all(results)

    doc = invoice.document
    if doc is None and invoice.document_id is not None:
        doc = db.get(Document, invoice.document_id)
    if doc is not None and doc.status in {
        DocumentStatus.EXTRACTED,
        DocumentStatus.NEEDS_REVIEW,
    }:
        new_status = (
            DocumentStatus.NEEDS_REVIEW
            if should_route_to_review(results)
            else DocumentStatus.EXTRACTED
        )
        target_invoice_status = InvoiceStatus(new_status.value)
        if doc.status != new_status or invoice.status != target_invoice_status:
            old_status = doc.status.value
            doc.status = new_status
            invoice.status = target_invoice_status
            db.add(
                AuditLog(
                    user_id=user_id,
                    client_id=doc.client_id,
                    entity_type="document",
                    entity_id=str(doc.id),
                    action=AuditAction.UPDATE,
                    field="status",
                    old_value=old_status,
                    new_value=new_status.value,
                )
            )


def recheck_related_duplicates(
    db: Session,
    *,
    scopes: Sequence[DuplicateScopeSnapshot],
    exclude_invoice_id: int | None = None,
    settings: Settings | None = None,
    user_id: int | None = None,
) -> list[int]:
    """Re-validate all peer invoices sharing any duplicate scope and return updated IDs."""
    impacted_ids: set[int] = set()

    for scope in scopes:
        clauses = []
        if (
            scope.financial_year_id is not None
            and scope.supplier_gstin is not None
            and scope.invoice_number_normalized is not None
        ):
            same_sup_rows = db.scalars(
                select(Invoice).where(
                    Invoice.client_id == scope.client_id,
                    Invoice.financial_year_id == scope.financial_year_id,
                    Invoice.supplier_gstin == scope.supplier_gstin,
                )
            ).all()
            target_folded = _fold_ocr_homoglyphs(scope.invoice_number_normalized)
            for cand in same_sup_rows:
                if cand.id == exclude_invoice_id or cand.invoice_number_normalized is None:
                    continue
                cand_norm = _clean_upper(cand.invoice_number_normalized)
                if cand_norm and (
                    cand_norm == scope.invoice_number_normalized
                    or _fold_ocr_homoglyphs(cand_norm) == target_folded
                ):
                    impacted_ids.add(cand.id)
        if (
            scope.supplier_gstin is not None
            and scope.invoice_date is not None
            and scope.total_amount is not None
        ):
            clauses.append(
                (Invoice.supplier_gstin == scope.supplier_gstin)
                & (Invoice.invoice_date == scope.invoice_date)
                & (Invoice.total_amount == scope.total_amount)
            )

        if clauses:
            stmt = select(Invoice.id).where(
                Invoice.client_id == scope.client_id,
                or_(*clauses),
            )
            if exclude_invoice_id is not None:
                stmt = stmt.where(Invoice.id != exclude_invoice_id)
            impacted_ids.update(db.scalars(stmt).all())

        if scope.file_sha256:
            file_stmt = (
                select(Invoice.id)
                .join(Document, Invoice.document_id == Document.id)
                .where(
                    Document.client_id == scope.client_id,
                    Document.sha256 == scope.file_sha256,
                )
            )
            if exclude_invoice_id is not None:
                file_stmt = file_stmt.where(Invoice.id != exclude_invoice_id)
            impacted_ids.update(db.scalars(file_stmt).all())

    updated_ids: list[int] = []
    for inv_id in sorted(impacted_ids):
        peer = db.scalar(
            select(Invoice)
            .options(selectinload(Invoice.document), selectinload(Invoice.lines))
            .where(Invoice.id == inv_id)
        )
        if peer is not None:
            revalidate_invoice(db, peer, settings=settings, user_id=user_id)
            updated_ids.append(inv_id)
    return updated_ids


def recheck_duplicates_after_edit(
    db: Session,
    invoice: Invoice,
    *,
    previous_scope: DuplicateScopeSnapshot,
    settings: Settings | None = None,
    user_id: int | None = None,
) -> list[int]:
    """Re-validate an edited invoice and all invoices in its old and new duplicate scopes."""
    revalidate_invoice(db, invoice, settings=settings, user_id=user_id)
    peer_ids = recheck_related_duplicates(
        db,
        scopes=[previous_scope, capture_duplicate_scope(invoice)],
        exclude_invoice_id=invoice.id,
        settings=settings,
        user_id=user_id,
    )
    return sorted({invoice.id, *peer_ids})


def recheck_duplicates_after_delete(
    db: Session,
    *,
    deleted_scope: DuplicateScopeSnapshot,
    settings: Settings | None = None,
    user_id: int | None = None,
) -> list[int]:
    """Re-validate remaining invoices after a colliding invoice/document is deleted."""
    return recheck_related_duplicates(
        db,
        scopes=[deleted_scope],
        settings=settings,
        user_id=user_id,
    )
