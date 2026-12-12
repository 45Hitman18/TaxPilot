"""Presentation-only UI routes (login screen, audit log, health UI, styleguide)."""

import os
import shutil
from datetime import datetime
from decimal import Decimal

import pytesseract
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.db import get_db
from app.exports.csv_export import preview_csv_export
from app.gst.money import to_money
from app.models import (
    AuditLog,
    Document,
    DocumentStatus,
    Invoice,
    InvoiceStatus,
    User,
    ValidationSeverity,
)
from app.web.auth import (
    get_accessible_clients,
    get_current_user,
    list_client_exports,
    require_client_access,
)

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str | None = Query(default=None)) -> HTMLResponse:
    """Render the clean sign-in card (session wiring added on Day 4)."""
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error},
    )


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_redirect(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Redirect /dashboard to the first accessible client's dashboard."""
    clients = get_accessible_clients(db, user)
    if clients:
        return RedirectResponse(url=f"/clients/{clients[0].id}/dashboard", status_code=303)
    return RedirectResponse(url="/clients", status_code=303)


@router.get("/clients/{client_id}/dashboard", response_class=HTMLResponse)
def client_dashboard(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the client overview dashboard with workflow summary, charts, and health."""
    client = require_client_access(db, user, client_id)
    clients = get_accessible_clients(db, user)
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())

    docs = list(
        db.scalars(select(Document).where(Document.client_id == client.id)).all()
    )
    processing_set = {DocumentStatus.UPLOADED, DocumentStatus.PROCESSING}
    status_counts = {
        "total": len(docs),
        "processing": sum(1 for d in docs if d.status in processing_set),
        "extracted": sum(1 for d in docs if d.status == DocumentStatus.EXTRACTED),
        "needs_review": sum(1 for d in docs if d.status == DocumentStatus.NEEDS_REVIEW),
        "approved": sum(1 for d in docs if d.status == DocumentStatus.APPROVED),
        "rejected": sum(1 for d in docs if d.status == DocumentStatus.REJECTED),
        "failed": sum(1 for d in docs if d.status == DocumentStatus.FAILED),
    }

    invoices = list(
        db.scalars(
            select(Invoice)
            .options(joinedload(Invoice.validation_results))
            .where(Invoice.client_id == client.id)
        )
        .unique()
        .all()
    )
    needs_attention = [
        inv for inv in invoices if inv.status == InvoiceStatus.NEEDS_REVIEW
    ][:5]
    approved_invs = [inv for inv in invoices if inv.status == InvoiceStatus.APPROVED]
    approved_total = to_money(
        sum((inv.total_amount or Decimal("0.00") for inv in approved_invs), Decimal("0.00"))
    )

    rule_counts: dict[str, int] = {}
    for inv in invoices:
        for vr in inv.validation_results:
            if vr.severity == ValidationSeverity.ERROR:
                rule_counts[vr.rule_code] = rule_counts.get(vr.rule_code, 0) + 1
    max_rule = max(rule_counts.values(), default=1)
    top_rules = [
        {"code": code, "count": cnt, "pct": int((cnt / max_rule) * 100)}
        for code, cnt in sorted(rule_counts.items(), key=lambda x: (-x[1], x[0]))[:5]
    ]

    fy_months = [
        (4, "Apr"), (5, "May"), (6, "Jun"), (7, "Jul"), (8, "Aug"), (9, "Sep"),
        (10, "Oct"), (11, "Nov"), (12, "Dec"), (1, "Jan"), (2, "Feb"), (3, "Mar"),
    ]
    month_counts_map = {m: 0 for m, _ in fy_months}
    for inv in invoices:
        if inv.invoice_date is not None and inv.invoice_date.month in month_counts_map:
            month_counts_map[inv.invoice_date.month] += 1
    max_month = max(month_counts_map.values(), default=1) or 1
    monthly_bars = [
        {
            "label": label,
            "count": month_counts_map[m],
            "height": max(2, int((month_counts_map[m] / max_month) * 80))
            if month_counts_map[m] > 0
            else 2,
            "is_peak": month_counts_map[m] == max_month and month_counts_map[m] > 0,
        }
        for m, label in fy_months
    ]

    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    worker_ok = getattr(request.app.state, "worker", None) is not None

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": client,
            "status_counts": status_counts,
            "needs_attention": needs_attention,
            "top_rules": top_rules,
            "monthly_bars": monthly_bars,
            "approved_count": len(approved_invs),
            "approved_total": approved_total,
            "db_ok": db_ok,
            "worker_ok": worker_ok,
            "llm_provider": app_settings.LLM_PROVIDER,
            "active_nav": "dashboard",
        },
    )


@router.get("/clients/{client_id}/exports", response_class=HTMLResponse)
def client_exports_page(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the dedicated Exports hub (CSV, Tally XML, Purchase Register, history)."""
    client = require_client_access(db, user, client_id)
    clients = get_accessible_clients(db, user)
    exports = list_client_exports(db, user, client.id)
    preview = preview_csv_export(db, user, client.id)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="exports.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": client,
            "exports": exports,
            "preview": preview,
            "active_nav": "exports",
        },
    )


@router.get("/clients/{client_id}/audit-log", response_class=HTMLResponse)
def client_audit_log(
    request: Request,
    client_id: int,
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render filterable audit log table for a client."""
    client = require_client_access(db, user, client_id)
    clients = get_accessible_clients(db, user)
    stmt = (
        select(AuditLog)
        .options(joinedload(AuditLog.user))
        .where(AuditLog.client_id == client.id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(200)
    )
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    entries = list(db.scalars(stmt).all())

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="audit_log.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": client,
            "entries": entries,
            "filter_action": action or "",
            "filter_entity": entity_type or "",
            "active_nav": "audit",
        },
    )


@router.get("/health/ui", response_class=HTMLResponse)
def health_ui_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render human-readable system health and queue status table."""
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    clients = get_accessible_clients(db, user)

    try:
        db.execute(text("SELECT 1"))
        db_ok = True
        db_msg = "Connected and responding"
    except Exception as exc:
        db_ok = False
        db_msg = f"Database error: {exc}"

    try:
        if app_settings.TESSERACT_CMD:
            pytesseract.pytesseract.tesseract_cmd = app_settings.TESSERACT_CMD
        ocr_ver = str(pytesseract.get_tesseract_version())
        ocr_ok = True
        ocr_msg = f"Available (v{ocr_ver})"
    except Exception:
        ocr_ok = False
        ocr_msg = "Missing — install Tesseract and set TESSERACT_CMD in .env"

    queue_depth = int(
        db.scalar(
            select(func.count(Document.id)).where(
                Document.status.in_([DocumentStatus.UPLOADED, DocumentStatus.PROCESSING])
            )
        )
        or 0
    )
    storage_dir = app_settings.STORAGE_DIR
    storage_dir.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(str(storage_dir))
    free_gb = Decimal(disk.free) / Decimal(1024**3)

    worker_alive = getattr(request.app.state, "worker", None) is not None
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="health.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": clients[0] if clients else None,
            "checks": [
                {
                    "name": "Database",
                    "status": "ok" if db_ok else "error",
                    "detail": db_msg,
                },
                {
                    "name": "OCR Engine (Tesseract)",
                    "status": "ok" if ocr_ok else "warning",
                    "detail": ocr_msg,
                },
                {
                    "name": "LLM Provider",
                    "status": "ok",
                    "detail": app_settings.LLM_PROVIDER,
                },
                {
                    "name": "Background Worker",
                    "status": "ok" if worker_alive else "warning",
                    "detail": "Running" if worker_alive else "Idle / not attached",
                },
                {
                    "name": "Storage Free Space",
                    "status": "ok" if free_gb > Decimal("1.0") else "warning",
                    "detail": f"{free_gb:.2f} GB free at {storage_dir}",
                },
                {
                    "name": "Queue Depth",
                    "status": "ok" if queue_depth == 0 else "warning",
                    "detail": f"{queue_depth} document(s) queued or processing",
                },
            ],
            "checked_at": datetime.now(),
            "active_nav": "health",
        },
    )


@router.get("/_styleguide", response_class=HTMLResponse)
def styleguide_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Hidden component styleguide enabled only when DEBUG=true."""
    if os.getenv("DEBUG", "").lower() not in {"1", "true", "yes"}:
        raise HTTPException(status_code=404, detail="Not found")
    clients = get_accessible_clients(db, user)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="styleguide.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": clients[0] if clients else None,
            "active_nav": "",
        },
    )
