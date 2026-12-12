"""Base Extractor protocol and extraction hint contracts."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.schemas.extraction import InvoiceExtraction


@dataclass
class ExtractionHints:
    """Contextual hints passed to extractors (client identity, OCR confidence, and tables)."""

    client_gstin: str | None = None
    client_name: str | None = None
    client_state_code: str | None = None
    filename: str | None = None
    document_sha256: str | None = None
    ocr_confidence: Decimal | None = None
    tables: list[list[list[str | None]]] = field(default_factory=list)
    header_blocks: list[str] = field(default_factory=list)


@runtime_checkable
class Extractor(Protocol):
    """Protocol implemented by rule-based and LLM-backed invoice extractors."""

    name: str

    def extract(
        self,
        text: str,
        *,
        hints: ExtractionHints | None = None,
    ) -> InvoiceExtraction:
        """Extract structured invoice fields and per-field confidence from raw text."""
        ...
