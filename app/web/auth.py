"""Session-based authentication, CSRF helpers, and centralized client-isolation helpers."""

import math
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dt_time
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload, sessionmaker

from app.db import SessionLocal, get_db
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    ClientSettings,
    Document,
    Export,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    User,
    UserRole,
    ValidationResult,
    ValidationSeverity,
)
from app.models.audit import GENESIS_HASH, compute_audit_row_hash

SESSION_DURATION_SECONDS = 8 * 3600


class UnauthenticatedRedirect(Exception):
    """Raised when an unauthenticated request hits a protected route."""

    def __init__(self, next_url: str, *, is_htmx: bool = False) -> None:
        self.next_url = next_url
        self.is_htmx = is_htmx
        super().__init__("Authentication required")


class ForcePasswordChangeRedirect(Exception):
    """Raised when a user with must_change_password=True accesses another route."""


def is_safe_redirect_target(next_url: str | None) -> str:
    """Validate next_url is a relative local path to prevent open redirects."""
    if not next_url:
        return "/"
    candidate = next_url.strip()
    if not candidate.startswith("/"):
        return "/"
    if candidate.startswith("//") or "\\" in candidate or "\r" in candidate or "\n" in candidate:
        return "/"
    if "://" in candidate.split("?", 1)[0]:
        return "/"
    return candidate


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the SQLAlchemy sessionmaker from app state (defaults to SessionLocal)."""
    factory = getattr(request.app.state, "session_factory", None)
    return factory if factory is not None else SessionLocal


def get_or_create_csrf_token(request: Request) -> str:
    """Return the per-session CSRF token, creating one if absent."""
    session = request.session
    token = session.get("csrf_token")
    if not isinstance(token, str) or len(token) < 16:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def get_or_create_login_csrf_token(request: Request) -> str:
    """Return the pre-login CSRF token stored in the session."""
    session = request.session
    token = session.get("login_csrf_token")
    if not isinstance(token, str) or len(token) < 16:
        token = secrets.token_urlsafe(32)
        session["login_csrf_token"] = token
    return token


def rotate_session_for_user(request: Request, user: User) -> str:
    """Clear any prior session data, bind user_id/session_version, and return new CSRF token."""
    now = int(time.time())
    request.session.clear()
    csrf_token = secrets.token_urlsafe(32)
    request.session["user_id"] = user.id
    request.session["session_version"] = user.session_version
    request.session["login_at"] = now
    request.session["last_seen_at"] = now
    request.session["csrf_token"] = csrf_token
    return csrf_token


def clear_session(request: Request) -> None:
    """Clear all session keys on logout."""
    request.session.clear()


def get_optional_current_user(request: Request, db: Session) -> User | None:
    """Return the authenticated active User if session is valid and unexpired, else None."""
    session = request.session
    user_id = session.get("user_id")
    session_ver = session.get("session_version")
    last_seen = session.get("last_seen_at")
    if not isinstance(user_id, int) or not isinstance(session_ver, int):
        return None
    now = int(time.time())
    if not isinstance(last_seen, int) or (now - last_seen) > SESSION_DURATION_SECONDS:
        session.clear()
        return None

    user = db.get(User, user_id)
    if user is None or not user.is_active or user.session_version != session_ver:
        session.clear()
        return None

    session["last_seen_at"] = now
    return user


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    """Require an authenticated active user; redirect unauthenticated requests to /login."""
    user = get_optional_current_user(request, db)
    if user is None:
        raw_path = request.url.path
        if request.url.query:
            raw_path = f"{raw_path}?{request.url.query}"
        safe_next = is_safe_redirect_target(raw_path)
        encoded_next = quote(safe_next, safe="/?=&")
        expired_qs = "&expired=1" if "taxpilot_session" in request.cookies else ""
        raise UnauthenticatedRedirect(
            next_url=f"/login?next={encoded_next}{expired_qs}",
            is_htmx=request.headers.get("HX-Request") == "true",
        )

    if user.must_change_password and request.url.path not in {
        "/account/password",
        "/logout",
    }:
        raise ForcePasswordChangeRedirect()

    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    """Require an authenticated user with ADMIN role."""
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required: expected admin role.",
        )
    return user


def get_accessible_clients(db: Session, user: User) -> list[Client]:
    """Return all clients visible to the given user, ordered by name."""
    if user.role == UserRole.ADMIN:
        return list(db.scalars(select(Client).order_by(Client.name.asc())).all())

    return list(
        db.scalars(
            select(Client)
            .join(ClientMember, ClientMember.client_id == Client.id)
            .where(ClientMember.user_id == user.id)
            .order_by(Client.name.asc())
        ).all()
    )


def require_client_access(db: Session, user: User, client_id: int) -> Client:
    """Fetch a client by id and verify the user is authorized to access it."""
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(
            status_code=404,
            detail=f"Client not found: expected an existing client id, got {client_id}.",
        )

    if user.role != UserRole.ADMIN:
        membership = db.get(ClientMember, (user.id, client_id))
        if membership is None:
            raise HTTPException(
                status_code=404,
                detail=f"Client not found: expected an accessible client id, got {client_id}.",
            )
    return client


def require_client_access_dep(
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Client:
    """FastAPI dependency enforcing client membership for URL-scoped routes."""
    return require_client_access(db, user, client_id)


def audit_admin_client_access(db: Session, user: User, client_id: int, *, resource: str) -> None:
    """Record an audit log row when an admin accesses a client resource."""
    if user.role == UserRole.ADMIN:
        db.add(
            AuditLog(
                user_id=user.id,
                client_id=client_id,
                entity_type="client",
                entity_id=str(client_id),
                action=AuditAction.UPDATE,
                field="admin_access",
                old_value=None,
                new_value=resource,
            )
        )
        db.commit()


def validate_safe_stored_path(
    raw_path: str | Path,
    *,
    base_dir: Path | None = None,
) -> Path:
    """Reject '..' traversal and ensure resolved path stays within base_dir when provided."""
    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise HTTPException(
            status_code=400,
            detail="Invalid file path: path traversal '..' is forbidden.",
        )
    resolved = candidate.resolve()
    if base_dir is not None:
        base_resolved = base_dir.resolve()
        try:
            resolved.relative_to(base_resolved)
        except ValueError as exc:
            raise HTTPException(
                status_code=403,
                detail="Access denied: resolved file path is outside storage root.",
            ) from exc
    return resolved


def list_client_invoice_counts(
    db: Session,
    user: User,
    client_ids: list[int],
) -> dict[int, int]:
    """Return invoice counts per authorized client_id."""
    allowed_ids = {c.id for c in get_accessible_clients(db, user)}
    scoped_ids = [cid for cid in client_ids if cid in allowed_ids]
    if not scoped_ids:
        return {}
    rows = db.execute(
        select(Invoice.client_id, func.count(Invoice.id))
        .where(Invoice.client_id.in_(scoped_ids))
        .group_by(Invoice.client_id)
    ).all()
    return {int(cid): int(cnt) for cid, cnt in rows}


def list_client_invoices_for_dashboard(
    db: Session,
    user: User,
    client_id: int,
) -> list[Invoice]:
    """Return all invoices (with validation results) for an authorized client."""
    require_client_access(db, user, client_id)
    return list(
        db.scalars(
            select(Invoice)
            .options(joinedload(Invoice.validation_results))
            .where(Invoice.client_id == client_id)
        )
        .unique()
        .all()
    )


def get_next_review_invoice(db: Session, user: User, client_id: int) -> Invoice | None:
    """Return the first needs_review (or latest) invoice for an authorized client."""
    require_client_access(db, user, client_id)
    target = db.scalar(
        select(Invoice)
        .where(
            Invoice.client_id == client_id,
            Invoice.status == InvoiceStatus.NEEDS_REVIEW,
        )
        .order_by(Invoice.id.asc())
    )
    if target is None:
        target = db.scalar(
            select(Invoice)
            .where(Invoice.client_id == client_id)
            .order_by(Invoice.id.desc())
        )
    return target


def get_next_in_queue_invoice(
    db: Session,
    user: User,
    invoice_id: int,
) -> Invoice | None:
    """Return the next needs_review invoice for the same authorized client."""
    current = get_scoped_invoice(db, user, invoice_id)
    error_count_expr = func.coalesce(
        func.sum(
            case(
                (ValidationResult.severity == ValidationSeverity.ERROR, 1),
                else_=0,
            )
        ),
        0,
    )
    stmt = (
        select(Invoice)
        .join(Document, Invoice.document_id == Document.id)
        .outerjoin(ValidationResult, ValidationResult.invoice_id == Invoice.id)
        .where(
            Invoice.client_id == current.client_id,
            Invoice.status == InvoiceStatus.NEEDS_REVIEW,
            Invoice.id != current.id,
        )
        .group_by(Invoice.id, Document.created_at)
        .order_by(error_count_expr.desc(), Document.created_at.asc(), Invoice.id.asc())
    )
    return db.scalar(stmt)


def list_client_audit_logs(
    db: Session,
    user: User,
    client_id: int,
    *,
    action: str | None = None,
    entity_type: str | None = None,
    limit: int = 200,
) -> list[AuditLog]:
    """Return audit log rows scoped to an authorized client_id."""
    require_client_access(db, user, client_id)
    stmt = (
        select(AuditLog)
        .options(joinedload(AuditLog.user))
        .where(AuditLog.client_id == client_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(limit)
    )
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    return list(db.scalars(stmt).all())


def get_processing_queue_depth(db: Session, user: User) -> int:
    """Return processing queue depth across clients accessible to user."""
    from app.models import DocumentStatus

    allowed_ids = [c.id for c in get_accessible_clients(db, user)]
    if not allowed_ids:
        return 0
    return int(
        db.scalar(
            select(func.count(Document.id)).where(
                Document.client_id.in_(allowed_ids),
                Document.status.in_([DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]),
            )
        )
        or 0
    )


def get_oldest_waiting_document_age_seconds(db: Session) -> int | None:
    """Return age in seconds of the oldest UPLOADED/PROCESSING document, or None."""
    from app.models import DocumentStatus

    oldest = db.scalar(
        select(Document.created_at)
        .where(Document.status.in_([DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]))
        .order_by(Document.created_at.asc())
        .limit(1)
    )
    if oldest is None:
        return None
    ts = oldest if oldest.tzinfo is not None else oldest.replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - ts).total_seconds()))


def count_document_manual_retries(db: Session, document_id: int) -> int:
    """Count prior manual retry audit entries for a document."""
    return int(
        db.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_type == "document",
                AuditLog.entity_id == str(document_id),
                AuditLog.field == "manual_retry",
            )
        )
        or 0
    )


def list_client_documents(db: Session, client_id: int) -> list[Document]:
    """Return all documents belonging to client_id ordered newest-first."""
    return list(
        db.scalars(
            select(Document)
            .options(joinedload(Document.invoice))
            .where(Document.client_id == client_id)
            .order_by(Document.created_at.desc(), Document.id.desc())
        ).all()
    )


def get_scoped_document(db: Session, user: User, document_id: int) -> Document:
    """Fetch a document and verify the user has access to its owning client."""
    document = db.get(Document, document_id)
    if document is None:
        raise HTTPException(
            status_code=404,
            detail=f"Document not found: expected an existing document id, got {document_id}.",
        )
    require_client_access(db, user, document.client_id)
    return document


def get_scoped_invoice(db: Session, user: User, invoice_id: int) -> Invoice:
    """Fetch an invoice with lines/document and verify access to its owning client."""
    invoice = db.scalar(
        select(Invoice)
        .options(
            joinedload(Invoice.document),
            joinedload(Invoice.client),
            joinedload(Invoice.financial_year),
            joinedload(Invoice.lines),
        )
        .where(Invoice.id == invoice_id)
    )
    if invoice is None:
        raise HTTPException(
            status_code=404,
            detail=f"Invoice not found: expected an existing invoice id, got {invoice_id}.",
        )
    require_client_access(db, user, invoice.client_id)
    return invoice


def get_scoped_client_settings(db: Session, user: User, client_id: int) -> ClientSettings:
    """Return the ClientSettings row for an authorized client, creating defaults if missing."""
    client = require_client_access(db, user, client_id)
    settings_row = db.scalar(
        select(ClientSettings).where(ClientSettings.client_id == client.id)
    )
    if settings_row is None:
        settings_row = ClientSettings(
            client_id=client.id,
            tally_company_name=client.name,
        )
        db.add(settings_row)
        db.flush()
    return settings_row


def list_client_exports(db: Session, user: User, client_id: int) -> list[Export]:
    """Return recorded exports for an authorized client, newest first."""
    require_client_access(db, user, client_id)
    return list(
        db.scalars(
            select(Export)
            .where(Export.client_id == client_id)
            .order_by(Export.created_at.desc(), Export.id.desc())
        )
    )


def get_scoped_export(db: Session, user: User, export_id: int) -> Export:
    """Fetch an Export record and enforce membership access to its owning client."""
    export_row = db.scalar(
        select(Export)
        .options(joinedload(Export.client))
        .where(Export.id == export_id)
    )
    if export_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Export not found: expected an existing export id, got {export_id}.",
        )
    require_client_access(db, user, export_row.client_id)
    return export_row


@dataclass(slots=True)
class AuditVerifyResult:
    """Result of verifying the SHA-256 hash chain across audit_log."""

    ok: bool
    total_rows: int
    first_broken_id: int | None
    reason: str | None
    message: str


@dataclass(slots=True)
class AuditPageResult:
    """Paginated audit log query result with resolved invoice links."""

    entries: list[AuditLog]
    total_count: int
    page: int
    page_size: int
    total_pages: int
    invoice_links: dict[int, tuple[int, str]]
    users: list[User]


def verify_audit_chain_rows(db: Session) -> AuditVerifyResult:
    """Verify prev_hash and row_hash across every audit_log row in chronological id order."""
    rows = list(
        db.scalars(
            select(AuditLog)
            .order_by(AuditLog.id.asc())
            .execution_options(populate_existing=True)
        ).all()
    )
    if not rows:
        return AuditVerifyResult(
            ok=True,
            total_rows=0,
            first_broken_id=None,
            reason=None,
            message="OK: 0 audit rows in database.",
        )

    expected_prev = GENESIS_HASH
    for row in rows:
        if not row.prev_hash or not row.row_hash:
            return AuditVerifyResult(
                ok=False,
                total_rows=len(rows),
                first_broken_id=row.id,
                reason="Missing prev_hash or row_hash",
                message=(
                    f"Integrity check failed at audit_log id={row.id}: "
                    f"expected SHA-256 hash chain values, found missing hash."
                ),
            )
        if row.prev_hash != expected_prev:
            return AuditVerifyResult(
                ok=False,
                total_rows=len(rows),
                first_broken_id=row.id,
                reason="prev_hash mismatch (possible deleted or reordered row)",
                message=(
                    f"Integrity check failed at audit_log id={row.id}: "
                    f"prev_hash mismatch (expected {expected_prev[:12]}..., "
                    f"found {row.prev_hash[:12]}...)."
                ),
            )
        expected_row = compute_audit_row_hash(
            prev_hash=row.prev_hash,
            user_id=row.user_id,
            client_id=row.client_id,
            entity_type=row.entity_type,
            entity_id=str(row.entity_id),
            action=row.action.value if isinstance(row.action, AuditAction) else str(row.action),
            field=row.field,
            old_value=row.old_value,
            new_value=row.new_value,
            created_at=row.created_at,
        )
        if row.row_hash != expected_row:
            return AuditVerifyResult(
                ok=False,
                total_rows=len(rows),
                first_broken_id=row.id,
                reason="row_hash mismatch (row content was modified)",
                message=(
                    f"Integrity check failed at audit_log id={row.id}: "
                    f"row_hash mismatch (row fields were altered outside the application)."
                ),
            )
        expected_prev = row.row_hash

    return AuditVerifyResult(
        ok=True,
        total_rows=len(rows),
        first_broken_id=None,
        reason=None,
        message=f"OK: all {len(rows)} audit row(s) verified intact.",
    )


def _apply_audit_filters(
    stmt,
    *,
    client_id: int | None = None,
    user_id: int | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Apply optional audit log filters to a SQLAlchemy Select statement."""
    if client_id is not None:
        stmt = stmt.where(AuditLog.client_id == client_id)
    if user_id is not None:
        stmt = stmt.where(AuditLog.user_id == user_id)
    if action:
        stmt = stmt.where(AuditLog.action == action.strip().lower())
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type.strip())
    if field:
        stmt = stmt.where(AuditLog.field.ilike(f"%{field.strip()}%"))
    if date_from is not None:
        start_dt = datetime.combine(date_from, dt_time.min, tzinfo=UTC)
        stmt = stmt.where(AuditLog.created_at >= start_dt)
    if date_to is not None:
        end_dt = datetime.combine(date_to, dt_time.max, tzinfo=UTC)
        stmt = stmt.where(AuditLog.created_at <= end_dt)
    return stmt


def _resolve_invoice_links(
    db: Session,
    entries: list[AuditLog],
    *,
    client_id: int | None,
) -> dict[int, tuple[int, str]]:
    """Map AuditLog.id -> (invoice_id, label) for invoice and invoice_line audit rows."""
    invoice_ids: set[int] = set()
    line_ids: set[int] = set()
    for row in entries:
        if row.entity_type == "invoice" and str(row.entity_id).isdigit():
            invoice_ids.add(int(row.entity_id))
        elif row.entity_type == "invoice_line" and str(row.entity_id).isdigit():
            line_ids.add(int(row.entity_id))

    line_to_inv: dict[int, int] = {}
    if line_ids:
        line_stmt = select(InvoiceLine.id, InvoiceLine.invoice_id).where(
            InvoiceLine.id.in_(line_ids)
        )
        for lid, inv_id in db.execute(line_stmt).all():
            line_to_inv[lid] = inv_id
            invoice_ids.add(inv_id)

    inv_labels: dict[int, str] = {}
    if invoice_ids:
        inv_stmt = select(Invoice.id, Invoice.invoice_number).where(Invoice.id.in_(invoice_ids))
        if client_id is not None:
            inv_stmt = inv_stmt.where(Invoice.client_id == client_id)
        for inv_id, inv_num in db.execute(inv_stmt).all():
            inv_labels[inv_id] = inv_num or f"Invoice #{inv_id}"

    links: dict[int, tuple[int, str]] = {}
    for row in entries:
        target_inv_id: int | None = None
        if row.entity_type == "invoice" and str(row.entity_id).isdigit():
            target_inv_id = int(row.entity_id)
        elif row.entity_type == "invoice_line" and str(row.entity_id).isdigit():
            target_inv_id = line_to_inv.get(int(row.entity_id))
        if target_inv_id is not None and target_inv_id in inv_labels:
            links[row.id] = (target_inv_id, inv_labels[target_inv_id])
    return links


def query_audit_logs_page(
    db: Session,
    *,
    client_id: int | None = None,
    user_id: int | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    page_size: int = 50,
) -> AuditPageResult:
    """Query paginated, filtered audit_log entries with resolved invoice links."""
    safe_page = max(1, page)
    safe_size = max(1, min(page_size, 200))

    count_stmt = _apply_audit_filters(
        select(func.count(AuditLog.id)),
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
    )
    total_count = int(db.scalar(count_stmt) or 0)
    total_pages = max(1, math.ceil(total_count / safe_size))
    if safe_page > total_pages:
        safe_page = total_pages

    data_stmt = _apply_audit_filters(
        select(AuditLog).options(joinedload(AuditLog.user), joinedload(AuditLog.client)),
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
    ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())

    offset = (safe_page - 1) * safe_size
    entries = list(db.scalars(data_stmt.offset(offset).limit(safe_size)).all())
    invoice_links = _resolve_invoice_links(db, entries, client_id=client_id)
    users = list(db.scalars(select(User).order_by(User.email.asc())).all())

    return AuditPageResult(
        entries=entries,
        total_count=total_count,
        page=safe_page,
        page_size=safe_size,
        total_pages=total_pages,
        invoice_links=invoice_links,
        users=users,
    )


def query_audit_logs_for_export(
    db: Session,
    *,
    actor: User,
    client_id: int | None = None,
    user_id: int | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[AuditLog]:
    """Fetch filtered audit rows for CSV export and record an EXPORT audit row."""
    stmt = _apply_audit_filters(
        select(AuditLog).options(joinedload(AuditLog.user), joinedload(AuditLog.client)),
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
    ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    rows = list(db.scalars(stmt.limit(5000)).all())

    db.add(
        AuditLog(
            user_id=actor.id,
            client_id=client_id,
            entity_type="audit_log",
            entity_id=str(client_id) if client_id is not None else "all",
            action=AuditAction.EXPORT,
            field="audit_csv",
            old_value=None,
            new_value=f"rows={len(rows)}",
        )
    )
    db.commit()
    return rows
