"""Purchase invoice, line item, and validation result ORM models."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.enums import (
    ExtractionMethod,
    ExtractorProvider,
    InvoiceStatus,
    ValidationSeverity,
)

if TYPE_CHECKING:
    from app.models.document import Document
    from app.models.user import Client, FinancialYear, User


def _utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Invoice(Base):
    """Extracted and validated purchase invoice associated with a single document."""

    __tablename__ = "invoices"
    __table_args__ = (
        Index(
            "ix_invoices_duplicate_lookup",
            "client_id",
            "financial_year_id",
            "supplier_gstin",
            "invoice_number_normalized",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    financial_year_id: Mapped[int | None] = mapped_column(
        ForeignKey("financial_years.id", ondelete="SET NULL"),
        nullable=True,
    )
    supplier_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    supplier_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    supplier_state_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    buyer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    buyer_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    invoice_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_number_normalized: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    place_of_supply_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    reverse_charge: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    taxable_value: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    cgst: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    sgst: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    igst: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    cess: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    round_off: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    total_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )

    extraction_method: Mapped[ExtractionMethod] = mapped_column(
        SAEnum(
            ExtractionMethod,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        nullable=False,
    )
    extractor: Mapped[ExtractorProvider] = mapped_column(
        SAEnum(
            ExtractorProvider,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        nullable=False,
    )
    field_confidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    ocr_confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[InvoiceStatus] = mapped_column(
        SAEnum(
            InvoiceStatus,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        default=InvoiceStatus.EXTRACTED,
        server_default=InvoiceStatus.EXTRACTED.value,
        index=True,
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default="1",
        nullable=False,
    )
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    override_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    edited_fields: Mapped[list[str]] = mapped_column(
        JSON,
        default=list,
        nullable=False,
    )
    approved_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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

    document: Mapped[Document] = relationship(back_populates="invoice")
    client: Mapped[Client] = relationship(back_populates="invoices")
    financial_year: Mapped[FinancialYear | None] = relationship(back_populates="invoices")
    approver: Mapped[User | None] = relationship(
        back_populates="approved_invoices",
        foreign_keys=[approved_by],
    )
    lines: Mapped[list[InvoiceLine]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="InvoiceLine.line_no",
    )
    validation_results: Mapped[list[ValidationResult]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class InvoiceLine(Base):
    """Line item belonging to a purchase invoice."""

    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_sac: Mapped[str | None] = mapped_column(String(16), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(14, 3),
        default=Decimal("1.000"),
        nullable=False,
    )
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rate: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    taxable_value: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    cgst: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    sgst: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    igst: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        default=Decimal("0.00"),
        nullable=False,
    )

    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class ValidationResult(Base):
    """Outcome of a single GST validation rule check executed against an invoice."""

    __tablename__ = "validation_results"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    run_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    rule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[ValidationSeverity] = mapped_column(
        SAEnum(
            ValidationSeverity,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        nullable=False,
    )
    field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    expected: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actual: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    invoice: Mapped[Invoice] = relationship(back_populates="validation_results")
