"""Tests for duplicate invoice, duplicate file, possible duplicate, isolation, and re-checks."""

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.extraction import normalize_invoice_number, process_document
from app.gst.gstin import generate_fake_gstin
from app.models import (
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceLine,
    ValidationResult,
)
from app.samples.models import (
    SyntheticBuyer,
    SyntheticInvoiceSpec,
    SyntheticLineSpec,
    SyntheticSupplier,
)
from app.samples.pdf_renderer import render_invoice_pdf
from app.samples.words import amount_in_words
from app.services.uploads import ingest_uploads
from app.validation import (
    capture_duplicate_scope,
    recheck_duplicates_after_delete,
    recheck_duplicates_after_edit,
    revalidate_invoice,
)


def _setup_test_db(tmp_path: Path) -> tuple[sessionmaker[Session], Settings, object]:
    """Create isolated SQLite database and test settings."""
    db_path = tmp_path / "dup_test.db"
    storage_dir = tmp_path / "uploads"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        MAX_UPLOAD_MB=5,
        WORKER_THREADS=1,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )
    return SessionFactory, settings, engine


def _seed_client_and_fys(
    db: Session,
    *,
    name: str = "Navrang Textiles Pvt Ltd",
    gstin: str = "24AABCT1234F1ZW",
    state_code: str = "24",
) -> tuple[Client, FinancialYear, FinancialYear]:
    """Create a client with FY 2025-26 and FY 2026-27."""
    client = Client(name=name, gstin=gstin, state_code=state_code)
    db.add(client)
    db.flush()
    fy_prev = FinancialYear(
        client_id=client.id,
        label="2025-26",
        start_date=date(2025, 4, 1),
        end_date=date(2026, 3, 31),
    )
    fy_curr = FinancialYear(
        client_id=client.id,
        label="2026-27",
        start_date=date(2026, 4, 1),
        end_date=date(2027, 3, 31),
    )
    db.add_all([fy_prev, fy_curr])
    db.flush()
    return client, fy_prev, fy_curr


def _create_clean_invoice(
    db: Session,
    *,
    client: Client,
    fy: FinancialYear,
    supplier_gstin: str,
    supplier_name: str = "Shree Traders",
    invoice_number: str = "INV/26-27/0045",
    invoice_date: date = date(2026, 6, 15),
    taxable: Decimal = Decimal("10000.00"),
    tax_half: Decimal = Decimal("900.00"),
    total: Decimal = Decimal("11800.00"),
    sha256: str | None = None,
    filename: str = "inv.pdf",
    created_at: datetime | None = None,
    settings: Settings | None = None,
) -> tuple[Document, Invoice]:
    """Persist a clean Document + Invoice row and run validation."""
    stamp = created_at or datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    digest_seed = f"{client.id}_{invoice_number}_{stamp.timestamp()}".encode().hex()
    digest = sha256 or digest_seed[:64].ljust(64, "a")
    doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename=filename,
        stored_path=f"/tmp/{digest}.pdf",
        sha256=digest,
        mime_type="application/pdf",
        size_bytes=1234,
        source=DocumentSource.UPLOAD,
        status=DocumentStatus.EXTRACTED,
        created_at=stamp,
    )
    db.add(doc)
    db.flush()

    supplier_state = supplier_gstin[:2]
    is_intra = supplier_state == client.state_code
    invoice = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name=supplier_name,
        supplier_gstin=supplier_gstin,
        supplier_state_code=supplier_state,
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number=invoice_number,
        invoice_number_normalized=normalize_invoice_number(invoice_number),
        invoice_date=invoice_date,
        place_of_supply_code=client.state_code,
        reverse_charge=False,
        taxable_value=taxable,
        cgst=tax_half if is_intra else Decimal("0.00"),
        sgst=tax_half if is_intra else Decimal("0.00"),
        igst=Decimal("0.00") if is_intra else tax_half * 2,
        cess=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total_amount=total,
        extraction_method=ExtractionMethod.TEXT,
        extractor=ExtractorProvider.RULE,
        field_confidence={"supplier_gstin": {"confidence": 0.99}},
        lines=[
            InvoiceLine(
                line_no=1,
                description="Cotton Yarn",
                hsn_sac="5205",
                quantity=Decimal("10.000"),
                unit="KG",
                rate=taxable / Decimal("10"),
                taxable_value=taxable,
                gst_rate=Decimal("18.00"),
                cgst=tax_half if is_intra else Decimal("0.00"),
                sgst=tax_half if is_intra else Decimal("0.00"),
                igst=Decimal("0.00") if is_intra else tax_half * 2,
                amount=total,
            )
        ],
    )
    db.add(invoice)
    db.flush()
    revalidate_invoice(db, invoice, settings=settings)
    db.flush()
    return doc, invoice


def test_duplicate_invoice_same_fy_and_normalization_and_scopes(tmp_path: Path) -> None:
    """Verify DUPLICATE_INVOICE flags later invoice and respects FY, supplier, and client scope."""
    SessionFactory, settings, engine = _setup_test_db(tmp_path)
    supplier_gj = generate_fake_gstin("24", random.Random(101))
    other_supplier_gj = generate_fake_gstin("24", random.Random(102))
    t0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

    try:
        with SessionFactory() as db:
            c1, c1_prev_fy, c1_curr_fy = _seed_client_and_fys(db)
            c2, _, c2_curr_fy = _seed_client_and_fys(
                db, name="Sahyadri Precision", gstin="27AAACM3025E1ZZ", state_code="27"
            )

            # Original invoice in c1 FY 2026-27
            d_orig, inv_orig = _create_clean_invoice(
                db,
                client=c1,
                fy=c1_curr_fy,
                supplier_gstin=supplier_gj,
                supplier_name="Shree Traders",
                invoice_number="INV/26-27/0045",
                invoice_date=date(2026, 6, 15),
                sha256="1" * 64,
                created_at=t0,
                settings=settings,
            )
            # Duplicate with punctuation variation in same client + FY
            d_dup, inv_dup = _create_clean_invoice(
                db,
                client=c1,
                fy=c1_curr_fy,
                supplier_gstin=supplier_gj,
                supplier_name="Shree Traders",
                invoice_number="INV-26-27-0045",
                invoice_date=date(2026, 6, 20),
                total=Decimal("11801.00"),
                sha256="2" * 64,
                created_at=t0 + timedelta(hours=1),
                settings=settings,
            )
            # Different FY (2025-26) -> NOT duplicate
            d_diff_fy, _ = _create_clean_invoice(
                db,
                client=c1,
                fy=c1_prev_fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV/26-27/0045",
                invoice_date=date(2026, 3, 15),
                sha256="3" * 64,
                created_at=t0 + timedelta(hours=2),
                settings=settings,
            )
            # Different supplier GSTIN in same FY -> NOT duplicate
            d_diff_sup, _ = _create_clean_invoice(
                db,
                client=c1,
                fy=c1_curr_fy,
                supplier_gstin=other_supplier_gj,
                invoice_number="INV/26-27/0045",
                invoice_date=date(2026, 6, 22),
                sha256="4" * 64,
                created_at=t0 + timedelta(hours=3),
                settings=settings,
            )
            # Same supplier + invoice number under DIFFERENT client -> isolation (NOT duplicate)
            d_other_client, _ = _create_clean_invoice(
                db,
                client=c2,
                fy=c2_curr_fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV/26-27/0045",
                invoice_date=date(2026, 6, 20),
                taxable=Decimal("10000.00"),
                tax_half=Decimal("900.00"),
                total=Decimal("11800.00"),
                sha256="1" * 64,  # even identical SHA-256 across clients is isolated!
                created_at=t0 + timedelta(hours=4),
                settings=settings,
            )
            db.commit()

            assert d_orig.status == DocumentStatus.EXTRACTED
            assert d_dup.status == DocumentStatus.NEEDS_REVIEW
            assert d_diff_fy.status == DocumentStatus.EXTRACTED
            assert d_diff_sup.status == DocumentStatus.EXTRACTED
            assert d_other_client.status == DocumentStatus.EXTRACTED

            dup_findings = db.scalars(
                select(ValidationResult).where(
                    ValidationResult.invoice_id == inv_dup.id,
                    ValidationResult.rule_code == "DUPLICATE_INVOICE",
                )
            ).all()
            assert len(dup_findings) == 1
            msg = dup_findings[0].message
            assert "INV/26-27/0045" in msg
            assert "Shree Traders" in msg
            assert f"invoice #{inv_orig.id}" in msg
            assert "12 Dec 2026" in msg
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_duplicate_file_upload_creates_document_and_flags_later(tmp_path: Path) -> None:
    """Verify uploading identical file twice creates both docs and flags later DUPLICATE_FILE."""
    SessionFactory, settings, engine = _setup_test_db(tmp_path)
    supplier_gj = generate_fake_gstin("24", random.Random(105))
    pdf_path = tmp_path / "sample_dup_file.pdf"
    render_invoice_pdf(
        SyntheticInvoiceSpec(
            buyer=SyntheticBuyer(
                slug="navrang-textiles",
                name="Navrang Textiles Pvt Ltd",
                gstin="24AABCT1234F1ZW",
                state_code="24",
                address="Naroda, Ahmedabad",
            ),
            supplier=SyntheticSupplier(
                name="Narmada Fasteners",
                gstin=supplier_gj,
                state_code="24",
                address="12 GIDC, Surat",
            ),
            supplier_gstin=supplier_gj,
            invoice_number="NF-7788",
            invoice_date=date(2026, 7, 10),
            place_of_supply_name="Gujarat",
            place_of_supply_code="24",
            reverse_charge=False,
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            igst=Decimal("0.00"),
            cess=Decimal("0.00"),
            round_off=Decimal("0.00"),
            total_amount=Decimal("1180.00"),
            amount_in_words=amount_in_words(Decimal("1180.00")),
            lines=[
                SyntheticLineSpec(
                    line_no=1,
                    description="Steel Bolts",
                    hsn_sac="7318",
                    quantity=Decimal("10.000"),
                    unit="BOX",
                    rate=Decimal("100.00"),
                    taxable_value=Decimal("1000.00"),
                    gst_rate=Decimal("18"),
                    cgst=Decimal("90.00"),
                    sgst=Decimal("90.00"),
                    igst=Decimal("0.00"),
                    amount=Decimal("1180.00"),
                )
            ],
            template="classic_boxed",
            file_name="sample_dup_file.pdf",
        ),
        pdf_path,
    )
    raw = pdf_path.read_bytes()

    try:
        with SessionFactory() as db:
            client, _, _ = _seed_client_and_fys(db)
            db.commit()
            client_id = client.id

        with SessionFactory() as db:
            docs = await ingest_uploads(
                db,
                client_id=client_id,
                user_id=None,
                files=[
                    UploadFile(filename="first_upload.pdf", file=BytesIO(raw)),
                    UploadFile(filename="second_upload.pdf", file=BytesIO(raw)),
                ],
                settings=settings,
            )
            assert len(docs) == 2
            doc1_id, doc2_id = docs[0].id, docs[1].id

        res1 = process_document(doc1_id, session_factory=SessionFactory, settings=settings)
        res2 = process_document(doc2_id, session_factory=SessionFactory, settings=settings)
        assert res1 is not None and res1.status == DocumentStatus.EXTRACTED
        assert res2 is not None and res2.status == DocumentStatus.NEEDS_REVIEW

        with SessionFactory() as db:
            inv2 = db.scalar(select(Invoice).where(Invoice.document_id == doc2_id))
            assert inv2 is not None
            codes = {
                r.rule_code: r.message
                for r in db.scalars(
                    select(ValidationResult).where(ValidationResult.invoice_id == inv2.id)
                ).all()
            }
            assert "DUPLICATE_FILE" in codes
            assert "DUPLICATE_INVOICE" in codes
            assert f"document #{doc1_id}" in codes["DUPLICATE_FILE"]
            assert "first_upload.pdf" in codes["DUPLICATE_FILE"]
    finally:
        engine.dispose()


def test_possible_duplicate_warning_and_edit_delete_recheck(tmp_path: Path) -> None:
    """Verify POSSIBLE_DUPLICATE and full re-checking when an invoice is edited or deleted."""
    SessionFactory, settings, engine = _setup_test_db(tmp_path)
    supplier_gj = generate_fake_gstin("24", random.Random(109))
    t0 = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)

    try:
        with SessionFactory() as db:
            client, _, fy = _seed_client_and_fys(db)

            # Pair 1: Different invoice numbers, same supplier + date + total -> POSSIBLE_DUPLICATE
            d_p1, inv_p1 = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV-100",
                invoice_date=date(2026, 8, 1),
                total=Decimal("11800.00"),
                sha256="a" * 64,
                created_at=t0,
                settings=settings,
            )
            d_p2, inv_p2 = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV-101",
                invoice_date=date(2026, 8, 1),
                total=Decimal("11800.00"),
                sha256="b" * 64,
                created_at=t0 + timedelta(minutes=10),
                settings=settings,
            )
            assert d_p1.status == DocumentStatus.EXTRACTED
            assert d_p2.status == DocumentStatus.EXTRACTED  # Warning alone doesn't force review
            p2_warnings = db.scalars(
                select(ValidationResult).where(
                    ValidationResult.invoice_id == inv_p2.id,
                    ValidationResult.rule_code == "POSSIBLE_DUPLICATE",
                )
            ).all()
            assert len(p2_warnings) == 1
            assert f"invoice #{inv_p1.id}" in p2_warnings[0].message

            # Pair 2: Exact DUPLICATE_INVOICE, then edit date to swap earlier/later order!
            d_a, inv_a = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV-200",
                invoice_date=date(2026, 9, 10),
                sha256="c" * 64,
                created_at=t0,
                settings=settings,
            )
            d_b, inv_b = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="INV/200",
                invoice_date=date(2026, 9, 15),
                taxable=Decimal("20000.00"),
                tax_half=Decimal("1800.00"),
                total=Decimal("23600.00"),
                sha256="d" * 64,
                created_at=t0 + timedelta(minutes=5),
                settings=settings,
            )
            assert d_a.status == DocumentStatus.EXTRACTED
            assert d_b.status == DocumentStatus.NEEDS_REVIEW

            # Edit inv_a's invoice_date to swap order so inv_b becomes original and inv_a duplicate!
            inv_a = db.scalar(
                select(Invoice)
                .options(selectinload(Invoice.document), selectinload(Invoice.lines))
                .where(Invoice.id == inv_a.id)
            )
            assert inv_a is not None
            prev_scope = capture_duplicate_scope(inv_a)
            inv_a.invoice_date = date(2026, 9, 25)
            updated_ids = recheck_duplicates_after_edit(
                db, inv_a, previous_scope=prev_scope, settings=settings
            )
            db.commit()

            assert set(updated_ids) == {inv_a.id, inv_b.id}
            db.refresh(d_a)
            db.refresh(d_b)
            assert d_b.status == DocumentStatus.EXTRACTED
            assert d_a.status == DocumentStatus.NEEDS_REVIEW

            # Now delete inv_b -> inv_a must lose DUPLICATE_INVOICE and return to EXTRACTED
            inv_b = db.scalar(
                select(Invoice)
                .options(selectinload(Invoice.document))
                .where(Invoice.id == inv_b.id)
            )
            assert inv_b is not None
            deleted_scope = capture_duplicate_scope(inv_b)
            db.delete(inv_b)
            db.flush()
            survivors = recheck_duplicates_after_delete(
                db, deleted_scope=deleted_scope, settings=settings
            )
            db.commit()

            assert inv_a.id in survivors
            db.refresh(d_a)
            assert d_a.status == DocumentStatus.EXTRACTED
            remaining_dup = db.scalars(
                select(ValidationResult).where(
                    ValidationResult.invoice_id == inv_a.id,
                    ValidationResult.rule_code == "DUPLICATE_INVOICE",
                )
            ).all()
            assert remaining_dup == []
    finally:
        engine.dispose()


def test_ocr_homoglyph_duplicate_matching_is_guarded(tmp_path: Path) -> None:
    """Verify OCR homoglyphs ('I' vs '1') catch OCR duplicates while guarding TEXT invoices."""
    SessionFactory, settings, engine = _setup_test_db(tmp_path)
    supplier_gj = generate_fake_gstin("24", random.Random(115))
    t0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

    try:
        with SessionFactory() as db:
            client, _, fy = _seed_client_and_fys(db)
            d_orig, _ = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="SI26/0075",
                invoice_date=date(2026, 5, 1),
                sha256="1" * 64,
                created_at=t0,
                settings=settings,
            )
            # A TEXT invoice with S126/0075 (different series) must not match via OCR homoglyph
            d_text_diff, inv_text_diff = _create_clean_invoice(
                db,
                client=client,
                fy=fy,
                supplier_gstin=supplier_gj,
                invoice_number="S126/0075",
                invoice_date=date(2026, 5, 2),
                sha256="2" * 64,
                created_at=t0 + timedelta(minutes=1),
                settings=settings,
            )
            assert d_orig.status == DocumentStatus.EXTRACTED
            assert d_text_diff.status == DocumentStatus.EXTRACTED

            # Flip to OCR extraction method and re-validate -> now catches DUPLICATE_INVOICE
            inv_text_diff.extraction_method = ExtractionMethod.OCR
            revalidate_invoice(db, inv_text_diff, settings=settings)
            db.commit()

            db.refresh(d_orig)
            db.refresh(d_text_diff)
            assert d_orig.status == DocumentStatus.EXTRACTED
            assert d_text_diff.status == DocumentStatus.NEEDS_REVIEW
            codes = {
                r.rule_code
                for r in db.scalars(
                    select(ValidationResult).where(ValidationResult.invoice_id == inv_text_diff.id)
                ).all()
            }
            assert "DUPLICATE_INVOICE" in codes
    finally:
        engine.dispose()
