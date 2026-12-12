"""PDF text, table, and spatial two-column header extraction via pdfplumber."""

import re
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from statistics import median
from typing import Any

import pdfplumber

DEFAULT_MIN_MEANINGFUL_CHARS = 50
_VALID_GSTIN_INLINE_RE = re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
_BLOCK_SPLIT_MARKERS = (
    "bill to",
    "billed to",
    "ship to",
    "shipped to",
    "supplier",
    "billed from",
    "bill from",
    "buyer",
    "recipient",
    "consignee",
    "sold by",
)


@dataclass(frozen=True)
class PdfTextResult:
    """Result of extracting embedded text, tables, and spatial headers from a PDF."""

    text: str
    tables: list[list[list[str | None]]]
    page_count: int
    meaningful_chars: int
    has_text_layer: bool
    header_blocks: list[str] = field(default_factory=list)
    has_images: bool = False
    has_valid_gstin: bool = False


def _group_words_into_lines(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group pdfplumber words by vertical coordinate into left-to-right text lines."""
    if not words:
        return []
    sorted_words = sorted(words, key=lambda w: (float(w["top"]), float(w["x0"])))
    lines: list[list[dict[str, Any]]] = []
    current_line: list[dict[str, Any]] = [sorted_words[0]]
    current_top = float(sorted_words[0]["top"])

    for word in sorted_words[1:]:
        w_top = float(word["top"])
        if abs(w_top - current_top) <= 3.5:
            current_line.append(word)
        else:
            current_line.sort(key=lambda w: float(w["x0"]))
            lines.append(current_line)
            current_line = [word]
            current_top = w_top

    if current_line:
        current_line.sort(key=lambda w: float(w["x0"]))
        lines.append(current_line)
    return lines


def _split_column_into_blocks(col_words: list[dict[str, Any]]) -> list[str]:
    """Split a single column's words into coherent address/metadata blocks."""
    rows = _group_words_into_lines(col_words)
    if not rows:
        return []

    gaps = [
        float(rows[i][0]["top"]) - float(rows[i - 1][0]["top"])
        for i in range(1, len(rows))
        if float(rows[i][0]["top"]) > float(rows[i - 1][0]["top"])
    ]
    normal_step = min(gaps) if gaps else 12.0
    if len(gaps) >= 3:
        normal_step = min(normal_step, float(median(gaps)))

    blocks: list[list[str]] = [[]]
    prev_top = float(rows[0][0]["top"])

    for idx, row in enumerate(rows):
        line_text = " ".join(str(w["text"]) for w in row).strip()
        if not line_text:
            continue
        cur_top = float(row[0]["top"])
        lower = line_text.lower()
        starts_marker = any(lower.startswith(marker) for marker in _BLOCK_SPLIT_MARKERS)
        large_y_gap = idx > 0 and (cur_top - prev_top) > (normal_step * 1.35 + 1.5)

        if blocks[-1] and (starts_marker or large_y_gap):
            blocks.append([])
        blocks[-1].append(line_text)
        prev_top = cur_top

    return ["\n".join(lines) for lines in blocks if lines]


def _extract_header_blocks_from_words(page: Any) -> list[str]:
    """Use pdfplumber.extract_words() x/y geometry to split two-column headers into blocks."""
    words = page.extract_words(keep_blank_chars=False, x_tolerance=3, y_tolerance=3) or []
    if not words:
        return []

    page_width = float(getattr(page, "width", 595.0) or 595.0)
    page_height = float(getattr(page, "height", 842.0) or 842.0)

    visual_lines = _group_words_into_lines(words)
    table_start_top = page_height * 0.58
    for row in visual_lines:
        row_text = " ".join(str(w["text"]) for w in row).lower()
        if (
            ("hsn" in row_text and ("qty" in row_text or "rate" in row_text))
            or ("description" in row_text and "amount" in row_text)
        ):
            table_start_top = float(row[0]["top"]) - 2.0
            break

    header_words = [w for w in words if float(w["top"]) < table_start_top]
    header_lines = _group_words_into_lines(header_words)
    if not header_lines:
        return []

    # Detect wide horizontal gap separating left and right header columns
    gap_midpoints: list[float] = []
    min_gap = max(36.0, page_width * 0.06)
    kept_words: list[dict[str, Any]] = []

    for row in header_lines:
        row_text = " ".join(str(w["text"]) for w in row).strip()
        row_x0 = float(row[0]["x0"])
        row_x1 = float(row[-1]["x1"])
        left_margin = row_x0
        right_margin = page_width - row_x1
        is_centered_title = (
            abs(left_margin - right_margin) <= page_width * 0.12
            and row_x0 > page_width * 0.25
            and row_x1 < page_width * 0.75
            and any(k in row_text.lower() for k in ("tax invoice", "invoice", "bill of supply"))
        )
        if is_centered_title:
            continue

        kept_words.extend(row)
        best_gap = 0.0
        best_mid = 0.0
        for idx in range(len(row) - 1):
            gap = float(row[idx + 1]["x0"]) - float(row[idx]["x1"])
            if gap > best_gap:
                best_gap = gap
                best_mid = (float(row[idx]["x1"]) + float(row[idx + 1]["x0"])) / 2.0
        if best_gap >= min_gap:
            gap_midpoints.append(best_mid)

    if not kept_words:
        return []

    if gap_midpoints:
        split_x = float(median(gap_midpoints))
    else:
        split_x = page_width * 0.48

    left_words = [w for w in kept_words if (float(w["x0"]) + float(w["x1"])) / 2.0 < split_x]
    right_words = [w for w in kept_words if (float(w["x0"]) + float(w["x1"])) / 2.0 >= split_x]

    blocks: list[str] = []
    blocks.extend(_split_column_into_blocks(left_words))
    blocks.extend(_split_column_into_blocks(right_words))
    return blocks


def extract_pdf_text(
    source: Path | bytes,
    *,
    min_meaningful_chars: int = DEFAULT_MIN_MEANINGFUL_CHARS,
) -> PdfTextResult:
    """Extract embedded text, tables, and spatial headers from a PDF."""
    pdf_input: Path | BytesIO = BytesIO(source) if isinstance(source, bytes) else source

    page_texts: list[str] = []
    tables: list[list[list[str | None]]] = []
    header_blocks: list[str] = []
    has_images = False

    with pdfplumber.open(pdf_input) as pdf:
        page_count = len(pdf.pages)
        for idx, page in enumerate(pdf.pages):
            page_texts.append(page.extract_text() or "")
            page_tables = page.extract_tables() or []
            tables.extend(page_tables)
            if idx == 0:
                header_blocks = _extract_header_blocks_from_words(page)
            if getattr(page, "images", None):
                has_images = True

    if page_count > 1:
        full_text = "\n\n".join(
            f"--- Page {idx} ---\n{txt.strip()}" for idx, txt in enumerate(page_texts, start=1)
        ).strip()
    else:
        full_text = "\n".join(page_texts).strip()

    meaningful_chars = len(re.sub(r"\s+", "", full_text))
    has_text_layer = meaningful_chars >= min_meaningful_chars
    has_valid_gstin = bool(_VALID_GSTIN_INLINE_RE.search(full_text))

    return PdfTextResult(
        text=full_text,
        tables=tables,
        page_count=page_count,
        meaningful_chars=meaningful_chars,
        has_text_layer=has_text_layer,
        header_blocks=header_blocks,
        has_images=has_images,
        has_valid_gstin=has_valid_gstin,
    )
