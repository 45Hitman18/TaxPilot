"""Tests for monthly/FY Purchase Register aggregation, reconciliation, and exports."""

import csv
import io
from collections.abc import Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.exports.register import REGISTER_HEADERS, build_purchase_register
from app.gst.gstin import generate_fake_gstin
from app.main import create_app
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    Document,
    DocumentSource,
    DocumentStatus,
    Export,
    ExportKind,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    User,
    UserRole,
)
from app.web.auth import get_current_user


@pytest.fixture()
def reg_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create a temp DB + storage dir with two clients, staff, and FY 2026-27."""
    db_path = tmp_path / "register_test.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        LLM_PROVIDER="rule",
    )
    engine = create_app_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionFactory()
    try:
        staff1 = User(
            email="staff1@demo.local",
            full_name="Staff One",
            password_hash="hash",
            role=UserRole.STAFF,
        )
        staff2 = User(
            email="staff2@demo.local",
            full_name="Staff Two",
            password_hash="hash",
            role=UserRole.STAFF,
        )
        client1 = Client(name="Navrang Textiles", gstin="24AABCT1234F1ZW", state_code="24")
        client2 = Client(name="Kaveri Cloud", gstin="29AABCK1234M1Z1", state_code="29")
        db.add_all([staff1, staff2, client1, client2])
        db.flush()

        db.add_all(
            [
                ClientMember(user_id=staff1.id, client_id=client1.id),
                ClientMember(user_id=staff2.id, client_id=client2.id),
            ]
        )
        fy1 = FinancialYear(
            client_id=client1.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        db.add(fy1)
        db.commit()

        yield {
            "db": db,
            "SessionFactory": SessionFactory,
            "settings": settings,
            "staff1": staff1,
            "staff2": staff2,
            "client1": client1,
            "client2": client2,
            "fy1": fy1,
        }
    finally:
        db.close()
        engine.dispose()


def _insert_reg_invoice(
    db: Session,
    *,
    client: Client,
    fy: FinancialYear,
    status: InvoiceStatus,
    supplier_name: str,
    supplier_state: str,
    invoice_number: str,
    invoice_date: date,
    upload_at: datetime,
    taxable: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    round_off: Decimal,
    total: Decimal,
    gst_rate: Decimal,
    sha_char: str,
) -> Invoice:
    """Insert a Document (with explicit upload_at), Invoice, and InvoiceLine."""
    doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename=f"{sha_char}.pdf",
        stored_path=f"data/uploads/{client.id}/{sha_char * 8}.pdf",
        sha256=sha_char * 64,
        mime_type="application/pdf",
        size_bytes=1024,
        source=DocumentSource.UPLOAD,
        status=DocumentStatus(status.value),
        created_at=upload_at,
    )
    db.add(doc)
    db.flush()

    inv = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name=supplier_name,
        supplier_gstin=generate_fake_gstin(supplier_state),
        supplier_state_code=supplier_state,
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number=invoice_number,
        invoice_number_normalized=invoice_number.upper().replace("/", ""),
        invoice_date=invoice_date,
        place_of_supply_code=client.state_code,
        reverse_charge=False,
        taxable_value=taxable,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        cess=Decimal("0.00"),
        round_off=round_off,
        total_amount=total,
        extraction_method=ExtractionMethod.TEXT,
        extractor=ExtractorProvider.RULE,
        status=status,
    )
    db.add(inv)
    db.flush()

    db.add(
        InvoiceLine(
            invoice_id=inv.id,
            line_no=1,
            description="Item",
            hsn_sac="5205",
            quantity=Decimal("1.000"),
            unit="NOS",
            rate=taxable,
            taxable_value=taxable,
            gst_rate=gst_rate,
            cgst=cgst,
            sgst=sgst,
            igst=igst,
            amount=total - round_off,
        )
    )
    db.commit()
    return inv


def test_register_decimal_drift_invoice_date_month_and_reconciliation(
    reg_env: dict[str, object],
) -> None:
    """Verify 0.10+0.20 Decimal exactness, invoice_date month placement, and summaries."""
    db: Session = reg_env["db"]  # type: ignore[assignment]
    staff1: User = reg_env["staff1"]  # type: ignore[assignment]
    client1: Client = reg_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = reg_env["fy1"]  # type: ignore[assignment]

    # Uploaded in July, but invoice_date is in May -> must appear in May, NOT July!
    # Also uses 0.10 + 0.20 totals to verify zero float rounding drift.
    inv1 = _insert_reg_invoice(
        db,
        client=client1,
        fy=fy1,
        status=InvoiceStatus.APPROVED,
        supplier_name="Alpha Yarn",
        supplier_state="24",
        invoice_number="AY/001",
        invoice_date=date(2026, 5, 10),
        upload_at=datetime(2026, 7, 2, 10, 0, tzinfo=UTC),
        taxable=Decimal("0.10"),
        cgst=Decimal("0.00"),
        sgst=Decimal("0.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("0.10"),
        gst_rate=Decimal("0.00"),
        sha_char="1",
    )
    inv2 = _insert_reg_invoice(
        db,
        client=client1,
        fy=fy1,
        status=InvoiceStatus.APPROVED,
        supplier_name="Beta Steel",
        supplier_state="27",
        invoice_number="BS/002",
        invoice_date=date(2026, 5, 12),
        upload_at=datetime(2026, 7, 3, 10, 0, tzinfo=UTC),
        taxable=Decimal("0.20"),
        cgst=Decimal("0.00"),
        sgst=Decimal("0.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("0.20"),
        gst_rate=Decimal("18.00"),
        sha_char="2",
    )
    # Unapproved invoice in May -> must be excluded and counted in unapproved_count
    _insert_reg_invoice(
        db,
        client=client1,
        fy=fy1,
        status=InvoiceStatus.NEEDS_REVIEW,
        supplier_name="Pending Co",
        supplier_state="24",
        invoice_number="PEND/003",
        invoice_date=date(2026, 5, 20),
        upload_at=datetime(2026, 5, 20, 10, 0, tzinfo=UTC),
        taxable=Decimal("500.00"),
        cgst=Decimal("45.00"),
        sgst=Decimal("45.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("590.00"),
        gst_rate=Decimal("18.00"),
        sha_char="3",
    )

    may_report = build_purchase_register(db, staff1, client1.id, fy_id=fy1.id, month=5)
    assert len(may_report.rows) == 2
    assert may_report.totals.total_amount == Decimal("0.30")
    assert may_report.db_total_amount == Decimal("0.30")
    assert may_report.reconciled is True
    assert may_report.unapproved_count == 1
    expected_db_sum = inv1.total_amount + inv2.total_amount  # type: ignore[operator]
    assert may_report.totals.total_amount == expected_db_sum
    assert len(may_report.rate_summary) == 2
    assert len(may_report.top_suppliers) == 2

    # July must be empty despite upload_at in July!
    july_report = build_purchase_register(db, staff1, client1.id, fy_id=fy1.id, month=7)
    assert len(july_report.rows) == 0
    assert july_report.totals.total_amount == Decimal("0.00")
    assert july_report.reconciled is True


def test_register_web_routes_empty_state_csv_print_and_isolation(
    reg_env: dict[str, object],
) -> None:
    """Verify /register UI, empty month state, CSV/HTML downloads + audit, and 404 isolation."""
    db: Session = reg_env["db"]  # type: ignore[assignment]
    SessionFactory = reg_env["SessionFactory"]
    settings: Settings = reg_env["settings"]  # type: ignore[assignment]
    staff1: User = reg_env["staff1"]  # type: ignore[assignment]
    staff2: User = reg_env["staff2"]  # type: ignore[assignment]
    client1: Client = reg_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = reg_env["fy1"]  # type: ignore[assignment]

    _insert_reg_invoice(
        db,
        client=client1,
        fy=fy1,
        status=InvoiceStatus.APPROVED,
        supplier_name="Shreeji Solutions",
        supplier_state="24",
        invoice_number="SS/101",
        invoice_date=date(2026, 6, 15),
        upload_at=datetime(2026, 6, 15, 11, 0, tzinfo=UTC),
        taxable=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("1180.00"),
        gst_rate=Decimal("18.00"),
        sha_char="4",
    )

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_get_db() -> Generator[Session, None, None]:
        session = SessionFactory()
        try:
            yield session
        finally:
            session.close()

    staff1_id = staff1.id
    staff2_id = staff2.id

    def _as_staff1(db_sess: Session = Depends(get_db)) -> User:
        u = db_sess.get(User, staff1_id)
        assert u is not None
        return u

    def _as_staff2(db_sess: Session = Depends(get_db)) -> User:
        u = db_sess.get(User, staff2_id)
        assert u is not None
        return u

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _as_staff1
    try:
        with TestClient(app) as client:
            # Empty month (August)
            empty_page = client.get(f"/clients/{client1.id}/register?fy_id={fy1.id}&month=8")
            assert empty_page.status_code == 200
            assert "No approved purchase invoices found" in empty_page.text

            # June page with 1 invoice + reconciliation check
            june_page = client.get(f"/clients/{client1.id}/register?fy_id={fy1.id}&month=6")
            assert june_page.status_code == 200
            assert "Register total equals the sum of 1 approved invoice(s)" in june_page.text
            assert "Shreeji Solutions" in june_page.text

            # CSV download -> Export + AuditLog
            csv_resp = client.get(f"/clients/{client1.id}/register/csv?fy_id={fy1.id}&month=6")
            assert csv_resp.status_code == 200
            assert csv_resp.content.startswith(b"\xef\xbb\xbf")
            rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            assert tuple(rows[0]) == REGISTER_HEADERS
            assert rows[-1][0] == "TOTAL"
            assert rows[-1][-1] == "1180.00"

            # Printable HTML download -> A4 landscape + Export + AuditLog
            html_resp = client.get(f"/clients/{client1.id}/register/print?fy_id={fy1.id}&month=6")
            assert html_resp.status_code == 200
            assert "A4 landscape" in html_resp.text
            assert "Shreeji Solutions" in html_resp.text

            exports = db.scalars(select(Export).where(Export.client_id == client1.id)).all()
            assert {e.kind for e in exports} == {
                ExportKind.REGISTER_CSV,
                ExportKind.REGISTER_HTML,
            }
            audits = db.scalars(
                select(AuditLog).where(
                    AuditLog.client_id == client1.id,
                    AuditLog.action == AuditAction.EXPORT,
                )
            ).all()
            assert len(audits) == 2

            # Staff2 blocked with 404
            app.dependency_overrides[get_current_user] = _as_staff2
            assert client.get(f"/clients/{client1.id}/register").status_code == 404
    finally:
        app.dependency_overrides.clear()
