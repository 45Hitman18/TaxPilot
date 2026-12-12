"""Export batch history ORM model and storage path helper."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.enums import ExportKind

if TYPE_CHECKING:
    from app.models.user import Client, User


def _utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def resolve_export_path(storage_dir: Path, client_id: int, file_name: str) -> Path:
    """Return safe storage path under STORAGE_DIR/exports/<client_id>/<basename>."""
    safe_name = Path(file_name).name or "export.dat"
    return storage_dir / "exports" / str(client_id) / safe_name


class Export(Base):
    """Record of an invoice export or purchase register generated for a client."""

    __tablename__ = "exports"
    __table_args__ = (
        Index("ix_exports_client_created", "client_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    kind: Mapped[ExportKind] = mapped_column(
        SAEnum(
            ExportKind,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=32,
            validate_strings=True,
        ),
        nullable=False,
    )
    period_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    filters: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    invoice_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    client: Mapped[Client] = relationship(back_populates="exports")
    creator: Mapped[User | None] = relationship(
        back_populates="exports",
        foreign_keys=[created_by],
    )
