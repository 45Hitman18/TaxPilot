"""Monthly purchase register aggregation, reconciliation, CSV, and printable HTML exports."""

import calendar
import csv
import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.exports.csv_export import sanitize_csv_text
from app.gst.money import to_money
from app.gst.state_codes import state_name_of
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Export,
    ExportKind,
    FinancialYear,
    Invoice,
    InvoiceStatus,
    User,
    resolve_export_path,
)
from app.web.auth import require_client_access

logger = logging.getLogger(__name__)

REGISTER_HEADERS: tuple[str, ...] = (
    "Sr",
    "Invoice Date",
    "Invoice No",
    "Supplier",
    "GSTIN",
    "Place of Supply",
    "Taxable Value",
    "CGST",
    "SGST",
    "IGST",
    "Cess",
    "Round Off",
    "Total",
)

# Financial year month order: April (4) through March (3)
FY_MONTH_CHOICES: tuple[tuple[int, str], ...] = (
    (4, "April"),
    (5, "May"),
    (6, "June"),
    (7, "July"),
    (8, "August"),
    (9, "September"),
    (10, "October"),
    (11, "November"),
    (12, "December"),
    (1, "January"),
    (2, "February"),
    (3, "March"),
)


@dataclass(frozen=True)
class RegisterRow:
    """One formatted approved-invoice row in the purchase register."""

    sr: int
    invoice_id: int
    invoice_date: date | None
    invoice_number: str
    supplier_name: str
    supplier_gstin: str
    place_of_supply: str
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    round_off: Decimal
    total_amount: Decimal


@dataclass(frozen=True)
class RegisterTotals:
    """Decimal-exact column totals for the purchase register."""

    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    round_off: Decimal
    total_amount: Decimal


@dataclass(frozen=True)
class TaxTypeSummaryRow:
    """Summary bucket for intra-state vs inter-state purchases."""

    label: str
    count: int
    taxable_value: Decimal
    tax_amount: Decimal
    total_amount: Decimal


@dataclass(frozen=True)
class RateSummaryRow:
    """Summary bucket grouped by line-item GST rate."""

    gst_rate: Decimal
    line_count: int
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    amount: Decimal


@dataclass(frozen=True)
class SupplierSummaryRow:
    """Summary bucket for top suppliers by total purchase value."""

    supplier_name: str
    supplier_gstin: str
    invoice_count: int
    taxable_value: Decimal
    total_tax: Decimal
    total_amount: Decimal


@dataclass(frozen=True)
class PurchaseRegisterReport:
    """Complete purchase register data, summaries, and DB reconciliation."""

    client: Client
    financial_years: list[FinancialYear]
    selected_fy: FinancialYear | None
    selected_month: int | None
    period_label: str
    start_date: date | None
    end_date: date | None
    rows: list[RegisterRow]
    totals: RegisterTotals
    tax_type_summary: list[TaxTypeSummaryRow]
    rate_summary: list[RateSummaryRow]
    top_suppliers: list[SupplierSummaryRow]
    db_invoice_count: int
    db_total_amount: Decimal
    reconciled: bool
    unapproved_count: int
    generated_at: datetime


def _resolve_fy_and_range(
    db: Session,
    client_id: int,
    *,
    fy_id: int | None,
    month: int | None,
) -> tuple[list[FinancialYear], FinancialYear | None, date | None, date | None, str]:
    """Resolve available FYs, selected FY, date bounds, and human-readable period label."""
    fys = list(
        db.scalars(
            select(FinancialYear)
            .where(FinancialYear.client_id == client_id)
            .order_by(FinancialYear.start_date.desc())
        ).all()
    )
    selected_fy: FinancialYear | None = None
    if fy_id is not None:
        selected_fy = next((fy for fy in fys if fy.id == fy_id), None)
    if selected_fy is None and fys:
        selected_fy = fys[0]

    if selected_fy is None:
        return fys, None, None, None, "All Approved"

    if month is None:
        return (
            fys,
            selected_fy,
            selected_fy.start_date,
            selected_fy.end_date,
            f"FY {selected_fy.label} (All months)",
        )

    if month < 1 or month > 12:
        raise ValueError(f"Invalid month '{month}': expected 1..12, got {month}.")

    # Apr-Dec belong to start_date.year; Jan-Mar belong to end_date.year
    target_year = (
        selected_fy.start_date.year if month >= 4 else selected_fy.end_date.year
    )
    last_day = calendar.monthrange(target_year, month)[1]
    start_d = date(target_year, month, 1)
    end_d = date(target_year, month, last_day)
    month_name = calendar.month_name[month]
    return (
        fys,
        selected_fy,
        start_d,
        end_d,
        f"{month_name} {target_year} (FY {selected_fy.label})",
    )


def build_purchase_register(
    db: Session,
    user: User,
    client_id: int,
    *,
    fy_id: int | None = None,
    month: int | None = None,
) -> PurchaseRegisterReport:
    """Build the monthly/FY purchase register with summaries and SQL reconciliation."""
    client = require_client_access(db, user, client_id)
    fys, selected_fy, start_d, end_d, period_label = _resolve_fy_and_range(
        db,
        client_id,
        fy_id=fy_id,
        month=month,
    )

    approved_stmt = (
        select(Invoice)
        .options(joinedload(Invoice.lines))
        .where(
            Invoice.client_id == client_id,
            Invoice.status == InvoiceStatus.APPROVED,
        )
        .order_by(Invoice.invoice_date.asc(), Invoice.invoice_number.asc(), Invoice.id.asc())
    )
    db_sum_stmt = select(
        func.count(Invoice.id),
        func.coalesce(func.sum(Invoice.total_amount), 0),
    ).where(
        Invoice.client_id == client_id,
        Invoice.status == InvoiceStatus.APPROVED,
    )
    unapproved_stmt = select(func.count(Invoice.id)).where(
        Invoice.client_id == client_id,
        Invoice.status != InvoiceStatus.APPROVED,
    )

    if start_d is not None:
        approved_stmt = approved_stmt.where(Invoice.invoice_date >= start_d)
        db_sum_stmt = db_sum_stmt.where(Invoice.invoice_date >= start_d)
        unapproved_stmt = unapproved_stmt.where(Invoice.invoice_date >= start_d)
    if end_d is not None:
        approved_stmt = approved_stmt.where(Invoice.invoice_date <= end_d)
        db_sum_stmt = db_sum_stmt.where(Invoice.invoice_date <= end_d)
        unapproved_stmt = unapproved_stmt.where(Invoice.invoice_date <= end_d)

    invoices = list(db.scalars(approved_stmt).unique().all())
    db_count_raw, db_sum_raw = db.execute(db_sum_stmt).one()
    db_invoice_count = int(db_count_raw or 0)
    db_total_amount = to_money(Decimal(str(db_sum_raw or "0")))
    unapproved_count = int(db.scalar(unapproved_stmt) or 0)

    rows: list[RegisterRow] = []
    tot_taxable = Decimal("0.00")
    tot_cgst = Decimal("0.00")
    tot_sgst = Decimal("0.00")
    tot_igst = Decimal("0.00")
    tot_cess = Decimal("0.00")
    tot_round = Decimal("0.00")
    tot_grand = Decimal("0.00")

    intra_count = 0
    intra_taxable = Decimal("0.00")
    intra_tax = Decimal("0.00")
    intra_total = Decimal("0.00")

    inter_count = 0
    inter_taxable = Decimal("0.00")
    inter_tax = Decimal("0.00")
    inter_total = Decimal("0.00")

    rate_buckets: dict[Decimal, list[Decimal | int]] = {}
    supplier_buckets: dict[tuple[str, str], list[Decimal | int]] = {}

    for idx, inv in enumerate(invoices, start=1):
        taxable = to_money(inv.taxable_value or Decimal("0.00"))
        cgst = to_money(inv.cgst or Decimal("0.00"))
        sgst = to_money(inv.sgst or Decimal("0.00"))
        igst = to_money(inv.igst or Decimal("0.00"))
        cess = to_money(inv.cess or Decimal("0.00"))
        round_off = to_money(inv.round_off or Decimal("0.00"))
        total_amt = to_money(inv.total_amount or Decimal("0.00"))

        pos_code = inv.place_of_supply_code or ""
        pos_name = state_name_of(pos_code) if pos_code else None
        pos_display = f"{pos_code} ({pos_name})" if pos_name else pos_code

        rows.append(
            RegisterRow(
                sr=idx,
                invoice_id=inv.id,
                invoice_date=inv.invoice_date,
                invoice_number=inv.invoice_number or "",
                supplier_name=inv.supplier_name or "",
                supplier_gstin=inv.supplier_gstin or "",
                place_of_supply=pos_display,
                taxable_value=taxable,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                cess=cess,
                round_off=round_off,
                total_amount=total_amt,
            )
        )

        tot_taxable = to_money(tot_taxable + taxable)
        tot_cgst = to_money(tot_cgst + cgst)
        tot_sgst = to_money(tot_sgst + sgst)
        tot_igst = to_money(tot_igst + igst)
        tot_cess = to_money(tot_cess + cess)
        tot_round = to_money(tot_round + round_off)
        tot_grand = to_money(tot_grand + total_amt)

        is_inter = igst > Decimal("0.00") or (
            bool(inv.supplier_state_code)
            and bool(inv.place_of_supply_code)
            and inv.supplier_state_code != inv.place_of_supply_code
        )
        inv_tax = to_money(cgst + sgst + igst + cess)
        if is_inter:
            inter_count += 1
            inter_taxable = to_money(inter_taxable + taxable)
            inter_tax = to_money(inter_tax + inv_tax)
            inter_total = to_money(inter_total + total_amt)
        else:
            intra_count += 1
            intra_taxable = to_money(intra_taxable + taxable)
            intra_tax = to_money(intra_tax + inv_tax)
            intra_total = to_money(intra_total + total_amt)

        sup_key = (inv.supplier_name or "Unknown", inv.supplier_gstin or "")
        if sup_key not in supplier_buckets:
            supplier_buckets[sup_key] = [
                0,
                Decimal("0.00"),
                Decimal("0.00"),
                Decimal("0.00"),
            ]
        sb = supplier_buckets[sup_key]
        sb[0] = int(sb[0]) + 1
        sb[1] = to_money(Decimal(sb[1]) + taxable)
        sb[2] = to_money(Decimal(sb[2]) + inv_tax)
        sb[3] = to_money(Decimal(sb[3]) + total_amt)

        for line in inv.lines:
            r_key = to_money(line.gst_rate)
            if r_key not in rate_buckets:
                rate_buckets[r_key] = [
                    0,
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                    Decimal("0.00"),
                ]
            rb = rate_buckets[r_key]
            rb[0] = int(rb[0]) + 1
            rb[1] = to_money(Decimal(rb[1]) + line.taxable_value)
            rb[2] = to_money(Decimal(rb[2]) + line.cgst)
            rb[3] = to_money(Decimal(rb[3]) + line.sgst)
            rb[4] = to_money(Decimal(rb[4]) + line.igst)
            rb[5] = to_money(Decimal(rb[5]) + line.amount)

    totals = RegisterTotals(
        taxable_value=tot_taxable,
        cgst=tot_cgst,
        sgst=tot_sgst,
        igst=tot_igst,
        cess=tot_cess,
        round_off=tot_round,
        total_amount=tot_grand,
    )

    reconciled = (len(rows) == db_invoice_count) and (tot_grand == db_total_amount)
    if not reconciled:
        logger.error(
            "Purchase register reconciliation mismatch for client_id=%d period=%r: "
            "rendered_count=%d rendered_total=%s vs db_count=%d db_total=%s",
            client_id,
            period_label,
            len(rows),
            tot_grand,
            db_invoice_count,
            db_total_amount,
        )

    tax_type_summary = [
        TaxTypeSummaryRow(
            label="Intra-state (CGST + SGST)",
            count=intra_count,
            taxable_value=intra_taxable,
            tax_amount=intra_tax,
            total_amount=intra_total,
        ),
        TaxTypeSummaryRow(
            label="Inter-state (IGST)",
            count=inter_count,
            taxable_value=inter_taxable,
            tax_amount=inter_tax,
            total_amount=inter_total,
        ),
    ]

    rate_summary = [
        RateSummaryRow(
            gst_rate=rate,
            line_count=int(vals[0]),
            taxable_value=Decimal(vals[1]),
            cgst=Decimal(vals[2]),
            sgst=Decimal(vals[3]),
            igst=Decimal(vals[4]),
            amount=Decimal(vals[5]),
        )
        for rate, vals in sorted(rate_buckets.items(), key=lambda item: item[0])
    ]

    top_suppliers = [
        SupplierSummaryRow(
            supplier_name=key[0],
            supplier_gstin=key[1],
            invoice_count=int(vals[0]),
            taxable_value=Decimal(vals[1]),
            total_tax=Decimal(vals[2]),
            total_amount=Decimal(vals[3]),
        )
        for key, vals in sorted(
            supplier_buckets.items(),
            key=lambda item: (-Decimal(item[1][3]), item[0][0].lower()),
        )[:10]
    ]

    return PurchaseRegisterReport(
        client=client,
        financial_years=fys,
        selected_fy=selected_fy,
        selected_month=month,
        period_label=period_label,
        start_date=start_d,
        end_date=end_d,
        rows=rows,
        totals=totals,
        tax_type_summary=tax_type_summary,
        rate_summary=rate_summary,
        top_suppliers=top_suppliers,
        db_invoice_count=db_invoice_count,
        db_total_amount=db_total_amount,
        reconciled=reconciled,
        unapproved_count=unapproved_count,
        generated_at=datetime.now(UTC),
    )


def _fmt_dec(val: Decimal) -> str:
    """Format Decimal as plain 2-place string with no thousands separator."""
    return f"{to_money(val):.2f}"


def generate_register_csv_export(
    db: Session,
    user: User,
    client_id: int,
    *,
    fy_id: int | None = None,
    month: int | None = None,
    settings: Settings | None = None,
) -> tuple[Export, Path, bytes]:
    """Generate, store, and audit a Purchase Register CSV export with totals row."""
    report = build_purchase_register(db, user, client_id, fy_id=fy_id, month=month)
    app_settings = settings or get_settings()

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(REGISTER_HEADERS)
    for row in report.rows:
        writer.writerow(
            [
                str(row.sr),
                row.invoice_date.strftime("%d-%m-%Y") if row.invoice_date else "",
                sanitize_csv_text(row.invoice_number),
                sanitize_csv_text(row.supplier_name),
                sanitize_csv_text(row.supplier_gstin),
                sanitize_csv_text(row.place_of_supply),
                _fmt_dec(row.taxable_value),
                _fmt_dec(row.cgst),
                _fmt_dec(row.sgst),
                _fmt_dec(row.igst),
                _fmt_dec(row.cess),
                _fmt_dec(row.round_off),
                _fmt_dec(row.total_amount),
            ]
        )

    writer.writerow(
        [
            "TOTAL",
            "",
            "",
            f"{len(report.rows)} approved invoice(s)",
            "",
            "",
            _fmt_dec(report.totals.taxable_value),
            _fmt_dec(report.totals.cgst),
            _fmt_dec(report.totals.sgst),
            _fmt_dec(report.totals.igst),
            _fmt_dec(report.totals.cess),
            _fmt_dec(report.totals.round_off),
            _fmt_dec(report.totals.total_amount),
        ]
    )

    csv_bytes = buf.getvalue().encode("utf-8-sig")
    return _persist_register_export(
        db=db,
        user=user,
        report=report,
        kind=ExportKind.REGISTER_CSV,
        ext="csv",
        payload=csv_bytes,
        settings=app_settings,
    )


def generate_register_html_export(
    db: Session,
    user: User,
    client_id: int,
    request: Request,
    *,
    fy_id: int | None = None,
    month: int | None = None,
    settings: Settings | None = None,
) -> tuple[Export, Path, bytes]:
    """Render, store, and audit a printable HTML Purchase Register export."""
    report = build_purchase_register(db, user, client_id, fy_id=fy_id, month=month)
    app_settings = settings or get_settings()
    templates = request.app.state.templates
    html_str = templates.get_template("register_print.html").render(
        request=request,
        report=report,
    )
    html_bytes = html_str.encode("utf-8")
    return _persist_register_export(
        db=db,
        user=user,
        report=report,
        kind=ExportKind.REGISTER_HTML,
        ext="html",
        payload=html_bytes,
        settings=app_settings,
    )


def _persist_register_export(
    *,
    db: Session,
    user: User,
    report: PurchaseRegisterReport,
    kind: ExportKind,
    ext: str,
    payload: bytes,
    settings: Settings,
) -> tuple[Export, Path, bytes]:
    """Store a register export file, record Export + AuditLog, and stamp exported_at."""
    now = datetime.now(UTC)
    safe_period = (
        report.period_label.replace(" ", "_")
        .replace("(", "")
        .replace(")", "")
        .replace("/", "-")
    )
    stamp = now.strftime("%Y%m%d_%H%M%S_%f")
    file_name = f"purchase_register_{report.client.id}_{safe_period}_{stamp}.{ext}"
    dest_path = resolve_export_path(settings.STORAGE_DIR, report.client.id, file_name)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(payload)

    export_row = Export(
        client_id=report.client.id,
        kind=kind,
        period_label=report.period_label,
        filters={
            "fy_id": report.selected_fy.id if report.selected_fy else None,
            "month": report.selected_month,
            "only_approved": True,
        },
        invoice_count=len(report.rows),
        total_amount=report.totals.total_amount,
        file_name=file_name,
        sha256=hashlib.sha256(payload).hexdigest(),
        created_by=user.id,
    )
    db.add(export_row)
    db.flush()

    row_ids = [row.invoice_id for row in report.rows]
    if row_ids:
        invoices = list(db.scalars(select(Invoice).where(Invoice.id.in_(row_ids))).all())
        for inv in invoices:
            inv.exported_at = now

    db.add(
        AuditLog(
            user_id=user.id,
            client_id=report.client.id,
            entity_type="export",
            entity_id=str(export_row.id),
            action=AuditAction.EXPORT,
            field=None,
            old_value=None,
            new_value=(
                f"{kind.value}: {len(report.rows)} invoice(s), "
                f"total={report.totals.total_amount:.2f}, period={report.period_label}, "
                f"file={file_name}"
            ),
        )
    )
    db.commit()
    db.refresh(export_row)
    return export_row, dest_path, payload
