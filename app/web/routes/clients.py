"""Web routes for client listing and creation."""

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.gst.gstin import state_code_of, validate_gstin
from app.gst.state_codes import state_name_of
from app.models import Client, ClientMember, FinancialYear, Invoice, User, UserRole
from app.web.auth import get_accessible_clients, get_current_user

router = APIRouter()


def _client_rows_with_counts(db: Session, user: User) -> list[dict[str, object]]:
    """Return accessible clients paired with invoice counts and resolved state names."""
    clients = get_accessible_clients(db, user)
    if not clients:
        return []

    client_ids = [c.id for c in clients]
    counts_raw = db.execute(
        select(Invoice.client_id, func.count(Invoice.id))
        .where(Invoice.client_id.in_(client_ids))
        .group_by(Invoice.client_id)
    ).all()
    counts_map = {cid: int(cnt) for cid, cnt in counts_raw}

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
    if user.role != UserRole.ADMIN:
        db.add(ClientMember(user_id=user.id, client_id=new_client.id))

    db.commit()
    return RedirectResponse(url=f"/clients/{new_client.id}/inbox", status_code=303)
