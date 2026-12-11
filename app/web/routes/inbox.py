"""Web routes for client invoice inbox, HTMX polling, and multi-file upload."""

from fastapi import APIRouter, BackgroundTasks, Depends, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Document, DocumentStatus, User
from app.services import UploadFileResult, ingest_uploads_per_file
from app.web.auth import (
    get_accessible_clients,
    get_current_user,
    get_session_factory,
    list_client_documents,
    require_client_access,
)

router = APIRouter()

_PROCESSING_STATUSES = {DocumentStatus.UPLOADED, DocumentStatus.PROCESSING}


def _build_inbox_context(
    db: Session,
    user: User,
    client_id: int,
    *,
    upload_results: list[UploadFileResult] | None = None,
) -> dict[str, object]:
    """Build template context for a client's inbox page and partial table."""
    client = require_client_access(db, user, client_id)
    clients = get_accessible_clients(db, user)
    documents: list[Document] = list_client_documents(db, client.id)
    any_processing = any(doc.status in _PROCESSING_STATUSES for doc in documents)
    return {
        "user": user,
        "clients": clients,
        "current_client": client,
        "documents": documents,
        "any_processing": any_processing,
        "active_nav": "inbox",
        "upload_results": upload_results or [],
    }


@router.get("/clients/{client_id}/inbox", response_class=HTMLResponse)
def client_inbox(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the multi-file upload panel and document status table for a client."""
    templates = request.app.state.templates
    context = _build_inbox_context(db, user, client_id)
    return templates.TemplateResponse(request=request, name="inbox.html", context=context)


@router.get("/clients/{client_id}/inbox/rows", response_class=HTMLResponse)
def client_inbox_rows(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the HTMX-polled document table fragment for a client's inbox."""
    templates = request.app.state.templates
    context = _build_inbox_context(db, user, client_id)
    return templates.TemplateResponse(
        request=request,
        name="partials/inbox_rows.html",
        context=context,
    )


@router.post("/clients/{client_id}/upload")
async def upload_invoices(
    request: Request,
    client_id: int,
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Accept multi-file uploads for a client and return per-file acceptance/rejection."""
    client = require_client_access(db, user, client_id)
    session_factory = get_session_factory(request)
    settings = getattr(request.app.state, "settings", None)

    results = await ingest_uploads_per_file(
        db,
        client_id=client.id,
        user_id=user.id,
        files=files,
        background_tasks=background_tasks,
        settings=settings,
        session_factory=session_factory,
    )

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
