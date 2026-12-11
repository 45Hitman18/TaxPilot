"""Offline regex and table-driven invoice field extractor."""

import logging
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.extraction.base import ExtractionHints
from app.gst.gstin import GSTIN_REGEX
from app.gst.money import to_money
from app.gst.state_codes import is_valid_state_code, resolve_state_code
from app.schemas.extraction import InvoiceExtraction, InvoiceLineExtraction

logger = logging.getLogger(__name__)

_BUYER_BLOCK_MARKERS = (
    "buyer",
    "billed to",
    "bill to",
    "recipient",
    "customer",
    "consignee",
)
_SUPPLIER_BLOCK_MARKERS = (
    "supplier",
    "billed from",
    "bill from",
    "seller",
    "vendor",
    "sold by",
    "consignor",
)

_STOP_LABELS = (
    r"Invoice\s*(?:No\.?|Number|Date)|Inv\.?\s*(?:No\.?|Date)|Dated?|"
    r"Place\s*of\s*Supply|Reverse\s*Charge|TAX\s*INVOICE|Buyer|Supplier|"
    r"Billed\s*To|Billed\s*From|GSTIN"
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d-%B-%Y",
    "%d %B %Y",
    "%d/%b/%Y",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%m-%y",
    "%d/%m/%y",
)


def _clean_text(value: str | None) -> str:
    """Collapse internal whitespace and newlines into single spaces."""
    if not value:
        return ""
    return " ".join(value.split()).strip()


def _parse_decimal(raw: str | None, *, default: Decimal | None = None) -> Decimal | None:
    """Parse an Indian/standard numeric string (with optional INR/Rs/commas/parens) to Decimal."""
    if not raw:
        return default
    cleaned = raw.strip()
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    cleaned = re.sub(r"(?:INR|RS\.?|₹)", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = cleaned.replace(",", "")
    if not cleaned:
        return default
    try:
        parsed = Decimal(cleaned)
    except InvalidOperation:
        return default
    if not parsed.is_finite():
        return default
    return -parsed if negative else parsed


def _parse_date_str(raw: str) -> date | None:
    """Parse common Indian and ISO invoice date representations."""
    cleaned = _clean_text(raw).rstrip(",.")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _classify_party_block(text_block: str) -> str | None:
    """Return 'buyer', 'supplier', or None based on block header keywords."""
    lowered = text_block.lower()
    buyer_pos = max((lowered.find(m) for m in _BUYER_BLOCK_MARKERS), default=-1)
    # Use earliest positive index for each role
    buyer_hits = [lowered.find(m) for m in _BUYER_BLOCK_MARKERS if lowered.find(m) != -1]
    supplier_hits = [lowered.find(m) for m in _SUPPLIER_BLOCK_MARKERS if lowered.find(m) != -1]
    _ = buyer_pos
    if buyer_hits and not supplier_hits:
        return "buyer"
    if supplier_hits and not buyer_hits:
        return "supplier"
    if buyer_hits and supplier_hits:
        return "buyer" if min(buyer_hits) < min(supplier_hits) else "supplier"
    return None


def _extract_block_party_details(block_text: str) -> tuple[str | None, str | None, str | None]:
    """Extract (party_name, gstin_candidate, state_code) from a single party block."""
    lines = [line.strip() for line in block_text.splitlines() if line.strip()]
    party_name: str | None = None
    gstin_candidate: str | None = None
    state_code: str | None = None

    for idx, line in enumerate(lines):
        lower = line.lower()
        if idx == 0 and any(m in lower for m in _BUYER_BLOCK_MARKERS + _SUPPLIER_BLOCK_MARKERS):
            # Look at remainder after colon on header line or next line
            after_colon = line.split(":", 1)[1].strip() if ":" in line else ""
            if after_colon and "gstin" not in after_colon.lower():
                party_name = after_colon
            elif idx + 1 < len(lines) and "gstin" not in lines[idx + 1].lower():
                party_name = lines[idx + 1]

        gstin_match = re.search(
            r"GSTIN(?:/UIN)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
            line,
            flags=re.IGNORECASE,
        )
        if gstin_match:
            gstin_candidate = gstin_match.group(1).strip()

        state_match = re.search(
            r"State(?:\s*Code)?\s*[:\-]?\s*(?:[A-Za-z\s&]+?\()?([0-9]{2})\)?",
            line,
            flags=re.IGNORECASE,
        )
        if state_match and is_valid_state_code(state_match.group(1)):
            state_code = state_match.group(1)

    if party_name is None:
        for line in lines:
            lower = line.lower()
            if "gstin" in lower or "state" in lower:
                continue
            if any(m in lower for m in _BUYER_BLOCK_MARKERS + _SUPPLIER_BLOCK_MARKERS):
                continue
            party_name = line
            break

    return party_name, gstin_candidate, state_code


def _extract_parties(
    text: str,
    hints: ExtractionHints | None,
) -> dict[str, str | None]:
    """Identify supplier and buyer names, GSTINs, and supplier state code."""
    supplier_name: str | None = None
    supplier_gstin_raw: str | None = None
    supplier_state: str | None = None
    buyer_name: str | None = None
    buyer_gstin_raw: str | None = None
    buyer_state: str | None = None

    # 1. Inspect table cells first (handles boxed / split / reversed party blocks cleanly)
    if hints and hints.tables:
        for table in hints.tables:
            for row in table:
                for cell in row:
                    if not cell or len(cell.strip()) < 5:
                        continue
                    role = _classify_party_block(cell)
                    if role is None:
                        continue
                    name, gstin_tok, st_code = _extract_block_party_details(cell)
                    if role == "supplier":
                        supplier_name = supplier_name or name
                        supplier_gstin_raw = supplier_gstin_raw or gstin_tok
                        supplier_state = supplier_state or st_code
                    elif role == "buyer":
                        buyer_name = buyer_name or name
                        buyer_gstin_raw = buyer_gstin_raw or gstin_tok
                        buyer_state = buyer_state or st_code

    # 2. Scan plain text with labeled GSTIN patterns + contextual lookback
    explicit_sup = re.search(
        r"(?:Supplier|Vendor|Seller|Billed\s*From)\s*GSTIN(?:/UIN)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    )
    if explicit_sup and not supplier_gstin_raw:
        supplier_gstin_raw = explicit_sup.group(1).strip()

    explicit_buy = re.search(
        r"(?:Buyer|Customer|Recipient|Bill(?:ed)?\s*To)\s*GSTIN(?:/UIN)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    )
    if explicit_buy and not buyer_gstin_raw:
        buyer_gstin_raw = explicit_buy.group(1).strip()

    # Collect all GSTIN-labeled or GSTIN-shaped tokens in document order
    all_gstin_candidates: list[tuple[str, int]] = []
    for match in re.finditer(
        r"GSTIN(?:/UIN)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    ):
        all_gstin_candidates.append((match.group(1).strip(), match.start()))

    for match in re.finditer(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b", text):
        tok = match.group(1)
        if not any(existing == tok for existing, _ in all_gstin_candidates):
            all_gstin_candidates.append((tok, match.start()))

    # 3. Client GSTIN hint disambiguation
    client_gstin_hint = (
        hints.client_gstin.strip().upper() if hints and hints.client_gstin else None
    )
    if client_gstin_hint:
        for tok, _ in all_gstin_candidates:
            if tok.upper() == client_gstin_hint:
                buyer_gstin_raw = tok.upper()
                break
        if supplier_gstin_raw and supplier_gstin_raw.upper() == client_gstin_hint:
            supplier_gstin_raw = None

    # Assign remaining candidates using context window, then positional fallback
    for tok, pos in all_gstin_candidates:
        if client_gstin_hint and tok.upper() == client_gstin_hint:
            continue
        if supplier_gstin_raw and tok == supplier_gstin_raw:
            continue
        if buyer_gstin_raw and tok == buyer_gstin_raw:
            continue

        window = text[max(0, pos - 180) : pos].lower()
        last_buyer = max((window.rfind(m) for m in _BUYER_BLOCK_MARKERS), default=-1)
        last_supplier = max((window.rfind(m) for m in _SUPPLIER_BLOCK_MARKERS), default=-1)
        if last_buyer > last_supplier and buyer_gstin_raw is None:
            buyer_gstin_raw = tok
        elif supplier_gstin_raw is None:
            supplier_gstin_raw = tok
        elif buyer_gstin_raw is None:
            buyer_gstin_raw = tok

    # Fallback supplier/buyer names from plain text if table cells were absent
    if supplier_name is None:
        sup_block_match = re.search(
            r"(?:Supplier|Billed\s*From|Vendor|Sold\s*By)[^\n]*\n([^\n]+)",
            text,
            flags=re.IGNORECASE,
        )
        if sup_block_match:
            supplier_name = _clean_text(sup_block_match.group(1))
        else:
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or "tax invoice" in stripped.lower():
                    continue
                if any(
                    k in stripped.lower()
                    for k in ("invoice no", "gstin", "buyer", "billed to", "date")
                ):
                    continue
                supplier_name = stripped
                break

    if buyer_name is None:
        buy_block_match = re.search(
            r"(?:Buyer|Billed\s*To|Bill\s*To|Recipient)[^\n]*\n([^\n]+)",
            text,
            flags=re.IGNORECASE,
        )
        if buy_block_match:
            buyer_name = _clean_text(buy_block_match.group(1))
        elif hints and hints.client_name:
            buyer_name = hints.client_name

    # Validate GSTINs against strict pattern without hiding GSTIN_FORMAT defects
    supplier_gstin = (
        supplier_gstin_raw
        if supplier_gstin_raw and GSTIN_REGEX.fullmatch(supplier_gstin_raw)
        else None
    )
    buyer_gstin = (
        buyer_gstin_raw
        if buyer_gstin_raw and GSTIN_REGEX.fullmatch(buyer_gstin_raw)
        else None
    )

    if supplier_state is None and supplier_gstin:
        supplier_state = supplier_gstin[:2]
    elif supplier_state is None and supplier_gstin_raw and len(supplier_gstin_raw) >= 2:
        prefix = supplier_gstin_raw[:2]
        if is_valid_state_code(prefix):
            supplier_state = prefix

    return {
        "supplier_name": supplier_name,
        "supplier_gstin": supplier_gstin,
        "supplier_gstin_raw": supplier_gstin_raw,
        "supplier_state_code": supplier_state,
        "buyer_name": buyer_name,
        "buyer_gstin": buyer_gstin,
        "buyer_state_code": buyer_state,
    }


def _map_line_columns(header_row: list[str | None]) -> dict[str, int] | None:
    """Identify column indices from a line-item table header row."""
    normalized = [_clean_text(cell).lower() for cell in header_row]
    if not any("desc" in col or "particular" in col or "item" in col for col in normalized):
        return None
    if not any("taxable" in col or "amount" in col or "rate" in col for col in normalized):
        return None

    mapping: dict[str, int] = {}
    for idx, col in enumerate(normalized):
        if col in ("#", "sr", "sr.", "s.no", "sl", "sl.", "no", "line"):
            mapping.setdefault("line_no", idx)
        elif "desc" in col or "particular" in col or "item" in col:
            mapping.setdefault("description", idx)
        elif "hsn" in col or "sac" in col:
            mapping.setdefault("hsn_sac", idx)
        elif col in ("qty", "quantity", "qnty"):
            mapping.setdefault("quantity", idx)
        elif col in ("unit", "uom"):
            mapping.setdefault("unit", idx)
        elif col in ("rate", "unit rate", "price", "unit price"):
            mapping.setdefault("rate", idx)
        elif "taxable" in col:
            mapping.setdefault("taxable_value", idx)
        elif "gst%" in col or "gst %" in col or "gst rate" in col or "tax%" in col:
            mapping.setdefault("gst_rate", idx)
        elif "cgst" in col:
            mapping.setdefault("cgst", idx)
        elif "sgst" in col or "utgst" in col:
            mapping.setdefault("sgst", idx)
        elif "igst" in col:
            mapping.setdefault("igst", idx)
        elif "amount" in col or "total" in col:
            mapping.setdefault("amount", idx)

    if "description" not in mapping or "taxable_value" not in mapping:
        return None
    return mapping


def _extract_lines_from_tables(
    tables: list[list[list[str | None]]],
) -> list[InvoiceLineExtraction]:
    """Parse InvoiceLineExtraction rows from detected pdfplumber tables."""
    lines: list[InvoiceLineExtraction] = []
    for table in tables:
        if len(table) < 2:
            continue
        col_map = _map_line_columns(table[0])
        if col_map is None:
            continue

        for row in table[1:]:
            if not row or all(not _clean_text(cell) for cell in row):
                continue
            desc = _clean_text(row[col_map["description"]])
            if not desc or desc.lower() in ("total", "sub total", "grand total"):
                continue

            taxable = _parse_decimal(row[col_map["taxable_value"]])
            if taxable is None:
                continue

            line_no_raw = (
                _clean_text(row[col_map["line_no"]])
                if "line_no" in col_map
                else str(len(lines) + 1)
            )
            line_no = int(line_no_raw) if line_no_raw.isdigit() else len(lines) + 1

            hsn = _clean_text(row[col_map["hsn_sac"]]) or None if "hsn_sac" in col_map else None
            qty = (
                _parse_decimal(row[col_map["quantity"]], default=Decimal("1.000"))
                if "quantity" in col_map
                else Decimal("1.000")
            )
            unit = _clean_text(row[col_map["unit"]]) or None if "unit" in col_map else None
            rate = (
                _parse_decimal(row[col_map["rate"]], default=Decimal("0.00"))
                if "rate" in col_map
                else Decimal("0.00")
            )
            gst_rate = (
                _parse_decimal(row[col_map["gst_rate"]], default=Decimal("0.00"))
                if "gst_rate" in col_map
                else Decimal("0.00")
            )
            cgst = (
                _parse_decimal(row[col_map["cgst"]], default=Decimal("0.00"))
                if "cgst" in col_map
                else Decimal("0.00")
            )
            sgst = (
                _parse_decimal(row[col_map["sgst"]], default=Decimal("0.00"))
                if "sgst" in col_map
                else Decimal("0.00")
            )
            igst = (
                _parse_decimal(row[col_map["igst"]], default=Decimal("0.00"))
                if "igst" in col_map
                else Decimal("0.00")
            )
            amount = (
                _parse_decimal(row[col_map["amount"]], default=None)
                if "amount" in col_map
                else None
            )
            if amount is None:
                amount = to_money(
                    taxable
                    + (cgst or Decimal("0.00"))
                    + (sgst or Decimal("0.00"))
                    + (igst or Decimal("0.00"))
                )

            lines.append(
                InvoiceLineExtraction(
                    line_no=line_no,
                    description=desc,
                    hsn_sac=hsn,
                    quantity=(qty or Decimal("1.000")).quantize(Decimal("0.001")),
                    unit=unit,
                    rate=to_money(rate or Decimal("0.00")),
                    taxable_value=to_money(taxable),
                    gst_rate=to_money(gst_rate or Decimal("0.00")),
                    cgst=to_money(cgst or Decimal("0.00")),
                    sgst=to_money(sgst or Decimal("0.00")),
                    igst=to_money(igst or Decimal("0.00")),
                    amount=to_money(amount),
                )
            )
    return lines


def _extract_summary_from_tables(
    tables: list[list[list[str | None]]],
) -> dict[str, Decimal]:
    """Extract header tax and total fields from summary key-value tables."""
    summary: dict[str, Decimal] = {}
    label_map = (
        ("taxable_value", ("taxable total", "taxable value", "taxable amount", "sub total")),
        ("cgst", ("cgst", "total cgst")),
        ("sgst", ("sgst", "total sgst", "utgst")),
        ("igst", ("igst", "total igst")),
        ("cess", ("cess",)),
        ("round_off", ("round off", "round-off", "roundoff")),
        ("total_amount", ("grand total", "total amount", "invoice total", "net payable")),
    )

    for table in tables:
        for row in table:
            cells = [_clean_text(cell) for cell in row if _clean_text(cell)]
            if len(cells) < 2:
                continue
            label = cells[0].lower().rstrip(":")
            val = _parse_decimal(cells[-1])
            if val is None:
                continue
            for field_name, aliases in label_map:
                if label in aliases and field_name not in summary:
                    summary[field_name] = val
    return summary


def _extract_amount_from_text(text: str, label_pattern: str) -> Decimal | None:
    """Search plain text for a labeled currency amount."""
    pattern = (
        rf"(?:{label_pattern})\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*"
        r"([\-+]?[0-9,]+(?:\.[0-9]{1,2})?|\([0-9,]+(?:\.[0-9]{1,2})?\))"
    )
    matches = re.findall(pattern, text, flags=re.IGNORECASE)
    for candidate in reversed(matches):
        parsed = _parse_decimal(candidate)
        if parsed is not None:
            return parsed
    return None


class RuleExtractor:
    """Offline rule-based invoice extractor driven by generic labels and table structure."""

    name = "rule"

    def extract(
        self,
        text: str,
        *,
        hints: ExtractionHints | None = None,
    ) -> InvoiceExtraction:
        """Extract InvoiceExtraction fields and per-field confidence from text and tables."""
        confidence: dict[str, Decimal] = {}
        tables = hints.tables if hints else []
        search_chunks = [text]
        for table in tables:
            for row in table:
                for cell in row:
                    if cell:
                        search_chunks.append(cell)
        combined_text = "\n".join(search_chunks)

        # 1. Parties
        parties = _extract_parties(text, hints)
        supplier_name = parties["supplier_name"] or "Unknown Supplier"
        confidence["supplier_name"] = (
            Decimal("0.90") if parties["supplier_name"] else Decimal("0.10")
        )
        confidence["supplier_gstin"] = (
            Decimal("0.95") if parties["supplier_gstin"] else Decimal("0.00")
        )
        confidence["buyer_gstin"] = (
            Decimal("0.95") if parties["buyer_gstin"] else Decimal("0.00")
        )

        # 2. Invoice Number
        inv_num_match = re.search(
            r"(?:Invoice\s*(?:No\.?|Number|#)|Inv\.?\s*No\.?|Bill\s*No\.?|Document\s*No\.?)"
            r"\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9/\-_\s]{0,60}?)"
            rf"(?=\s+(?:{_STOP_LABELS})\b|\n|$)",
            combined_text,
            flags=re.IGNORECASE,
        )
        if inv_num_match:
            invoice_number = _clean_text(inv_num_match.group(1)).rstrip(".,;:")
            confidence["invoice_number"] = Decimal("0.95")
        else:
            invoice_number = "UNKNOWN"
            confidence["invoice_number"] = Decimal("0.10")

        # 3. Invoice Date
        inv_date: date | None = None
        date_match = re.search(
            r"(?:Invoice\s*Date|Inv\.?\s*Date|Dated?)\s*[:\-]?\s*"
            r"([0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}"
            r"|[0-9]{1,2}[-/\s][A-Za-z]{3,9}[-/\s,]+[0-9]{2,4}"
            r"|[0-9]{1,2}[-/][0-9]{1,2}[-/][0-9]{2,4})",
            combined_text,
            flags=re.IGNORECASE,
        )
        if date_match:
            inv_date = _parse_date_str(date_match.group(1))
        if inv_date is not None:
            confidence["invoice_date"] = Decimal("0.95")
        else:
            inv_date = date.today()
            confidence["invoice_date"] = Decimal("0.10")

        # 4. Place of Supply
        pos_code: str | None = None
        pos_match = re.search(
            r"Place\s*of\s*Supply(?:\s*\(POS\))?\s*[:\-]?\s*([A-Za-z0-9\s&()\-]{2,60}?)"
            rf"(?=\s+(?:{_STOP_LABELS})\b|\n|$)",
            combined_text,
            flags=re.IGNORECASE,
        )
        if pos_match:
            pos_raw = _clean_text(pos_match.group(1))
            code_in_parens = re.search(r"\b([0-9]{2})\b", pos_raw)
            if code_in_parens and is_valid_state_code(code_in_parens.group(1)):
                pos_code = code_in_parens.group(1)
            else:
                try:
                    pos_code = resolve_state_code(re.sub(r"\([^)]*\)", "", pos_raw))
                except ValueError:
                    pos_code = None
        confidence["place_of_supply_code"] = (
            Decimal("0.95") if pos_code else Decimal("0.00")
        )

        # 5. Reverse Charge
        reverse_charge = False
        rcm_match = re.search(
            r"Reverse\s*Charge(?:\s*\(RCM\))?\s*[:\-]?\s*(Yes|No|True|False|Y|N)\b",
            combined_text,
            flags=re.IGNORECASE,
        )
        if rcm_match:
            reverse_charge = rcm_match.group(1).strip().lower() in ("yes", "true", "y")

        # 6. Line items and summary totals
        lines = _extract_lines_from_tables(tables)
        summary = _extract_summary_from_tables(tables)

        taxable_value = summary.get("taxable_value")
        if taxable_value is None:
            taxable_value = _extract_amount_from_text(
                text,
                r"Taxable\s*(?:Total|Value|Amount)|Sub\s*Total",
            )
        if taxable_value is None and lines:
            taxable_value = to_money(sum((ln.taxable_value for ln in lines), Decimal("0.00")))
        if taxable_value is None:
            taxable_value = Decimal("0.00")
            confidence["taxable_value"] = Decimal("0.10")
        else:
            confidence["taxable_value"] = Decimal("0.95")

        cgst = summary.get("cgst")
        if cgst is None:
            cgst = _extract_amount_from_text(text, r"Total\s*CGST|CGST")
        if cgst is None:
            cgst = to_money(sum((ln.cgst for ln in lines), Decimal("0.00")))

        sgst = summary.get("sgst")
        if sgst is None:
            sgst = _extract_amount_from_text(text, r"Total\s*SGST|SGST|UTGST")
        if sgst is None:
            sgst = to_money(sum((ln.sgst for ln in lines), Decimal("0.00")))

        igst = summary.get("igst")
        if igst is None:
            igst = _extract_amount_from_text(text, r"Total\s*IGST|IGST")
        if igst is None:
            igst = to_money(sum((ln.igst for ln in lines), Decimal("0.00")))

        cess = summary.get("cess")
        if cess is None:
            cess = _extract_amount_from_text(text, r"\bCess\b") or Decimal("0.00")

        round_off = summary.get("round_off")
        if round_off is None:
            round_off = _extract_amount_from_text(text, r"Round(?:\s*|-)?Off") or Decimal("0.00")

        total_amount = summary.get("total_amount")
        if total_amount is None:
            total_amount = _extract_amount_from_text(
                text,
                r"Grand\s*Total|Invoice\s*Total|Total\s*Invoice\s*Value|Net\s*Payable|Total\s*Amount",
            )
        if total_amount is None:
            total_amount = to_money(taxable_value + cgst + sgst + igst + cess + round_off)
            confidence["total_amount"] = Decimal("0.50")
        else:
            confidence["total_amount"] = Decimal("0.95")

        return InvoiceExtraction(
            supplier_name=supplier_name,
            supplier_gstin=parties["supplier_gstin"],
            supplier_state_code=parties["supplier_state_code"],
            buyer_name=parties["buyer_name"],
            buyer_gstin=parties["buyer_gstin"],
            invoice_number=invoice_number,
            invoice_date=inv_date,
            place_of_supply_code=pos_code,
            reverse_charge=reverse_charge,
            taxable_value=to_money(taxable_value),
            cgst=to_money(cgst),
            sgst=to_money(sgst),
            igst=to_money(igst),
            cess=to_money(cess),
            round_off=to_money(round_off),
            total_amount=to_money(total_amount),
            lines=lines,
            field_confidence=confidence,
        )
