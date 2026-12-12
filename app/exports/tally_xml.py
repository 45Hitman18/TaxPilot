"""Tally-compatible XML voucher and party-ledger generator with XSD validation."""

import hashlib
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.exports.csv_export import ExportPeriod, resolve_export_period
from app.gst.money import to_money
from app.gst.state_codes import state_name_of
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientSettings,
    Export,
    ExportKind,
    Invoice,
    InvoiceStatus,
    User,
    resolve_export_path,
)
from app.web.auth import get_scoped_client_settings, require_client_access

logger = logging.getLogger(__name__)

TALLY_XSD_PATH = Path(__file__).resolve().parent.parent.parent / "schemas" / "tally_import.xsd"
_TALLY_NSMAP = {"UDF": "TallyUDF"}
_XML10_ILLEGAL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]"
)


class TallyExportError(ValueError):
    """Raised when an invoice cannot be exported as a valid balanced Tally voucher."""


def clean_xml_text(value: object) -> str:
    """Strip XML 1.0-illegal control characters and return a clean string."""
    if value is None:
        return ""
    return _XML10_ILLEGAL_RE.sub("", str(value)).strip()


def _fmt_tally_date(value: date | None, *, invoice_id: int) -> str:
    """Format a date as YYYYMMDD or raise TallyExportError if missing."""
    if value is None:
        raise TallyExportError(
            f"Cannot export invoice {invoice_id} to Tally XML: invoice_date is missing."
        )
    return value.strftime("%Y%m%d")


def _fmt_amount(value: Decimal) -> str:
    """Format a signed Decimal to 2 decimal places."""
    return f"{to_money(value):.2f}"


def validate_tally_xml_bytes(xml_bytes: bytes, *, xsd_path: Path = TALLY_XSD_PATH) -> None:
    """Validate generated Tally XML bytes against schemas/tally_import.xsd."""
    if not xsd_path.exists():
        raise TallyExportError(
            f"Tally XSD schema file not found: expected {xsd_path}."
        )
    schema_doc = etree.parse(str(xsd_path))
    schema = etree.XMLSchema(schema_doc)
    xml_doc = etree.fromstring(xml_bytes)
    if not schema.validate(xml_doc):
        errors = "; ".join(str(err) for err in schema.error_log)
        raise TallyExportError(f"Generated Tally XML failed XSD validation: {errors}")


def _add_text_el(parent: etree._Element, tag: str, text: object) -> etree._Element:
    """Create a child element with XML-1.0-safe text."""
    el = etree.SubElement(parent, tag)
    el.text = clean_xml_text(text)
    return el


def _build_voucher_entries(
    invoice: Invoice,
    client_settings: ClientSettings,
) -> list[tuple[str, str, Decimal]]:
    """Build balanced (ledger_name, is_deemed_positive, signed_amount) entries for an invoice."""
    party_name = clean_xml_text(invoice.supplier_name) or (
        clean_xml_text(invoice.supplier_gstin) or f"Supplier-{invoice.id}"
    )
    total_amt = to_money(invoice.total_amount) if invoice.total_amount is not None else None
    taxable_amt = to_money(invoice.taxable_value) if invoice.taxable_value is not None else None
    if total_amt is None or taxable_amt is None:
        raise TallyExportError(
            f"Cannot export invoice {invoice.id} ({invoice.invoice_number or 'N/A'}): "
            "taxable_value and total_amount are required."
        )

    cgst_amt = to_money(invoice.cgst or Decimal("0.00"))
    sgst_amt = to_money(invoice.sgst or Decimal("0.00"))
    igst_amt = to_money(invoice.igst or Decimal("0.00"))
    cess_amt = to_money(invoice.cess or Decimal("0.00"))
    round_off_amt = to_money(invoice.round_off or Decimal("0.00"))

    entries: list[tuple[str, str, Decimal]] = [
        (party_name, "No", total_amt),
        (clean_xml_text(client_settings.purchase_ledger), "Yes", -taxable_amt),
    ]
    if cgst_amt != Decimal("0.00"):
        entries.append((clean_xml_text(client_settings.input_cgst_ledger), "Yes", -cgst_amt))
    if sgst_amt != Decimal("0.00"):
        entries.append((clean_xml_text(client_settings.input_sgst_ledger), "Yes", -sgst_amt))
    if igst_amt != Decimal("0.00"):
        entries.append((clean_xml_text(client_settings.input_igst_ledger), "Yes", -igst_amt))
    if cess_amt != Decimal("0.00"):
        entries.append((clean_xml_text(client_settings.input_cess_ledger), "Yes", -cess_amt))
    if round_off_amt != Decimal("0.00"):
        is_debit = "Yes" if round_off_amt > Decimal("0.00") else "No"
        entries.append((clean_xml_text(client_settings.round_off_ledger), is_debit, -round_off_amt))

    signed_sum = to_money(sum((amt for _, _, amt in entries), Decimal("0.00")))
    if signed_sum != Decimal("0.00"):
        raise TallyExportError(
            f"Unbalanced voucher for invoice id {invoice.id} "
            f"({invoice.invoice_number or 'N/A'}): expected signed ledger sum 0.00, "
            f"got {signed_sum:.2f}."
        )
    return entries


def build_tally_xml_bytes(
    *,
    client: Client,
    client_settings: ClientSettings,
    invoices: list[Invoice],
) -> bytes:
    """Build and XSD-validate Tally XML bytes for a list of approved invoices."""
    sorted_invoices = sorted(
        invoices,
        key=lambda inv: (
            inv.invoice_date or date.min,
            clean_xml_text(inv.invoice_number),
            inv.id,
        ),
    )

    envelope = etree.Element("ENVELOPE")
    header = etree.SubElement(envelope, "HEADER")
    _add_text_el(header, "TALLYREQUEST", "Import Data")

    body = etree.SubElement(envelope, "BODY")
    import_data = etree.SubElement(body, "IMPORTDATA")
    req_desc = etree.SubElement(import_data, "REQUESTDESC")
    _add_text_el(req_desc, "REPORTNAME", "Vouchers")
    static_vars = etree.SubElement(req_desc, "STATICVARIABLES")
    company_name = clean_xml_text(client_settings.tally_company_name) or clean_xml_text(client.name)
    _add_text_el(static_vars, "SVCURRENTCOMPANY", company_name)

    req_data = etree.SubElement(import_data, "REQUESTDATA")

    if client_settings.create_party_ledgers:
        seen_suppliers: dict[str, Invoice] = {}
        for inv in sorted_invoices:
            party_name = clean_xml_text(inv.supplier_name) or (
                clean_xml_text(inv.supplier_gstin) or f"Supplier-{inv.id}"
            )
            if party_name not in seen_suppliers:
                seen_suppliers[party_name] = inv

        for party_name, sample_inv in seen_suppliers.items():
            msg = etree.SubElement(req_data, "TALLYMESSAGE", nsmap=_TALLY_NSMAP)
            ledger = etree.SubElement(
                msg,
                "LEDGER",
                NAME=party_name,
                ACTION="Create",
            )
            name_list = etree.SubElement(ledger, "NAME.LIST")
            _add_text_el(name_list, "NAME", party_name)
            _add_text_el(ledger, "PARENT", client_settings.party_group)
            _add_text_el(ledger, "ISBILLWISEON", "Yes")
            _add_text_el(ledger, "GSTREGISTRATIONTYPE", "Regular")
            if sample_inv.supplier_gstin:
                _add_text_el(ledger, "PARTYGSTIN", sample_inv.supplier_gstin)
            state_code = sample_inv.supplier_state_code or (
                sample_inv.supplier_gstin[:2] if sample_inv.supplier_gstin else None
            )
            state_name = state_name_of(state_code) if state_code else None
            if state_name:
                _add_text_el(ledger, "STATENAME", state_name)
            _add_text_el(ledger, "COUNTRYOFRESIDENCE", "India")

    vch_type = clean_xml_text(client_settings.voucher_type) or "Purchase"
    buyer_name = clean_xml_text(client.name)
    for inv in sorted_invoices:
        inv_date_str = _fmt_tally_date(inv.invoice_date, invoice_id=inv.id)
        inv_number = clean_xml_text(inv.invoice_number)
        if not inv_number:
            raise TallyExportError(
                f"Cannot export invoice {inv.id} to Tally XML: invoice_number is missing."
            )
        party_name = clean_xml_text(inv.supplier_name) or (
            clean_xml_text(inv.supplier_gstin) or f"Supplier-{inv.id}"
        )
        entries = _build_voucher_entries(inv, client_settings)

        msg = etree.SubElement(req_data, "TALLYMESSAGE", nsmap=_TALLY_NSMAP)
        voucher = etree.SubElement(
            msg,
            "VOUCHER",
            VCHTYPE=vch_type,
            ACTION="Create",
            OBJVIEW="Accounting Voucher View",
        )
        _add_text_el(voucher, "DATE", inv_date_str)
        _add_text_el(voucher, "VOUCHERTYPENAME", vch_type)
        _add_text_el(voucher, "VOUCHERNUMBER", inv_number)
        _add_text_el(voucher, "REFERENCE", inv_number)
        _add_text_el(voucher, "REFERENCEDATE", inv_date_str)
        _add_text_el(voucher, "PARTYLEDGERNAME", party_name)
        if inv.supplier_gstin:
            _add_text_el(voucher, "PARTYGSTIN", inv.supplier_gstin)
        pos_name = state_name_of(inv.place_of_supply_code) if inv.place_of_supply_code else None
        if pos_name or inv.place_of_supply_code:
            _add_text_el(voucher, "PLACEOFSUPPLY", pos_name or inv.place_of_supply_code)
        _add_text_el(voucher, "BASICBUYERNAME", buyer_name)
        _add_text_el(voucher, "NARRATION", f"Imported from GST Invoice Inbox, invoice id {inv.id}")
        _add_text_el(voucher, "ISINVOICE", "Yes")

        for ledger_name, is_positive, amt in entries:
            entry_el = etree.SubElement(voucher, "ALLLEDGERENTRIES.LIST")
            _add_text_el(entry_el, "LEDGERNAME", ledger_name)
            _add_text_el(entry_el, "ISDEEMEDPOSITIVE", is_positive)
            _add_text_el(entry_el, "AMOUNT", _fmt_amount(amt))

    xml_bytes = etree.tostring(
        envelope,
        encoding="utf-8",
        xml_declaration=True,
        pretty_print=True,
    )
    validate_tally_xml_bytes(xml_bytes)
    return xml_bytes


def _query_approved_invoices(
    db: Session,
    client_id: int,
    period: ExportPeriod,
) -> list[Invoice]:
    """Fetch approved invoices for client_id within period, ordered by date then invoice no."""
    stmt = (
        select(Invoice)
        .options(joinedload(Invoice.client))
        .where(
            Invoice.client_id == client_id,
            Invoice.status == InvoiceStatus.APPROVED,
        )
        .order_by(Invoice.invoice_date.asc(), Invoice.invoice_number.asc(), Invoice.id.asc())
    )
    if period.start_date is not None:
        stmt = stmt.where(Invoice.invoice_date >= period.start_date)
    if period.end_date is not None:
        stmt = stmt.where(Invoice.invoice_date <= period.end_date)
    return list(db.scalars(stmt).unique().all())


def generate_tally_xml_export(
    db: Session,
    user: User,
    client_id: int,
    *,
    month: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    fy_id: int | None = None,
    settings: Settings | None = None,
) -> tuple[Export, Path, bytes]:
    """Generate, XSD-validate, persist, audit, and mark exported_at for Tally XML."""
    client = require_client_access(db, user, client_id)
    client_settings = get_scoped_client_settings(db, user, client_id)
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
    xml_bytes = build_tally_xml_bytes(
        client=client,
        client_settings=client_settings,
        invoices=invoices,
    )

    sha256 = hashlib.sha256(xml_bytes).hexdigest()
    total_amount = to_money(
        sum((inv.total_amount or Decimal("0.00") for inv in invoices), Decimal("0.00"))
    )

    now = datetime.now(UTC)
    safe_period = (
        period.period_label.replace(" ", "_").replace("/", "-").replace(":", "-")
    )
    stamp = now.strftime("%Y%m%d_%H%M%S_%f")
    file_name = f"tally_vouchers_{client.id}_{safe_period}_{stamp}.xml"
    dest_path = resolve_export_path(app_settings.STORAGE_DIR, client.id, file_name)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(xml_bytes)

    export_row = Export(
        client_id=client.id,
        kind=ExportKind.TALLY_XML,
        period_label=period.period_label,
        filters={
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
                f"tally_xml: {len(invoices)} invoice(s), "
                f"total={total_amount:.2f}, period={period.period_label}, file={file_name}"
            ),
        )
    )
    db.commit()
    db.refresh(export_row)
    logger.info(
        "Generated Tally XML export id=%d client_id=%d invoices=%d total=%s",
        export_row.id,
        client.id,
        len(invoices),
        total_amount,
    )
    return export_row, dest_path, xml_bytes
