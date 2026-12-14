"""Generate structured PDF and Word (.docx) review sheets for an invoice."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from docx import Document as DocxDocument
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.gst.money import to_money
from app.gst.state_codes import state_name_of
from app.models import Invoice, ValidationResult, ValidationSeverity


def _format_indian_number(amount: Decimal) -> str:
    """Format a Decimal with Indian comma grouping (e.g. 1,23,456.00)."""
    quantized = to_money(amount)
    sign = "-" if quantized < Decimal("0.00") else ""
    abs_val = abs(quantized)
    whole, frac = f"{abs_val:.2f}".split(".")
    if len(whole) > 3:
        last3 = whole[-3:]
        rest = whole[:-3]
        groups: list[str] = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        whole = ",".join(groups) + "," + last3
    return f"{sign}{whole}.{frac}"


def _fmt_money(amount: Decimal | None, *, currency: str) -> str:
    """Format a nullable Decimal money value for display."""
    if amount is None:
        return "Missing"
    return f"{currency}{_format_indian_number(amount)}"


def _fmt_qty(value: Decimal | None) -> str:
    """Format line quantity cleanly without trailing zeroes beyond 2-3 places."""
    if value is None:
        return "-"
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _fmt_rate(value: Decimal | None) -> str:
    """Format GST rate percentage."""
    if value is None:
        return "-"
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _fmt_state(code: str | None) -> str:
    """Return 'CODE (State Name)' or '-' if missing."""
    if not code:
        return "Missing"
    name = state_name_of(code)
    return f"{code} ({name})" if name else code


def safe_review_filename(invoice: Invoice, ext: str) -> str:
    """Build a safe download filename for the invoice review sheet."""
    raw = invoice.invoice_number or f"invoice-{invoice.id}"
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_") or f"invoice-{invoice.id}"
    return f"review_{slug[:48]}.{ext}"


def _collect_review_context(
    invoice: Invoice,
    validation_results: list[ValidationResult],
) -> dict[str, object]:
    """Assemble normalized metadata, totals, lines, and findings for export."""
    client = invoice.client
    document = invoice.document
    fy_label = invoice.financial_year.label if invoice.financial_year else "Unassigned"
    status_label = invoice.status.value.replace("_", " ").upper()
    method = invoice.extraction_method.value.upper() if invoice.extraction_method else "TEXT"
    extractor = invoice.extractor.value if invoice.extractor else "rule"
    ocr_note = f" (OCR {invoice.ocr_confidence}%)" if invoice.ocr_confidence is not None else ""
    generated_at = datetime.now(UTC).strftime("%d-%m-%Y %H:%M UTC")

    error_count = sum(1 for r in validation_results if r.severity == ValidationSeverity.ERROR)
    warning_count = sum(1 for r in validation_results if r.severity == ValidationSeverity.WARNING)

    return {
        "client_name": client.name if client else "-",
        "client_gstin": client.gstin if client else "-",
        "fy_label": fy_label,
        "status_label": status_label,
        "extraction_label": f"{method} / {extractor}{ocr_note}",
        "filename": document.original_filename if document else "-",
        "generated_at": generated_at,
        "error_count": error_count,
        "warning_count": warning_count,
    }


def build_review_pdf(
    invoice: Invoice,
    validation_results: list[ValidationResult],
) -> bytes:
    """Render a well-structured A4 PDF review report for an invoice."""
    ctx = _collect_review_context(invoice, validation_results)
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Invoice Review - {invoice.invoice_number or invoice.id}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReviewTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=15,
        leading=18,
        textColor=colors.HexColor("#111111"),
        spaceAfter=2,
    )
    sub_style = ParagraphStyle(
        "ReviewSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#55554F"),
        spaceAfter=8,
    )
    sec_style = ParagraphStyle(
        "SectionTitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=10.5,
        leading=13,
        textColor=colors.HexColor("#111111"),
        spaceBefore=8,
        spaceAfter=4,
    )
    cell_style = ParagraphStyle(
        "Cell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10.5,
        textColor=colors.HexColor("#111111"),
    )
    cell_bold = ParagraphStyle(
        "CellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )
    cell_right = ParagraphStyle(
        "CellRight",
        parent=cell_style,
        alignment=2,
    )
    cell_right_bold = ParagraphStyle(
        "CellRightBold",
        parent=cell_bold,
        alignment=2,
    )

    def p(text: object, style: ParagraphStyle = cell_style) -> Paragraph:
        return Paragraph(escape(str(text if text is not None else "-")), style)

    story: list[object] = []
    inv_label = invoice.invoice_number or f"#{invoice.id}"
    story.append(p(f"GST Purchase Invoice Review Sheet - {inv_label}", title_style))
    story.append(
        p(
            f"Client: {ctx['client_name']} ({ctx['client_gstin']}) | FY {ctx['fy_label']} | "
            f"Status: {ctx['status_label']} | Version: v{invoice.version} | "
            f"Generated: {ctx['generated_at']}",
            sub_style,
        )
    )

    # 1. Invoice & Party Details
    story.append(p("1. Party & Invoice Details", sec_style))
    meta_rows = [
        [
            p("Supplier Name", cell_bold),
            p(invoice.supplier_name or "Missing"),
            p("Invoice Number", cell_bold),
            p(invoice.invoice_number or "Missing"),
        ],
        [
            p("Supplier GSTIN", cell_bold),
            p(invoice.supplier_gstin or "Missing"),
            p("Invoice Date", cell_bold),
            p(invoice.invoice_date.strftime("%d-%m-%Y") if invoice.invoice_date else "Missing"),
        ],
        [
            p("Supplier State", cell_bold),
            p(_fmt_state(invoice.supplier_state_code)),
            p("Place of Supply", cell_bold),
            p(_fmt_state(invoice.place_of_supply_code)),
        ],
        [
            p("Buyer Name", cell_bold),
            p(invoice.buyer_name or "-"),
            p("Reverse Charge", cell_bold),
            p("Yes" if invoice.reverse_charge else "No"),
        ],
        [
            p("Buyer GSTIN", cell_bold),
            p(invoice.buyer_gstin or "-"),
            p("Extraction", cell_bold),
            p(ctx["extraction_label"]),
        ],
        [
            p("Source File", cell_bold),
            p(ctx["filename"]),
            p("Invoice ID", cell_bold),
            p(f"#{invoice.id}"),
        ],
    ]
    meta_table = Table(meta_rows, colWidths=[30 * mm, 61 * mm, 30 * mm, 61 * mm])
    meta_table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8D5CC")),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F7F6F2")),
                ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F7F6F2")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(meta_table)

    # 2. Tax & Totals Summary
    story.append(p("2. Tax & Totals Summary (INR)", sec_style))
    totals_rows = [
        [
            p("Component", cell_bold),
            p("Amount", cell_right_bold),
            p("Component", cell_bold),
            p("Amount", cell_right_bold),
        ],
        [
            p("Taxable Value"),
            p(_fmt_money(invoice.taxable_value, currency="Rs. "), cell_right),
            p("CGST"),
            p(_fmt_money(invoice.cgst, currency="Rs. "), cell_right),
        ],
        [
            p("SGST"),
            p(_fmt_money(invoice.sgst, currency="Rs. "), cell_right),
            p("IGST"),
            p(_fmt_money(invoice.igst, currency="Rs. "), cell_right),
        ],
        [
            p("Cess"),
            p(_fmt_money(invoice.cess, currency="Rs. "), cell_right),
            p("Round Off"),
            p(_fmt_money(invoice.round_off, currency="Rs. "), cell_right),
        ],
        [
            p("Grand Total", cell_bold),
            p(_fmt_money(invoice.total_amount, currency="Rs. "), cell_right_bold),
            p("Validation Summary", cell_bold),
            p(f"{ctx['error_count']} error(s), {ctx['warning_count']} warning(s)", cell_right),
        ],
    ]
    totals_table = Table(totals_rows, colWidths=[40 * mm, 51 * mm, 40 * mm, 51 * mm])
    totals_table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8D5CC")),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F7F6F2")),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF4D1")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(totals_table)

    # 3. Line Items
    story.append(p("3. Line Items", sec_style))
    if invoice.lines:
        line_rows = [
            [
                p("#", cell_bold),
                p("Description", cell_bold),
                p("HSN", cell_bold),
                p("Qty", cell_right_bold),
                p("Rate", cell_right_bold),
                p("Taxable", cell_right_bold),
                p("GST%", cell_right_bold),
                p("Total", cell_right_bold),
            ]
        ]
        for line in invoice.lines:
            line_rows.append(
                [
                    p(line.line_no),
                    p(line.description or "-"),
                    p(line.hsn_sac or "-"),
                    p(f"{_fmt_qty(line.quantity)} {line.unit or ''}".strip(), cell_right),
                    p(_fmt_money(line.rate, currency=""), cell_right),
                    p(_fmt_money(line.taxable_value, currency=""), cell_right),
                    p(_fmt_rate(line.gst_rate), cell_right),
                    p(_fmt_money(line.amount, currency=""), cell_right),
                ]
            )
        line_table = Table(
            line_rows,
            colWidths=[8 * mm, 56 * mm, 18 * mm, 20 * mm, 20 * mm, 24 * mm, 12 * mm, 24 * mm],
            repeatRows=1,
        )
        line_table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8D5CC")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F7F6F2")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(line_table)
    else:
        story.append(p("No reliable line items were extracted for this invoice."))

    # 4. Validation Findings
    story.append(p("4. GST Validation Findings", sec_style))
    if validation_results:
        val_rows = [
            [
                p("Severity", cell_bold),
                p("Rule", cell_bold),
                p("Field", cell_bold),
                p("Finding & Expected vs Actual", cell_bold),
            ]
        ]
        val_styles = [
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D8D5CC")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F7F6F2")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]
        for idx, res in enumerate(validation_results, start=1):
            sev = res.severity.value.upper()
            bg = "#FCE9E7" if res.severity == ValidationSeverity.ERROR else "#FFF1D6"
            val_styles.append(("BACKGROUND", (0, idx), (0, idx), colors.HexColor(bg)))
            detail = res.message
            if res.expected or res.actual:
                detail = f"{detail} (Expected: {res.expected or '-'} | Actual: {res.actual or '-'})"
            val_rows.append([p(sev, cell_bold), p(res.rule_code), p(res.field or "-"), p(detail)])
        val_table = Table(val_rows, colWidths=[18 * mm, 38 * mm, 24 * mm, 102 * mm], repeatRows=1)
        val_table.setStyle(TableStyle(val_styles))
        story.append(val_table)
    else:
        story.append(p("All GST validation checks passed (0 errors, 0 warnings)."))

    # 5. Review & Audit Notes
    notes: list[str] = []
    if invoice.approver or invoice.approved_at:
        who = invoice.approver.full_name if invoice.approver else "staff"
        when = invoice.approved_at.strftime("%d-%m-%Y %H:%M UTC") if invoice.approved_at else ""
        notes.append(f"Approved by {who}{' on ' + when if when else ''}.")
    if invoice.override_reason:
        notes.append(f"Override reason: {invoice.override_reason}")
    if invoice.rejected_reason:
        notes.append(f"Rejection reason: {invoice.rejected_reason}")
    if invoice.review_note:
        notes.append(f"Review note: {invoice.review_note}")
    if invoice.edited_fields:
        notes.append(f"Human-edited fields: {', '.join(invoice.edited_fields)}")
    if notes:
        story.append(p("5. Review & Approval Notes", sec_style))
        for note in notes:
            story.append(p(f"- {note}"))
        story.append(Spacer(1, 2 * mm))

    doc.build(story)
    return buf.getvalue()


def _set_cell_shading(cell: object, hex_color: str) -> None:
    """Apply background shading to a python-docx table cell."""
    tc_pr = cell._tc.get_or_add_tcPr()  # type: ignore[attr-defined]
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tc_pr.append(shd)


def build_review_docx(
    invoice: Invoice,
    validation_results: list[ValidationResult],
) -> bytes:
    """Render a well-structured Word (.docx) review report for an invoice."""
    ctx = _collect_review_context(invoice, validation_results)
    doc = DocxDocument()

    for section in doc.sections:
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Mm(14)
        section.bottom_margin = Mm(14)
        section.left_margin = Mm(14)
        section.right_margin = Mm(14)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(9.5)
    normal_style.font.color.rgb = RGBColor(0x11, 0x11, 0x11)

    inv_label = invoice.invoice_number or f"#{invoice.id}"
    title_p = doc.add_paragraph()
    title_p.paragraph_format.space_after = Pt(2)
    title_run = title_p.add_run(f"GST Purchase Invoice Review Sheet — {inv_label}")
    title_run.bold = True
    title_run.font.size = Pt(15)
    title_run.font.color.rgb = RGBColor(0x11, 0x11, 0x11)

    sub_p = doc.add_paragraph()
    sub_p.paragraph_format.space_after = Pt(10)
    sub_run = sub_p.add_run(
        f"Client: {ctx['client_name']} ({ctx['client_gstin']})  |  FY {ctx['fy_label']}  |  "
        f"Status: {ctx['status_label']}  |  Version: v{invoice.version}  |  "
        f"Generated: {ctx['generated_at']}"
    )
    sub_run.font.size = Pt(8.5)
    sub_run.font.color.rgb = RGBColor(0x55, 0x55, 0x4F)

    def add_section_heading(text: str) -> None:
        hp = doc.add_paragraph()
        hp.paragraph_format.space_before = Pt(8)
        hp.paragraph_format.space_after = Pt(4)
        hr = hp.add_run(text)
        hr.bold = True
        hr.font.size = Pt(11)
        hr.font.color.rgb = RGBColor(0x11, 0x11, 0x11)

    def set_cell_text(
        cell: object,
        text: str,
        *,
        bold: bool = False,
        right: bool = False,
        shade: str | None = None,
        color_rgb: RGBColor | None = None,
    ) -> None:
        cell.text = ""  # type: ignore[attr-defined]
        para = cell.paragraphs[0]  # type: ignore[attr-defined]
        para.paragraph_format.space_before = Pt(2)
        para.paragraph_format.space_after = Pt(2)
        if right:
            para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        run = para.add_run(text)
        run.bold = bold
        run.font.size = Pt(8.5)
        if color_rgb is not None:
            run.font.color.rgb = color_rgb
        if shade:
            _set_cell_shading(cell, shade)

    # 1. Party & Invoice Details
    add_section_heading("1. Party & Invoice Details")
    meta_rows = [
        (
            "Supplier Name",
            invoice.supplier_name or "Missing",
            "Invoice Number",
            invoice.invoice_number or "Missing",
        ),
        (
            "Supplier GSTIN",
            invoice.supplier_gstin or "Missing",
            "Invoice Date",
            invoice.invoice_date.strftime("%d-%m-%Y") if invoice.invoice_date else "Missing",
        ),
        (
            "Supplier State",
            _fmt_state(invoice.supplier_state_code),
            "Place of Supply",
            _fmt_state(invoice.place_of_supply_code),
        ),
        (
            "Buyer Name",
            invoice.buyer_name or "-",
            "Reverse Charge",
            "Yes" if invoice.reverse_charge else "No",
        ),
        ("Buyer GSTIN", invoice.buyer_gstin or "-", "Extraction", str(ctx["extraction_label"])),
        ("Source File", str(ctx["filename"]), "Invoice ID", f"#{invoice.id}"),
    ]
    meta_tbl = doc.add_table(rows=len(meta_rows), cols=4)
    meta_tbl.style = "Table Grid"
    meta_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    for r_idx, (k1, v1, k2, v2) in enumerate(meta_rows):
        row = meta_tbl.rows[r_idx].cells
        set_cell_text(row[0], k1, bold=True, shade="F7F6F2")
        set_cell_text(row[1], v1)
        set_cell_text(row[2], k2, bold=True, shade="F7F6F2")
        set_cell_text(row[3], v2)

    # 2. Tax & Totals Summary
    add_section_heading("2. Tax & Totals Summary (INR)")
    tot_rows = [
        (
            "Taxable Value",
            _fmt_money(invoice.taxable_value, currency="₹"),
            "CGST",
            _fmt_money(invoice.cgst, currency="₹"),
        ),
        (
            "SGST",
            _fmt_money(invoice.sgst, currency="₹"),
            "IGST",
            _fmt_money(invoice.igst, currency="₹"),
        ),
        (
            "Cess",
            _fmt_money(invoice.cess, currency="₹"),
            "Round Off",
            _fmt_money(invoice.round_off, currency="₹"),
        ),
        (
            "Grand Total",
            _fmt_money(invoice.total_amount, currency="₹"),
            "Validation Summary",
            f"{ctx['error_count']} error(s), {ctx['warning_count']} warning(s)",
        ),
    ]
    tot_tbl = doc.add_table(rows=len(tot_rows) + 1, cols=4)
    tot_tbl.style = "Table Grid"
    tot_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    hdr = tot_tbl.rows[0].cells
    set_cell_text(hdr[0], "Component", bold=True, shade="F7F6F2")
    set_cell_text(hdr[1], "Amount", bold=True, right=True, shade="F7F6F2")
    set_cell_text(hdr[2], "Component", bold=True, shade="F7F6F2")
    set_cell_text(hdr[3], "Amount", bold=True, right=True, shade="F7F6F2")
    for idx, (k1, v1, k2, v2) in enumerate(tot_rows, start=1):
        row = tot_tbl.rows[idx].cells
        is_last = idx == len(tot_rows)
        shade = "FFF4D1" if is_last else None
        set_cell_text(row[0], k1, bold=is_last, shade=shade)
        set_cell_text(row[1], v1, bold=is_last, right=True, shade=shade)
        set_cell_text(row[2], k2, bold=is_last, shade=shade)
        set_cell_text(row[3], v2, right=True, shade=shade)

    # 3. Line Items
    add_section_heading("3. Line Items")
    if invoice.lines:
        l_tbl = doc.add_table(rows=len(invoice.lines) + 1, cols=8)
        l_tbl.style = "Table Grid"
        l_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        lh = l_tbl.rows[0].cells
        headers = [
            ("#", False),
            ("Description", False),
            ("HSN", False),
            ("Qty", True),
            ("Rate", True),
            ("Taxable", True),
            ("GST%", True),
            ("Total", True),
        ]
        for c_idx, (label, is_r) in enumerate(headers):
            set_cell_text(lh[c_idx], label, bold=True, right=is_r, shade="F7F6F2")
        for r_idx, line in enumerate(invoice.lines, start=1):
            row = l_tbl.rows[r_idx].cells
            set_cell_text(row[0], str(line.line_no))
            set_cell_text(row[1], line.description or "-")
            set_cell_text(row[2], line.hsn_sac or "-")
            set_cell_text(
                row[3], f"{_fmt_qty(line.quantity)} {line.unit or ''}".strip(), right=True
            )
            set_cell_text(row[4], _fmt_money(line.rate, currency=""), right=True)
            set_cell_text(row[5], _fmt_money(line.taxable_value, currency=""), right=True)
            set_cell_text(row[6], _fmt_rate(line.gst_rate), right=True)
            set_cell_text(row[7], _fmt_money(line.amount, currency=""), right=True)
    else:
        doc.add_paragraph("No reliable line items were extracted for this invoice.")

    # 4. Validation Findings
    add_section_heading("4. GST Validation Findings")
    if validation_results:
        v_tbl = doc.add_table(rows=len(validation_results) + 1, cols=4)
        v_tbl.style = "Table Grid"
        v_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        vh = v_tbl.rows[0].cells
        for c_idx, label in enumerate(
            ("Severity", "Rule", "Field", "Finding & Expected vs Actual")
        ):
            set_cell_text(vh[c_idx], label, bold=True, shade="F7F6F2")
        for r_idx, res in enumerate(validation_results, start=1):
            row = v_tbl.rows[r_idx].cells
            is_err = res.severity == ValidationSeverity.ERROR
            sev_shade = "FCE9E7" if is_err else "FFF1D6"
            sev_rgb = RGBColor(0xB3, 0x26, 0x1E) if is_err else RGBColor(0x9A, 0x5B, 0x00)
            detail = res.message
            if res.expected or res.actual:
                detail = f"{detail} (Expected: {res.expected or '-'} | Actual: {res.actual or '-'})"
            set_cell_text(
                row[0], res.severity.value.upper(), bold=True, shade=sev_shade, color_rgb=sev_rgb
            )
            set_cell_text(row[1], res.rule_code)
            set_cell_text(row[2], res.field or "-")
            set_cell_text(row[3], detail)
    else:
        doc.add_paragraph("All GST validation checks passed (0 errors, 0 warnings).")

    # 5. Review & Approval Notes
    notes: list[str] = []
    if invoice.approver or invoice.approved_at:
        who = invoice.approver.full_name if invoice.approver else "staff"
        when = invoice.approved_at.strftime("%d-%m-%Y %H:%M UTC") if invoice.approved_at else ""
        notes.append(f"Approved by {who}{' on ' + when if when else ''}.")
    if invoice.override_reason:
        notes.append(f"Override reason: {invoice.override_reason}")
    if invoice.rejected_reason:
        notes.append(f"Rejection reason: {invoice.rejected_reason}")
    if invoice.review_note:
        notes.append(f"Review note: {invoice.review_note}")
    if invoice.edited_fields:
        notes.append(f"Human-edited fields: {', '.join(invoice.edited_fields)}")
    if notes:
        add_section_heading("5. Review & Approval Notes")
        for note in notes:
            np = doc.add_paragraph(f"• {note}")
            np.paragraph_format.space_after = Pt(2)

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
