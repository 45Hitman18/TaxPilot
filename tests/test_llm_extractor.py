"""Mocked HTTP tests for hardened LLMExtractor, schemas, caching, backoff, and hybrid mode."""

import json
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.extraction import (
    EXTRACTION_SYSTEM_PROMPT,
    ExtractionHints,
    LLMExtractor,
    build_gemini_response_schema,
    build_openai_response_schema,
    process_document,
)
from app.models import Client, Document, DocumentSource, DocumentStatus, ExtractorProvider
from app.schemas import FieldConfidenceEntry


def _valid_payload_dict(**overrides: object) -> dict[str, object]:
    """Return a valid InvoiceExtraction JSON-serializable payload dictionary."""
    base: dict[str, object] = {
        "supplier_name": "Apex Components Pvt Ltd",
        "supplier_gstin": "27AAACM3025E1ZZ",
        "supplier_state_code": "27",
        "buyer_name": "Navrang Textiles Pvt Ltd",
        "buyer_gstin": "24AABCT1234F1ZW",
        "invoice_number": "APX/26-27/001",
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
        "field_confidence": {"invoice_number": "0.98"},
    }
    base.update(overrides)
    return base


def test_prompts_and_derived_schemas() -> None:
    """Verify prompt instructions and Gemini/OpenAI schemas derived from InvoiceExtraction."""
    prompt_lower = EXTRACTION_SYSTEM_PROMPT.lower()
    assert "only what is printed" in prompt_lower
    assert "null" in prompt_lower
    assert "never calculate" in prompt_lower
    assert "exactly as printed" in prompt_lower
    assert "2-digit numeric" in prompt_lower

    gemini_schema = build_gemini_response_schema()
    assert "$defs" not in json.dumps(gemini_schema)
    assert "invoice_number" in gemini_schema["properties"]

    openai_schema = build_openai_response_schema()
    assert "$defs" not in json.dumps(openai_schema)
    assert "total_amount" in openai_schema["properties"]


def test_gemini_valid_json_and_cache_hit(tmp_path: Path) -> None:
    """Verify Gemini request schema config and SHA256+model+prompt caching."""
    calls = 0
    valid_json = json.dumps(_valid_payload_dict())

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        gen_cfg = body["generationConfig"]
        assert gen_cfg["temperature"] == 0
        assert gen_cfg["response_mime_type"] == "application/json"
        assert "response_schema" in gen_cfg
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": valid_json}]}}]},
        )

    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="gemini",
        LLM_API_KEY="secret-key-xyz",
        LLM_MODEL="gemini-2.5-flash",
        LLM_CACHE_DIR=tmp_path / "cache",
    )
    hints = ExtractionHints(document_sha256="deadbeef" * 8)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        extractor = LLMExtractor(settings=settings, http_client=client)
        first = extractor.extract("Invoice Text Alpha", hints=hints)
        second = extractor.extract("Invoice Text Alpha", hints=hints)

    assert calls == 1  # Second call served entirely from JSON cache
    assert first.invoice_number == "APX/26-27/001"
    assert second.total_amount == Decimal("1180.00")


def test_openai_invalid_json_then_valid_with_retry_feedback(tmp_path: Path) -> None:
    """Verify OpenAI structured output schema and 1 validation retry sending error back."""
    seen_bodies: list[dict[str, object]] = []
    valid_json = json.dumps(_valid_payload_dict())

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        assert body["response_format"]["type"] == "json_schema"
        content = "{broken json" if len(seen_bodies) == 1 else valid_json
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="openai",
        LLM_API_KEY="sk-test-secret",
        LLM_CACHE_DIR=tmp_path / "cache",
    )
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        extractor = LLMExtractor(settings=settings, http_client=client)
        result = extractor.extract("Invoice Text Beta")

    assert len(seen_bodies) == 2
    retry_prompt = seen_bodies[1]["messages"][1]["content"]  # type: ignore[index]
    assert "failed JSON/Pydantic validation" in retry_prompt
    assert result.total_amount == Decimal("1180.00")


def test_429_backoff_and_total_failure_falls_back_without_leaking_text_or_key(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify backoff on 429/5xx, fallback on total failure, and zero secret/text leakage."""
    sleeps: list[float] = []
    secret = "ollama-or-api-secret-999"
    full_doc_marker = "CONFIDENTIAL_FULL_DOCUMENT_BODY_XYZ"

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "service unavailable"})

    sample_text = (
        f"{full_doc_marker}\n"
        "Supplier GSTIN: 27AAACM3025E1ZZ\n"
        "Buyer GSTIN: 24AABCT1234F1ZW\n"
        "Invoice No: OL-77\n"
        "Invoice Date: 2026-07-04\n"
        "Place of Supply: Gujarat (24)\n"
        "Taxable Total: INR 200.00\n"
        "IGST: INR 36.00\n"
        "Grand Total: INR 236.00\n"
    )
    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="ollama",
        LLM_API_KEY=secret,
        LLM_CACHE_DIR=tmp_path / "cache",
    )

    with caplog.at_level(logging.INFO):
        with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
            extractor = LLMExtractor(
                settings=settings,
                http_client=client,
                sleep_fn=sleeps.append,
                max_http_retries=2,
            )
            result = extractor.extract(
                sample_text,
                hints=ExtractionHints(client_gstin="24AABCT1234F1ZW"),
            )

    assert sleeps == [0.5, 1.0]
    assert result.invoice_number == "OL-77"
    assert result.total_amount == Decimal("236.00")
    assert extractor.last_error is not None
    assert "unreachable" in extractor.last_error.lower()
    assert secret not in caplog.text
    assert full_doc_marker not in caplog.text


def test_hybrid_mode_merges_agreements_and_flags_disagreements_in_pipeline(
    tmp_path: Path,
) -> None:
    """Verify hybrid mode boosts agreement confidence and stores both values on disagreement."""
    # LLM agrees on supplier_gstin, invoice_date, taxable_value;
    # disagrees with RuleExtractor on invoice_number ("HYB/001-RAW" vs "HYB/001") & total_amount
    llm_json = json.dumps(
        _valid_payload_dict(
            invoice_number="HYB/001-RAW",
            total_amount="1190.00",
        )
    )

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": llm_json}]}}]},
        )

    db_path = tmp_path / "hybrid.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    # Create a small text-based PDF using reportlab for full pipeline check
    from app.samples.models import SyntheticBuyer, SyntheticInvoiceSpec, SyntheticSupplier
    from app.samples.pdf_renderer import render_invoice_pdf
    from app.samples.words import amount_in_words

    pdf_path = tmp_path / "hybrid_sample.pdf"
    buyer = SyntheticBuyer(
        slug="navrang",
        name="Navrang Textiles Pvt Ltd",
        gstin="24AABCT1234F1ZW",
        state_code="24",
        address="Ahmedabad",
    )
    supplier = SyntheticSupplier(
        name="Apex Components Pvt Ltd",
        gstin="27AAACM3025E1ZZ",
        state_code="27",
        address="Pune",
    )
    spec = SyntheticInvoiceSpec(
        buyer=buyer,
        supplier=supplier,
        supplier_gstin=supplier.gstin,
        invoice_number="HYB/001",
        invoice_date=date(2026, 6, 15),
        place_of_supply_code="24",
        place_of_supply_name="Gujarat",
        reverse_charge=False,
        taxable_value=Decimal("1000.00"),
        cgst=Decimal("0.00"),
        sgst=Decimal("0.00"),
        igst=Decimal("180.00"),
        cess=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total_amount=Decimal("1180.00"),
        amount_in_words=amount_in_words(Decimal("1180.00")),
        lines=[],
        template="classic_boxed",
        file_name="hybrid_sample.pdf",
    )
    render_invoice_pdf(spec, pdf_path)

    settings = Settings(
        _env_file=None,
        LLM_PROVIDER="hybrid",
        HYBRID_LLM_PROVIDER="gemini",
        LLM_API_KEY="fake-gemini-key",
        LLM_CACHE_DIR=tmp_path / "cache",
    )

    try:
        with SessionFactory() as db:
            client = Client(name=buyer.name, gstin=buyer.gstin, state_code="24")
            db.add(client)
            db.flush()
            doc = Document(
                client_id=client.id,
                original_filename="hybrid_sample.pdf",
                stored_path=str(pdf_path),
                sha256="f" * 64,
                mime_type="application/pdf",
                size_bytes=pdf_path.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add(doc)
            db.commit()
            doc_id = doc.id

        with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
            hybrid_extractor = LLMExtractor(settings=settings, http_client=client)
            res = process_document(
                doc_id,
                session_factory=SessionFactory,
                extractor=hybrid_extractor,
                settings=settings,
            )

        assert res is not None and res.status == DocumentStatus.NEEDS_REVIEW
        with SessionFactory() as db:
            doc = db.get(Document, doc_id)
            assert doc is not None and doc.invoice is not None
            inv = doc.invoice
            assert inv.extractor == ExtractorProvider.HYBRID
            # Disagreed fields take LLM value with confidence 0.50 and both values stored
            assert inv.invoice_number == "HYB/001-RAW"
            assert inv.total_amount == Decimal("1190.00")
            assert inv.field_confidence is not None
            inv_conf = inv.field_confidence["invoice_number"]
            assert isinstance(inv_conf, dict)
            assert Decimal(inv_conf["confidence"]) == Decimal("0.50")
            assert inv_conf["llm_value"] == "HYB/001-RAW"
            assert inv_conf["rule_value"] == "HYB/001"
            # Agreed field has high confidence
            assert Decimal(str(inv.field_confidence["taxable_value"])) >= Decimal("0.92")
            _ = FieldConfidenceEntry  # verify exported symbol usage
    finally:
        engine.dispose()
