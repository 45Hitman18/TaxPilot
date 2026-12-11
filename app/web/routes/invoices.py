"""Web routes for read-only invoice detail inspection and document previews."""

from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from PIL import Image
from sqlalchemy.orm import Session

from app.db import get_db
from app.gst.state_codes import state_name_of
from app.models import User
from app.web.auth import get_accessible_clients, get_current_user, get_scoped_invoice

router = APIRouter()

LOW_CONFIDENCE_THRESHOLD = Decimal("0.80")


def _low_confidence_fields(field_confidence: dict[str, object] | None) -> dict[str, Decimal]:
    """Identify extracted fields whose confidence score is below 0.80."""
    if not field_confidence:
        return {}
    low: dict[str, Decimal] = {}
    for field_name, raw_val in field_confidence.items():
        try:
            score = Decimal(str(raw_val))
        except Exception:
            continue
        if score < LOW_CONFIDENCE_THRESHOLD:
            low[field_name] = score
    return low


@router.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(
    request: Request,
    invoice_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render two-column invoice preview and extracted header/line details."""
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

    low_fields = _low_confidence_fields(invoice.field_confidence)
    pos_name = (
        state_name_of(invoice.place_of_supply_code)
        if invoice.place_of_supply_code
        else None
    )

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
            "pos_name": pos_name,
            "active_nav": "inbox",
        },
    )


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
    file_path = Path(document.stored_path)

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
        return Response(content=buf.getvalue(), media_type="image/png")

    suffix = file_path.suffix.lower()
    if suffix in (".tif", ".tiff"):
        with Image.open(file_path) as img:
            buf = BytesIO()
            img.convert("RGB").save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")

    return Response(content=file_path.read_bytes(), media_type=document.mime_type)
