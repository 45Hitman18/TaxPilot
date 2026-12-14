"""Presentation-only UI routes (login screen, audit log, health UI, styleguide)."""

import os
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.exports.csv_export import preview_csv_export
from app.gst.money import to_money
from app.models import (
    DocumentStatus,
    InvoiceStatus,
    User,
    UserRole,
    ValidationSeverity,
)
from app.services.audit import (
    generate_audit_csv,
    list_audit_logs_filtered,
    verify_audit_chain,
)
from app.services.health import collect_health_details
from app.web.auth import (
    get_accessible_clients,
    get_current_user,
    list_client_documents,
    list_client_exports,
    list_client_invoices_for_dashboard,
    require_client_access,
)

router = APIRouter()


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

    docs = list_client_documents(db, client.id)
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

    invoices = list_client_invoices_for_dashboard(db, user, client.id)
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
    watcher = getattr(request.app.state, "watcher", None)
    watch_snap = watcher.status_snapshot() if watcher is not None else None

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
            "watch_enabled": app_settings.WATCH_ENABLED,
            "watch_running": watch_snap.running if watch_snap is not None else False,
            "watch_files_waiting": watch_snap.files_waiting if watch_snap is not None else 0,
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


def _parse_optional_date(raw: str | None) -> date | None:
    """Parse YYYY-MM-DD query string or return None."""
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def _parse_optional_int(raw: str | None) -> int | None:
    """Parse integer query string or return None."""
    if not raw or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _render_audit_page(
    request: Request,
    db: Session,
    user: User,
    *,
    client_id: int | None,
    user_id: str | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    verify_result: object | None = None,
) -> HTMLResponse:
    """Render client-scoped or admin-wide audit log page."""
    clients = get_accessible_clients(db, user)
    current_client = (
        require_client_access(db, user, client_id)
        if client_id is not None
        else (clients[0] if clients else None)
    )
    parsed_user_id = _parse_optional_int(user_id)
    parsed_from = _parse_optional_date(date_from)
    parsed_to = _parse_optional_date(date_to)

    page_data = list_audit_logs_filtered(
        db,
        client_id=client_id,
        user_id=parsed_user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=parsed_from,
        date_to=parsed_to,
        page=page,
        page_size=50,
    )
    base_url = f"/clients/{client_id}/audit" if client_id is not None else "/admin/audit"
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="audit_log.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": current_client,
            "is_admin_view": client_id is None,
            "audit_base_url": base_url,
            "entries": page_data.entries,
            "invoice_links": page_data.invoice_links,
            "audit_users": page_data.users,
            "total_count": page_data.total_count,
            "page": page_data.page,
            "total_pages": page_data.total_pages,
            "filter_user_id": parsed_user_id,
            "filter_action": action or "",
            "filter_entity": entity_type or "",
            "filter_field": field or "",
            "filter_date_from": date_from or "",
            "filter_date_to": date_to or "",
            "verify_result": verify_result,
            "active_nav": "audit",
        },
    )


@router.get("/clients/{client_id}/audit", response_class=HTMLResponse)
@router.get("/clients/{client_id}/audit-log", response_class=HTMLResponse)
def client_audit_log(
    request: Request,
    client_id: int,
    user_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    field: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render filterable, paginated audit log table for a client."""
    return _render_audit_page(
        request,
        db,
        user,
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
        page=page,
    )


@router.post("/clients/{client_id}/audit/verify", response_class=HTMLResponse)
def client_audit_verify(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Verify hash-chain integrity and render result on client audit page."""
    require_client_access(db, user, client_id)
    result = verify_audit_chain(db)
    return _render_audit_page(request, db, user, client_id=client_id, verify_result=result)


@router.get("/clients/{client_id}/audit/export.csv")
def client_audit_export_csv(
    client_id: int,
    user_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    field: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Download filtered client audit log as UTF-8 BOM CSV (audited)."""
    require_client_access(db, user, client_id)
    csv_bytes = generate_audit_csv(
        db,
        user=user,
        client_id=client_id,
        user_id=_parse_optional_int(user_id),
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=_parse_optional_date(date_from),
        date_to=_parse_optional_date(date_to),
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="audit_client_{client_id}.csv"'},
    )


def _require_admin_user(user: User) -> None:
    """Raise 403 when non-admin accesses admin-only audit routes."""
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required: expected admin role to view firm-wide audit log.",
        )


@router.get("/admin/audit", response_class=HTMLResponse)
def admin_audit_log(
    request: Request,
    user_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    field: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render firm-wide audit log across all clients (admin only)."""
    _require_admin_user(user)
    return _render_audit_page(
        request,
        db,
        user,
        client_id=None,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
        page=page,
    )


@router.post("/admin/audit/verify", response_class=HTMLResponse)
def admin_audit_verify(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Verify hash-chain integrity and render result on admin audit page."""
    _require_admin_user(user)
    result = verify_audit_chain(db)
    return _render_audit_page(request, db, user, client_id=None, verify_result=result)


@router.get("/admin/audit/export.csv")
def admin_audit_export_csv(
    user_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    field: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Download firm-wide audit log as UTF-8 BOM CSV (admin only, audited)."""
    _require_admin_user(user)
    csv_bytes = generate_audit_csv(
        db,
        user=user,
        client_id=None,
        user_id=_parse_optional_int(user_id),
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=_parse_optional_date(date_from),
        date_to=_parse_optional_date(date_to),
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit_all_clients.csv"'},
    )


@router.get("/health/ui", response_class=HTMLResponse)
def health_ui_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render human-readable system health and queue status table with fix hints."""
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    clients = get_accessible_clients(db, user)
    details = collect_health_details(
        db=db, request=request, app_settings=app_settings, user=user
    )

    oldest_age = details["oldest_waiting_age_seconds"]
    queue_detail = f"{details['queue_depth']} document(s) queued or processing"
    if oldest_age is not None:
        queue_detail += f" (oldest waiting: {oldest_age}s)"

    watch = details["watcher"]
    watch_detail = (
        f"Enabled ({'running' if watch['running'] else 'stopped'}) · "
        f"{watch['files_waiting']} file(s) waiting in {watch['watch_dir']}"
        if watch["enabled"]
        else f"Disabled (WATCH_ENABLED=false) · Drop root: {watch['watch_dir']}"
    )
    if watch["last_scan_at"]:
        watch_detail += f" · Last scan: {watch['last_scan_at']}"

    hb = details["worker"]["last_heartbeat"]
    worker_detail = (
        f"Running (heartbeat {hb})" if details["worker"]["alive"] else "Idle / not attached"
    )

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="health.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": clients[0] if clients else None,
            "overall_status": details["status"],
            "app_version": details["app_version"],
            "build_time": details["build_time"],
            "checks": [
                {
                    "name": "Database & Migrations",
                    "status": details["db"]["status"],
                    "detail": details["db"]["detail"],
                    "fix": details["db"]["fix"],
                },
                {
                    "name": "OCR Engine (Tesseract)",
                    "status": details["tesseract"]["status"],
                    "detail": details["tesseract"]["detail"],
                    "fix": details["tesseract"]["fix"],
                },
                {
                    "name": "LLM Provider",
                    "status": details["llm"]["status"],
                    "detail": details["llm"]["detail"],
                    "fix": details["llm"]["fix"],
                },
                {
                    "name": "Background Worker",
                    "status": "ok" if details["worker"]["alive"] else "warning",
                    "detail": worker_detail,
                    "fix": "" if details["worker"]["alive"] else "Restart the application.",
                },
                {
                    "name": "Storage Free Space",
                    "status": "ok" if details["storage"]["ok"] else "warning",
                    "detail": (
                        f"{details['storage']['free_gb']} GB "
                        f"({details['storage']['free_mb']} MB) free at {details['storage']['path']}"
                    ),
                    "fix": (
                        ""
                        if details["storage"]["ok"]
                        else f"Free disk space below {app_settings.MIN_FREE_MB} MB threshold."
                    ),
                },
                {
                    "name": "Queue Depth",
                    "status": "ok" if details["queue_depth"] == 0 else "warning",
                    "detail": queue_detail,
                    "fix": "",
                },
                {
                    "name": "Watched Folder",
                    "status": "ok" if (not watch["enabled"] or watch["running"]) else "warning",
                    "detail": watch_detail,
                    "fix": "",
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
