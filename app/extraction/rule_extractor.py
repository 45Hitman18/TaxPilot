"""Offline rule-based invoice extractor resilient to both PDF text and OCR damage."""

import logging
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.extraction.base import ExtractionHints
from app.gst.gstin import GSTIN_REGEX
from app.gst.money import parse_amount_in_words, to_money
from app.gst.state_codes import is_valid_state_code, resolve_state_code
from app.schemas.extraction import (
    FieldConfidenceEntry,
    InvoiceExtraction,
    InvoiceLineExtraction,
)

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
    r"Billed\s*To|Billed\s*From|GSTIN(?:/UIN)?"
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d/%b/%Y",
    "%d.%b.%Y",
    "%d-%B-%Y",
    "%d %B %Y",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%d-%b-%y",
    "%d %b %y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%d.%m.%y",
)

_LABEL_ALIASES: dict[str, tuple[str, ...]] = {
    "invoice_number": (
        "invoiceno",
        "invoicenumber",
        "invno",
        "billno",
        "documentno",
        "docno",
    ),
    "invoice_date": ("invoicedate", "invdate", "dated", "billdate", "date"),
    "place_of_supply": ("placeofsupply", "pos", "supplyplace"),
    "reverse_charge": ("reversecharge", "rcm", "taxpayableonreversecharge"),
    "taxable_value": (
        "taxabletotal",
        "taxablevalue",
        "taxableamount",
        "subtotal",
        "totaltaxablevalue",
    ),
    "cgst": ("cgst", "totalcgst", "cgstamount"),
    "sgst": ("sgst", "totalsgst", "sgstamount", "utgst", "totalutgst"),
    "igst": ("igst", "totaligst", "igstamount"),
    "cess": ("cess", "totalcess"),
    "round_off": ("roundoff", "roundingoff", "roundoffamt"),
    "total_amount": (
        "grandtotal",
        "totalamount",
        "invoicetotal",
        "totalinvoicevalue",
        "invoicevalue",
        "netamount",
        "nettotal",
        "netpayable",
        "totalpayable",
        "billamount",
        "total",
    ),
}

_GENERIC_TOTAL_ALIASES = frozenset({"total"})
_UNIT_PAREN_RE = re.compile(
    r"\(\s*(?:rs\.?|inr|₹|usd|%|percent|in\s+rs\.?|amount)[^)]*\)",
    flags=re.IGNORECASE,
)
_TRAILING_CURRENCY_WORD_RE = re.compile(r"\b(?:rs\.?|inr)\b|₹", flags=re.IGNORECASE)

_DIGIT_POS_MAP = {"O": "0", "o": "0", "I": "1", "i": "1", "l": "1", "S": "5", "s": "5", "B": "8"}
_ALPHA_POS_MAP = {"0": "O", "1": "I", "5": "S", "8": "B"}
_DIGIT_POSITIONS = {0, 1, 7, 8, 9, 10}
_ALPHA_POSITIONS = {2, 3, 4, 5, 6, 11}


def _clean_text(value: str | None) -> str:
    """Collapse internal whitespace and newlines into single spaces."""
    if not value:
        return ""
    return " ".join(value.split()).strip()


def _edit_distance(a: str, b: str) -> int:
    """Compute Levenshtein edit distance between two short strings."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _normalize_label_strict(raw: str) -> str:
    """Normalize a label to lowercase alphanumeric, stripping rate and currency suffixes."""
    cleaned = re.sub(r"@\s*[0-9]+(?:\.[0-9]+)?\s*%?", "", raw)
    cleaned = _UNIT_PAREN_RE.sub("", cleaned)
    cleaned = re.sub(r"\([^)]*%[^)]*\)", "", cleaned)
    cleaned = _TRAILING_CURRENCY_WORD_RE.sub("", cleaned)
    return re.sub(r"[^a-z0-9]", "", cleaned.lower())


def _normalize_label_ocr(raw: str) -> str:
    """Normalize a label and resolve common OCR letter-digit/symbol lookalikes."""
    cleaned = _UNIT_PAREN_RE.sub("", raw)
    pre = (
        cleaned.replace("$", "s")
        .replace("|", "i")
        .replace("(", "c")
        .replace("[", "c")
    )
    strict = _normalize_label_strict(pre)
    return strict.translate(str.maketrans({"1": "l", "0": "o"}))


_ALL_EXACT_ALIASES: dict[str, str] = {
    alias: field_name
    for field_name, aliases in _LABEL_ALIASES.items()
    for alias in aliases
}

_SHORT_TAX_PREFIX_CLASSES: dict[str, tuple[str, ...]] = {
    "cgst": ("c", "o", "q", "g"),
    "sgst": ("s", "5"),
    "igst": ("i", "l", "1", "t"),
    "utgst": ("u", "v"),
    "cess": ("c",),
}


def _tax_initial_compatible(norm: str, alias: str) -> bool:
    """Prevent short 4-char GST tax codes from cross-matching via edit-distance 1."""
    allowed = _SHORT_TAX_PREFIX_CLASSES.get(alias)
    if allowed is None or not norm:
        return True
    if alias == "cess":
        # Avoid confusing 'cgst'/'igst'/'sgst' (ending in gst) with 'cess'
        return norm.startswith("c") and not norm.endswith("gst")
    return norm[0] in allowed


def _fuzzy_match_label(raw_label: str, aliases: tuple[str, ...]) -> str | None:
    """Return 'exact', 'fuzzy', or None if raw_label matches one of the aliases."""
    strict = _normalize_label_strict(raw_label)
    if not strict:
        return None
    if strict in aliases:
        return "exact"

    ocr_norm = _normalize_label_ocr(raw_label)
    if ocr_norm in aliases:
        return "fuzzy"

    # Never fuzzy-match a string that is already an exact alias of another field (e.g. sgst vs igst)
    if strict in _ALL_EXACT_ALIASES or ocr_norm in _ALL_EXACT_ALIASES:
        return None

    if len(ocr_norm) < 3:
        return None

    for alias in aliases:
        if not _tax_initial_compatible(ocr_norm, alias):
            continue
        max_dist = 1 if len(alias) <= 7 else 2
        if len(ocr_norm) == 3 and alias.endswith("gst"):
            # e.g. '| gst' -> 'gst' cannot infer i/c/s safely unless prefix symbol survived;
            # '| gst' after translation is already 'igst' (len 4).
            continue
        if (
            abs(len(ocr_norm) - len(alias)) <= max_dist
            and _edit_distance(ocr_norm, alias) <= max_dist
        ):
            return "fuzzy"
    return None


def _strip_ocr_edge_noise(line: str) -> str:
    """Trim isolated OCR box-border noise at line ends while preserving valid endings."""
    cleaned = line.strip()
    for _ in range(2):
        cleaned = re.sub(r"[\s|\]\[{}!;:`~'\"]+$", "", cleaned)
        # Drop single isolated right-margin pipe artifact (e.g. '29) i', '451927.00 q', '0064 1')
        cleaned = re.sub(r"(?<=[0-9)])\s+[A-Za-z0-9|!\]\[{}();:~]$", "", cleaned)
    return cleaned


def _clean_numeric_token(raw: str) -> str:
    """Strip currency markers and repair OCR spacing/comma/O-l artefacts in a number."""
    cleaned = raw.strip().strip("|;'\"")
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()

    cleaned = re.sub(r"(?:INR|RS\.?|₹)", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = cleaned.replace("§", "5")
    # Fix OCR letter substitutions in numeric tokens before inspecting decimal/space patterns
    cleaned = cleaned.translate(str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1"}))

    # Strip trailing stray comma/dot punctuation after decimals
    cleaned = cleaned.rstrip(",.;:")

    # Recover dropped decimal point before 2 paise digits (e.g. '42704 55' -> '42704.55')
    if "." not in cleaned and re.fullmatch(r"[\-+]?[0-9,]+\s+[0-9]{2}", cleaned):
        head, cents = cleaned.rsplit(None, 1)
        cleaned = f"{head}.{cents}"

    cleaned = re.sub(r"\s+", "", cleaned)

    # Handle European/OCR comma decimal separator when no dot exists and 2 decimal digits end it
    if "." not in cleaned and re.fullmatch(r"[\-+]?[0-9]+,[0-9]{2}", cleaned):
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")

    if negative and not cleaned.startswith("-"):
        cleaned = f"-{cleaned}"
    return cleaned


def _parse_decimal(raw: str | None, *, default: Decimal | None = None) -> Decimal | None:
    """Parse an Indian/OCR-artefact numeric string into a finite Decimal."""
    if not raw:
        return default
    cleaned = _clean_numeric_token(raw)
    if not cleaned:
        return default
    try:
        parsed = Decimal(cleaned)
    except InvalidOperation:
        return default
    if not parsed.is_finite():
        return default
    return parsed


def _parse_date_str(raw: str) -> date | None:
    """Parse common Indian and ISO invoice date representations including OCR digit noise."""
    cleaned = _clean_text(raw).rstrip(",.;:|")
    # Fix OCR O/I/l inside purely numeric date segments (preserving 3-letter month names)
    parts = re.split(r"([-/. ])", cleaned)
    fixed_parts: list[str] = []
    for part in parts:
        if any(ch.isdigit() for ch in part):
            fixed_parts.append(
                part.translate(str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1"}))
            )
        else:
            fixed_parts.append(part)
    normalized = "".join(fixed_parts)

    for candidate in (cleaned, normalized):
        for fmt in _DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def _cleanup_gstin_by_position(raw_token: str) -> tuple[str | None, str | None]:
    """Apply strictly positional OCR character cleanup to a 15-char GSTIN candidate.

    Returns (valid_gstin_or_None, ocr_corrected_from_or_None).
    Never alters position 15 (the checksum character).
    """
    token = raw_token.strip().strip("|.,;:")
    if GSTIN_REGEX.fullmatch(token):
        return token, None

    if len(token) != 15:
        return None, None

    chars = list(token)
    for idx, ch in enumerate(chars):
        if idx in _DIGIT_POSITIONS and ch in _DIGIT_POS_MAP:
            chars[idx] = _DIGIT_POS_MAP[ch]
        elif idx in _ALPHA_POSITIONS and ch in _ALPHA_POS_MAP:
            chars[idx] = _ALPHA_POS_MAP[ch]
        elif idx == 13 and ch in ("2", "z"):
            chars[idx] = "Z"

    candidate = "".join(chars)
    if GSTIN_REGEX.fullmatch(candidate):
        corrected_from = token if candidate != token else None
        return candidate, corrected_from
    return None, None


def _compute_confidence(
    *,
    ocr_confidence: Decimal | None,
    label_match: str,
    format_valid: bool,
    ocr_corrected: bool = False,
) -> Decimal:
    """Combine OCR word confidence, label exactness, and format validity into [0.00, 1.00]."""
    if label_match == "missing":
        return Decimal("0.00")

    label_weights = {
        "exact": Decimal("1.00"),
        "fuzzy": Decimal("0.85"),
        "fallback": Decimal("0.65"),
    }
    label_factor = label_weights.get(label_match, Decimal("0.50"))
    format_factor = Decimal("1.00") if format_valid else Decimal("0.30")

    if ocr_confidence is not None:
        ocr_factor = max(Decimal("0.45"), min(Decimal("1.00"), ocr_confidence / Decimal("100")))
    else:
        ocr_factor = Decimal("1.00")

    score = label_factor * format_factor * ocr_factor
    if ocr_corrected:
        score -= Decimal("0.12")

    score = max(Decimal("0.00"), min(Decimal("1.00"), score))
    return score.quantize(Decimal("0.01"))


def _classify_party_block(text_block: str) -> str | None:
    """Return 'buyer', 'supplier', 'ship_to', or None based on block header keywords."""
    lowered = text_block.lower().strip()
    if lowered.startswith("ship to") or lowered.startswith("shipped to"):
        return "ship_to"
    buyer_hits = [lowered.find(m) for m in _BUYER_BLOCK_MARKERS if lowered.find(m) != -1]
    supplier_hits = [lowered.find(m) for m in _SUPPLIER_BLOCK_MARKERS if lowered.find(m) != -1]
    if buyer_hits and not supplier_hits:
        return "buyer"
    if supplier_hits and not buyer_hits:
        return "supplier"
    if buyer_hits and supplier_hits:
        return "buyer" if min(buyer_hits) < min(supplier_hits) else "supplier"
    return None


_PARTY_TRAILING_METADATA_RE = re.compile(
    r"\s+(?:[il1]?nvoice\s*(?:date|no\.?|number)|dated?|place\s*of\s*supply|"
    r"reverse\s*charge|gst[il1]n(?:/u[il1]n)?|state(?:\s*code)?)\s*[:\-].*$",
    flags=re.IGNORECASE,
)


def _clean_party_name(raw: str | None) -> str | None:
    """Strip OCR box-border artifacts and trailing right-column invoice metadata."""
    if not raw:
        return None
    cleaned = _PARTY_TRAILING_METADATA_RE.sub("", raw).strip(" \t|;:,-_[]{}()~‘’“”'\"")
    cleaned = re.sub(r"^(?:[1Il|\]\[}{.,;:'\"‘’“”]\s+)+(?=[A-Za-z])", "", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned or None


def _split_two_column_party_line(
    line: str,
    *,
    client_name: str | None,
) -> tuple[str | None, str | None]:
    """Split a merged two-column OCR party line into (supplier_name, buyer_name)."""
    cleaned = _clean_party_name(line)
    if not cleaned:
        return None, None
    if client_name:
        target = client_name.strip()
        idx = cleaned.lower().find(target.lower())
        if idx > 2:
            left = _clean_party_name(cleaned[:idx])
            right = _clean_party_name(cleaned[idx:])
            if left and right:
                return left, right
        elif idx == 0 and len(cleaned) > len(target) + 2:
            left = _clean_party_name(cleaned[: len(target)])
            right = _clean_party_name(cleaned[len(target) :])
            if left and right:
                return right, left
    return cleaned, None


def _looks_like_gstin_or_non_name(line: str) -> bool:
    """Return True if a line is a GSTIN token, label, or non-party metadata."""
    cleaned = line.strip(" |;:-")
    if not cleaned or len(cleaned) < 3:
        return True
    lower = cleaned.lower()
    if re.fullmatch(r"[A-Za-z0-9]{13,17}", cleaned) and any(ch.isdigit() for ch in cleaned):
        return True
    if re.match(r"^[0-9]{2}[A-Za-z]{4,5}[0-9]{4}[A-Za-z0-9]{3,5}\b", cleaned):
        return True
    if any(
        tok in lower
        for tok in (
            "gstin",
            "tax invoice",
            "original for",
            "duplicate for",
            "invoice no",
            "inv. no",
            "dated",
            "place of supply",
            "reverse charge",
            "hsn/sac",
            "sl.",
            "sr.",
        )
    ):
        return True
    if lower.startswith(("state", "pan", "date", "phone", "tel", "email", "web")):
        return True
    return False


def _extract_block_party_details(block_text: str) -> tuple[str | None, str | None, str | None]:
    """Extract (party_name, gstin_candidate, state_code) from a single party block."""
    lines = [line.strip() for line in block_text.splitlines() if line.strip()]
    party_name: str | None = None
    gstin_candidate: str | None = None
    state_code: str | None = None

    for idx, line in enumerate(lines):
        lower = line.lower()
        if idx == 0 and any(m in lower for m in _BUYER_BLOCK_MARKERS + _SUPPLIER_BLOCK_MARKERS):
            after_colon = line.split(":", 1)[1].strip() if ":" in line else ""
            if after_colon and not _looks_like_gstin_or_non_name(after_colon):
                party_name = after_colon
            elif idx + 1 < len(lines) and not _looks_like_gstin_or_non_name(lines[idx + 1]):
                party_name = lines[idx + 1]

        gstin_match = re.search(
            r"GST[Il1]N(?:/U[Il1]N)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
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
            if _looks_like_gstin_or_non_name(line):
                continue
            if any(m in lower for m in _BUYER_BLOCK_MARKERS + _SUPPLIER_BLOCK_MARKERS):
                continue
            party_name = line
            break

    return party_name, gstin_candidate, state_code


def _extract_parties(
    text: str,
    hints: ExtractionHints | None,
) -> dict[str, object]:
    """Identify supplier/buyer names and GSTINs using spatial blocks, tables, and text."""
    supplier_name: str | None = None
    supplier_gstin_raw: str | None = None
    supplier_state: str | None = None
    buyer_name: str | None = None
    buyer_gstin_raw: str | None = None
    buyer_state: str | None = None
    sup_label_match = "missing"
    buy_label_match = "missing"

    client_gstin_hint = (
        hints.client_gstin.strip().upper() if hints and hints.client_gstin else None
    )

    candidate_blocks: list[str] = []
    if hints and hints.header_blocks:
        candidate_blocks.extend(hints.header_blocks)
    if hints and hints.tables:
        for table in hints.tables:
            for row in table:
                for cell in row:
                    if cell and len(cell.strip()) >= 5:
                        candidate_blocks.append(cell)

    for block in candidate_blocks:
        role = _classify_party_block(block)
        if role == "ship_to":
            continue
        name, gstin_tok, st_code = _extract_block_party_details(block)
        cleaned_gstin, _ = _cleanup_gstin_by_position(gstin_tok) if gstin_tok else (None, None)

        if role is None and gstin_tok:
            # Unmarked party block whose GSTIN differs from client is treated as supplier block
            if client_gstin_hint and (
                gstin_tok.upper() == client_gstin_hint or cleaned_gstin == client_gstin_hint
            ):
                role = "buyer"
            else:
                role = "supplier"

        if role == "supplier":
            if gstin_tok and not supplier_gstin_raw:
                supplier_name = name or supplier_name
                supplier_gstin_raw = gstin_tok
                sup_label_match = "exact"
            elif supplier_name is None and name:
                supplier_name = name
            supplier_state = supplier_state or st_code
        elif role == "buyer":
            if gstin_tok and not buyer_gstin_raw:
                buyer_name = name or buyer_name
                buyer_gstin_raw = gstin_tok
                buy_label_match = "exact"
            elif buyer_name is None and name:
                buyer_name = name
            buyer_state = buyer_state or st_code

    explicit_sup = re.search(
        r"(?:Supplier|Vendor|Seller|Billed\s*From)\s*GST[Il1]N(?:/U[Il1]N)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    )
    if explicit_sup and not supplier_gstin_raw:
        supplier_gstin_raw = explicit_sup.group(1).strip()
        sup_label_match = "exact" if "gstin" in explicit_sup.group(0).lower() else "fuzzy"

    explicit_buy = re.search(
        r"(?:Buyer|Customer|Recipient|Bill(?:ed)?\s*To)\s*GST[Il1]N(?:/U[Il1]N)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    )
    if explicit_buy and not buyer_gstin_raw:
        buyer_gstin_raw = explicit_buy.group(1).strip()
        buy_label_match = "exact" if "gstin" in explicit_buy.group(0).lower() else "fuzzy"

    all_gstin_candidates: list[tuple[str, int, str]] = []
    for match in re.finditer(
        r"GST[Il1]N(?:/U[Il1]N)?\s*[:\-]?\s*([A-Za-z0-9]{10,20})",
        text,
        flags=re.IGNORECASE,
    ):
        lbl_quality = "exact" if "gstin" in match.group(0).lower() else "fuzzy"
        all_gstin_candidates.append((match.group(1).strip(), match.start(), lbl_quality))

    gstin_inline_re = re.compile(
        r"\b([0-9OIlSB]{2}[A-Z0158]{5}[0-9OIlSB]{4}[A-Z0158][1-9A-Z][Z2][0-9A-Z])\b"
    )
    for match in gstin_inline_re.finditer(text):
        tok = match.group(1)
        if not any(existing == tok for existing, _, _ in all_gstin_candidates):
            all_gstin_candidates.append((tok, match.start(), "fallback"))

    client_gstin_hint = (
        hints.client_gstin.strip().upper() if hints and hints.client_gstin else None
    )
    if client_gstin_hint:
        for tok, _, lbl_q in all_gstin_candidates:
            cleaned_tok, _ = _cleanup_gstin_by_position(tok)
            if tok.upper() == client_gstin_hint or cleaned_tok == client_gstin_hint:
                buyer_gstin_raw = tok
                buy_label_match = lbl_q
                break
        if supplier_gstin_raw:
            sup_cleaned, _ = _cleanup_gstin_by_position(supplier_gstin_raw)
            if (
                supplier_gstin_raw.upper() == client_gstin_hint
                or sup_cleaned == client_gstin_hint
            ):
                supplier_gstin_raw = None
                sup_label_match = "missing"

    for tok, pos, lbl_q in all_gstin_candidates:
        cleaned_tok, _ = _cleanup_gstin_by_position(tok)
        if client_gstin_hint and (
            tok.upper() == client_gstin_hint or cleaned_tok == client_gstin_hint
        ):
            continue
        if supplier_gstin_raw and tok == supplier_gstin_raw:
            continue
        if buyer_gstin_raw and tok == buyer_gstin_raw:
            continue

        window = text[max(0, pos - 200) : pos].lower()
        last_buyer = max((window.rfind(m) for m in _BUYER_BLOCK_MARKERS), default=-1)
        last_supplier = max((window.rfind(m) for m in _SUPPLIER_BLOCK_MARKERS), default=-1)
        if last_buyer > last_supplier and buyer_gstin_raw is None:
            buyer_gstin_raw = tok
            buy_label_match = lbl_q
        elif supplier_gstin_raw is None:
            supplier_gstin_raw = tok
            sup_label_match = lbl_q
        elif buyer_gstin_raw is None:
            buyer_gstin_raw = tok
            buy_label_match = lbl_q

    if supplier_name is None:
        sup_block_match = re.search(
            r"(?:Supplier|Billed\s*From|Vendor|Sold\s*By)(?!\s*GST[Il1]N)[^\n]*\n+\s*([^\n]+)",
            text,
            flags=re.IGNORECASE,
        )
        if sup_block_match:
            cand_line = sup_block_match.group(1)
            if not _looks_like_gstin_or_non_name(cand_line):
                left, right = _split_two_column_party_line(
                    cand_line,
                    client_name=hints.client_name if hints else None,
                )
                supplier_name = left
                if buyer_name is None and right:
                    buyer_name = right
        if supplier_name is None:
            for line in text.splitlines():
                stripped = _clean_party_name(line) or ""
                if _looks_like_gstin_or_non_name(stripped):
                    continue
                if any(
                    k in stripped.lower()
                    for k in ("buyer", "billed to", "bill to", "recipient")
                ):
                    continue
                supplier_name = stripped
                break

    if buyer_name is None:
        buy_block_match = re.search(
            r"(?:Buyer|Billed\s*To|Bill\s*To|Recipient)(?!\s*GST[Il1]N)[^\n]*\n+\s*([^\n]+)",
            text,
            flags=re.IGNORECASE,
        )
        if buy_block_match:
            cand_line = buy_block_match.group(1)
            if not _looks_like_gstin_or_non_name(cand_line):
                left, right = _split_two_column_party_line(
                    cand_line,
                    client_name=hints.client_name if hints else None,
                )
                buyer_name = right or left
        if buyer_name is None and hints and hints.client_name:
            buyer_name = hints.client_name

    supplier_name = _clean_party_name(supplier_name)
    buyer_name = _clean_party_name(buyer_name)

    supplier_gstin: str | None = None
    supplier_corrected_from: str | None = None
    if supplier_gstin_raw:
        supplier_gstin, supplier_corrected_from = _cleanup_gstin_by_position(supplier_gstin_raw)

    buyer_gstin: str | None = None
    buyer_corrected_from: str | None = None
    if buyer_gstin_raw:
        buyer_gstin, buyer_corrected_from = _cleanup_gstin_by_position(buyer_gstin_raw)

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
        "supplier_corrected_from": supplier_corrected_from,
        "supplier_label_match": sup_label_match,
        "supplier_state_code": supplier_state,
        "buyer_name": buyer_name,
        "buyer_gstin": buyer_gstin,
        "buyer_corrected_from": buyer_corrected_from,
        "buyer_label_match": buy_label_match,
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


def _extract_lines_from_ocr_text(text: str) -> list[InvoiceLineExtraction]:
    """Parse OCR line-item rows by HSN/SAC + Qty + trailing numeric column patterns."""
    lines: list[InvoiceLineExtraction] = []
    # Anchor cleanly on: desc + HSN (4-8 digits) + qty (3 dec or int) + optional unit + numeric tail
    tail_anchor_re = re.compile(
        r"^(?P<head>.+?)\s+"
        r"(?P<hsn>[0-9$SOIl]{4,8})\s*[|.,:;'\"]*\s+"
        r"(?P<qty>[0-9OIl]+(?:[.,][0-9OIl]{1,3})?)\s*[|.,:;'\"]*\s*"
        r"(?:(?P<unit>[A-Za-z]{2,6})\b[|.,:;'\"]*\s+)?"
        r"(?P<nums>.+?)\s*$"
    )
    prefix_no_re = re.compile(r"^(?P<line_no>[0-9]{1,2})[.)]?\s+(?P<desc>.+)$")
    # Require at least one digit so standalone punctuation like ',' never counts as a token
    num_tok_re = re.compile(r"[0-9OIl§][0-9OIl,]*(?:\.[0-9OIl]{1,2})?")

    for raw_line in text.splitlines():
        cleaned_line = re.sub(r"^[\s\\|()\[\]{}'.,~]+", "", raw_line)
        cleaned_line = _strip_ocr_edge_noise(cleaned_line)
        if not cleaned_line:
            continue
        lowered = cleaned_line.lower()
        if any(
            stop in lowered
            for stop in ("taxable total", "grand total", "amount in words", "authorised signatory")
        ):
            break

        cleaned_for_match = re.sub(r"[\\|\]\)\}_;—]+", " ", cleaned_line)
        cleaned_for_match = re.sub(r"(?<=\d)/", " ", cleaned_for_match)
        match = tail_anchor_re.match(cleaned_for_match)
        if not match:
            continue

        tail_clean = match.group("nums").replace("§", "5")
        raw_tokens = num_tok_re.findall(tail_clean)
        # Only parse clean 4-column, 6-column (omitted 0.00 IGST), or 7-column GST numeric tails
        if len(raw_tokens) not in (4, 6, 7):
            continue

        # Normalize comma decimals inside OCR tokens (e.g. '2180,25' -> '2180.25')
        parsed_nums = [_parse_decimal(tok.rstrip(",.")) for tok in raw_tokens]
        if any(val is None for val in parsed_nums):
            continue
        vals: list[Decimal] = [v for v in parsed_nums if v is not None]

        if len(vals) == 7:
            rate, taxable, gst_rate, cgst, sgst, igst, amount = vals
        elif len(vals) == 6:
            rate, taxable, gst_rate, cgst, sgst, amount = vals
            igst = Decimal("0.00")
        else:
            rate, taxable, gst_rate, amount = vals
            cgst = sgst = igst = Decimal("0.00")

        if (
            taxable < Decimal("0.00")
            or amount < Decimal("0.00")
            or gst_rate < Decimal("0.00")
            or gst_rate > Decimal("100.00")
        ):
            continue

        qty_raw = match.group("qty").strip(".,")
        if re.fullmatch(r"[0-9OIl]+,[0-9OIl]{3}", qty_raw):
            qty_raw = qty_raw.replace(",", ".")
        qty = _parse_decimal(qty_raw, default=Decimal("1.000")) or Decimal("1.000")

        head = _clean_text(match.group("head"))
        line_no = len(lines) + 1
        desc = head
        m_prefix = prefix_no_re.match(head)
        if m_prefix:
            line_no = int(m_prefix.group("line_no"))
            desc = _clean_text(m_prefix.group("desc"))
        if not desc:
            continue

        lines.append(
            InvoiceLineExtraction(
                line_no=line_no,
                description=desc,
                hsn_sac=match.group("hsn"),
                quantity=qty.quantize(Decimal("0.001")),
                unit=match.group("unit"),
                rate=to_money(rate),
                taxable_value=to_money(taxable),
                gst_rate=to_money(gst_rate),
                cgst=to_money(cgst),
                sgst=to_money(sgst),
                igst=to_money(igst),
                amount=to_money(amount),
            )
        )
    return lines


def _label_specificity(raw_label: str, field_name: str) -> int:
    """Return specificity tier (2=specific alias, 1=generic alias like 'total') for ranking."""
    strict = _normalize_label_strict(raw_label)
    ocr_norm = _normalize_label_ocr(raw_label)
    if strict in _GENERIC_TOTAL_ALIASES or ocr_norm in _GENERIC_TOTAL_ALIASES:
        return 1
    if field_name in _LABEL_ALIASES:
        return 2
    return 1


def _extract_summary_candidates_from_tables(
    tables: list[list[list[str | None]]],
    field_name: str,
) -> list[tuple[int, int, int, Decimal, str]]:
    """Collect (specificity, exactness, order_idx, val, match_kind) from tables."""
    aliases = _LABEL_ALIASES[field_name]
    hits: list[tuple[int, int, int, Decimal, str]] = []
    order_idx = 0
    for table in tables:
        for row in table:
            order_idx += 1
            cells = [_clean_text(cell) for cell in row if _clean_text(cell)]
            if len(cells) < 2:
                continue
            val = _parse_decimal(cells[-1])
            if val is None:
                continue
            match_kind = _fuzzy_match_label(cells[0], aliases)
            if match_kind is None:
                continue
            spec = _label_specificity(cells[0], field_name)
            exact_tier = 2 if match_kind == "exact" else 1
            hits.append((spec, exact_tier, order_idx, val, match_kind))
    return hits


def _extract_summary_from_tables(
    tables: list[list[list[str | None]]],
) -> dict[str, tuple[Decimal, str]]:
    """Extract header tax and total fields from summary key-value tables."""
    summary: dict[str, tuple[Decimal, str]] = {}
    summary_fields = (
        "taxable_value",
        "cgst",
        "sgst",
        "igst",
        "cess",
        "round_off",
        "total_amount",
    )
    for field_name in summary_fields:
        hits = _extract_summary_candidates_from_tables(tables, field_name)
        if hits:
            best = max(hits, key=lambda h: (h[0], h[1], h[2]))
            summary[field_name] = (best[3], best[4])
    return summary


def _extract_labeled_amount_candidates_fuzzy(
    text: str,
    field_name: str,
) -> list[tuple[int, int, int, Decimal, str]]:
    """Collect (specificity, exactness, line_idx, val, match_kind) for a monetary field."""
    aliases = _LABEL_ALIASES[field_name]
    # Matches labels with inline currency, unit suffix '(Rs.)', or ':'/'-' separators
    num_pat = r"[\-+]?\s*[0-9OIl§,\s]+(?:\s*\.\s*[0-9OIl\s]{1,2})?|\([0-9OIl§,\s.]+\)"
    tail_curr_re = re.compile(
        rf"^(?P<prefix>.*?)\s*(?:INR|Rs\.?|₹)\s*(?P<val>{num_pat})\s*[|,.;]*$",
        flags=re.IGNORECASE,
    )
    suffix_amount_re = re.compile(
        rf"^(?P<prefix>.*?(?:\(\s*(?:rs\.?|inr|₹|in\s+rs\.?|amount)\s*\)|:|\s+-\s+))\s*"
        rf"(?:INR|Rs\.?|₹)?\s*(?P<val>{num_pat})\s*[|,.;]*$",
        flags=re.IGNORECASE,
    )
    bare_space_amount_re = re.compile(
        rf"^(?P<prefix>[A-Za-z][A-Za-z0-9\s@%().₹$|\-]{{1,45}}?)\s+(?P<val>{num_pat})\s*[|,.;]*$",
        flags=re.IGNORECASE,
    )

    def _match_prefix_label(raw_prefix: str) -> tuple[str, int] | None:
        cleaned = re.split(
            r"(?:Amount\s+(?:Chargeable\s*\(in\s*words\)|in\s*words)\s*:?|\bOnly\b)",
            raw_prefix,
            flags=re.IGNORECASE,
        )[-1]
        cleaned = _UNIT_PAREN_RE.sub(" ", cleaned)
        cleaned = re.sub(r"\b(?:rs\.?|inr)\b|₹", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"[^A-Za-z0-9@%$|(\[\s]+", " ", cleaned).strip()
        if not cleaned:
            return None
        words = cleaned.split()
        # Try 3-, 2-, and 1-word windows so 'Total Invoice Value' matches before 'Value'
        for word_count in (3, 2, 1):
            if len(words) >= word_count:
                candidate = " ".join(words[-word_count:])
                kind = _fuzzy_match_label(candidate, aliases)
                if kind is not None:
                    return kind, _label_specificity(candidate, field_name)
        return None

    hits: list[tuple[int, int, int, Decimal, str]] = []
    for line_idx, raw_line in enumerate(text.splitlines(), start=1):
        line_stripped = _strip_ocr_edge_noise(raw_line)
        if not line_stripped:
            continue

        # Pass 1: explicit currency before value or currency-unit/colon suffix after label
        matched_line = False
        for pattern in (tail_curr_re, suffix_amount_re):
            m_curr = pattern.match(line_stripped)
            if not m_curr:
                continue
            lbl_info = _match_prefix_label(m_curr.group("prefix"))
            if lbl_info is not None:
                match_kind, spec = lbl_info
                parsed = _parse_decimal(m_curr.group("val"))
                if parsed is not None:
                    exact_tier = 2 if match_kind == "exact" else 1
                    hits.append((spec, exact_tier, line_idx, parsed, match_kind))
                    matched_line = True
                    break
        if matched_line:
            continue

        # Pass 2: multi-column segments with colon/dash or space-separated summary row
        for segment in re.split(r"\s{3,}|\|", line_stripped):
            seg = segment.strip()
            if not seg:
                continue
            for seg_pat in (suffix_amount_re, bare_space_amount_re):
                m = seg_pat.match(seg)
                if not m:
                    continue
                lbl_info = _match_prefix_label(m.group("prefix"))
                if lbl_info is None:
                    continue
                match_kind, spec = lbl_info
                # Avoid matching accidental prose lines when no currency/colon marker exists
                if seg_pat is bare_space_amount_re and match_kind != "exact":
                    continue
                parsed = _parse_decimal(m.group("val"))
                if parsed is not None:
                    exact_tier = 2 if match_kind == "exact" else 1
                    hits.append((spec, exact_tier, line_idx, parsed, match_kind))
                    break

    return hits


def _extract_labeled_amount_fuzzy(
    text: str,
    field_name: str,
) -> tuple[Decimal | None, str]:
    """Search plain text using exact and fuzzy label matching for a monetary field."""
    hits = _extract_labeled_amount_candidates_fuzzy(text, field_name)
    if not hits:
        return None, "missing"
    best = max(hits, key=lambda h: (h[0], h[1], h[2]))
    return best[3], best[4]


def _extract_labeled_text_fuzzy(
    text: str,
    field_name: str,
) -> tuple[str | None, str]:
    """Search plain text lines/segments for fuzzy-matched string metadata fields."""
    aliases = _LABEL_ALIASES[field_name]
    for raw_line in text.splitlines():
        for segment in re.split(r"\s{2,}|\|", raw_line):
            seg = segment.strip()
            if ":" not in seg:
                continue
            label_part, value_part = seg.split(":", 1)
            match_kind = _fuzzy_match_label(label_part, aliases)
            if match_kind is not None and value_part.strip():
                return _clean_text(value_part), match_kind
    return None, "missing"


class RuleExtractor:
    """Offline rule-based invoice extractor resilient to both text PDFs and OCR damage."""

    name = "rule"

    def extract(
        self,
        text: str,
        *,
        hints: ExtractionHints | None = None,
    ) -> InvoiceExtraction:
        """Extract InvoiceExtraction fields and per-field confidence from text and tables."""
        ocr_conf = hints.ocr_confidence if hints else None
        confidence: dict[str, Decimal | FieldConfidenceEntry] = {}
        tables = hints.tables if hints else []
        search_chunks = [text]
        for table in tables:
            for row in table:
                for cell in row:
                    if cell:
                        search_chunks.append(cell)
        combined_text = "\n".join(search_chunks)

        # 1. Parties (with positional GSTIN cleanup & correction tracking)
        parties = _extract_parties(text, hints)
        raw_sup_name = parties["supplier_name"]
        supplier_name = str(raw_sup_name).strip() if raw_sup_name else None
        confidence["supplier_name"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match="exact" if supplier_name else "missing",
            format_valid=supplier_name is not None,
        )

        sup_gstin = parties["supplier_gstin"]
        sup_raw = parties.get("supplier_gstin_raw")
        sup_corr = parties["supplier_corrected_from"]
        sup_lbl = str(parties["supplier_label_match"])
        sup_conf_score = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=sup_lbl,
            format_valid=sup_gstin is not None,
            ocr_corrected=sup_corr is not None,
        )
        if isinstance(sup_corr, str):
            confidence["supplier_gstin"] = FieldConfidenceEntry(
                value=str(sup_gstin) if sup_gstin else None,
                confidence=sup_conf_score,
                ocr_corrected_from=sup_corr,
            )
        elif (
            sup_gstin is None
            and sup_lbl in ("exact", "fuzzy")
            and isinstance(sup_raw, str)
            and sup_raw.strip()
        ):
            # Preserve explicitly labeled malformed GSTIN so SUPPLIER_GSTIN_FORMAT flags it
            confidence["supplier_gstin"] = FieldConfidenceEntry(
                value=sup_raw.strip(),
                confidence=sup_conf_score,
            )
        else:
            confidence["supplier_gstin"] = sup_conf_score

        buy_gstin = parties["buyer_gstin"]
        buy_raw = parties.get("buyer_gstin_raw")
        buy_corr = parties["buyer_corrected_from"]
        buy_conf_score = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=str(parties["buyer_label_match"]),
            format_valid=buy_gstin is not None,
            ocr_corrected=buy_corr is not None,
        )
        if isinstance(buy_corr, str):
            confidence["buyer_gstin"] = FieldConfidenceEntry(
                value=str(buy_gstin) if buy_gstin else None,
                confidence=buy_conf_score,
                ocr_corrected_from=buy_corr,
            )
        elif (
            buy_gstin is None
            and str(parties["buyer_label_match"]) in ("exact", "fuzzy")
            and isinstance(buy_raw, str)
            and buy_raw.strip()
        ):
            confidence["buyer_gstin"] = FieldConfidenceEntry(
                value=buy_raw.strip(),
                confidence=buy_conf_score,
            )
        else:
            confidence["buyer_gstin"] = buy_conf_score

        # 2. Invoice Number (prefer spatially separated header_blocks first)
        header_only_text = (
            "\n".join(hints.header_blocks) + "\n" + combined_text
            if hints and hints.header_blocks
            else combined_text
        )
        clean_header_lines = "\n".join(
            _strip_ocr_edge_noise(line) for line in header_only_text.splitlines()
        )
        inv_num_match = re.search(
            r"(?:Invoice\s*(?:No\.?|Number|#)|Inv\.?\s*No\.?|Bill\s*No\.?|Document\s*No\.?)"
            r"\s*[:\-]?\s*([A-Za-z0-9$][A-Za-z0-9/\-_\s$]{0,60}?)"
            rf"(?=\s+(?:{_STOP_LABELS})\b|[.\s]*\n|$)",
            clean_header_lines,
            flags=re.IGNORECASE,
        )
        inv_num_label = "missing"
        invoice_number: str | None = None
        if inv_num_match:
            invoice_number = _clean_text(inv_num_match.group(1)).rstrip(".,;:|!") or None
            if invoice_number is not None:
                inv_num_label = "exact"
        else:
            fuzzy_inv, fuzzy_kind = _extract_labeled_text_fuzzy(
                clean_header_lines, "invoice_number"
            )
            if fuzzy_inv:
                # Truncate if next label sits on same segment
                candidate_inv = re.split(
                    rf"\s+(?:{_STOP_LABELS})\b",
                    fuzzy_inv,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0].strip(" .,:;|!")
                if candidate_inv:
                    invoice_number = candidate_inv
                    inv_num_label = fuzzy_kind
        if invoice_number and ocr_conf is not None and "$" in invoice_number:
            # Tesseract occasionally misreads leading 'S' as '$' (e.g. '$126/0099' -> 'S126/0099')
            invoice_number = invoice_number.replace("$", "S")
        confidence["invoice_number"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=inv_num_label,
            format_valid=invoice_number is not None and len(invoice_number) >= 2,
        )

        # 3. Invoice Date (including dd.mm.yyyy, dd-Mon-yyyy, and 2-digit years)
        inv_date: date | None = None
        date_label = "missing"
        date_token_re = (
            r"([0-9OIl]{4}[-/.][0-9OIl]{1,2}[-/.][0-9OIl]{1,2}"
            r"|[0-9OIl]{1,2}[-/.\s][A-Za-z]{3,9}[-/.\s,]+[0-9OIl]{2,4}"
            r"|[0-9OIl]{1,2}[-/.][0-9OIl]{1,2}[-/.][0-9OIl]{2,4})"
        )
        date_match = re.search(
            rf"(?:Invoice\s*Date|Inv\.?\s*Date|Dated?)\s*[:\-]?\s*{date_token_re}",
            clean_header_lines,
            flags=re.IGNORECASE,
        )
        if date_match:
            inv_date = _parse_date_str(date_match.group(1))
            if inv_date is not None:
                date_label = "exact"
        if inv_date is None:
            fuzzy_date_raw, fuzzy_date_kind = _extract_labeled_text_fuzzy(
                clean_header_lines,
                "invoice_date",
            )
            if fuzzy_date_raw:
                token_m = re.search(date_token_re, fuzzy_date_raw)
                if token_m:
                    inv_date = _parse_date_str(token_m.group(1))
                    if inv_date is not None:
                        date_label = fuzzy_date_kind
        confidence["invoice_date"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=date_label,
            format_valid=inv_date is not None,
        )

        # 4. Place of Supply
        pos_code: str | None = None
        pos_label = "missing"
        pos_match = re.search(
            r"Place\s*of\s*Supply(?:\s*\(POS\))?\s*[:\-]?\s*([A-Za-z0-9\s&()\-]{2,60}?)"
            rf"(?=\s+(?:{_STOP_LABELS})\b|\s+[a-z](?=\s|$)|\n|$)",
            clean_header_lines,
            flags=re.IGNORECASE,
        )
        pos_raw: str | None = None
        if pos_match:
            pos_raw = _clean_text(pos_match.group(1))
            pos_label = "exact"
        else:
            fuzzy_pos, fuzzy_pos_kind = _extract_labeled_text_fuzzy(
                clean_header_lines,
                "place_of_supply",
            )
            if fuzzy_pos:
                pos_raw = re.split(
                    rf"\s+(?:{_STOP_LABELS})\b",
                    fuzzy_pos,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0]
                pos_label = fuzzy_pos_kind

        if pos_raw:
            code_in_parens = re.search(r"\b([0-9]{2})\b", pos_raw)
            if code_in_parens and is_valid_state_code(code_in_parens.group(1)):
                pos_code = code_in_parens.group(1)
            else:
                try:
                    pos_code = resolve_state_code(re.sub(r"\([^)]*\)", "", pos_raw))
                except ValueError:
                    pos_code = None
        confidence["place_of_supply_code"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=pos_label if pos_code else "missing",
            format_valid=pos_code is not None,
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

        # 6. Line items (table-first for text PDFs, numeric pattern fallback for OCR)
        if tables:
            lines = _extract_lines_from_tables(tables)
            lines_conf = _compute_confidence(
                ocr_confidence=ocr_conf,
                label_match="exact" if lines else "missing",
                format_valid=bool(lines),
            )
        else:
            lines = _extract_lines_from_ocr_text(text)
            lines_conf = (
                _compute_confidence(
                    ocr_confidence=ocr_conf,
                    label_match="fallback",
                    format_valid=True,
                )
                if lines
                else Decimal("0.00")
            )
        confidence["lines"] = lines_conf

        # 7. Summary totals (tables and labeled plain text only; NEVER calculate fallbacks)
        def _resolve_printed_money(field_name: str) -> tuple[Decimal | None, str]:
            table_hits = _extract_summary_candidates_from_tables(tables, field_name)
            text_hits = _extract_labeled_amount_candidates_fuzzy(text, field_name)
            all_hits = [
                (spec, exact_tier, pos, val, kind)
                for spec, exact_tier, pos, val, kind in table_hits
            ] + [
                (spec, exact_tier, 100_000 + line_idx, val, kind)
                for spec, exact_tier, line_idx, val, kind in text_hits
            ]
            if not all_hits:
                return None, "missing"
            best = max(all_hits, key=lambda h: (h[0], h[1], h[2]))
            return to_money(best[3]), best[4]

        taxable_value, taxable_lbl = _resolve_printed_money("taxable_value")
        cgst, cgst_lbl = _resolve_printed_money("cgst")
        sgst, sgst_lbl = _resolve_printed_money("sgst")
        igst, igst_lbl = _resolve_printed_money("igst")
        cess, cess_lbl = _resolve_printed_money("cess")
        round_off, round_off_lbl = _resolve_printed_money("round_off")
        total_amount, total_lbl = _resolve_printed_money("total_amount")

        confidence["taxable_value"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=taxable_lbl,
            format_valid=taxable_value is not None and taxable_value >= Decimal("0.00"),
        )
        confidence["cgst"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=cgst_lbl,
            format_valid=cgst is not None and cgst >= Decimal("0.00"),
        )
        confidence["sgst"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=sgst_lbl,
            format_valid=sgst is not None and sgst >= Decimal("0.00"),
        )
        confidence["igst"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=igst_lbl,
            format_valid=igst is not None and igst >= Decimal("0.00"),
        )
        confidence["cess"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=cess_lbl,
            format_valid=cess is not None and cess >= Decimal("0.00"),
        )
        confidence["round_off"] = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=round_off_lbl,
            format_valid=round_off is not None,
        )
        total_conf = _compute_confidence(
            ocr_confidence=ocr_conf,
            label_match=total_lbl,
            format_valid=total_amount is not None and total_amount >= Decimal("0.00"),
        )

        # Amount-in-words cross-check lowers confidence when words disagree, without altering value
        words_amount = parse_amount_in_words(text)
        if (
            total_amount is not None
            and words_amount is not None
            and abs(total_amount - words_amount) > Decimal("1.00")
        ):
            total_conf = min(total_conf, Decimal("0.50"))
        confidence["total_amount"] = total_conf

        return InvoiceExtraction(
            supplier_name=supplier_name,
            supplier_gstin=str(sup_gstin) if sup_gstin else None,
            supplier_state_code=str(parties["supplier_state_code"])
            if parties["supplier_state_code"]
            else None,
            buyer_name=str(parties["buyer_name"]) if parties["buyer_name"] else None,
            buyer_gstin=str(buy_gstin) if buy_gstin else None,
            invoice_number=invoice_number,
            invoice_date=inv_date,
            place_of_supply_code=pos_code,
            reverse_charge=reverse_charge,
            taxable_value=taxable_value,
            cgst=cgst,
            sgst=sgst,
            igst=igst,
            cess=cess,
            round_off=round_off,
            total_amount=total_amount,
            lines=lines,
            field_confidence=confidence,
        )
