"""Web routes for read-only invoice detail inspection and document previews."""

from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.exports.review_export import (
    build_review_docx,
    build_review_pdf,
    safe_review_filename,
)
from app.gst.state_codes import state_name_of
from app.models import (
    AuditAction,
    AuditLog,
    DocumentStatus,
    InvoiceStatus,
    User,
    ValidationResult,
    ValidationSeverity,
)
from app.services.review import (
    ConflictError,
    ReviewValidationError,
    approve_invoice,
    bulk_approve,
    next_in_queue,
    reject_invoice,
    reopen_invoice,
    update_invoice_field,
)
from app.web.auth import (
    audit_admin_client_access,
    count_document_manual_retries,
    get_accessible_clients,
    get_current_user,
    get_next_review_invoice,
    get_scoped_document,
    get_scoped_invoice,
    require_client_access,
    validate_safe_stored_path,
)

router = APIRouter()

LOW_CONFIDENCE_THRESHOLD = Decimal("0.80")


def _parse_confidence_details(
    field_confidence: dict[str, object] | None,
) -> tuple[dict[str, Decimal], dict[str, str], dict[str, tuple[str | None, str | None]]]:
    """Extract low-confidence fields (< 0.80), OCR corrections, and hybrid disagreements."""
    if not field_confidence:
        return {}, {}, {}
    low: dict[str, Decimal] = {}
    corrections: dict[str, str] = {}
    disagreements: dict[str, tuple[str | None, str | None]] = {}
    for field_name, raw_val in field_confidence.items():
        if isinstance(raw_val, dict):
            raw_score = raw_val.get("confidence")
            orig = raw_val.get("ocr_corrected_from")
            if isinstance(orig, str) and orig:
                corrections[field_name] = orig
            if "llm_value" in raw_val or "rule_value" in raw_val:
                llm_v = raw_val.get("llm_value")
                rule_v = raw_val.get("rule_value")
                disagreements[field_name] = (
                    str(llm_v) if llm_v is not None else None,
                    str(rule_v) if rule_v is not None else None,
                )
        else:
            raw_score = raw_val
        try:
            score = Decimal(str(raw_score))
        except Exception:
            continue
        if score < LOW_CONFIDENCE_THRESHOLD:
            low[field_name] = score
    return low, corrections, disagreements


def _render_invoice_detail(
    request: Request,
    db: Session,
    user: User,
    invoice_id: int,
    *,
    flash_msg: str | None = None,
    error_msg: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render the two-column invoice review, validation, and editing page."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    clients = get_accessible_clients(db, user)
    document = invoice.document
    is_pdf = (
        document.mime_type.lower() == "application/pdf"
        or Path(document.stored_path).suffix.lower() == ".pdf"
    )
    page_count = max(1, document.page_count or 1) if is_pdf else 1
    preview_urls = (
        [f"/invoices/{invoice.id}/preview?page={p}" for p in range(1, page_count + 1)]
        if is_pdf
        else [f"/invoices/{invoice.id}/preview"]
    )

    low_fields, ocr_corrections, hybrid_disagreements = _parse_confidence_details(
        invoice.field_confidence
    )
    pos_name = (
        state_name_of(invoice.place_of_supply_code)
        if invoice.place_of_supply_code
        else None
    )
    val_results = list(
        db.scalars(
            select(ValidationResult)
            .where(ValidationResult.invoice_id == invoice.id)
            .order_by(ValidationResult.severity.asc(), ValidationResult.id.asc())
        ).all()
    )
    error_count = sum(1 for v in val_results if v.severity == ValidationSeverity.ERROR)
    warning_count = sum(1 for v in val_results if v.severity == ValidationSeverity.WARNING)

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="invoice_detail.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": invoice.client,
            "invoice": invoice,
            "document": document,
            "preview_urls": preview_urls,
            "is_pdf": is_pdf,
            "low_fields": low_fields,
            "ocr_corrections": ocr_corrections,
            "hybrid_disagreements": hybrid_disagreements,
            "pos_name": pos_name,
            "validation_results": val_results,
            "error_count": error_count,
            "warning_count": warning_count,
            "is_locked": invoice.status == InvoiceStatus.APPROVED,
            "flash_msg": flash_msg,
            "error_msg": error_msg,
            "active_nav": "review",
        },
        status_code=status_code,
    )


@router.get("/clients/{client_id}/review")
def client_review_entry(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Open the top invoice needing review for a client, or render an empty queue state."""
    client = require_client_access(db, user, client_id)
    target = get_next_review_invoice(db, user, client.id)
    if target is not None:
        return RedirectResponse(url=f"/invoices/{target.id}", status_code=303)

    clients = get_accessible_clients(db, user)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="review_empty.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": client,
            "active_nav": "review",
        },
    )


@router.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(
    request: Request,
    invoice_id: int,
    msg: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render two-column invoice preview and editable header/line/validation details."""
    inv = get_scoped_invoice(db, user, invoice_id)
    audit_admin_client_access(db, user, inv.client_id, resource=f"invoice:{inv.id}")
    return _render_invoice_detail(request, db, user, invoice_id, flash_msg=msg)


@router.post("/invoices/{invoice_id}/fields")
def edit_invoice_field_route(
    request: Request,
    invoice_id: int,
    field: str = Form(...),
    value: str = Form(default=""),
    version: int = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Apply an inline edit to one invoice header field, audit it, and revalidate."""
    app_settings = getattr(request.app.state, "settings", None)
    try:
        update_invoice_field(
            db,
            invoice_id,
            field,
            value,
            expected_version=version,
            user=user,
            settings=app_settings,
        )
    except ConflictError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=409
        )
    except ReviewValidationError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=400
        )
    return RedirectResponse(
        url=f"/invoices/{invoice_id}?msg=Updated+{field}",
        status_code=303,
    )


@router.post("/invoices/{invoice_id}/approve")
def approve_invoice_route(
    request: Request,
    invoice_id: int,
    version: int = Form(...),
    override_reason: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Approve an invoice (or override open errors with a >=10-char reason)."""
    try:
        approve_invoice(
            db,
            invoice_id,
            expected_version=version,
            user=user,
            override_reason=override_reason,
        )
    except ConflictError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=409
        )
    except ReviewValidationError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=400
        )
    return RedirectResponse(url=f"/invoices/{invoice_id}?msg=Approved", status_code=303)


@router.post("/invoices/{invoice_id}/reject")
def reject_invoice_route(
    request: Request,
    invoice_id: int,
    reason: str = Form(default=""),
    version: int | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Reject an invoice with a mandatory reason."""
    try:
        reject_invoice(db, invoice_id, reason=reason, user=user, expected_version=version)
    except ConflictError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=409
        )
    except ReviewValidationError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=400
        )
    return RedirectResponse(url=f"/invoices/{invoice_id}?msg=Rejected", status_code=303)


@router.post("/invoices/{invoice_id}/reopen")
def reopen_invoice_route(
    request: Request,
    invoice_id: int,
    reason: str = Form(default=""),
    version: int | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Reopen an approved or rejected invoice back into needs_review."""
    try:
        reopen_invoice(db, invoice_id, reason=reason, user=user, expected_version=version)
    except ConflictError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=409
        )
    except ReviewValidationError as exc:
        return _render_invoice_detail(
            request, db, user, invoice_id, error_msg=str(exc), status_code=400
        )
    return RedirectResponse(url=f"/invoices/{invoice_id}?msg=Reopened", status_code=303)


@router.get("/invoices/{invoice_id}/next")
def next_in_queue_route(
    invoice_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Navigate to the next needs_review invoice for the same client, or back to inbox."""
    current = get_scoped_invoice(db, user, invoice_id)
    nxt = next_in_queue(db, invoice_id, user)
    if nxt is None:
        return RedirectResponse(url=f"/clients/{current.client_id}/inbox", status_code=303)
    return RedirectResponse(url=f"/invoices/{nxt.id}", status_code=303)


@router.post("/clients/{client_id}/bulk-approve")
def bulk_approve_route(
    client_id: int,
    invoice_ids: list[int] = Form(default=[]),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Bulk-approve clean invoices (zero errors and zero warnings) for a client."""
    require_client_access(db, user, client_id)
    if invoice_ids:
        bulk_approve(db, invoice_ids, user)
    return RedirectResponse(url=f"/clients/{client_id}/inbox", status_code=303)


@router.get("/invoices/{invoice_id}/preview")
def invoice_preview(
    invoice_id: int,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Serve a client-scoped PNG preview of a PDF page or the uploaded image."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    document = invoice.document
    file_path = validate_safe_stored_path(document.stored_path)
    no_cache_headers = {"Cache-Control": "private, no-store"}

    if not file_path.exists():
        raise HTTPException(
            status_code=404,
            detail=(
                f"Document preview unavailable for invoice_id={invoice_id}: "
                f"stored file not found at '{file_path}'."
            ),
        )

    is_pdf = (
        document.mime_type.lower() == "application/pdf"
        or file_path.suffix.lower() == ".pdf"
    )
    if is_pdf:
        pdf_doc = pdfium.PdfDocument(str(file_path))
        try:
            total_pages = len(pdf_doc)
            if page > total_pages:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Requested PDF page {page} out of range: "
                        f"expected 1..{total_pages}, got {page}."
                    ),
                )
            bitmap = pdf_doc[page - 1].render(scale=150 / 72.0)
            pil_image = bitmap.to_pil().convert("RGB")
        finally:
            pdf_doc.close()

        buf = BytesIO()
        pil_image.save(buf, format="PNG")
        return Response(
            content=buf.getvalue(),
            media_type="image/png",
            headers=no_cache_headers,
        )

    # Strip EXIF/GPS metadata and cap preview dimensions for all image types
    with Image.open(file_path) as img:
        clean_img = ImageOps.exif_transpose(img).convert("RGB")
        clean_img.thumbnail((2000, 2000))
        buf = BytesIO()
        clean_img.save(buf, format="PNG")
    return Response(
        content=buf.getvalue(),
        media_type="image/png",
        headers=no_cache_headers,
    )


@router.get("/invoices/{invoice_id}/download")
def invoice_download_original(
    invoice_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Stream the original uploaded file for an authorized invoice."""
    invoice = get_scoped_invoice(db, user, invoice_id)
    document = invoice.document
    file_path = validate_safe_stored_path(document.stored_path)
    if not file_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Original file missing for invoice_id={invoice_id}.",
        )
    safe_name = Path(document.original_filename).name or f"invoice_{invoice_id}"
    return Response(
        content=file_path.read_bytes(),
        media_type=document.mime_type,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="{safe_name}"',
        },
    )


@router.post("/documents/{document_id}/retry")
def retry_failed_document(
    request: Request,
    document_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Re-queue a failed document for processing (audited, max 3 manual retries)."""
    document = get_scoped_document(db, user, document_id)
    if document.status != DocumentStatus.FAILED:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot retry document {document_id}: expected status 'failed', "
                f"got '{document.status.value}'."
            ),
        )
    prior_retries = count_document_manual_retries(db, document.id)
    if prior_retries >= 3:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Retry limit reached for document {document_id}: "
                "maximum 3 manual retries allowed."
            ),
        )

    document.status = DocumentStatus.UPLOADED
    document.error_message = None
    db.add(
        AuditLog(
            user_id=user.id,
            client_id=document.client_id,
            entity_type="document",
            entity_id=str(document.id),
            action=AuditAction.UPDATE,
            field="manual_retry",
            old_value="failed",
            new_value=f"uploaded (attempt {prior_retries + 1}/3)",
        )
    )
    db.commit()

    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.notify()

    return RedirectResponse(url=f"/clients/{document.client_id}/inbox", status_code=303)


@router.get("/invoices/{invoice_id}/download-review")
def download_invoice_review(
    invoice_id: int,
    fmt: str = Query(default="pdf"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Download a structured PDF or Word (.docx) review sheet for an invoice."""
    norm_fmt = fmt.strip().lower()
    if norm_fmt not in {"pdf", "docx"}:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported review format '{fmt}': expected 'pdf' or 'docx'.",
        )

    invoice = get_scoped_invoice(db, user, invoice_id)
    audit_admin_client_access(
        db,
        user,
        invoice.client_id,
        resource=f"invoice:{invoice.id}:review_{norm_fmt}",
    )
    val_results = list(
        db.scalars(
            select(ValidationResult)
            .where(ValidationResult.invoice_id == invoice.id)
            .order_by(ValidationResult.severity, ValidationResult.id)
        ).all()
    )

    if norm_fmt == "pdf":
        content = build_review_pdf(invoice, val_results)
        media_type = "application/pdf"
    else:
        content = build_review_docx(invoice, val_results)
        media_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=invoice.client_id,
            entity_type="invoice",
            entity_id=str(invoice.id),
            action=AuditAction.EXPORT,
            field="review_sheet",
            old_value=None,
            new_value=norm_fmt,
        )
    )
    db.commit()

    filename = safe_review_filename(invoice, norm_fmt)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
