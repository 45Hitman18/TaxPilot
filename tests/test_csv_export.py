"""Tests for CSV export, formula-injection safety, isolation, audit, and export UI."""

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
from app.exports.csv_export import (
    INVOICE_CSV_HEADERS,
    LINE_ITEM_CSV_HEADERS,
    generate_csv_export,
)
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
def csv_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create a temp DB + storage dir with two clients, two users, and mixed-status invoices."""
    db_path = tmp_path / "csv_export.db"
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
        admin = User(
            email="admin@demo.local",
            full_name="Admin User",
            password_hash="hash",
            role=UserRole.ADMIN,
        )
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
        client1 = Client(name="Navrang Textiles ₹", gstin="24AABCT1234F1ZW", state_code="24")
        client2 = Client(name="Kaveri Cloud", gstin="29AABCK1234M1Z1", state_code="29")
        db.add_all([admin, staff1, staff2, client1, client2])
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
        fy2 = FinancialYear(
            client_id=client2.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        db.add_all([fy1, fy2])
        db.commit()

        yield {
            "db": db,
            "SessionFactory": SessionFactory,
            "settings": settings,
            "admin": admin,
            "staff1": staff1,
            "staff2": staff2,
            "client1": client1,
            "client2": client2,
            "fy1": fy1,
            "fy2": fy2,
        }
    finally:
        db.close()
        engine.dispose()


def _add_invoice(
    db: Session,
    *,
    client: Client,
    fy: FinancialYear,
    approver: User | None,
    status: InvoiceStatus,
    supplier_name: str,
    invoice_number: str,
    invoice_date: date,
    taxable: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    round_off: Decimal,
    total: Decimal,
    sha_char: str,
    description: str = "Cotton Yarn",
) -> Invoice:
    """Insert a Document, Invoice, and InvoiceLine with the requested status."""
    doc_status = DocumentStatus(status.value)
    doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename=f"{sha_char}.pdf",
        stored_path=f"data/uploads/{client.id}/{sha_char * 8}.pdf",
        sha256=sha_char * 64,
        mime_type="application/pdf",
        size_bytes=1024,
        source=DocumentSource.UPLOAD,
        status=doc_status,
    )
    db.add(doc)
    db.flush()

    sup_gstin = generate_fake_gstin(client.state_code)
    inv = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name=supplier_name,
        supplier_gstin=sup_gstin,
        supplier_state_code=sup_gstin[:2],
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number=invoice_number,
        invoice_number_normalized=invoice_number.upper().replace("/", "").replace("-", ""),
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
        approved_by=approver.id if (approver and status == InvoiceStatus.APPROVED) else None,
        approved_at=(
            datetime(2026, 6, 15, 11, 0, tzinfo=UTC)
            if status == InvoiceStatus.APPROVED
            else None
        ),
        override_reason="Verified" if status == InvoiceStatus.APPROVED else None,
    )
    db.add(inv)
    db.flush()

    line = InvoiceLine(
        invoice_id=inv.id,
        line_no=1,
        description=description,
        hsn_sac="5205",
        quantity=Decimal("10.000"),
        unit="KG",
        rate=taxable / Decimal("10"),
        taxable_value=taxable,
        gst_rate=Decimal("18.00"),
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        amount=total - round_off,
    )
    db.add(line)
    db.commit()
    db.refresh(inv)
    return inv


def test_csv_export_totals_bom_injection_and_status_client_isolation(
    csv_env: dict[str, object],
) -> None:
    """Verify BOM, plain 2dp decimals, injection guard, status/client isolation, and audit."""
    db: Session = csv_env["db"]  # type: ignore[assignment]
    settings: Settings = csv_env["settings"]  # type: ignore[assignment]
    staff1: User = csv_env["staff1"]  # type: ignore[assignment]
    staff2: User = csv_env["staff2"]  # type: ignore[assignment]
    client1: Client = csv_env["client1"]  # type: ignore[assignment]
    client2: Client = csv_env["client2"]  # type: ignore[assignment]
    fy1: FinancialYear = csv_env["fy1"]  # type: ignore[assignment]
    fy2: FinancialYear = csv_env["fy2"]  # type: ignore[assignment]

    app1 = _add_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=staff1,
        status=InvoiceStatus.APPROVED,
        supplier_name='=HYPERLINK("http://evil.example","Click")',
        invoice_number="INV/26-27/001",
        invoice_date=date(2026, 5, 10),
        taxable=Decimal("100000.00"),
        cgst=Decimal("9000.00"),
        sgst=Decimal("9000.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("-0.28"),
        total=Decimal("117999.72"),
        sha_char="1",
        description="-Discounted Yarn",
    )
    app2 = _add_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=staff1,
        status=InvoiceStatus.APPROVED,
        supplier_name="Shree Traders",
        invoice_number="+INV-002",
        invoice_date=date(2026, 5, 20),
        taxable=Decimal("2000.00"),
        cgst=Decimal("180.00"),
        sgst=Decimal("180.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("2360.00"),
        sha_char="2",
    )
    # Pending and rejected invoices must NEVER appear
    _add_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=None,
        status=InvoiceStatus.NEEDS_REVIEW,
        supplier_name="Pending Supplier",
        invoice_number="PEND/001",
        invoice_date=date(2026, 5, 21),
        taxable=Decimal("500.00"),
        cgst=Decimal("45.00"),
        sgst=Decimal("45.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("590.00"),
        sha_char="3",
    )
    _add_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=None,
        status=InvoiceStatus.REJECTED,
        supplier_name="Rejected Supplier",
        invoice_number="REJ/001",
        invoice_date=date(2026, 5, 22),
        taxable=Decimal("500.00"),
        cgst=Decimal("45.00"),
        sgst=Decimal("45.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("590.00"),
        sha_char="4",
    )
    # Another client's approved invoice must NEVER appear
    _add_invoice(
        db,
        client=client2,
        fy=fy2,
        approver=staff2,
        status=InvoiceStatus.APPROVED,
        supplier_name="Other Client Supplier",
        invoice_number="OTH/001",
        invoice_date=date(2026, 5, 15),
        taxable=Decimal("9999.00"),
        cgst=Decimal("899.91"),
        sgst=Decimal("899.91"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.18"),
        total=Decimal("11799.00"),
        sha_char="5",
    )

    export_row, dest_path, csv_bytes = generate_csv_export(
        db,
        staff1,
        client1.id,
        variant="invoices",
        settings=settings,
    )
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    assert dest_path.exists()
    assert dest_path.parent == settings.STORAGE_DIR / "exports" / str(client1.id)
    assert export_row.kind == ExportKind.CSV
    assert export_row.invoice_count == 2

    decoded = csv_bytes.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(decoded)))
    assert tuple(rows[0]) == INVOICE_CSV_HEADERS
    data_rows = rows[1:]
    assert len(data_rows) == 2

    # CSV injection guard on text columns, NEVER on negative numeric round_off
    assert data_rows[0][4] == '\'=HYPERLINK("http://evil.example","Click")'
    assert data_rows[0][15] == "-0.28"
    assert data_rows[0][16] == "117999.72"
    assert "," not in data_rows[0][10]  # no thousands separator
    assert data_rows[1][3] == "'+INV-002"
    assert data_rows[0][2] == "10-05-2026"  # DD-MM-YYYY

    # Independent Decimal sum check against DB
    csv_total_sum = sum(Decimal(r[16]) for r in data_rows)
    db_total_sum = (app1.total_amount or Decimal("0.00")) + (app2.total_amount or Decimal("0.00"))
    assert csv_total_sum == db_total_sum == Decimal("120359.72")
    assert export_row.total_amount == db_total_sum

    # Check exported_at set on included invoices only
    db.refresh(app1)
    db.refresh(app2)
    assert app1.exported_at is not None and app2.exported_at is not None

    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "export",
            AuditLog.entity_id == str(export_row.id),
            AuditLog.action == AuditAction.EXPORT,
        )
    )
    assert audit is not None and audit.client_id == client1.id

    # Line items variant
    _, _, line_bytes = generate_csv_export(
        db,
        staff1,
        client1.id,
        variant="line_items",
        month="2026-05",
        settings=settings,
    )
    assert line_bytes.startswith(b"\xef\xbb\xbf")
    line_rows = list(csv.reader(io.StringIO(line_bytes.decode("utf-8-sig"))))
    assert tuple(line_rows[0]) == LINE_ITEM_CSV_HEADERS
    assert len(line_rows) == 3
    assert line_rows[1][3] == "'-Discounted Yarn"
    assert line_rows[2][0] == "'+INV-002"


def test_export_web_routes_preview_download_and_isolation(
    csv_env: dict[str, object],
) -> None:
    """Inbox renders Export UI, preview counts match, and cross-client downloads return 404."""
    db: Session = csv_env["db"]  # type: ignore[assignment]
    SessionFactory = csv_env["SessionFactory"]
    settings: Settings = csv_env["settings"]  # type: ignore[assignment]
    staff1: User = csv_env["staff1"]  # type: ignore[assignment]
    staff2: User = csv_env["staff2"]  # type: ignore[assignment]
    client1: Client = csv_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = csv_env["fy1"]  # type: ignore[assignment]

    _add_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=staff1,
        status=InvoiceStatus.APPROVED,
        supplier_name="Shreeji Solutions",
        invoice_number="INV/01",
        invoice_date=date(2026, 6, 5),
        taxable=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("1180.00"),
        sha_char="6",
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
        user = db_sess.get(User, staff1_id)
        assert user is not None
        return user

    def _as_staff2(db_sess: Session = Depends(get_db)) -> User:
        user = db_sess.get(User, staff2_id)
        assert user is not None
        return user

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _as_staff1
    try:
        with TestClient(app) as client:
            inbox_resp = client.get(f"/clients/{client1.id}/inbox")
            assert inbox_resp.status_code == 200
            assert "Export Approved Invoices" in inbox_resp.text
            assert "Only approved invoices (locked)" in inbox_resp.text
            assert "1 approved invoice(s)" in inbox_resp.text

            preview_may = client.get(f"/clients/{client1.id}/exports/preview?month=2026-05")
            assert preview_may.status_code == 200
            assert "0 approved invoice(s)" in preview_may.text

            preview_jun = client.get(f"/clients/{client1.id}/exports/preview?month=2026-06")
            assert preview_jun.status_code == 200
            assert "1 approved invoice(s)" in preview_jun.text
            assert "1180.00" in preview_jun.text

            post_resp = client.post(
                f"/clients/{client1.id}/exports",
                data={"kind": "csv_invoices", "month": "2026-06"},
            )
            assert post_resp.status_code == 200
            assert post_resp.content.startswith(b"\xef\xbb\xbf")
            assert "Shreeji Solutions" in post_resp.content.decode("utf-8-sig")

            exp = db.scalar(select(Export).where(Export.client_id == client1.id))
            assert exp is not None

            dl_resp = client.get(f"/exports/{exp.id}/download")
            assert dl_resp.status_code == 200
            assert dl_resp.content == post_resp.content

            # Staff2 (no access to client1) gets 404 on export download
            app.dependency_overrides[get_current_user] = _as_staff2
            denied = client.get(f"/exports/{exp.id}/download")
            assert denied.status_code == 404
    finally:
        app.dependency_overrides.clear()
