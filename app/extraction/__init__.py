"""Document text extraction, OCR, and structured parsing."""

from app.extraction.base import ExtractionHints, Extractor
from app.extraction.llm_extractor import (
    LLMExtractor,
    build_gemini_response_schema,
    build_openai_response_schema,
)
from app.extraction.ocr import (
    TESSERACT_MISSING_MESSAGE,
    OcrDocumentResult,
    OcrPageResult,
    TesseractUnavailableError,
    extract_ocr_text,
    preprocess_page_for_ocr,
)
from app.extraction.pdf_text import PdfTextResult, extract_pdf_text
from app.extraction.pipeline import (
    build_extractor,
    normalize_invoice_number,
    process_document,
    resolve_financial_year,
)
from app.extraction.prompts import EXTRACTION_SYSTEM_PROMPT, PROMPT_VERSION
from app.extraction.rule_extractor import RuleExtractor

__all__ = [
    "EXTRACTION_SYSTEM_PROMPT",
    "ExtractionHints",
    "Extractor",
    "LLMExtractor",
    "OcrDocumentResult",
    "OcrPageResult",
    "PROMPT_VERSION",
    "PdfTextResult",
    "RuleExtractor",
    "TESSERACT_MISSING_MESSAGE",
    "TesseractUnavailableError",
    "build_extractor",
    "build_gemini_response_schema",
    "build_openai_response_schema",
    "extract_ocr_text",
    "extract_pdf_text",
    "normalize_invoice_number",
    "preprocess_page_for_ocr",
    "process_document",
    "resolve_financial_year",
]
