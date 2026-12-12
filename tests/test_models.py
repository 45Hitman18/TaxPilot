"""ORM relationship, constraint, precision, and cascade tests in temp SQLite DB."""

from collections.abc import Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base, create_app_engine
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    ClientMember,
    ClientSettings,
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
    ValidationResult,
    ValidationSeverity,
    resolve_export_path,
)


@pytest.fixture()
def db_session(tmp_path: Path) -> Generator[Session, None, None]:
    """Create a fresh SQLite database with all tables and foreign keys enabled."""
    db_path = tmp_path / "models_test.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionFactory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _create_sample_graph(db: Session) -> dict[str, object]:
    """Populate a full connected graph of users, client, FY, document, invoice, and audit log."""
    user = User(
        email="staff1@demo.local",
        full_name="Staff One",
        password_hash="hashed-pw",
        role=UserRole.STAFF,
    )
    client = Client(
        name="Navrang Textiles Pvt Ltd",
        gstin="24AABCT1234F1ZW",
        state_code="24",
    )
    db.add_all([user, client])
    db.flush()

    membership = ClientMember(user_id=user.id, client_id=client.id)
    settings_row = ClientSettings(
        client_id=client.id,
        tally_company_name=client.name,
    )
    fy = FinancialYear(
        client_id=client.id,
        label="2026-27",
        start_date=date(2026, 4, 1),
        end_date=date(2027, 3, 31),
    )
    db.add_all([membership, settings_row, fy])
    db.flush()

    doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename="inv_001.pdf",
        stored_path="data/uploads/1/inv_001.pdf",
        sha256="a" * 64,
        mime_type="application/pdf",
        size_bytes=12345,
        page_count=1,
        source=DocumentSource.UPLOAD,
        status=DocumentStatus.NEEDS_REVIEW,
        uploaded_by=user.id,
    )
    db.add(doc)
    db.flush()

    invoice = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name="Surat Yarn Mills",
        supplier_gstin="24AAACS1234A1Z5",
        supplier_state_code="24",
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number="SYM/26-27/001",
        invoice_number_normalized="SYM2627001",
        invoice_date=date(2026, 5, 10),
        place_of_supply_code="24",
        reverse_charge=False,
        taxable_value=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        cess=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total_amount=Decimal("1180.00"),
        extraction_method=ExtractionMethod.TEXT,
        extractor=ExtractorProvider.RULE,
        field_confidence={"invoice_number": "0.98"},
        raw_text="Sample invoice text",
        status=InvoiceStatus.NEEDS_REVIEW,
        version=1,
        review_note="Checked supplier rate",
        edited_fields=["total_amount"],
        approved_by=user.id,
    )
    db.add(invoice)
    db.flush()

    line = InvoiceLine(
        invoice_id=invoice.id,
        line_no=1,
        description="Cotton Yarn 40s",
        hsn_sac="5205",
        quantity=Decimal("10.500"),
        unit="KG",
        rate=Decimal("95.24"),
        taxable_value=Decimal("1000.00"),
        gst_rate=Decimal("18.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        amount=Decimal("1180.00"),
    )
    validation = ValidationResult(
        invoice_id=invoice.id,
        run_id="run-001",
        rule_code="GSTIN_CHECKSUM",
        severity=ValidationSeverity.ERROR,
        field="supplier_gstin",
        message="Invalid supplier GSTIN checksum.",
        expected="valid check digit",
        actual="5",
    )
    audit = AuditLog(
        user_id=user.id,
        client_id=client.id,
        entity_type="invoice",
        entity_id=str(invoice.id),
        action=AuditAction.CREATE,
        field=None,
        old_value=None,
        new_value="SYM/26-27/001",
    )
    export_row = Export(
        client_id=client.id,
        kind=ExportKind.TALLY_XML,
        period_label="2026-05",
        filters={"status": "approved"},
        invoice_count=1,
        total_amount=Decimal("1180.00"),
        file_name="tally_2026_05.xml",
        sha256="c" * 64,
        created_by=user.id,
    )
    db.add_all([line, validation, audit, export_row])
    db.commit()

    return {
        "user": user,
        "client": client,
        "settings": settings_row,
        "fy": fy,
        "doc": doc,
        "invoice": invoice,
        "line": line,
        "validation": validation,
        "audit": audit,
        "export": export_row,
    }


def test_relationships_and_decimal_round_trip(db_session: Session) -> None:
    """Verify ORM relationships and Decimal precision across invoice and line columns."""
    graph = _create_sample_graph(db_session)
    db_session.expire_all()

    user = db_session.get(User, graph["user"].id)  # type: ignore[attr-defined]
    client = db_session.get(Client, graph["client"].id)  # type: ignore[attr-defined]
    doc = db_session.get(Document, graph["doc"].id)  # type: ignore[attr-defined]
    invoice = db_session.get(Invoice, graph["invoice"].id)  # type: ignore[attr-defined]

    assert user is not None and len(user.client_memberships) == 1
    assert client is not None and len(client.financial_years) == 1
    assert len(client.documents) == 1
    assert doc is not None and doc.invoice is not None
    assert doc.uploader is not None and doc.uploader.email == "staff1@demo.local"
    assert invoice is not None and len(invoice.lines) == 1
    assert len(invoice.validation_results) == 1
    assert isinstance(invoice.total_amount, Decimal)
    assert invoice.total_amount == Decimal("1180.00")
    assert isinstance(invoice.lines[0].quantity, Decimal)
    assert invoice.lines[0].quantity == Decimal("10.500")
    assert invoice.lines[0].gst_rate == Decimal("18.00")
    assert invoice.status == InvoiceStatus.NEEDS_REVIEW
    assert invoice.version == 1
    assert invoice.review_note == "Checked supplier rate"
    assert invoice.edited_fields == ["total_amount"]
    assert invoice.override_reason is None
    assert invoice.rejected_reason is None
    assert invoice.exported_at is None

    assert client.settings is not None
    assert client.settings.purchase_ledger == "Purchase Account"
    assert client.settings.input_cgst_ledger == "Input CGST"
    assert client.settings.input_sgst_ledger == "Input SGST"
    assert client.settings.input_igst_ledger == "Input IGST"
    assert client.settings.input_cess_ledger == "Input Cess"
    assert client.settings.round_off_ledger == "Round Off"
    assert client.settings.voucher_type == "Purchase"
    assert client.settings.create_party_ledgers is True
    assert client.settings.party_group == "Sundry Creditors"

    assert len(client.exports) == 1
    export_row = client.exports[0]
    assert export_row.kind == ExportKind.TALLY_XML
    assert isinstance(export_row.total_amount, Decimal)
    assert export_row.total_amount == Decimal("1180.00")
    assert export_row.filters == {"status": "approved"}


def test_day3_invoice_status_export_path_and_settings_uniqueness(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Verify Invoice Day 3 review fields, Export path layout, and ClientSettings PK."""
    graph = _create_sample_graph(db_session)
    client: Client = graph["client"]  # type: ignore[assignment]
    invoice: Invoice = graph["invoice"]  # type: ignore[assignment]

    invoice.status = InvoiceStatus.APPROVED
    invoice.version += 1
    invoice.override_reason = "Supplier credit note covers discrepancy"
    invoice.rejected_reason = None
    invoice.exported_at = datetime(2026, 6, 1, 10, 30, tzinfo=UTC)
    invoice.edited_fields = [*invoice.edited_fields, "taxable_value"]
    db_session.commit()
    db_session.expire_all()

    reloaded = db_session.get(Invoice, invoice.id)
    assert reloaded is not None
    assert reloaded.status == InvoiceStatus.APPROVED
    assert reloaded.version == 2
    assert reloaded.override_reason == "Supplier credit note covers discrepancy"
    assert reloaded.exported_at is not None
    assert reloaded.edited_fields == ["total_amount", "taxable_value"]

    export_path = resolve_export_path(tmp_path, client.id, "register_2026_05.csv")
    assert export_path == tmp_path / "exports" / str(client.id) / "register_2026_05.csv"

    client_id = client.id
    db_session.expunge_all()
    db_session.add(ClientSettings(client_id=client_id, tally_company_name="Duplicate"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_duplicate_invoices_are_allowed_not_blocked(db_session: Session) -> None:
    """Verify duplicate supplier GSTIN + normalized invoice number rows are allowed."""
    graph = _create_sample_graph(db_session)
    client: Client = graph["client"]  # type: ignore[assignment]
    fy: FinancialYear = graph["fy"]  # type: ignore[assignment]

    dup_doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename="inv_001_copy.pdf",
        stored_path="data/uploads/1/inv_001_copy.pdf",
        sha256="b" * 64,
        mime_type="application/pdf",
        size_bytes=12345,
        source=DocumentSource.WATCH_FOLDER,
        status=DocumentStatus.NEEDS_REVIEW,
    )
    db_session.add(dup_doc)
    db_session.flush()

    dup_invoice = Invoice(
        document_id=dup_doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name="Surat Yarn Mills",
        supplier_gstin="24AAACS1234A1Z5",
        invoice_number="SYM/26-27/001",
        invoice_number_normalized="SYM2627001",
        invoice_date=date(2026, 5, 10),
        taxable_value=Decimal("1000.00"),
        total_amount=Decimal("1180.00"),
        extraction_method=ExtractionMethod.TEXT,
        extractor=ExtractorProvider.RULE,
    )
    db_session.add(dup_invoice)
    db_session.commit()

    count = db_session.scalar(
        select(func.count(Invoice.id)).where(
            Invoice.client_id == client.id,
            Invoice.financial_year_id == fy.id,
            Invoice.supplier_gstin == "24AAACS1234A1Z5",
            Invoice.invoice_number_normalized == "SYM2627001",
        )
    )
    assert count == 2


def test_unique_financial_year_per_client(db_session: Session) -> None:
    """Verify unique(client_id, label) prevents duplicate financial year labels."""
    graph = _create_sample_graph(db_session)
    client: Client = graph["client"]  # type: ignore[assignment]

    db_session.add(
        FinancialYear(
            client_id=client.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_delete_document_cascades_to_invoice_lines_and_validations(db_session: Session) -> None:
    """Verify deleting a Document cascades to Invoice, InvoiceLine, and ValidationResult."""
    graph = _create_sample_graph(db_session)
    doc = db_session.get(Document, graph["doc"].id)  # type: ignore[attr-defined]
    assert doc is not None

    db_session.delete(doc)
    db_session.commit()

    assert db_session.scalar(select(func.count(Invoice.id))) == 0
    assert db_session.scalar(select(func.count(InvoiceLine.id))) == 0
    assert db_session.scalar(select(func.count(ValidationResult.id))) == 0


def test_delete_client_cascades_and_preserves_audit_log_with_null_client(
    db_session: Session,
) -> None:
    """Verify deleting a Client removes scoped rows and sets audit_log.client_id to NULL."""
    graph = _create_sample_graph(db_session)
    client = db_session.get(Client, graph["client"].id)  # type: ignore[attr-defined]
    audit_id: int = graph["audit"].id  # type: ignore[attr-defined]
    assert client is not None

    db_session.delete(client)
    db_session.commit()

    assert db_session.scalar(select(func.count(ClientMember.user_id))) == 0
    assert db_session.scalar(select(func.count(ClientSettings.client_id))) == 0
    assert db_session.scalar(select(func.count(Export.id))) == 0
    assert db_session.scalar(select(func.count(FinancialYear.id))) == 0
    assert db_session.scalar(select(func.count(Document.id))) == 0
    assert db_session.scalar(select(func.count(Invoice.id))) == 0
    assert db_session.scalar(select(func.count(InvoiceLine.id))) == 0
    assert db_session.scalar(select(func.count(ValidationResult.id))) == 0

    audit_row = db_session.get(AuditLog, audit_id)
    assert audit_row is not None
    assert audit_row.client_id is None


def test_delete_user_cascades_memberships_and_nullifies_references(
    db_session: Session,
) -> None:
    """Verify deleting a User removes ClientMember rows and nullifies uploader/approver/audit."""
    graph = _create_sample_graph(db_session)
    user = db_session.get(User, graph["user"].id)  # type: ignore[attr-defined]
    doc_id: int = graph["doc"].id  # type: ignore[attr-defined]
    inv_id: int = graph["invoice"].id  # type: ignore[attr-defined]
    audit_id: int = graph["audit"].id  # type: ignore[attr-defined]
    export_id: int = graph["export"].id  # type: ignore[attr-defined]
    assert user is not None

    db_session.delete(user)
    db_session.commit()

    assert db_session.scalar(select(func.count(ClientMember.user_id))) == 0

    doc = db_session.get(Document, doc_id)
    invoice = db_session.get(Invoice, inv_id)
    audit = db_session.get(AuditLog, audit_id)
    export_row = db_session.get(Export, export_id)
    assert doc is not None and doc.uploaded_by is None
    assert invoice is not None and invoice.approved_by is None
    assert audit is not None and audit.user_id is None
    assert export_row is not None and export_row.created_by is None
