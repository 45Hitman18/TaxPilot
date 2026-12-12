"""Tests for Tally XML voucher export, XSD validation, settings UI, and isolation."""

from collections.abc import Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.exports.tally_xml import (
    TallyExportError,
    build_tally_xml_bytes,
    generate_tally_xml_export,
    validate_tally_xml_bytes,
)
from app.gst.gstin import generate_fake_gstin
from app.main import create_app
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    ClientSettings,
    Document,
    DocumentSource,
    DocumentStatus,
    ExportKind,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceStatus,
    User,
    UserRole,
)
from app.web.auth import get_current_user


@pytest.fixture()
def tally_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create a temp DB + storage dir with two clients, settings, admin, and staff."""
    db_path = tmp_path / "tally_test.db"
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
        client1 = Client(name="Navrang Textiles Pvt Ltd", gstin="24AABCT1234F1ZW", state_code="24")
        client2 = Client(name="Kaveri Cloud", gstin="29AABCK1234M1Z1", state_code="29")
        db.add_all([admin, staff1, client1, client2])
        db.flush()

        db.add(ClientMember(user_id=staff1.id, client_id=client1.id))
        db.add_all(
            [
                ClientSettings(
                    client_id=client1.id,
                    tally_company_name="Navrang Textiles FY26-27",
                    purchase_ledger="GST Purchases",
                    input_cgst_ledger="CGST Input Credit",
                    input_sgst_ledger="SGST Input Credit",
                    input_igst_ledger="IGST Input Credit",
                    round_off_ledger="Rounding Diff",
                ),
                ClientSettings(client_id=client2.id, tally_company_name="Kaveri Cloud"),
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
            "client1": client1,
            "client2": client2,
            "fy1": fy1,
            "fy2": fy2,
        }
    finally:
        db.close()
        engine.dispose()


def _seed_tally_invoice(
    db: Session,
    *,
    client: Client,
    fy: FinancialYear,
    approver: User | None,
    status: InvoiceStatus,
    supplier_name: str,
    supplier_state: str,
    invoice_number: str,
    invoice_date: date,
    pos_code: str,
    taxable: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    round_off: Decimal,
    total: Decimal,
    sha_char: str,
) -> Invoice:
    """Insert a Document + Invoice row for Tally XML tests."""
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
    )
    db.add(doc)
    db.flush()

    sup_gstin = generate_fake_gstin(supplier_state)
    inv = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name=supplier_name,
        supplier_gstin=sup_gstin,
        supplier_state_code=supplier_state,
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number=invoice_number,
        invoice_number_normalized=invoice_number.upper().replace("/", "").replace("-", ""),
        invoice_date=invoice_date,
        place_of_supply_code=pos_code,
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
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv


def test_tally_xml_intra_inter_roundoff_escaping_and_xsd(
    tally_env: dict[str, object],
) -> None:
    """Verify voucher balance, XML escaping, custom ledgers, XSD pass/fail, and isolation."""
    db: Session = tally_env["db"]  # type: ignore[assignment]
    settings: Settings = tally_env["settings"]  # type: ignore[assignment]
    admin: User = tally_env["admin"]  # type: ignore[assignment]
    client1: Client = tally_env["client1"]  # type: ignore[assignment]
    client2: Client = tally_env["client2"]  # type: ignore[assignment]
    fy1: FinancialYear = tally_env["fy1"]  # type: ignore[assignment]
    fy2: FinancialYear = tally_env["fy2"]  # type: ignore[assignment]

    # Intra-state with negative round-off & special XML chars + control char
    _seed_tally_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=admin,
        status=InvoiceStatus.APPROVED,
        supplier_name='A & B <"Precision">\x00 Tools',
        supplier_state="24",
        invoice_number="INV/26-27/001",
        invoice_date=date(2026, 5, 10),
        pos_code="24",
        taxable=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("-0.28"),
        total=Decimal("1179.72"),
        sha_char="1",
    )
    # Inter-state (IGST) with positive round-off
    _seed_tally_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=admin,
        status=InvoiceStatus.APPROVED,
        supplier_name="Deccan Metals",
        supplier_state="27",
        invoice_number="DM-202",
        invoice_date=date(2026, 5, 12),
        pos_code="24",
        taxable=Decimal("2000.00"),
        cgst=Decimal("0.00"),
        sgst=Decimal("0.00"),
        igst=Decimal("360.00"),
        round_off=Decimal("0.40"),
        total=Decimal("2360.40"),
        sha_char="2",
    )
    # Unapproved & other client invoices must be excluded
    _seed_tally_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=None,
        status=InvoiceStatus.NEEDS_REVIEW,
        supplier_name="Pending Co",
        supplier_state="24",
        invoice_number="PEND-1",
        invoice_date=date(2026, 5, 15),
        pos_code="24",
        taxable=Decimal("500.00"),
        cgst=Decimal("45.00"),
        sgst=Decimal("45.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("590.00"),
        sha_char="3",
    )
    _seed_tally_invoice(
        db,
        client=client2,
        fy=fy2,
        approver=admin,
        status=InvoiceStatus.APPROVED,
        supplier_name="Other Client Co",
        supplier_state="29",
        invoice_number="OTH-1",
        invoice_date=date(2026, 5, 15),
        pos_code="29",
        taxable=Decimal("500.00"),
        cgst=Decimal("45.00"),
        sgst=Decimal("45.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("590.00"),
        sha_char="4",
    )

    export_row, dest_path, xml_bytes = generate_tally_xml_export(
        db,
        admin,
        client1.id,
        settings=settings,
    )
    assert export_row.kind == ExportKind.TALLY_XML
    assert export_row.invoice_count == 2
    assert dest_path.exists()
    validate_tally_xml_bytes(xml_bytes)

    root = etree.fromstring(xml_bytes)
    assert root.findtext(".//SVCURRENTCOMPANY") == "Navrang Textiles FY26-27"

    ledgers = root.findall(".//REQUESTDATA/TALLYMESSAGE/LEDGER")
    vouchers = root.findall(".//REQUESTDATA/TALLYMESSAGE/VOUCHER")
    assert len(ledgers) == 2
    assert len(vouchers) == 2

    # First TALLYMESSAGE elements are LEDGER masters, followed by VOUCHERs
    messages = root.findall(".//REQUESTDATA/TALLYMESSAGE")
    assert messages[0].find("LEDGER") is not None
    assert messages[1].find("LEDGER") is not None
    assert messages[2].find("VOUCHER") is not None
    assert messages[3].find("VOUCHER") is not None

    # Escaped supplier name in LEDGER NAME.LIST and VOUCHER
    assert ledgers[0].findtext("NAME.LIST/NAME") == 'A & B <"Precision"> Tools'

    # Check custom ledger names & exact signed balance == 0.00 on every voucher
    all_ledger_names: set[str] = set()
    for vch in vouchers:
        entries = vch.findall("ALLLEDGERENTRIES.LIST")
        signed_sum = Decimal("0.00")
        for entry in entries:
            all_ledger_names.add(entry.findtext("LEDGERNAME") or "")
            signed_sum += Decimal(entry.findtext("AMOUNT") or "0.00")
        assert signed_sum == Decimal("0.00")

    assert "GST Purchases" in all_ledger_names
    assert "CGST Input Credit" in all_ledger_names
    assert "SGST Input Credit" in all_ledger_names
    assert "IGST Input Credit" in all_ledger_names
    assert "Rounding Diff" in all_ledger_names
    assert "Pending Co" not in all_ledger_names
    assert "Other Client Co" not in all_ledger_names

    # XSD fails when a required element (e.g. DATE) is removed
    broken_root = etree.fromstring(xml_bytes)
    first_date = broken_root.find(".//VOUCHER/DATE")
    assert first_date is not None and first_date.getparent() is not None
    first_date.getparent().remove(first_date)
    with pytest.raises(TallyExportError, match="XSD validation"):
        broken_bytes = etree.tostring(broken_root, encoding="utf-8", xml_declaration=True)
        validate_tally_xml_bytes(broken_bytes)


def test_tally_xml_rejects_unbalanced_voucher(tally_env: dict[str, object]) -> None:
    """Unbalanced invoice raises TallyExportError naming the invoice."""
    db: Session = tally_env["db"]  # type: ignore[assignment]
    admin: User = tally_env["admin"]  # type: ignore[assignment]
    client1: Client = tally_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = tally_env["fy1"]  # type: ignore[assignment]

    inv = _seed_tally_invoice(
        db,
        client=client1,
        fy=fy1,
        approver=admin,
        status=InvoiceStatus.APPROVED,
        supplier_name="Bad Math Co",
        supplier_state="24",
        invoice_number="BAD-999",
        invoice_date=date(2026, 5, 10),
        pos_code="24",
        taxable=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total=Decimal("1200.00"),  # unbalanced by 20.00
        sha_char="8",
    )
    client_settings = db.get(ClientSettings, client1.id)
    assert client_settings is not None
    with pytest.raises(TallyExportError, match="BAD-999"):
        build_tally_xml_bytes(client=client1, client_settings=client_settings, invoices=[inv])


def test_client_settings_page_admin_audit_and_staff_block(
    tally_env: dict[str, object],
) -> None:
    """Admin can edit ledger/company settings (audited); non-admin staff receives 403."""
    db: Session = tally_env["db"]  # type: ignore[assignment]
    SessionFactory = tally_env["SessionFactory"]
    settings: Settings = tally_env["settings"]  # type: ignore[assignment]
    admin: User = tally_env["admin"]  # type: ignore[assignment]
    staff1: User = tally_env["staff1"]  # type: ignore[assignment]
    client1: Client = tally_env["client1"]  # type: ignore[assignment]

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_get_db() -> Generator[Session, None, None]:
        session = SessionFactory()
        try:
            yield session
        finally:
            session.close()

    admin_id = admin.id
    staff1_id = staff1.id

    def _as_admin(db_sess: Session = Depends(get_db)) -> User:
        u = db_sess.get(User, admin_id)
        assert u is not None
        return u

    def _as_staff(db_sess: Session = Depends(get_db)) -> User:
        u = db_sess.get(User, staff1_id)
        assert u is not None
        return u

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _as_staff
    try:
        with TestClient(app) as client:
            denied = client.get(f"/clients/{client1.id}/settings")
            assert denied.status_code == 403

            app.dependency_overrides[get_current_user] = _as_admin
            page = client.get(f"/clients/{client1.id}/settings")
            assert page.status_code == 200
            assert "Navrang Textiles FY26-27" in page.text

            post_resp = client.post(
                f"/clients/{client1.id}/settings",
                data={
                    "tally_company_name": "Navrang Tally Updated",
                    "voucher_type": "Purchase",
                    "purchase_ledger": "Local Purchases",
                    "input_cgst_ledger": "Input CGST",
                    "input_sgst_ledger": "Input SGST",
                    "input_igst_ledger": "Input IGST",
                    "input_cess_ledger": "Input Cess",
                    "round_off_ledger": "Round Off",
                    "party_group": "Sundry Creditors",
                    "create_party_ledgers": "true",
                },
                follow_redirects=True,
            )
            assert post_resp.status_code == 200
            assert "Settings saved and audited." in post_resp.text

            audits = db.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "client_settings",
                    AuditLog.entity_id == str(client1.id),
                    AuditLog.action == AuditAction.UPDATE,
                )
            ).all()
            audited_fields = {a.field for a in audits}
            assert "tally_company_name" in audited_fields
            assert "purchase_ledger" in audited_fields
    finally:
        app.dependency_overrides.clear()
