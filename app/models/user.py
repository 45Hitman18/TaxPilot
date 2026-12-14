"""User, client, membership, and financial year ORM models."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.enums import UserRole

if TYPE_CHECKING:
    from app.models.audit import AuditLog
    from app.models.document import Document
    from app.models.export import Export
    from app.models.invoice import Invoice


def _utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class User(Base):
    """CA firm staff or administrator account."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        SAEnum(
            UserRole,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        default=UserRole.STAFF,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    session_version: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    client_memberships: Mapped[list[ClientMember]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    uploaded_documents: Mapped[list[Document]] = relationship(
        back_populates="uploader",
        foreign_keys="Document.uploaded_by",
    )
    approved_invoices: Mapped[list[Invoice]] = relationship(
        back_populates="approver",
        foreign_keys="Invoice.approved_by",
    )
    exports: Mapped[list[Export]] = relationship(
        back_populates="creator",
        foreign_keys="Export.created_by",
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(back_populates="user")


class Client(Base):
    """Client business entity whose purchase invoices are managed in TaxPilot."""

    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    gstin: Mapped[str] = mapped_column(String(15), unique=True, index=True, nullable=False)
    state_code: Mapped[str] = mapped_column(String(2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    members: Mapped[list[ClientMember]] = relationship(
        back_populates="client",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    financial_years: Mapped[list[FinancialYear]] = relationship(
        back_populates="client",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    documents: Mapped[list[Document]] = relationship(
        back_populates="client",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="client",
        passive_deletes=True,
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(
        back_populates="client",
        passive_deletes=True,
    )
    settings: Mapped[ClientSettings | None] = relationship(
        back_populates="client",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    exports: Mapped[list[Export]] = relationship(
        back_populates="client",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ClientSettings(Base):
    """Per-client Tally export and ledger mapping configuration (one row per client)."""

    __tablename__ = "client_settings"

    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tally_company_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    purchase_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Purchase Account",
        server_default="Purchase Account",
        nullable=False,
    )
    input_cgst_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Input CGST",
        server_default="Input CGST",
        nullable=False,
    )
    input_sgst_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Input SGST",
        server_default="Input SGST",
        nullable=False,
    )
    input_igst_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Input IGST",
        server_default="Input IGST",
        nullable=False,
    )
    input_cess_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Input Cess",
        server_default="Input Cess",
        nullable=False,
    )
    round_off_ledger: Mapped[str] = mapped_column(
        String(255),
        default="Round Off",
        server_default="Round Off",
        nullable=False,
    )
    voucher_type: Mapped[str] = mapped_column(
        String(64),
        default="Purchase",
        server_default="Purchase",
        nullable=False,
    )
    create_party_ledgers: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )
    party_group: Mapped[str] = mapped_column(
        String(255),
        default="Sundry Creditors",
        server_default="Sundry Creditors",
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    client: Mapped[Client] = relationship(back_populates="settings")


class ClientMember(Base):
    """Mapping between staff users and the clients they are authorized to access."""

    __tablename__ = "client_members"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        primary_key=True,
    )

    user: Mapped[User] = relationship(back_populates="client_memberships")
    client: Mapped[Client] = relationship(back_populates="members")


class FinancialYear(Base):
    """Indian GST financial year window (1 Apr to 31 Mar) scoped to a client."""

    __tablename__ = "financial_years"
    __table_args__ = (
        UniqueConstraint("client_id", "label", name="uq_financial_years_client_label"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    label: Mapped[str] = mapped_column(String(16), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    client: Mapped[Client] = relationship(back_populates="financial_years")
    documents: Mapped[list[Document]] = relationship(back_populates="financial_year")
    invoices: Mapped[list[Invoice]] = relationship(back_populates="financial_year")


class LoginAttempt(Base):
    """Recorded login attempt used for brute-force rate limiting."""

    __tablename__ = "login_attempts"
    __table_args__ = (
        Index("ix_login_attempts_email_created", "email", "created_at"),
        Index("ix_login_attempts_ip_created", "ip", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )
