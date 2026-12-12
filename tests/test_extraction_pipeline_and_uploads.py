"""Tests for pdf_text, LLMExtractor retry/fallback, pipeline, and upload service."""

import json
import logging
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.extraction import (
    ExtractionHints,
    LLMExtractor,
    extract_pdf_text,
    normalize_invoice_number,
    process_document,
)
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
)
from app.services import UploadValidationError, detect_magic_format, ingest_uploads

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"
MANIFEST_PATH = SAMPLE_ROOT / "manifest.json"


@pytest.fixture()
def isolated_db(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Settings], None, None]:
    """Provide an isolated SQLite DB session factory and Settings for pipeline/upload tests."""
    db_path = tmp_path / "pipeline_test.db"
    storage_dir = tmp_path / "uploads"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        MAX_UPLOAD_MB=1,
    )
    try:
        yield SessionFactory, settings
    finally:
        engine.dispose()


def _first_sample_by_format(fmt: str) -> tuple[Path, dict[str, object]]:
    """Return path and manifest entry for the first invoice of the requested format."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), parse_float=Decimal)
    for entry in manifest["invoices"]:
        if entry["format"] == fmt and not entry["planted_errors"]:
            return SAMPLE_ROOT / str(entry["relative_path"]), entry
    for entry in manifest["invoices"]:
        if entry["format"] == fmt:
            return SAMPLE_ROOT / str(entry["relative_path"]), entry
    raise AssertionError(f"No sample with format={fmt} found")


def test_pdf_text_detects_text_vs_scanned_pdf() -> None:
    """Verify pdf_text sets has_text_layer=True on text PDF and False on scanned PDF."""
    text_pdf, _ = _first_sample_by_format("text_pdf")
    scanned_pdf, _ = _first_sample_by_format("scanned_pdf")

    res_text = extract_pdf_text(text_pdf)
    assert res_text.has_text_layer is True
    assert res_text.meaningful_chars >= 50
    assert res_text.page_count == 1
    assert len(res_text.tables) >= 1

    res_scan = extract_pdf_text(scanned_pdf)
    assert res_scan.has_text_layer is False
    assert res_scan.meaningful_chars == 0
    assert res_scan.page_count == 1


def test_llm_extractor_retries_once_then_succeeds_without_logging_secret(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify LLMExtractor retries once on invalid JSON/schema and never logs API key."""
    secret_token = "sk-super-secret-do-not-log-12345"
    attempts = 0
    valid_json = json.dumps(
        {
            "supplier_name": "Apex Components",
            "supplier_gstin": "27AAACM3025E1ZZ",
            "supplier_state_code": "27",
            "buyer_name": "Navrang Textiles Pvt Ltd",
            "buyer_gstin": "24AABCT1234F1ZW",
            "invoice_number": "APX/26/001",
            "invoice_date": "2026-06-15",
            "place_of_supply_code": "24",
            "reverse_charge": False,
            "taxable_value": "1000.00",
            "cgst": "0.00",
            "sgst": "0.00",
            "igst": "180.00",
            "cess": "0.00",
            "round_off": "0.00",
            "total_amount": "1180.00",
            "lines": [],
            "field_confidence": {"invoice_number": "0.99"},
        }
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.headers["Authorization"] == f"Bearer {secret_token}"
        content = "{invalid json" if attempts == 1 else valid_json
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    transport = httpx.MockTransport(_handler)
    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="openai",
        LLM_API_KEY=secret_token,
        LLM_MODEL="gpt-4o-mini",
        LLM_CACHE_DIR=tmp_path / "cache",
    )
    with caplog.at_level(logging.DEBUG):
        with httpx.Client(transport=transport) as client:
            extractor = LLMExtractor(settings=settings, http_client=client)
            result = extractor.extract("Invoice No: APX/26/001")

    assert attempts == 2
    assert result.invoice_number == "APX/26/001"
    assert result.total_amount == Decimal("1180.00")
    assert secret_token not in caplog.text


def test_llm_extractor_falls_back_to_rule_after_two_failures(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify LLMExtractor falls back to RuleExtractor after two invalid responses."""
    secret_token = "AIzaSy-secret-gemini-999"
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.headers["x-goog-api-key"] == secret_token
        assert secret_token not in str(request.url)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]},
        )

    sample_text = (
        "Supplier (Billed From):\nTest Vendor\nSupplier GSTIN: 27AAACM3025E1ZZ\n"
        "Invoice No: TV-101\nInvoice Date: 2026-05-01\nPlace of Supply: Gujarat (24)\n"
        "Buyer (Billed To):\nNavrang Textiles\nBuyer GSTIN: 24AABCT1234F1ZW\n"
        "Taxable Total: INR 500.00\nIGST: INR 90.00\nGrand Total: INR 590.00\n"
    )
    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="gemini",
        LLM_API_KEY=secret_token,
        LLM_CACHE_DIR=tmp_path / "cache",
    )
    with caplog.at_level(logging.INFO):
        with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
            extractor = LLMExtractor(settings=settings, http_client=client)
            result = extractor.extract(
                sample_text,
                hints=ExtractionHints(client_gstin="24AABCT1234F1ZW"),
            )

    assert attempts == 2
    assert result.invoice_number == "TV-101"
    assert result.total_amount == Decimal("590.00")
    assert "Falling back to rule extractor" in caplog.text
    assert secret_token not in caplog.text


@pytest.mark.anyio
async def test_upload_validation_storage_and_pipeline_execution(
    isolated_db: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify upload magic-byte/size checks, SHA256 storage, and process_document DB mapping."""
    SessionFactory, settings = isolated_db
    text_pdf_path, entry = _first_sample_by_format("text_pdf")
    scanned_pdf_path, _ = _first_sample_by_format("scanned_pdf")
    gt: dict[str, object] = entry["ground_truth"]  # type: ignore[assignment]

    with SessionFactory() as db:
        client = Client(
            name=str(gt["buyer_name"]),
            gstin=str(gt["buyer_gstin"]),
            state_code=str(gt["buyer_state_code"]),
        )
        db.add(client)
        db.flush()
        fy = FinancialYear(
            client_id=client.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        db.add(fy)
        db.commit()
        client_id = client.id
        fy_id = fy.id

    # 1. Magic-byte mismatch rejected
    with SessionFactory() as db:
        fake_pdf = UploadFile(filename="../../evil.pdf", file=BytesIO(b"NOT_A_PDF_HEADER"))
        with pytest.raises(UploadValidationError, match="signature mismatch"):
            await ingest_uploads(
                db,
                client_id=client_id,
                user_id=None,
                files=[fake_pdf],
                settings=settings,
            )

    # 2. Oversized file rejected
    with SessionFactory() as db:
        oversized = UploadFile(
            filename="big.pdf",
            file=BytesIO(b"%PDF-1.4\n" + (b"0" * (1024 * 1024 + 10))),
        )
        with pytest.raises(UploadValidationError, match="exceeds maximum size") as exc_info:
            await ingest_uploads(
                db,
                client_id=client_id,
                user_id=None,
                files=[oversized],
                settings=settings,
            )
        assert exc_info.value.status_code == 413

    # 3. Valid multi-file upload (1 text PDF + 1 scanned PDF)
    with SessionFactory() as db:
        up1 = UploadFile(
            filename="../dir/invoice_alpha.pdf",
            file=BytesIO(text_pdf_path.read_bytes()),
        )
        up2 = UploadFile(filename="scan_beta.pdf", file=BytesIO(scanned_pdf_path.read_bytes()))
        docs = await ingest_uploads(
            db,
            client_id=client_id,
            user_id=None,
            files=[up1, up2],
            settings=settings,
        )

    assert len(docs) == 2
    for doc in docs:
        assert doc.status == DocumentStatus.UPLOADED
        stored = Path(doc.stored_path)
        assert stored.exists()
        assert stored.name == f"{doc.sha256}.pdf"
        assert stored.parent == settings.STORAGE_DIR / str(client_id)
        assert "invoice_alpha" not in str(stored)

    # Process queued documents; force missing Tesseract for deterministic scan check
    monkeypatch.setattr("pytesseract.pytesseract.tesseract_cmd", "tesseract")
    missing_tess_settings = Settings(
        _env_file=None,
        DATABASE_URL=settings.DATABASE_URL,
        STORAGE_DIR=settings.STORAGE_DIR,
        TESSERACT_CMD="Z:/nonexistent/tesseract.exe",
    )
    for doc in docs:
        process_document(
            doc.id,
            session_factory=SessionFactory,
            settings=missing_tess_settings,
        )

    with SessionFactory() as db:
        doc_text = db.get(Document, docs[0].id)
        doc_scan = db.get(Document, docs[1].id)
        assert doc_text is not None and doc_text.status == DocumentStatus.EXTRACTED
        assert doc_text.financial_year_id == fy_id
        assert doc_text.invoice is not None

        inv: Invoice = doc_text.invoice
        assert inv.extraction_method == ExtractionMethod.TEXT
        assert inv.extractor == ExtractorProvider.RULE
        assert inv.invoice_number == gt["invoice_number"]
        assert inv.invoice_number_normalized == normalize_invoice_number(str(gt["invoice_number"]))
        assert inv.total_amount == Decimal(str(gt["total_amount"]))
        assert len(inv.lines) == len(gt["lines"])  # type: ignore[arg-type]

        # Scanned PDF when Tesseract is missing fails cleanly without crashing worker
        assert doc_scan is not None and doc_scan.status == DocumentStatus.FAILED
        assert doc_scan.error_message is not None
        assert "tesseract ocr is not installed" in doc_scan.error_message.lower()

        audit_actions = db.scalars(
            select(AuditLog.action).where(AuditLog.client_id == client_id)
        ).all()
        assert AuditAction.UPLOAD in audit_actions
        assert AuditAction.CREATE in audit_actions
        assert AuditAction.UPDATE in audit_actions


def test_detect_magic_format_variants() -> None:
    """Verify magic-byte detection for PDF, PNG, JPEG, and TIFF."""
    assert detect_magic_format(b"%PDF-1.7\n") == "pdf"
    assert detect_magic_format(b"\x89PNG\r\n\x1a\n\x00\x00") == "png"
    assert detect_magic_format(b"\xff\xd8\xff\xe0\x00\x10JFIF") == "jpeg"
    assert detect_magic_format(b"II*\x00\x08\x00\x00\x00") == "tiff"
    assert detect_magic_format(b"MM\x00*\x00\x00\x00\x08") == "tiff"
    assert detect_magic_format(b"MZ\x90\x00") is None
