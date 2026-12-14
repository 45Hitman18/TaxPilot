"""Web routes for client listing and creation."""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.gst.gstin import state_code_of, validate_gstin
from app.gst.state_codes import state_name_of
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    ClientSettings,
    FinancialYear,
    User,
    UserRole,
)
from app.services.watch_folder import client_watch_path
from app.web.auth import (
    get_accessible_clients,
    get_current_user,
    get_scoped_client_settings,
    list_client_invoice_counts,
    require_client_access,
)

router = APIRouter()


def _client_rows_with_counts(db: Session, user: User) -> list[dict[str, object]]:
    """Return accessible clients paired with invoice counts and resolved state names."""
    clients = get_accessible_clients(db, user)
    if not clients:
        return []

    client_ids = [c.id for c in clients]
    counts_map = list_client_invoice_counts(db, user, client_ids)

    return [
        {
            "client": c,
            "invoice_count": counts_map.get(c.id, 0),
            "state_name": state_name_of(c.state_code) or c.state_code,
        }
        for c in clients
    ]


@router.get("/", response_class=HTMLResponse)
def root_redirect(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Redirect root path to the first accessible client inbox or /clients."""
    clients = get_accessible_clients(db, user)
    if clients:
        return RedirectResponse(url=f"/clients/{clients[0].id}/inbox", status_code=302)
    return RedirectResponse(url="/clients", status_code=302)


@router.get("/clients", response_class=HTMLResponse)
def list_clients(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the client directory with invoice counts and add-client form."""
    templates = request.app.state.templates
    clients = get_accessible_clients(db, user)
    rows = _client_rows_with_counts(db, user)
    return templates.TemplateResponse(
        request=request,
        name="clients.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": clients[0] if clients else None,
            "client_rows": rows,
            "active_nav": "clients",
            "form_errors": [],
            "form_values": {"name": "", "gstin": ""},
        },
    )


@router.post("/clients", response_class=HTMLResponse)
def create_client(
    request: Request,
    name: str = Form(default=""),
    gstin: str = Form(default=""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Validate GSTIN, derive state_code, and create a new client with FY 2026-27."""
    templates = request.app.state.templates
    cleaned_name = " ".join(name.split()).strip()
    cleaned_gstin = gstin.strip().upper()
    errors: list[str] = []

    if not cleaned_name:
        errors.append("Missing client name: expected a non-empty business name, got blank.")

    gstin_problems = validate_gstin(cleaned_gstin)
    errors.extend(gstin_problems)

    if not errors:
        existing = db.scalar(select(Client).where(Client.gstin == cleaned_gstin))
        if existing is not None:
            errors.append(
                f"Duplicate GSTIN '{cleaned_gstin}': expected a unique client GSTIN, "
                f"already registered for '{existing.name}'."
            )

    if errors:
        clients = get_accessible_clients(db, user)
        rows = _client_rows_with_counts(db, user)
        return templates.TemplateResponse(
            request=request,
            name="clients.html",
            context={
                "user": user,
                "clients": clients,
                "current_client": clients[0] if clients else None,
                "client_rows": rows,
                "active_nav": "clients",
                "form_errors": errors,
                "form_values": {"name": cleaned_name, "gstin": cleaned_gstin},
            },
            status_code=400,
        )

    derived_state = state_code_of(cleaned_gstin)
    new_client = Client(
        name=cleaned_name,
        gstin=cleaned_gstin,
        state_code=derived_state,
    )
    db.add(new_client)
    db.flush()

    db.add(
        FinancialYear(
            client_id=new_client.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
    )
    db.add(
        ClientSettings(
            client_id=new_client.id,
            tally_company_name=new_client.name,
        )
    )
    if user.role != UserRole.ADMIN:
        db.add(ClientMember(user_id=user.id, client_id=new_client.id))

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=new_client.id,
            entity_type="client",
            entity_id=str(new_client.id),
            action=AuditAction.CREATE,
            field="name",
            old_value=None,
            new_value=f"{new_client.name} ({new_client.gstin})",
        )
    )
    db.commit()
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    client_watch_path(app_settings.WATCH_DIR, new_client).mkdir(parents=True, exist_ok=True)
    return RedirectResponse(url=f"/clients/{new_client.id}/inbox", status_code=303)


def _require_admin(user: User) -> None:
    """Enforce admin role on client accounting/Tally settings pages."""
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required: expected admin role to edit client settings.",
        )


@router.get("/clients/{client_id}/settings", response_class=HTMLResponse)
def client_settings_page(
    request: Request,
    client_id: int,
    saved: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render Tally company and ledger mapping settings for an admin."""
    client = require_client_access(db, user, client_id)
    _require_admin(user)
    client_settings = get_scoped_client_settings(db, user, client_id)
    clients = get_accessible_clients(db, user)
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    watch_path = client_watch_path(app_settings.WATCH_DIR, client).as_posix()
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="client_settings.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": client,
            "client_settings": client_settings,
            "watch_folder_path": watch_path,
            "watch_enabled": app_settings.WATCH_ENABLED,
            "saved": bool(saved),
            "error": None,
            "active_nav": "settings",
        },
    )


@router.post("/clients/{client_id}/settings", response_class=HTMLResponse)
def update_client_settings(
    request: Request,
    client_id: int,
    tally_company_name: str = Form(default=""),
    voucher_type: str = Form(default="Purchase"),
    purchase_ledger: str = Form(default="Purchase Account"),
    input_cgst_ledger: str = Form(default="Input CGST"),
    input_sgst_ledger: str = Form(default="Input SGST"),
    input_igst_ledger: str = Form(default="Input IGST"),
    input_cess_ledger: str = Form(default="Input Cess"),
    round_off_ledger: str = Form(default="Round Off"),
    party_group: str = Form(default="Sundry Creditors"),
    create_party_ledgers: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Update and audit Tally company and ledger settings for a client (admin only)."""
    client = require_client_access(db, user, client_id)
    _require_admin(user)
    client_settings = get_scoped_client_settings(db, user, client_id)

    updates: dict[str, object] = {
        "tally_company_name": tally_company_name.strip() or (client.name if client else ""),
        "voucher_type": voucher_type.strip() or "Purchase",
        "purchase_ledger": purchase_ledger.strip() or "Purchase Account",
        "input_cgst_ledger": input_cgst_ledger.strip() or "Input CGST",
        "input_sgst_ledger": input_sgst_ledger.strip() or "Input SGST",
        "input_igst_ledger": input_igst_ledger.strip() or "Input IGST",
        "input_cess_ledger": input_cess_ledger.strip() or "Input Cess",
        "round_off_ledger": round_off_ledger.strip() or "Round Off",
        "party_group": party_group.strip() or "Sundry Creditors",
        "create_party_ledgers": create_party_ledgers is not None,
    }

    for field, new_val in updates.items():
        old_val = getattr(client_settings, field)
        if old_val != new_val:
            setattr(client_settings, field, new_val)
            db.add(
                AuditLog(
                    user_id=user.id,
                    client_id=client_id,
                    entity_type="client_settings",
                    entity_id=str(client_id),
                    action=AuditAction.UPDATE,
                    field=field,
                    old_value=None if old_val is None else str(old_val),
                    new_value=None if new_val is None else str(new_val),
                )
            )

    db.commit()
    return RedirectResponse(url=f"/clients/{client_id}/settings?saved=1", status_code=303)
