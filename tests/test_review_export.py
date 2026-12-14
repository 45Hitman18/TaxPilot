"""Tests for structured PDF and Word (.docx) invoice review sheet exports."""

from __future__ import annotations

from collections.abc import Generator
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pdfplumber
import pytest
from docx import Document as DocxDocument
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, get_db
from app.main import create_app
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    User,
    UserRole,
    ValidationResult,
    ValidationSeverity,
)
from app.web.auth import get_current_user


@pytest.fixture()
def review_export_env(
    tmp_path: Path,
) -> Generator[dict[str, object], None, None]:
    """Create an isolated SQLite DB with two clients, two users, and one reviewed invoice."""
    db_path = tmp_path / "review_export.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _conn_record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    test_settings = Settings(
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=tmp_path / "uploads",
        WATCH_DIR=tmp_path / "watch",
        WATCH_ENABLED=False,
        SECRET_KEY="test-review-export-secret-key",
        LLM_PROVIDER="rule",
    )

    with SessionFactory() as db:
        user_a = User(
            email="staff.a@demo.local",
            full_name="Staff A",
            password_hash="hashed",
            role=UserRole.STAFF,
        )
        user_b = User(
            email="staff.b@demo.local",
            full_name="Staff B",
            password_hash="hashed",
            role=UserRole.STAFF,
        )
        client_a = Client(
            name="Navrang Textiles Pvt Ltd",
            gstin="24AABCT1234F1ZW",
            state_code="24",
        )
        client_b = Client(
            name="Kaveri Cloud Pvt Ltd",
            gstin="29AABCK5123D1ZV",
            state_code="29",
        )
        db.add_all([user_a, user_b, client_a, client_b])
        db.flush()

        db.add_all(
            [
                ClientMember(user_id=user_a.id, client_id=client_a.id),
                ClientMember(user_id=user_b.id, client_id=client_b.id),
            ]
        )
        fy_a = FinancialYear(
            client_id=client_a.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        db.add(fy_a)
        db.flush()

        doc = Document(
            client_id=client_a.id,
            financial_year_id=fy_a.id,
            original_filename="shreeji_inv_0190.pdf",
            stored_path=f"{client_a.id}/abc123.pdf",
            sha256="abc123" * 10 + "abcd",
            mime_type="application/pdf",
            size_bytes=4096,
            page_count=1,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.NEEDS_REVIEW,
            uploaded_by=user_a.id,
        )
        db.add(doc)
        db.flush()

        invoice = Invoice(
            document_id=doc.id,
            client_id=client_a.id,
            financial_year_id=fy_a.id,
            supplier_name="Shreeji Office Solutions Pvt. Ltd.",
            supplier_gstin="24AABCS1429B1Z5",
            supplier_state_code="24",
            buyer_name=client_a.name,
            buyer_gstin=client_a.gstin,
            invoice_number="SVO/26-27/0190",
            invoice_number_normalized="SVO26270190",
            invoice_date=date(2026, 12, 8),
            place_of_supply_code="24",
            reverse_charge=False,
            taxable_value=Decimal("40516.10"),
            cgst=Decimal("3646.45"),
            sgst=Decimal("3646.45"),
            igst=Decimal("0.00"),
            cess=Decimal("0.00"),
            round_off=Decimal("0.00"),
            total_amount=Decimal("48309.00"),
            extraction_method=ExtractionMethod.TEXT,
            extractor=ExtractorProvider.RULE,
            status=InvoiceStatus.NEEDS_REVIEW,
            version=2,
            review_note="Verify grand total against printed bill.",
            edited_fields=["supplier_name"],
        )
        db.add(invoice)
        db.flush()

        db.add(
            InvoiceLine(
                invoice_id=invoice.id,
                line_no=1,
                description="Ergonomic Office Chairs",
                hsn_sac="94013000",
                quantity=Decimal("10.000"),
                unit="NOS",
                rate=Decimal("4051.61"),
                taxable_value=Decimal("40516.10"),
                gst_rate=Decimal("18.00"),
                cgst=Decimal("3646.45"),
                sgst=Decimal("3646.45"),
                igst=Decimal("0.00"),
                amount=Decimal("47809.00"),
            )
        )
        db.add(
            ValidationResult(
                invoice_id=invoice.id,
                run_id="run-1",
                rule_code="GRAND_TOTAL_WRONG",
                severity=ValidationSeverity.ERROR,
                field="total_amount",
                message="Grand total does not match sum of taxable value, taxes, and round off.",
                expected="47809.00",
                actual="48309.00",
            )
        )
        db.commit()
        user_a_id = user_a.id
        user_b_id = user_b.id
        invoice_id = invoice.id

    app = create_app()
    active_user_id = {"id": user_a_id}

    def _override_get_db() -> Generator[Session, None, None]:
        s = SessionFactory()
        try:
            yield s
        finally:
            s.close()

    def _current_user(db: Session = Depends(get_db)) -> User:
        u = db.get(User, active_user_id["id"])
        assert u is not None
        return u

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _current_user
    app.state.session_factory = SessionFactory
    app.state.settings = test_settings

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "SessionFactory": SessionFactory,
                "invoice_id": invoice_id,
                "user_a_id": user_a_id,
                "user_b_id": user_b_id,
                "active_user_id": active_user_id,
            }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_download_review_pdf_and_docx_structure(review_export_env: dict[str, object]) -> None:
    """Download review sheet as both PDF and Word (.docx) and verify structure & audit."""
    client: TestClient = review_export_env["client"]  # type: ignore[assignment]
    SessionFactory = review_export_env["SessionFactory"]  # type: ignore[assignment]
    invoice_id: int = review_export_env["invoice_id"]  # type: ignore[assignment]

    # Review page renders both download buttons
    detail = client.get(f"/invoices/{invoice_id}")
    assert detail.status_code == 200
    assert f"/invoices/{invoice_id}/download-review?fmt=pdf" in detail.text
    assert f"/invoices/{invoice_id}/download-review?fmt=docx" in detail.text

    # PDF download
    pdf_resp = client.get(f"/invoices/{invoice_id}/download-review?fmt=pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"].startswith("application/pdf")
    assert "attachment;" in pdf_resp.headers["content-disposition"]
    assert pdf_resp.content.startswith(b"%PDF-")

    with pdfplumber.open(BytesIO(pdf_resp.content)) as pdf:
        pdf_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "SVO/26-27/0190" in pdf_text
    assert "Shreeji Office Solutions Pvt. Ltd." in pdf_text
    assert "24AABCS1429B1Z5" in pdf_text
    assert "48,309.00" in pdf_text
    assert "Ergonomic Office Chairs" in pdf_text
    assert "GRAND_TOTAL_WRONG" in pdf_text

    # Word (.docx) download
    docx_resp = client.get(f"/invoices/{invoice_id}/download-review?fmt=docx")
    assert docx_resp.status_code == 200
    assert "wordprocessingml.document" in docx_resp.headers["content-type"]
    assert "review_SVO_26-27_0190.docx" in docx_resp.headers["content-disposition"]

    word_doc = DocxDocument(BytesIO(docx_resp.content))
    para_text = "\n".join(p.text for p in word_doc.paragraphs)
    table_text = "\n".join(
        cell.text for tbl in word_doc.tables for row in tbl.rows for cell in row.cells
    )
    full_word = f"{para_text}\n{table_text}"
    assert "GST Purchase Invoice Review Sheet" in full_word
    assert "1. Party & Invoice Details" in full_word
    assert "2. Tax & Totals Summary" in full_word
    assert "3. Line Items" in full_word
    assert "4. GST Validation Findings" in full_word
    assert "5. Review & Approval Notes" in full_word
    assert "Shreeji Office Solutions Pvt. Ltd." in full_word
    assert "Ergonomic Office Chairs" in full_word
    assert "GRAND_TOTAL_WRONG" in full_word
    assert "Verify grand total against printed bill." in full_word

    # Unsupported format rejected cleanly
    bad_resp = client.get(f"/invoices/{invoice_id}/download-review?fmt=xlsx")
    assert bad_resp.status_code == 400
    assert "Unsupported review format" in bad_resp.text

    # Audit log recorded both exports
    with SessionFactory() as db:
        exports = db.scalars(
            select(AuditLog).where(
                AuditLog.action == AuditAction.EXPORT,
                AuditLog.field == "review_sheet",
            )
        ).all()
        assert {e.new_value for e in exports} == {"pdf", "docx"}


def test_download_review_enforces_client_isolation(review_export_env: dict[str, object]) -> None:
    """Staff user without membership on the invoice's client gets 404."""
    client: TestClient = review_export_env["client"]  # type: ignore[assignment]
    invoice_id: int = review_export_env["invoice_id"]  # type: ignore[assignment]
    active_user_id: dict[str, int] = review_export_env["active_user_id"]  # type: ignore[assignment]
    user_b_id: int = review_export_env["user_b_id"]  # type: ignore[assignment]

    active_user_id["id"] = user_b_id
    for fmt in ("pdf", "docx"):
        resp = client.get(f"/invoices/{invoice_id}/download-review?fmt={fmt}")
        assert resp.status_code == 404
