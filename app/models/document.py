"""Ingested document ORM model."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.enums import DocumentSource, DocumentStatus

if TYPE_CHECKING:
    from app.models.invoice import Invoice
    from app.models.user import Client, FinancialYear, User


def _utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Document(Base):
    """Uploaded or watch-folder source file tracked through extraction and review."""

    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_client_status", "client_id", "status"),
        Index("ix_documents_client_sha256", "client_id", "sha256"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    financial_year_id: Mapped[int | None] = mapped_column(
        ForeignKey("financial_years.id", ondelete="SET NULL"),
        nullable=True,
    )
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[DocumentSource] = mapped_column(
        SAEnum(
            DocumentSource,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=24,
            validate_strings=True,
        ),
        default=DocumentSource.UPLOAD,
        nullable=False,
    )
    status: Mapped[DocumentStatus] = mapped_column(
        SAEnum(
            DocumentStatus,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=24,
            validate_strings=True,
        ),
        default=DocumentStatus.UPLOADED,
        nullable=False,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    uploaded_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    client: Mapped[Client] = relationship(back_populates="documents")
    financial_year: Mapped[FinancialYear | None] = relationship(back_populates="documents")
    uploader: Mapped[User | None] = relationship(
        back_populates="uploaded_documents",
        foreign_keys=[uploaded_by],
    )
    invoice: Mapped[Invoice | None] = relationship(
        back_populates="document",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
