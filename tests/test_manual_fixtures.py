"""Regression tests for manual fixture(s), no-fallback extraction, and format robustness."""

from datetime import date
from decimal import Decimal
from pathlib import Path

from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.extraction import ExtractionHints, RuleExtractor, extract_pdf_text, process_document
from app.gst.gstin import generate_fake_gstin
from app.models import (
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    FinancialYear,
    Invoice,
    ValidationResult,
    ValidationSeverity,
)

MANUAL_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "manual"


def test_manual_fixture_04_wrong_grand_total_pipeline(tmp_path: Path) -> None:
    """File 04 must extract Shreeji supplier name, printed total 48309.00, and GRAND_TOTAL_WRONG."""
    fixture = MANUAL_FIXTURES_DIR / "04_wrong_grand_total_SVO-0190.pdf"
    assert fixture.exists(), f"Missing manual fixture: {fixture}"

    pdf_res = extract_pdf_text(fixture)
    assert pdf_res.has_text_layer is True
    assert pdf_res.page_count == 1
    assert len(pdf_res.header_blocks) >= 2

    db_path = tmp_path / "manual04.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(_env_file=None, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")

    try:
        with SessionFactory() as db:
            client = Client(
                name="Parikh Engineering Works",
                gstin="24AABCP7364Q1ZU",
                state_code="24",
            )
            db.add(client)
            db.flush()
            db.add(
                FinancialYear(
                    client_id=client.id,
                    label="2026-27",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                )
            )
            doc = Document(
                client_id=client.id,
                original_filename=fixture.name,
                stored_path=str(fixture),
                sha256="4" * 64,
                mime_type="application/pdf",
                size_bytes=fixture.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add(doc)
            db.commit()
            doc_id = doc.id

        processed = process_document(doc_id, session_factory=SessionFactory, settings=settings)
        assert processed is not None
        assert processed.status == DocumentStatus.NEEDS_REVIEW

        with SessionFactory() as db:
            inv = db.scalar(select(Invoice).where(Invoice.document_id == doc_id))
            assert inv is not None
            assert inv.supplier_name == "Shreeji Office Solutions Pvt. Ltd."
            assert inv.supplier_gstin == "24AAKCS4821M1Z2"
            assert inv.buyer_gstin == "24AABCP7364Q1ZU"
            assert inv.invoice_number == "SVO/26-27/0190"
            assert inv.invoice_date == date(2026, 12, 8)
            assert inv.place_of_supply_code == "24"
            assert inv.taxable_value == Decimal("41596.00")
            assert inv.cgst == Decimal("3106.64")
            assert inv.sgst == Decimal("3106.64")
            assert inv.igst == Decimal("0.00")
            assert inv.round_off == Decimal("-0.28")
            assert inv.cess is None
            assert inv.total_amount == Decimal("48309.00")
            assert inv.field_confidence["cess"] == "0.00"
            assert len(inv.lines) == 4

            results = db.scalars(
                select(ValidationResult).where(ValidationResult.invoice_id == inv.id)
            ).all()
            rule_codes = {r.rule_code for r in results}
            assert "GRAND_TOTAL_WRONG" in rule_codes
            assert "TOTAL_WORDS_MISMATCH" not in rule_codes
    finally:
        engine.dispose()


def test_no_calculated_fallbacks_return_none_with_zero_confidence(tmp_path: Path) -> None:
    """Missing monetary/date/number fields return None with conf 0 and fail required checks."""
    text = (
        "Supplier (Billed From):\n"
        "Sunrise Traders\n"
        "GSTIN: 24AAKCS4821M1Z2\n"
        "Buyer GSTIN: 24AABCP7364Q1ZU\n"
        "10 Widgets 4802 10.000 NOS 100.00 1000.00 18.00 90.00 90.00 0.00 1180.00\n"
    )
    extractor = RuleExtractor()
    res = extractor.extract(text, hints=ExtractionHints(client_gstin="24AABCP7364Q1ZU"))
    assert res.invoice_number is None
    assert res.invoice_date is None
    assert res.taxable_value is None
    assert res.cgst is None
    assert res.sgst is None
    assert res.igst is None
    assert res.cess is None
    assert res.round_off is None
    assert res.total_amount is None
    for f in ("invoice_number", "invoice_date", "taxable_value", "total_amount", "cess"):
        assert res.field_confidence[f] == Decimal("0.00")


def test_borderless_two_column_header_splitting_with_extract_words(tmp_path: Path) -> None:
    """Two-column borderless PDF splits supplier block from right invoice metadata block."""
    pdf_path = tmp_path / "borderless_two_col.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, 770, "Shreeji Office Solutions Pvt. Ltd.")
    c.setFont("Helvetica", 10)
    c.drawString(320, 770, "Invoice No: SVO/26-27/0187")
    c.drawString(40, 755, "Plot 14, GIDC Estate, Vatva")
    c.drawString(320, 755, "Invoice Date: 08-12-2026")
    c.drawString(40, 740, "GSTIN: 24AAKCS4821M1Z2")
    c.drawString(320, 740, "Place of Supply: Gujarat (24)")
    c.drawString(40, 710, "Bill To:")
    c.drawString(40, 695, "Parikh Engineering Works")
    c.drawString(40, 680, "GSTIN: 24AABCP7364Q1ZU")
    c.drawString(40, 640, "Taxable Value (Rs.) 10,000.00")
    c.drawString(40, 625, "CGST (Rs.) 900.00")
    c.drawString(40, 610, "SGST (Rs.) 900.00")
    c.drawString(40, 595, "Grand Total (Rs.) 11,800.00")
    c.save()

    pdf_res = extract_pdf_text(pdf_path)
    assert pdf_res.has_text_layer is True
    assert any("Shreeji Office Solutions Pvt. Ltd." in blk for blk in pdf_res.header_blocks)
    assert not any(
        "Shreeji Office Solutions Pvt. Ltd." in blk and "Invoice No" in blk
        for blk in pdf_res.header_blocks
    )

    ext = RuleExtractor().extract(
        pdf_res.text,
        hints=ExtractionHints(
            client_gstin="24AABCP7364Q1ZU",
            tables=pdf_res.tables,
            header_blocks=pdf_res.header_blocks,
        ),
    )
    assert ext.supplier_name == "Shreeji Office Solutions Pvt. Ltd."
    assert ext.supplier_gstin == "24AAKCS4821M1Z2"
    assert ext.invoice_number == "SVO/26-27/0187"
    assert ext.total_amount == Decimal("11800.00")


def test_total_label_variants_multipage_bottom_most_and_words_mismatch(tmp_path: Path) -> None:
    """Verify total label variants, multipage bottom-most priority, and TOTAL_WORDS_MISMATCH."""
    # Multi-page text: page 1 has subtotal 5,000; page 2 has Total Invoice Value 1,23,456
    multi_text = (
        "--- Page 1 ---\n"
        "Supplier (Billed From):\nAtlas Precision\nGSTIN: 24AAKCS4821M1Z2\n"
        "Invoice No: AP/001\nInvoice Date: 10-06-2026\nPlace of Supply: Gujarat (24)\n"
        "Total 5,000\n\n"
        "--- Page 2 ---\n"
        "Taxable Value Rs.: 1,00,000\n"
        "CGST (INR) 11,728\n"
        "SGST (₹) 11,728\n"
        "Total Invoice Value (INR) 1,23,456\n"
        "Amount in words: Rupees One Lakh Twenty Thousand Only\n"
    )
    ext = RuleExtractor().extract(multi_text, hints=ExtractionHints(client_gstin="24AABCP7364Q1ZU"))
    assert ext.taxable_value == Decimal("100000.00")
    assert ext.cgst == Decimal("11728.00")
    assert ext.sgst == Decimal("11728.00")
    # Extracted value is NOT altered by words disagreement, only confidence lowered
    assert ext.total_amount == Decimal("123456.00")
    assert ext.field_confidence["total_amount"] <= Decimal("0.50")

    # End-to-end validation emits TOTAL_WORDS_MISMATCH warning while keeping total=123456.00
    db_path = tmp_path / "words_mismatch.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    try:
        from app.validation import ValidationContext, run_validation

        with SessionFactory():
            inv = Invoice(
                document_id=1,
                client_id=1,
                supplier_name=ext.supplier_name,
                supplier_gstin=ext.supplier_gstin,
                buyer_gstin=ext.buyer_gstin,
                invoice_number=ext.invoice_number,
                invoice_number_normalized="AP001",
                invoice_date=ext.invoice_date,
                place_of_supply_code="24",
                taxable_value=ext.taxable_value,
                cgst=ext.cgst,
                sgst=ext.sgst,
                total_amount=ext.total_amount,
                extraction_method=ExtractionMethod.TEXT,
                raw_text=multi_text,
            )
            results = run_validation(
                inv,
                ValidationContext(client_gstin="24AABCP7364Q1ZU", client_state_code="24"),
                db=None,
            )
            word_warnings = [r for r in results if r.rule_code == "TOTAL_WORDS_MISMATCH"]
            assert len(word_warnings) == 1
            assert word_warnings[0].severity == ValidationSeverity.WARNING
    finally:
        engine.dispose()


def test_hybrid_pdf_with_hidden_ocr_routes_by_valid_gstin(tmp_path: Path) -> None:
    """PDF containing both image + hidden text prefers text iff valid GSTIN present."""
    import random

    img_path = tmp_path / "blank_scan.png"
    Image.new("RGB", (400, 500), color="white").save(img_path)

    # Case 1: Image + garbage hidden text (no valid GSTIN) -> routes to OCR
    garbage_pdf = tmp_path / "hidden_garbage.pdf"
    c = canvas.Canvas(str(garbage_pdf), pagesize=A4)
    c.drawImage(str(img_path), 20, 200, width=200, height=250)
    c.setFont("Helvetica", 8)
    c.drawString(40, 150, "Scanned hidden text without valid GSTIN number anywhere on page")
    c.save()

    res_garbage = extract_pdf_text(garbage_pdf)
    assert res_garbage.has_text_layer is True
    assert res_garbage.has_images is True
    assert res_garbage.has_valid_gstin is False

    # Case 2: Image + valid GSTIN in hidden text -> prefers text layer
    valid_gstin = generate_fake_gstin("24", random.Random(77))
    good_pdf = tmp_path / "hidden_good.pdf"
    c2 = canvas.Canvas(str(good_pdf), pagesize=A4)
    c2.drawImage(str(img_path), 20, 200, width=200, height=250)
    c2.setFont("Helvetica", 8)
    c2.drawString(40, 150, f"Supplier GSTIN: {valid_gstin} Invoice No: TEST-999 Total Rs. 500")
    c2.save()

    res_good = extract_pdf_text(good_pdf)
    assert res_good.has_text_layer is True
    assert res_good.has_images is True
    assert res_good.has_valid_gstin is True

    # Verify pipeline chooses OCR for garbage_pdf and TEXT for good_pdf
    db_path = tmp_path / "hybrid_routing.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    try:
        with SessionFactory() as db:
            client = Client(name="Test Co", gstin="24AABCP7364Q1ZU", state_code="24")
            db.add(client)
            db.flush()
            d_bad = Document(
                client_id=client.id,
                original_filename="hidden_garbage.pdf",
                stored_path=str(garbage_pdf),
                sha256="a" * 64,
                mime_type="application/pdf",
                size_bytes=garbage_pdf.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            d_good = Document(
                client_id=client.id,
                original_filename="hidden_good.pdf",
                stored_path=str(good_pdf),
                sha256="b" * 64,
                mime_type="application/pdf",
                size_bytes=good_pdf.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add_all([d_bad, d_good])
            db.commit()
            bad_id, good_id = d_bad.id, d_good.id

        ocr_called: list[str] = []

        def _fake_ocr(p: Path) -> tuple[str, list[list[list[str | None]]]]:
            ocr_called.append(p.name)
            return (
                f"Supplier GSTIN: {valid_gstin}\nInvoice No: OCR-1\n"
                "Invoice Date: 10-06-2026\nGrand Total Rs. 1000.00\n",
                [],
            )

        res1 = process_document(bad_id, session_factory=SessionFactory, ocr_handler=_fake_ocr)
        res2 = process_document(good_id, session_factory=SessionFactory, ocr_handler=_fake_ocr)
        assert res1 is not None and res2 is not None
        assert ocr_called == ["hidden_garbage.pdf"]
        with SessionFactory() as db:
            assert db.get(Document, bad_id).invoice.extraction_method == ExtractionMethod.OCR
            assert db.get(Document, good_id).invoice.extraction_method == ExtractionMethod.TEXT
    finally:
        engine.dispose()


def test_supported_image_draw_unused_import_check() -> None:
    """Quick sanity check ensuring InvoiceExtraction accepts all-None money fields cleanly."""
    from app.schemas import InvoiceExtraction

    ext = InvoiceExtraction()
    assert ext.total_amount is None
    assert ext.taxable_value is None
    assert ext.invoice_date is None
