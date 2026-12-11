"""ReportLab PDF invoice renderer with 4 distinct professional TAX INVOICE layouts."""

from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.gst.state_codes import state_name_of
from app.samples.models import SyntheticInvoiceSpec

LAYOUT_TEMPLATES: tuple[str, ...] = (
    "classic_boxed",
    "modern_banner",
    "compact_grid",
    "split_header",
)

_PAGE_WIDTH, _ = A4
_MARGIN = 12 * mm
_USABLE_WIDTH = _PAGE_WIDTH - (2 * _MARGIN)


def _format_display_date(invoice: SyntheticInvoiceSpec) -> str:
    """Vary invoice date display style across templates while keeping dates unambiguous."""
    if invoice.template in ("modern_banner", "split_header"):
        return invoice.invoice_date.strftime("%d-%b-%Y")
    return invoice.invoice_date.isoformat()


def _styles() -> dict[str, ParagraphStyle]:
    """Create reusable ReportLab paragraph styles."""
    base = getSampleStyleSheet()
    return {
        "title_center": ParagraphStyle(
            "TitleCenter",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=14,
            leading=18,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#0F172A"),
        ),
        "title_white": ParagraphStyle(
            "TitleWhite",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=14,
            leading=18,
            alignment=TA_RIGHT,
            textColor=colors.white,
        ),
        "banner_left": ParagraphStyle(
            "BannerLeft",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=14,
            alignment=TA_LEFT,
            textColor=colors.white,
        ),
        "banner_sub": ParagraphStyle(
            "BannerSub",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=11,
            alignment=TA_LEFT,
            textColor=colors.HexColor("#E2E8F0"),
        ),
        "normal": ParagraphStyle(
            "BodyNormal",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=10.5,
            textColor=colors.HexColor("#1E293B"),
        ),
        "small": ParagraphStyle(
            "BodySmall",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.5,
            leading=9.5,
            textColor=colors.HexColor("#334155"),
        ),
        "bold": ParagraphStyle(
            "BodyBold",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor("#0F172A"),
        ),
        "th_white": ParagraphStyle(
            "ThWhite",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.2,
            leading=9,
            textColor=colors.white,
        ),
        "th_dark": ParagraphStyle(
            "ThDark",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.2,
            leading=9,
            textColor=colors.HexColor("#0F172A"),
        ),
        "right": ParagraphStyle(
            "RightNormal",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.5,
            leading=9.5,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#0F172A"),
        ),
        "right_bold": ParagraphStyle(
            "RightBold",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#0F172A"),
        ),
    }


def _supplier_block_html(invoice: SyntheticInvoiceSpec) -> str:
    """Format supplier details as labeled HTML lines for ReportLab Paragraph."""
    sup_state = state_name_of(invoice.supplier.state_code) or invoice.supplier.state_code
    return (
        f"<b>Supplier (Billed From):</b><br/>"
        f"<b>{invoice.supplier.name}</b><br/>"
        f"{invoice.supplier.address}<br/>"
        f"Supplier GSTIN: <b>{invoice.supplier_gstin}</b><br/>"
        f"Supplier State: {sup_state} ({invoice.supplier.state_code})"
    )


def _buyer_block_html(invoice: SyntheticInvoiceSpec) -> str:
    """Format buyer details as labeled HTML lines for ReportLab Paragraph."""
    buyer_state = state_name_of(invoice.buyer.state_code) or invoice.buyer.state_code
    return (
        f"<b>Buyer (Billed To):</b><br/>"
        f"<b>{invoice.buyer.name}</b><br/>"
        f"{invoice.buyer.address}<br/>"
        f"Buyer GSTIN: <b>{invoice.buyer.gstin}</b><br/>"
        f"Buyer State: {buyer_state} ({invoice.buyer.state_code})"
    )


def _meta_block_html(invoice: SyntheticInvoiceSpec) -> str:
    """Format invoice metadata as labeled HTML lines."""
    rcm = "Yes" if invoice.reverse_charge else "No"
    pos = f"{invoice.place_of_supply_name} ({invoice.place_of_supply_code})"
    return (
        f"<b>Invoice No:</b> {invoice.invoice_number}<br/>"
        f"<b>Invoice Date:</b> {_format_display_date(invoice)}<br/>"
        f"<b>Place of Supply:</b> {pos}<br/>"
        f"<b>Reverse Charge:</b> {rcm}"
    )


def _build_line_table(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
    *,
    header_bg: colors.Color,
    header_style: ParagraphStyle,
    grid_color: colors.Color,
    stripe_color: colors.Color | None,
    compact: bool = False,
) -> Table:
    """Build the GST line-item table with column widths summing to usable page width."""
    col_widths = [
        _USABLE_WIDTH * 0.035,  # #
        _USABLE_WIDTH * 0.210,  # Description
        _USABLE_WIDTH * 0.075,  # HSN/SAC
        _USABLE_WIDTH * 0.055,  # Qty
        _USABLE_WIDTH * 0.050,  # Unit
        _USABLE_WIDTH * 0.085,  # Rate
        _USABLE_WIDTH * 0.095,  # Taxable
        _USABLE_WIDTH * 0.055,  # GST %
        _USABLE_WIDTH * 0.085,  # CGST
        _USABLE_WIDTH * 0.085,  # SGST
        _USABLE_WIDTH * 0.075,  # IGST
        _USABLE_WIDTH * 0.095,  # Amount
    ]

    headers = [
        Paragraph("#", header_style),
        Paragraph("Description", header_style),
        Paragraph("HSN/SAC", header_style),
        Paragraph("Qty", header_style),
        Paragraph("Unit", header_style),
        Paragraph("Rate", header_style),
        Paragraph("Taxable", header_style),
        Paragraph("GST%", header_style),
        Paragraph("CGST", header_style),
        Paragraph("SGST", header_style),
        Paragraph("IGST", header_style),
        Paragraph("Amount", header_style),
    ]

    rows: list[list[object]] = [headers]
    for line in invoice.lines:
        rows.append(
            [
                Paragraph(str(line.line_no), st["small"]),
                Paragraph(line.description, st["small"]),
                Paragraph(line.hsn_sac, st["small"]),
                Paragraph(str(line.quantity), st["right"]),
                Paragraph(line.unit, st["small"]),
                Paragraph(f"{line.rate}", st["right"]),
                Paragraph(f"{line.taxable_value}", st["right"]),
                Paragraph(f"{line.gst_rate}", st["right"]),
                Paragraph(f"{line.cgst}", st["right"]),
                Paragraph(f"{line.sgst}", st["right"]),
                Paragraph(f"{line.igst}", st["right"]),
                Paragraph(f"{line.amount}", st["right"]),
            ]
        )

    pad_v = 3 if compact else 4.5
    style_cmds: list[tuple[object, ...]] = [
        ("BACKGROUND", (0, 0), (-1, 0), header_bg),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.5, grid_color),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]
    if stripe_color is not None:
        for row_idx in range(1, len(rows)):
            if row_idx % 2 == 0:
                style_cmds.append(("BACKGROUND", (0, row_idx), (-1, row_idx), stripe_color))

    table = Table(rows, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle(style_cmds))
    return table


def _build_tax_summary_table(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
    *,
    width: float,
    accent_bg: colors.Color,
) -> Table:
    """Build the tax summary and grand total table."""
    rows = [
        [
            Paragraph("Taxable Total", st["small"]),
            Paragraph(f"INR {invoice.taxable_value}", st["right"]),
        ],
        [Paragraph("CGST", st["small"]), Paragraph(f"INR {invoice.cgst}", st["right"])],
        [Paragraph("SGST", st["small"]), Paragraph(f"INR {invoice.sgst}", st["right"])],
        [Paragraph("IGST", st["small"]), Paragraph(f"INR {invoice.igst}", st["right"])],
        [Paragraph("Cess", st["small"]), Paragraph(f"INR {invoice.cess}", st["right"])],
        [Paragraph("Round Off", st["small"]), Paragraph(f"INR {invoice.round_off}", st["right"])],
        [
            Paragraph("Grand Total", st["bold"]),
            Paragraph(f"INR {invoice.total_amount}", st["right_bold"]),
        ],
    ]
    tbl = Table(rows, colWidths=[width * 0.52, width * 0.48])
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("BACKGROUND", (0, -1), (-1, -1), accent_bg),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return tbl


def _build_footer_signatory(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> Table:
    """Build the bottom words + authorised signatory footer block."""
    words_para = Paragraph(
        f"<b>Amount in Words:</b><br/>{invoice.amount_in_words}",
        st["normal"],
    )
    sig_para = Paragraph(
        f"For <b>{invoice.supplier.name}</b><br/><br/><br/>Authorised Signatory",
        ParagraphStyle(
            "SigRight",
            parent=st["small"],
            alignment=TA_RIGHT,
        ),
    )
    footer = Table(
        [[words_para, sig_para]],
        colWidths=[_USABLE_WIDTH * 0.62, _USABLE_WIDTH * 0.38],
    )
    footer.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("LINEBEFORE", (1, 0), (1, 0), 0.5, colors.HexColor("#CBD5E1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return footer


def _render_classic_boxed(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> list[object]:
    """Render Layout 1: Traditional boxed TAX INVOICE."""
    title_tbl = Table([[Paragraph("TAX INVOICE", st["title_center"])]], colWidths=[_USABLE_WIDTH])
    title_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EEF2F7")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#94A3B8")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    top_grid = Table(
        [
            [
                Paragraph(_supplier_block_html(invoice), st["normal"]),
                Paragraph(_meta_block_html(invoice), st["normal"]),
            ],
            [
                Paragraph(_buyer_block_html(invoice), st["normal"]),
                "",
            ],
        ],
        colWidths=[_USABLE_WIDTH * 0.58, _USABLE_WIDTH * 0.42],
    )
    top_grid.setStyle(
        TableStyle(
            [
                ("SPAN", (0, 1), (1, 1)),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#94A3B8")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    items_tbl = _build_line_table(
        invoice,
        st,
        header_bg=colors.HexColor("#1E293B"),
        header_style=st["th_white"],
        grid_color=colors.HexColor("#CBD5E1"),
        stripe_color=colors.HexColor("#F8FAFC"),
    )

    summary_tbl = _build_tax_summary_table(
        invoice,
        st,
        width=_USABLE_WIDTH * 0.44,
        accent_bg=colors.HexColor("#E2E8F0"),
    )
    bottom_split = Table(
        [
            [
                Paragraph(
                    f"<b>Amount in Words:</b><br/>{invoice.amount_in_words}",
                    st["normal"],
                ),
                summary_tbl,
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.56, _USABLE_WIDTH * 0.44],
    )
    bottom_split.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOX", (0, 0), (0, 0), 0.5, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (0, 0), 6),
                ("LEFTPADDING", (0, 0), (0, 0), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (1, 0), (1, 0), 0),
                ("LEFTPADDING", (1, 0), (1, 0), 6),
            ]
        )
    )

    sig_box = Table(
        [
            [
                Paragraph(
                    f"For <b>{invoice.supplier.name}</b><br/><br/>Authorised Signatory",
                    ParagraphStyle("ClassicSig", parent=st["small"], alignment=TA_RIGHT),
                )
            ]
        ],
        colWidths=[_USABLE_WIDTH],
    )
    sig_box.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )

    return [
        title_tbl,
        Spacer(1, 6),
        top_grid,
        Spacer(1, 8),
        items_tbl,
        Spacer(1, 8),
        bottom_split,
        Spacer(1, 6),
        sig_box,
    ]


def _render_modern_banner(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> list[object]:
    """Render Layout 2: Dark navy top banner with side-by-side cards."""
    banner = Table(
        [
            [
                Paragraph(
                    f"{invoice.supplier.name}<br/>"
                    f"<font size='8'>GSTIN: {invoice.supplier_gstin}</font>",
                    st["banner_left"],
                ),
                Paragraph("TAX INVOICE", st["title_white"]),
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.65, _USABLE_WIDTH * 0.35],
    )
    banner.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#0F172A")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )

    rcm = "Yes" if invoice.reverse_charge else "No"
    pos = f"{invoice.place_of_supply_name} ({invoice.place_of_supply_code})"
    meta_strip = Table(
        [
            [
                Paragraph(f"<b>Invoice No:</b> {invoice.invoice_number}", st["small"]),
                Paragraph(f"<b>Invoice Date:</b> {_format_display_date(invoice)}", st["small"]),
                Paragraph(f"<b>Place of Supply:</b> {pos}", st["small"]),
                Paragraph(f"<b>Reverse Charge:</b> {rcm}", st["small"]),
            ]
        ],
        colWidths=[
            _USABLE_WIDTH * 0.27,
            _USABLE_WIDTH * 0.23,
            _USABLE_WIDTH * 0.32,
            _USABLE_WIDTH * 0.18,
        ],
    )
    meta_strip.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F1F5F9")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    parties = Table(
        [
            [
                Paragraph(_supplier_block_html(invoice), st["normal"]),
                Paragraph(_buyer_block_html(invoice), st["normal"]),
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.5, _USABLE_WIDTH * 0.5],
    )
    parties.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    items_tbl = _build_line_table(
        invoice,
        st,
        header_bg=colors.HexColor("#E2E8F0"),
        header_style=st["th_dark"],
        grid_color=colors.HexColor("#CBD5E1"),
        stripe_color=None,
    )

    summary_tbl = _build_tax_summary_table(
        invoice,
        st,
        width=_USABLE_WIDTH * 0.45,
        accent_bg=colors.HexColor("#DBEAFE"),
    )
    summary_wrapper = Table(
        [["", summary_tbl]],
        colWidths=[_USABLE_WIDTH * 0.55, _USABLE_WIDTH * 0.45],
    )
    summary_wrapper.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    return [
        banner,
        Spacer(1, 5),
        meta_strip,
        Spacer(1, 6),
        parties,
        Spacer(1, 8),
        items_tbl,
        Spacer(1, 8),
        summary_wrapper,
        Spacer(1, 6),
        _build_footer_signatory(invoice, st),
    ]


def _render_compact_grid(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> list[object]:
    """Render Layout 3: Compact 3-column header grid with condensed line table."""
    header_bar = Table(
        [[Paragraph("TAX INVOICE", st["title_center"])]],
        colWidths=[_USABLE_WIDTH],
    )
    header_bar.setStyle(
        TableStyle(
            [
                ("LINEBELOW", (0, 0), (-1, -1), 1.5, colors.HexColor("#0F766E")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )

    three_col = Table(
        [
            [
                Paragraph(_supplier_block_html(invoice), st["small"]),
                Paragraph(_buyer_block_html(invoice), st["small"]),
                Paragraph(_meta_block_html(invoice), st["small"]),
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.35, _USABLE_WIDTH * 0.35, _USABLE_WIDTH * 0.30],
    )
    three_col.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#94A3B8")),
                ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#F0FDFA")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    items_tbl = _build_line_table(
        invoice,
        st,
        header_bg=colors.HexColor("#0F766E"),
        header_style=st["th_white"],
        grid_color=colors.HexColor("#CBD5E1"),
        stripe_color=colors.HexColor("#F8FAFC"),
        compact=True,
    )

    summary_tbl = _build_tax_summary_table(
        invoice,
        st,
        width=_USABLE_WIDTH * 0.42,
        accent_bg=colors.HexColor("#CCFBF1"),
    )
    bottom_row = Table(
        [
            [
                _build_footer_signatory_inner_left(invoice, st),
                summary_tbl,
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.56, _USABLE_WIDTH * 0.44],
    )
    bottom_row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    return [
        header_bar,
        Spacer(1, 6),
        three_col,
        Spacer(1, 7),
        items_tbl,
        Spacer(1, 7),
        bottom_row,
    ]


def _build_footer_signatory_inner_left(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> Table:
    """Create left-side stacked words + signatory box for compact_grid."""
    tbl = Table(
        [
            [Paragraph(f"<b>Amount in Words:</b><br/>{invoice.amount_in_words}", st["small"])],
            [
                Paragraph(
                    f"For <b>{invoice.supplier.name}</b><br/><br/>Authorised Signatory",
                    st["small"],
                )
            ],
        ],
        colWidths=[_USABLE_WIDTH * 0.54],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("LINEBELOW", (0, 0), (0, 0), 0.5, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return tbl


def _render_split_header(
    invoice: SyntheticInvoiceSpec,
    st: dict[str, ParagraphStyle],
) -> list[object]:
    """Render Layout 4: Reversed party order (Buyer left, Supplier right) with slate table."""
    top_strip = Table(
        [
            [
                Paragraph(_meta_block_html(invoice), st["small"]),
                Paragraph(
                    "<b>TAX INVOICE</b><br/><font size='8'>Original for Recipient</font>",
                    ParagraphStyle("SplitBadge", parent=st["title_center"], alignment=TA_RIGHT),
                ),
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.62, _USABLE_WIDTH * 0.38],
    )
    top_strip.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#64748B")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    # Intentionally place Buyer on left and Supplier on right to test label-driven extraction
    parties = Table(
        [
            [
                Paragraph(_buyer_block_html(invoice), st["normal"]),
                Paragraph(_supplier_block_html(invoice), st["normal"]),
            ]
        ],
        colWidths=[_USABLE_WIDTH * 0.5, _USABLE_WIDTH * 0.5],
    )
    parties.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#94A3B8")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    items_tbl = _build_line_table(
        invoice,
        st,
        header_bg=colors.HexColor("#334155"),
        header_style=st["th_white"],
        grid_color=colors.HexColor("#CBD5E1"),
        stripe_color=colors.HexColor("#F1F5F9"),
    )

    summary_tbl = _build_tax_summary_table(
        invoice,
        st,
        width=_USABLE_WIDTH,
        accent_bg=colors.HexColor("#E2E8F0"),
    )

    return [
        top_strip,
        Spacer(1, 6),
        parties,
        Spacer(1, 8),
        items_tbl,
        Spacer(1, 8),
        summary_tbl,
        Spacer(1, 6),
        _build_footer_signatory(invoice, st),
    ]


_RENDERERS = {
    "classic_boxed": _render_classic_boxed,
    "modern_banner": _render_modern_banner,
    "compact_grid": _render_compact_grid,
    "split_header": _render_split_header,
}


def render_invoice_pdf_bytes(invoice: SyntheticInvoiceSpec) -> bytes:
    """Render a SyntheticInvoiceSpec into an in-memory text-based PDF byte string."""
    renderer = _RENDERERS.get(invoice.template)
    if renderer is None:
        raise ValueError(
            f"Unknown invoice PDF template: expected one of {sorted(_RENDERERS)}, "
            f"got '{invoice.template}'."
        )

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=_MARGIN,
        rightMargin=_MARGIN,
        topMargin=_MARGIN,
        bottomMargin=_MARGIN,
        title=f"Tax Invoice {invoice.invoice_number}",
        author=invoice.supplier.name,
    )
    st = _styles()
    story = renderer(invoice, st)
    doc.build(story)
    return buffer.getvalue()


def render_invoice_pdf(invoice: SyntheticInvoiceSpec, output_path: Path) -> Path:
    """Render a SyntheticInvoiceSpec to a text-based PDF file using its assigned template."""
    pdf_bytes = render_invoice_pdf_bytes(invoice)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(pdf_bytes)
    return output_path
