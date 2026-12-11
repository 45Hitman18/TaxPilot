"""PDF text and table extraction via pdfplumber."""

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pdfplumber

DEFAULT_MIN_MEANINGFUL_CHARS = 50


@dataclass(frozen=True)
class PdfTextResult:
    """Result of extracting embedded text and tables from a PDF document."""

    text: str
    tables: list[list[list[str | None]]]
    page_count: int
    meaningful_chars: int
    has_text_layer: bool


def extract_pdf_text(
    source: Path | bytes,
    *,
    min_meaningful_chars: int = DEFAULT_MIN_MEANINGFUL_CHARS,
) -> PdfTextResult:
    """Extract embedded text and tables from a PDF and detect if a text layer exists."""
    pdf_input: Path | BytesIO = BytesIO(source) if isinstance(source, bytes) else source

    page_texts: list[str] = []
    tables: list[list[list[str | None]]] = []

    with pdfplumber.open(pdf_input) as pdf:
        page_count = len(pdf.pages)
        for page in pdf.pages:
            page_texts.append(page.extract_text() or "")
            page_tables = page.extract_tables() or []
            tables.extend(page_tables)

    full_text = "\n".join(page_texts).strip()
    meaningful_chars = len(re.sub(r"\s+", "", full_text))
    has_text_layer = meaningful_chars >= min_meaningful_chars

    return PdfTextResult(
        text=full_text,
        tables=tables,
        page_count=page_count,
        meaningful_chars=meaningful_chars,
        has_text_layer=has_text_layer,
    )
