"""CSV export service for approved GST purchase invoices and line items."""

import calendar
import csv
import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.gst.money import to_money
from app.models import (
    AuditAction,
    AuditLog,
    Export,
    ExportKind,
    FinancialYear,
    Invoice,
    InvoiceStatus,
    User,
    resolve_export_path,
)
from app.web.auth import get_scoped_export, require_client_access

logger = logging.getLogger(__name__)

INVOICE_CSV_HEADERS: tuple[str, ...] = (
    "Client",
    "FY",
    "Invoice Date",
    "Invoice Number",
    "Supplier Name",
    "Supplier GSTIN",
    "Supplier State Code",
    "Buyer GSTIN",
    "Place of Supply Code",
    "Reverse Charge",
    "Taxable Value",
    "CGST",
    "SGST",
    "IGST",
    "Cess",
    "Round Off",
    "Invoice Total",
    "Approved By",
    "Approved At",
    "Override Reason",
)

LINE_ITEM_CSV_HEADERS: tuple[str, ...] = (
    "Invoice Number",
    "Supplier GSTIN",
    "HSN/SAC",
    "Description",
    "Qty",
    "Unit",
    "Rate",
    "Taxable Value",
    "GST Rate",
    "CGST",
    "SGST",
    "IGST",
    "Amount",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


@dataclass(frozen=True)
class ExportPeriod:
    """Resolved export date range and metadata."""

    start_date: date | None
    end_date: date | None
    period_label: str
    financial_year: FinancialYear | None


@dataclass(frozen=True)
class ExportPreview:
    """Summary preview of approved invoices matching an export filter."""

    invoice_count: int
    total_amount: Decimal
    period_label: str
    start_date: date | None
    end_date: date | None


def sanitize_csv_text(value: object) -> str:
    """Guard text cells against spreadsheet formula injection without altering numbers."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _fmt_decimal(value: Decimal | None) -> str:
    """Format a Decimal as a plain 2-place string with no thousands separator."""
    if value is None:
        return ""
    return f"{to_money(value):.2f}"


def _fmt_date(value: date | None) -> str:
    """Format a date as DD-MM-YYYY."""
    if value is None:
        return ""
    return value.strftime("%d-%m-%Y")


def _fmt_datetime(value: datetime | None) -> str:
    """Format a datetime as DD-MM-YYYY HH:MM:SS."""
    if value is None:
        return ""
    return value.strftime("%d-%m-%Y %H:%M:%S")


def resolve_export_period(
    db: Session,
    client_id: int,
    *,
    month: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    fy_id: int | None = None,
) -> ExportPeriod:
    """Resolve an export date range from explicit dates, YYYY-MM month, or client's current FY."""
    fy: FinancialYear | None = None
    if fy_id is not None:
        fy = db.scalar(
            select(FinancialYear).where(
                FinancialYear.id == fy_id,
                FinancialYear.client_id == client_id,
            )
        )
    if fy is None:
        fy = db.scalar(
            select(FinancialYear)
            .where(FinancialYear.client_id == client_id)
            .order_by(FinancialYear.start_date.desc())
        )

    if start_date is not None or end_date is not None:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValueError(
                f"Invalid export date range: expected start_date <= end_date, "
                f"got {start_date.isoformat()} > {end_date.isoformat()}."
            )
        label_start = start_date.isoformat() if start_date else "..."
        label_end = end_date.isoformat() if end_date else "..."
        return ExportPeriod(
            start_date=start_date,
            end_date=end_date,
            period_label=f"{label_start} to {label_end}",
            financial_year=fy,
        )

    month_clean = (month or "").strip()
    if month_clean:
        try:
            year_str, mon_str = month_clean.split("-", 1)
            year_num = int(year_str)
            mon_num = int(mon_str)
            last_day = calendar.monthrange(year_num, mon_num)[1]
            m_start = date(year_num, mon_num, 1)
            m_end = date(year_num, mon_num, last_day)
        except (ValueError, calendar.IllegalMonthError) as exc:
            raise ValueError(
                f"Invalid month format: expected YYYY-MM, got {month!r}."
            ) from exc
        return ExportPeriod(
            start_date=m_start,
            end_date=m_end,
            period_label=month_clean,
            financial_year=fy,
        )

    if fy is not None:
        return ExportPeriod(
            start_date=fy.start_date,
            end_date=fy.end_date,
            period_label=f"FY {fy.label}",
            financial_year=fy,
        )

    return ExportPeriod(
        start_date=None,
        end_date=None,
        period_label="All Approved",
        financial_year=None,
    )


def _query_approved_invoices(
    db: Session,
    client_id: int,
    period: ExportPeriod,
) -> list[Invoice]:
    """Fetch approved invoices for client_id within period, strictly isolated by client_id."""
    stmt = (
        select(Invoice)
        .options(
            joinedload(Invoice.client),
            joinedload(Invoice.financial_year),
            joinedload(Invoice.approver),
            joinedload(Invoice.lines),
        )
        .where(
            Invoice.client_id == client_id,
            Invoice.status == InvoiceStatus.APPROVED,
        )
        .order_by(Invoice.invoice_date.asc(), Invoice.id.asc())
    )
    if period.start_date is not None:
        stmt = stmt.where(Invoice.invoice_date >= period.start_date)
    if period.end_date is not None:
        stmt = stmt.where(Invoice.invoice_date <= period.end_date)
    return list(db.scalars(stmt).unique().all())


def preview_csv_export(
    db: Session,
    user: User,
    client_id: int,
    *,
    month: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    fy_id: int | None = None,
) -> ExportPreview:
    """Compute count and total value of approved invoices matching the export filter."""
    require_client_access(db, user, client_id)
    period = resolve_export_period(
        db,
        client_id,
        month=month,
        start_date=start_date,
        end_date=end_date,
        fy_id=fy_id,
    )
    invoices = _query_approved_invoices(db, client_id, period)
    total = to_money(
        sum((inv.total_amount or Decimal("0.00") for inv in invoices), Decimal("0.00"))
    )
    return ExportPreview(
        invoice_count=len(invoices),
        total_amount=total,
        period_label=period.period_label,
        start_date=period.start_date,
        end_date=period.end_date,
    )


def _build_invoices_csv_bytes(invoices: list[Invoice]) -> bytes:
    """Serialize one row per invoice as UTF-8 with BOM CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(INVOICE_CSV_HEADERS)

    for inv in invoices:
        client_name = inv.client.name if inv.client else ""
        fy_label = inv.financial_year.label if inv.financial_year else ""
        approver_label = ""
        if inv.approver is not None:
            approver_label = inv.approver.email or inv.approver.full_name

        writer.writerow(
            [
                sanitize_csv_text(client_name),
                sanitize_csv_text(fy_label),
                _fmt_date(inv.invoice_date),
                sanitize_csv_text(inv.invoice_number),
                sanitize_csv_text(inv.supplier_name),
                sanitize_csv_text(inv.supplier_gstin),
                sanitize_csv_text(inv.supplier_state_code),
                sanitize_csv_text(inv.buyer_gstin),
                sanitize_csv_text(inv.place_of_supply_code),
                "Yes" if inv.reverse_charge else "No",
                _fmt_decimal(inv.taxable_value),
                _fmt_decimal(inv.cgst),
                _fmt_decimal(inv.sgst),
                _fmt_decimal(inv.igst),
                _fmt_decimal(inv.cess),
                _fmt_decimal(inv.round_off),
                _fmt_decimal(inv.total_amount),
                sanitize_csv_text(approver_label),
                _fmt_datetime(inv.approved_at),
                sanitize_csv_text(inv.override_reason),
            ]
        )

    return buf.getvalue().encode("utf-8-sig")


def _build_line_items_csv_bytes(invoices: list[Invoice]) -> bytes:
    """Serialize one row per line item across approved invoices as UTF-8 with BOM CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(LINE_ITEM_CSV_HEADERS)

    for inv in invoices:
        for line in sorted(inv.lines, key=lambda ln: ln.line_no):
            writer.writerow(
                [
                    sanitize_csv_text(inv.invoice_number),
                    sanitize_csv_text(inv.supplier_gstin),
                    sanitize_csv_text(line.hsn_sac),
                    sanitize_csv_text(line.description),
                    _fmt_decimal(line.quantity),
                    sanitize_csv_text(line.unit),
                    _fmt_decimal(line.rate),
                    _fmt_decimal(line.taxable_value),
                    _fmt_decimal(line.gst_rate),
                    _fmt_decimal(line.cgst),
                    _fmt_decimal(line.sgst),
                    _fmt_decimal(line.igst),
                    _fmt_decimal(line.amount),
                ]
            )

    return buf.getvalue().encode("utf-8-sig")


def generate_csv_export(
    db: Session,
    user: User,
    client_id: int,
    *,
    variant: str = "invoices",
    month: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    fy_id: int | None = None,
    settings: Settings | None = None,
) -> tuple[Export, Path, bytes]:
    """Generate, persist, audit, and mark exported_at for an approved-invoice CSV export."""
    client = require_client_access(db, user, client_id)
    if variant not in {"invoices", "line_items"}:
        raise ValueError(
            f"Unsupported CSV export variant: expected 'invoices' or 'line_items', "
            f"got {variant!r}."
        )

    app_settings = settings or get_settings()
    period = resolve_export_period(
        db,
        client_id,
        month=month,
        start_date=start_date,
        end_date=end_date,
        fy_id=fy_id,
    )
    invoices = _query_approved_invoices(db, client_id, period)

    csv_bytes = (
        _build_line_items_csv_bytes(invoices)
        if variant == "line_items"
        else _build_invoices_csv_bytes(invoices)
    )
    sha256 = hashlib.sha256(csv_bytes).hexdigest()
    total_amount = to_money(
        sum((inv.total_amount or Decimal("0.00") for inv in invoices), Decimal("0.00"))
    )

    now = datetime.now(UTC)
    safe_period = (
        period.period_label.replace(" ", "_").replace("/", "-").replace(":", "-")
    )
    stamp = now.strftime("%Y%m%d_%H%M%S_%f")
    file_name = f"gst_{variant}_{client.id}_{safe_period}_{stamp}.csv"
    dest_path = resolve_export_path(app_settings.STORAGE_DIR, client.id, file_name)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(csv_bytes)

    export_row = Export(
        client_id=client.id,
        kind=ExportKind.CSV,
        period_label=period.period_label,
        filters={
            "variant": variant,
            "only_approved": True,
            "month": month or None,
            "start_date": period.start_date.isoformat() if period.start_date else None,
            "end_date": period.end_date.isoformat() if period.end_date else None,
        },
        invoice_count=len(invoices),
        total_amount=total_amount,
        file_name=file_name,
        sha256=sha256,
        created_by=user.id,
    )
    db.add(export_row)
    db.flush()

    for inv in invoices:
        inv.exported_at = now

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=client.id,
            entity_type="export",
            entity_id=str(export_row.id),
            action=AuditAction.EXPORT,
            field=None,
            old_value=None,
            new_value=(
                f"csv ({variant}): {len(invoices)} invoice(s), "
                f"total={total_amount:.2f}, period={period.period_label}, file={file_name}"
            ),
        )
    )
    db.commit()
    db.refresh(export_row)
    logger.info(
        "Generated CSV export id=%d client_id=%d variant=%s invoices=%d total=%s",
        export_row.id,
        client.id,
        variant,
        len(invoices),
        total_amount,
    )
    return export_row, dest_path, csv_bytes


def get_export_file(
    db: Session,
    user: User,
    export_id: int,
    *,
    settings: Settings | None = None,
) -> tuple[Export, Path]:
    """Fetch an authorized Export record and its resolved file path on disk."""
    export_row = get_scoped_export(db, user, export_id)
    app_settings = settings or get_settings()
    file_path = resolve_export_path(
        app_settings.STORAGE_DIR,
        export_row.client_id,
        export_row.file_name,
    )
    return export_row, file_path
