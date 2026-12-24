"""Web routes for client invoice inbox, HTMX polling, and multi-file upload."""

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.exports.csv_export import preview_csv_export
from app.models import Document, DocumentStatus, User
from app.services import UploadFileResult, client_watch_path, ingest_uploads_per_file
from app.web.auth import (
    get_accessible_clients,
    get_current_user,
    list_client_documents,
    list_client_exports,
    require_client_access,
)

router = APIRouter()

_PROCESSING_STATUSES = {DocumentStatus.UPLOADED, DocumentStatus.PROCESSING}
INBOX_PAGE_SIZE = 10


def _build_inbox_context(
    db: Session,
    user: User,
    client_id: int,
    *,
    upload_results: list[UploadFileResult] | None = None,
    status_filter: str | None = None,
    search_query: str | None = None,
    page: int = 1,
    page_size: int = INBOX_PAGE_SIZE,
    settings: Settings | None = None,
) -> dict[str, object]:
    """Build template context for a client's inbox page and partial table."""
    app_settings = settings or get_settings()
    client = require_client_access(db, user, client_id)
    clients = get_accessible_clients(db, user)
    all_documents: list[Document] = list_client_documents(db, client.id)
    any_processing = any(doc.status in _PROCESSING_STATUSES for doc in all_documents)
    status_counts = {
        "total": len(all_documents),
        "processing": sum(1 for d in all_documents if d.status in _PROCESSING_STATUSES),
        "extracted": sum(1 for d in all_documents if d.status == DocumentStatus.EXTRACTED),
        "needs_review": sum(1 for d in all_documents if d.status == DocumentStatus.NEEDS_REVIEW),
        "approved": sum(1 for d in all_documents if d.status == DocumentStatus.APPROVED),
        "rejected": sum(1 for d in all_documents if d.status == DocumentStatus.REJECTED),
        "failed": sum(1 for d in all_documents if d.status == DocumentStatus.FAILED),
    }

    filtered_docs = all_documents
    clean_status = (status_filter or "").strip().lower()
    if clean_status:
        if clean_status == "processing":
            filtered_docs = [d for d in filtered_docs if d.status in _PROCESSING_STATUSES]
        else:
            filtered_docs = [d for d in filtered_docs if d.status.value == clean_status]

    clean_q = (search_query or "").strip().lower()
    if clean_q:
        filtered_docs = [
            d
            for d in filtered_docs
            if clean_q in d.original_filename.lower()
            or (
                d.invoice is not None
                and (
                    clean_q in (d.invoice.invoice_number or "").lower()
                    or clean_q in (d.invoice.supplier_name or "").lower()
                    or clean_q in (d.invoice.supplier_gstin or "").lower()
                )
            )
        ]

    total_filtered = len(filtered_docs)
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    current_page = max(1, min(page, total_pages))
    start_idx = (current_page - 1) * page_size
    paged_docs = filtered_docs[start_idx : start_idx + page_size]

    exports = list_client_exports(db, user, client.id)
    export_preview = preview_csv_export(db, user, client.id)
    watch_path = client_watch_path(app_settings.WATCH_DIR, client).as_posix()
    return {
        "user": user,
        "clients": clients,
        "current_client": client,
        "documents": paged_docs,
        "exports": exports,
        "preview": export_preview,
        "watch_folder_path": watch_path,
        "watch_enabled": app_settings.WATCH_ENABLED,
        "status_counts": status_counts,
        "status_filter": clean_status,
        "search_query": (search_query or "").strip(),
        "page": current_page,
        "total_pages": total_pages,
        "total_filtered": total_filtered,
        "page_size": page_size,
        "any_processing": any_processing,
        "active_nav": "inbox",
        "upload_results": upload_results or [],
    }


@router.get("/clients/{client_id}/inbox", response_class=HTMLResponse)
def client_inbox(
    request: Request,
    client_id: int,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the multi-file upload panel and document status table for a client."""
    templates = request.app.state.templates
    context = _build_inbox_context(
        db,
        user,
        client_id,
        status_filter=status,
        search_query=q,
        page=page,
    )
    return templates.TemplateResponse(request=request, name="inbox.html", context=context)


@router.get("/clients/{client_id}/inbox/rows", response_class=HTMLResponse)
def client_inbox_rows(
    request: Request,
    client_id: int,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the HTMX-polled document table fragment for a client's inbox."""
    templates = request.app.state.templates
    context = _build_inbox_context(
        db,
        user,
        client_id,
        status_filter=status,
        search_query=q,
        page=page,
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/inbox_rows.html",
        context=context,
    )


@router.post("/clients/{client_id}/upload")
async def upload_invoices(
    request: Request,
    client_id: int,
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Accept multi-file uploads for a client and return per-file acceptance/rejection."""
    client = require_client_access(db, user, client_id)
    settings = getattr(request.app.state, "settings", None)

    results = await ingest_uploads_per_file(
        db,
        client_id=client.id,
        user_id=user.id,
        files=files,
        settings=settings,
    )

    if any(r.accepted for r in results):
        worker = getattr(request.app.state, "worker", None)
        if worker is not None:
            worker.notify()

    accept_header = request.headers.get("accept", "").lower()
    is_htmx = request.headers.get("hx-request", "").lower() == "true"

    if "application/json" in accept_header and not is_htmx:
        accepted_count = sum(1 for r in results if r.accepted)
        if accepted_count == len(results):
            status_code = 200
        elif accepted_count > 0:
            status_code = 207
        else:
            status_code = max((r.status_code for r in results), default=400)

        return JSONResponse(
            status_code=status_code,
            content={
                "client_id": client.id,
                "results": [
                    {
                        "filename": r.filename,
                        "status": "accepted" if r.accepted else "rejected",
                        "message": r.message,
                        "document_id": r.document.id if r.document else None,
                    }
                    for r in results
                ],
            },
        )

    templates = request.app.state.templates
    context = _build_inbox_context(db, user, client.id, upload_results=results)

    if is_htmx:
        return templates.TemplateResponse(
            request=request,
            name="partials/upload_response.html",
            context=context,
        )

    return templates.TemplateResponse(
        request=request,
        name="inbox.html",
        context=context,
    )
