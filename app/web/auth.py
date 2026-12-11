"""Temporary single-user auth stub and centralized client-isolation helpers.

Day 4 replaces `get_current_user` with signed session authentication while keeping
all client-scoping helpers unchanged.
"""

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, sessionmaker

from app.db import SessionLocal, get_db
from app.models import Client, ClientMember, Document, Invoice, User, UserRole


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """Resolve the SQLAlchemy sessionmaker from app state (defaults to SessionLocal)."""
    factory = getattr(request.app.state, "session_factory", None)
    return factory if factory is not None else SessionLocal


def get_current_user(db: Session = Depends(get_db)) -> User:
    """Return the seeded admin user for Day 1 (replaced by real sessions on Day 4)."""
    user = db.scalar(
        select(User).where(
            User.email == "admin@demo.local",
            User.is_active.is_(True),
        )
    )
    if user is None:
        user = db.scalar(
            select(User)
            .where(User.role == UserRole.ADMIN, User.is_active.is_(True))
            .order_by(User.id.asc())
        )
    if user is None:
        raise HTTPException(
            status_code=500,
            detail=(
                "No active administrator account found in the database: "
                "run 'python scripts/seed.py' before opening the web UI."
            ),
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
                status_code=403,
                detail=(
                    f"Access denied for client_id={client_id}: "
                    f"user '{user.email}' is not assigned to this client."
                ),
            )
    return client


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
