"""Step 1 diagnostic CLI: inspect PDF metadata, raw text lines, and RuleExtractor decisions."""

import argparse
import re
import sys
from decimal import Decimal
from pathlib import Path

import pdfplumber

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import get_settings  # noqa: E402
from app.extraction.base import ExtractionHints  # noqa: E402
from app.extraction.ocr import extract_ocr_text  # noqa: E402
from app.extraction.pdf_text import extract_pdf_text  # noqa: E402
from app.extraction.rule_extractor import (  # noqa: E402
    _LABEL_ALIASES,
    _STOP_LABELS,
    RuleExtractor,
    _clean_text,
    _extract_labeled_amount_candidates_fuzzy,
    _extract_labeled_text_fuzzy,
    _extract_lines_from_ocr_text,
    _extract_lines_from_tables,
    _extract_parties,
    _extract_summary_candidates_from_tables,
    _fuzzy_match_label,
    _strip_ocr_edge_noise,
)


def _read_pdf_producer(file_path: Path) -> str | None:
    """Return the PDF Metadata Producer string using pdfplumber, if present."""
    with pdfplumber.open(file_path) as pdf:
        metadata = pdf.metadata or {}
        raw = metadata.get("Producer")
        return str(raw) if raw is not None else None


def _trace_money_field(
    field_name: str,
    text: str,
    tables: list[list[list[str | None]]],
    chosen_value: object,
) -> tuple[str, str, str]:
    """Return (code_path, matched_label, matched_text) explaining a monetary field."""
    aliases = _LABEL_ALIASES[field_name]
    table_hits = _extract_summary_candidates_from_tables(tables, field_name)
    text_hits = _extract_labeled_amount_candidates_fuzzy(text, field_name)
    all_hits = [
        ("table", spec, exact_tier, pos, val, kind)
        for spec, exact_tier, pos, val, kind in table_hits
    ] + [
        ("label match", spec, exact_tier, 100_000 + line_idx, val, kind)
        for spec, exact_tier, line_idx, val, kind in text_hits
    ]
    if all_hits and chosen_value is not None:
        src, _, _, pos, _, kind = max(all_hits, key=lambda h: (h[1], h[2], h[3]))
        if src == "table":
            for table in tables:
                for row in table:
                    cells = [_clean_text(c) for c in row if _clean_text(c)]
                    if len(cells) >= 2 and _fuzzy_match_label(cells[0], aliases) is not None:
                        return f"table ({kind})", cells[0], " | ".join(cells)
        line_idx = pos - 100_000
        lines = text.splitlines()
        matched_line = lines[line_idx - 1].strip() if 1 <= line_idx <= len(lines) else ""
        return f"label match ({kind})", field_name, matched_line

    return "missing (None, conf 0)", "(none)", "None"


def diagnose_file(file_path: Path, *, client_gstin: str | None = None) -> None:
    """Print PDF layer info, numbered raw lines, and field-level RuleExtractor trace."""
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: '{file_path}'")

    settings = get_settings()
    is_pdf = file_path.suffix.lower() == ".pdf"

    has_text_layer = False
    page_count = 1
    meaningful_chars = 0
    producer: str | None = None
    tables: list[list[list[str | None]]] = []
    header_blocks: list[str] = []
    ocr_conf: Decimal | None = None

    if is_pdf:
        producer = _read_pdf_producer(file_path)
        pdf_res = extract_pdf_text(file_path)
        has_text_layer = pdf_res.has_text_layer
        page_count = pdf_res.page_count
        meaningful_chars = pdf_res.meaningful_chars
        if pdf_res.has_text_layer and (not pdf_res.has_images or pdf_res.has_valid_gstin):
            raw_text = pdf_res.text
            tables = pdf_res.tables
            header_blocks = pdf_res.header_blocks
        else:
            ocr_res = extract_ocr_text(file_path, settings=settings)
            raw_text = ocr_res.text
            ocr_conf = ocr_res.mean_confidence
            page_count = ocr_res.page_count
    else:
        ocr_res = extract_ocr_text(file_path, settings=settings)
        raw_text = ocr_res.text
        ocr_conf = ocr_res.mean_confidence
        page_count = ocr_res.page_count

    print("=== DOCUMENT INFO ===")
    print(f"File             : {file_path}")
    print(f"Is PDF           : {is_pdf}")
    print(f"Has Text Layer   : {has_text_layer}")
    print(f"Page Count       : {page_count}")
    print(f"Meaningful Chars : {meaningful_chars}")
    print(f"PDF Producer     : {producer}")
    print(f"Tables Detected  : {len(tables)}")
    print(f"Header Blocks    : {len(header_blocks)}")
    print(f"OCR Confidence   : {ocr_conf}")

    print("\n=== RAW TEXT (LINE BY LINE) ===")
    for idx, line in enumerate(raw_text.splitlines(), start=1):
        print(f"{idx:03d}: {line}")

    hints = ExtractionHints(
        client_gstin=client_gstin,
        filename=file_path.name,
        ocr_confidence=ocr_conf,
        tables=tables,
        header_blocks=header_blocks,
    )
    extractor = RuleExtractor()
    extraction = extractor.extract(raw_text, hints=hints)

    search_chunks = [*header_blocks, raw_text]
    for table in tables:
        for row in table:
            for cell in row:
                if cell:
                    search_chunks.append(cell)
    combined_text = "\n".join(search_chunks)
    clean_header_lines = "\n".join(
        _strip_ocr_edge_noise(line) for line in combined_text.splitlines()
    )

    parties = _extract_parties(raw_text, hints)
    parsed_lines = (
        _extract_lines_from_tables(tables)
        if tables
        else _extract_lines_from_ocr_text(raw_text)
    )

    traces: list[tuple[str, str, str, object, object, str]] = []

    # Supplier / Buyer parties
    sup_path = (
        "label/block match"
        if parties["supplier_name"]
        else "fallback ('Unknown Supplier')"
    )
    traces.append(
        (
            "supplier_name",
            "party block / first non-header line",
            str(parties["supplier_name"]),
            extraction.supplier_name,
            extraction.field_confidence.get("supplier_name"),
            sup_path,
        )
    )
    traces.append(
        (
            "supplier_gstin",
            str(parties["supplier_label_match"]),
            str(parties.get("supplier_gstin_raw")),
            extraction.supplier_gstin,
            extraction.field_confidence.get("supplier_gstin"),
            (
                f"label match ({parties['supplier_label_match']})"
                if parties["supplier_gstin"]
                else "missing/invalid"
            ),
        )
    )
    traces.append(
        (
            "buyer_gstin",
            str(parties["buyer_label_match"]),
            str(parties.get("buyer_gstin_raw") or parties.get("buyer_gstin")),
            extraction.buyer_gstin,
            extraction.field_confidence.get("buyer_gstin"),
            (
                f"label match ({parties['buyer_label_match']})"
                if parties["buyer_gstin"]
                else "missing/invalid"
            ),
        )
    )

    # Invoice number
    inv_m = re.search(
        r"(?:Invoice\s*(?:No\.?|Number|#)|Inv\.?\s*No\.?|Bill\s*No\.?|Document\s*No\.?)"
        r"\s*[:\-]?\s*([A-Za-z0-9$][A-Za-z0-9/\-_\s$]{0,60}?)"
        rf"(?=\s+(?:{_STOP_LABELS})\b|\n|$)",
        clean_header_lines,
        flags=re.IGNORECASE,
    )
    if inv_m:
        inv_path, inv_lbl, inv_txt = "label match (exact)", "Invoice No", inv_m.group(0)
    else:
        f_inv, f_kind = _extract_labeled_text_fuzzy(clean_header_lines, "invoice_number")
        if f_inv:
            inv_path, inv_lbl, inv_txt = f"label match ({f_kind})", "fuzzy invoice_number", f_inv
        else:
            inv_path, inv_lbl, inv_txt = "fallback ('UNKNOWN')", "(none)", "UNKNOWN"
    traces.append(
        (
            "invoice_number",
            inv_lbl,
            inv_txt,
            extraction.invoice_number,
            extraction.field_confidence.get("invoice_number"),
            inv_path,
        )
    )

    # Invoice date
    date_token_re = (
        r"([0-9OIl]{4}[-/.][0-9OIl]{1,2}[-/.][0-9OIl]{1,2}"
        r"|[0-9OIl]{1,2}[-/.\s][A-Za-z]{3,9}[-/.\s,]+[0-9OIl]{2,4}"
        r"|[0-9OIl]{1,2}[-/.][0-9OIl]{1,2}[-/.][0-9OIl]{2,4})"
    )
    date_m = re.search(
        rf"(?:Invoice\s*Date|Inv\.?\s*Date|Dated?)\s*[:\-]?\s*{date_token_re}",
        clean_header_lines,
        flags=re.IGNORECASE,
    )
    if date_m:
        dt_path, dt_lbl, dt_txt = "label match (exact)", "Invoice Date", date_m.group(0)
    else:
        f_dt, f_dt_kind = _extract_labeled_text_fuzzy(clean_header_lines, "invoice_date")
        if f_dt:
            dt_path, dt_lbl, dt_txt = f"label match ({f_dt_kind})", "fuzzy date", f_dt
        else:
            dt_path = "fallback (date.today())"
            dt_lbl = "(none)"
            dt_txt = str(extraction.invoice_date)
    traces.append(
        (
            "invoice_date",
            dt_lbl,
            dt_txt,
            extraction.invoice_date,
            extraction.field_confidence.get("invoice_date"),
            dt_path,
        )
    )

    # Place of supply
    pos_m = re.search(
        r"Place\s*of\s*Supply(?:\s*\(POS\))?\s*[:\-]?\s*([A-Za-z0-9\s&()\-]{2,60}?)"
        rf"(?=\s+(?:{_STOP_LABELS})\b|\s+[a-z](?=\s|$)|\n|$)",
        clean_header_lines,
        flags=re.IGNORECASE,
    )
    if pos_m:
        pos_path, pos_lbl, pos_txt = "label match (exact)", "Place of Supply", pos_m.group(0)
    else:
        f_pos, f_pos_kind = _extract_labeled_text_fuzzy(clean_header_lines, "place_of_supply")
        if f_pos:
            pos_path, pos_lbl, pos_txt = f"label match ({f_pos_kind})", "fuzzy POS", f_pos
        else:
            pos_path, pos_lbl, pos_txt = "missing", "(none)", "None"
    traces.append(
        (
            "place_of_supply_code",
            pos_lbl,
            pos_txt,
            extraction.place_of_supply_code,
            extraction.field_confidence.get("place_of_supply_code"),
            pos_path,
        )
    )

    for mf in ("taxable_value", "cgst", "sgst", "igst", "cess", "round_off", "total_amount"):
        val = getattr(extraction, mf)
        path, lbl, matched = _trace_money_field(mf, raw_text, tables, val)
        traces.append(
            (mf, lbl, matched, val, extraction.field_confidence.get(mf), path)
        )

    # Lines
    if tables and parsed_lines:
        lines_path = "table"
    elif parsed_lines:
        lines_path = "ocr_text"
    else:
        lines_path = "missing"
    traces.append(
        (
            "lines",
            f"{len(tables)} table(s)",
            f"{len(parsed_lines)} line(s) parsed",
            len(extraction.lines),
            extraction.field_confidence.get("lines"),
            lines_path,
        )
    )

    print("\n=== FIELD EXTRACTION TRACE ===")
    for field_name, lbl, matched, chosen, conf, path in traces:
        conf_str = (
            f"{conf.confidence} (val={conf.value!r}, ocr_from={conf.ocr_corrected_from!r})"
            if hasattr(conf, "confidence")
            else str(conf)
        )
        print(
            f"- {field_name:22s} | path={path} | label={lbl!r} | matched={matched!r} "
            f"| value={chosen!r} | conf={conf_str}"
        )


def main() -> None:
    """CLI entrypoint for diagnosing pdfplumber + RuleExtractor behavior on one file."""
    parser = argparse.ArgumentParser(description="Diagnose extraction on a single invoice file.")
    parser.add_argument("file", type=Path, help="Path to PDF or image invoice file.")
    parser.add_argument(
        "--client-gstin",
        default=None,
        help="Optional client GSTIN hint for buyer/supplier disambiguation.",
    )
    args = parser.parse_args()
    diagnose_file(args.file, client_gstin=args.client_gstin)


if __name__ == "__main__":
    main()
