"""Web routes for the monthly/FY Purchase Register and its CSV/printable HTML downloads."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.db import get_db
from app.exports.register import (
    FY_MONTH_CHOICES,
    build_purchase_register,
    generate_register_csv_export,
    generate_register_html_export,
)
from app.models import User
from app.web.auth import get_accessible_clients, get_current_user

router = APIRouter()


def _parse_month_param(raw: str | None) -> int | None:
    """Parse optional month filter ('all'/blank -> None, or '1'..'12')."""
    cleaned = (raw or "").strip().lower()
    if not cleaned or cleaned == "all":
        return None
    try:
        num = int(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid month filter: expected 'all' or 1..12, got {raw!r}.",
        ) from exc
    if num < 1 or num > 12:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid month filter: expected 1..12, got {num}.",
        )
    return num


@router.get("/clients/{client_id}/register", response_class=HTMLResponse)
def client_register(
    request: Request,
    client_id: int,
    fy_id: int | None = Query(default=None),
    month: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the monthly/FY Purchase Register page with summaries and reconciliation."""
    parsed_month = _parse_month_param(month)
    report = build_purchase_register(db, user, client_id, fy_id=fy_id, month=parsed_month)
    clients = get_accessible_clients(db, user)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="register.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": report.client,
            "report": report,
            "month_choices": FY_MONTH_CHOICES,
            "active_nav": "register",
        },
    )


@router.get("/clients/{client_id}/register/csv")
def download_register_csv(
    request: Request,
    client_id: int,
    fy_id: int | None = Query(default=None),
    month: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Generate, record, and download the Purchase Register CSV."""
    parsed_month = _parse_month_param(month)
    app_settings = getattr(request.app.state, "settings", None)
    export_row, _path, csv_bytes = generate_register_csv_export(
        db,
        user,
        client_id,
        fy_id=fy_id,
        month=parsed_month,
        settings=app_settings,
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{export_row.file_name}"',
        },
    )


@router.get("/clients/{client_id}/register/print", response_class=HTMLResponse)
def print_register_html(
    request: Request,
    client_id: int,
    fy_id: int | None = Query(default=None),
    month: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Generate, record, and render the A4-landscape printable HTML Purchase Register."""
    parsed_month = _parse_month_param(month)
    app_settings = getattr(request.app.state, "settings", None)
    _export_row, _path, html_bytes = generate_register_html_export(
        db,
        user,
        client_id,
        request,
        fy_id=fy_id,
        month=parsed_month,
        settings=app_settings,
    )
    return HTMLResponse(content=html_bytes.decode("utf-8"))
