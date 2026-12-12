"""Tests for app/services/review.py review workflow, concurrency, audit, and isolation."""

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.gst.gstin import corrupt_checksum, generate_fake_gstin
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
from app.services.review import (
    ConflictError,
    ReviewValidationError,
    add_line,
    approve_invoice,
    bulk_approve,
    delete_line,
    next_in_queue,
    reject_invoice,
    reopen_invoice,
    update_invoice_field,
    update_line,
)
from app.validation.duplicates import revalidate_invoice

TEST_SETTINGS = Settings(_env_file=None, LLM_PROVIDER="rule")


@pytest.fixture()
def review_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create a fresh SQLite DB with two clients, two staff users, and an admin."""
    db_path = tmp_path / "review_test.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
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
        client1 = Client(
            name="Navrang Textiles",
            gstin="24AABCT1234F1ZW",
            state_code="24",
        )
        client2 = Client(
            name="Kaveri Cloud",
            gstin="29AABCK1234M1Z1",
            state_code="29",
        )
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


def _seed_invoice(
    db: Session,
    *,
    client: Client,
    fy: FinancialYear,
    supplier_gstin: str,
    invoice_number: str = "INV/26-27/001",
    invoice_date: date = date(2026, 5, 10),
    sha_char: str = "a",
    created_at: datetime | None = None,
    with_line: bool = True,
) -> Invoice:
    """Insert a valid intra-state invoice (unless caller supplies bad GSTIN/totals)."""
    doc = Document(
        client_id=client.id,
        financial_year_id=fy.id,
        original_filename=f"{invoice_number.replace('/', '_')}.pdf",
        stored_path=f"data/uploads/{client.id}/{sha_char * 8}.pdf",
        sha256=sha_char * 64,
        mime_type="application/pdf",
        size_bytes=2048,
        source=DocumentSource.UPLOAD,
        status=DocumentStatus.EXTRACTED,
    )
    if created_at is not None:
        doc.created_at = created_at
    db.add(doc)
    db.flush()

    inv = Invoice(
        document_id=doc.id,
        client_id=client.id,
        financial_year_id=fy.id,
        supplier_name="Shree Traders",
        supplier_gstin=supplier_gstin,
        supplier_state_code=supplier_gstin[:2],
        buyer_name=client.name,
        buyer_gstin=client.gstin,
        invoice_number=invoice_number,
        invoice_number_normalized=invoice_number.upper().replace("/", "").replace("-", ""),
        invoice_date=invoice_date,
        place_of_supply_code=client.state_code,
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
        field_confidence={
            "supplier_gstin": {"value": supplier_gstin, "confidence": "0.95"},
            "invoice_number": {"value": invoice_number, "confidence": "0.95"},
            "invoice_date": {"value": invoice_date.isoformat(), "confidence": "0.95"},
            "taxable_value": {"value": "1000.00", "confidence": "0.95"},
            "total_amount": {"value": "1180.00", "confidence": "0.95"},
            "lines": {"value": "1", "confidence": "0.95"},
        },
        status=InvoiceStatus.EXTRACTED,
    )
    db.add(inv)
    db.flush()

    if with_line:
        line = InvoiceLine(
            invoice_id=inv.id,
            line_no=1,
            description="Cotton Yarn",
            hsn_sac="5205",
            quantity=Decimal("10.000"),
            unit="KG",
            rate=Decimal("100.00"),
            taxable_value=Decimal("1000.00"),
            gst_rate=Decimal("18.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            igst=Decimal("0.00"),
            amount=Decimal("1180.00"),
        )
        db.add(line)
        db.flush()

    db.refresh(inv)
    revalidate_invoice(db, inv, settings=TEST_SETTINGS)
    db.commit()
    db.refresh(inv)
    return inv


def test_update_gstin_clears_checksum_error_and_writes_audit(
    review_env: dict[str, object],
) -> None:
    """Fixing a bad supplier GSTIN clears SUPPLIER_GSTIN_CHECKSUM and logs audit + confidence."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    valid_gstin = generate_fake_gstin("24")
    bad_gstin = corrupt_checksum(valid_gstin)
    inv = _seed_invoice(db, client=client1, fy=fy1, supplier_gstin=bad_gstin)
    assert inv.status == InvoiceStatus.NEEDS_REVIEW
    assert any(r.rule_code == "SUPPLIER_GSTIN_CHECKSUM" for r in inv.validation_results)

    updated = update_invoice_field(
        db,
        inv.id,
        "supplier_gstin",
        f"  {valid_gstin.lower()} ",
        expected_version=inv.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    assert updated.supplier_gstin == valid_gstin
    assert updated.version == 2
    assert "supplier_gstin" in updated.edited_fields
    assert updated.field_confidence["supplier_gstin"] == {
        "value": valid_gstin,
        "confidence": "1.0",
        "source": "human",
    }
    assert updated.status == InvoiceStatus.EXTRACTED
    assert not any(r.rule_code == "SUPPLIER_GSTIN_CHECKSUM" for r in updated.validation_results)

    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "invoice",
            AuditLog.entity_id == str(inv.id),
            AuditLog.action == AuditAction.UPDATE,
            AuditLog.field == "supplier_gstin",
        )
    )
    assert audit is not None
    assert audit.user_id == staff1.id
    assert audit.client_id == client1.id
    assert audit.old_value == bad_gstin
    assert audit.new_value == valid_gstin


def test_version_conflict_raises_conflict_error(review_env: dict[str, object]) -> None:
    """Stale expected_version raises ConflictError across edits and approval."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    inv = _seed_invoice(db, client=client1, fy=fy1, supplier_gstin=generate_fake_gstin("24"))
    update_invoice_field(
        db,
        inv.id,
        "supplier_name",
        "Shree Traders LLP",
        expected_version=1,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    with pytest.raises(ConflictError, match="expected version 1, found version 2"):
        update_invoice_field(
            db,
            inv.id,
            "supplier_name",
            "Another Name",
            expected_version=1,
            user=staff1,
            settings=TEST_SETTINGS,
        )


def test_line_crud_audits_and_revalidates(review_env: dict[str, object]) -> None:
    """add_line, update_line, and delete_line write invoice_line audits and revalidate."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    inv = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=generate_fake_gstin("24"),
        with_line=False,
    )
    # Missing lines produces LINES_NOT_EXTRACTED warning -> needs_review or extracted
    line = add_line(
        db,
        inv.id,
        {
            "description": "Steel Bolts",
            "hsn_sac": "7318",
            "quantity": "10",
            "unit": "BOX",
            "rate": "100",
            "taxable_value": "500.00",  # wrong taxable_value initially
            "gst_rate": "18",
            "cgst": "90.00",
            "sgst": "90.00",
            "igst": "0.00",
            "amount": "1180.00",
        },
        expected_version=inv.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    db.refresh(inv)
    assert inv.version == 2
    assert any(r.rule_code == "LINE_AMOUNT_WRONG" for r in inv.validation_results)

    update_line(
        db,
        inv.id,
        line.id,
        "taxable_value",
        "1000.00",
        expected_version=inv.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    db.refresh(inv)
    assert inv.version == 3
    assert not any(r.rule_code == "LINE_AMOUNT_WRONG" for r in inv.validation_results)

    delete_line(
        db,
        inv.id,
        line.id,
        expected_version=inv.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    db.refresh(inv)
    assert inv.version == 4
    assert len(inv.lines) == 0

    line_audits = db.scalars(
        select(AuditLog).where(
            AuditLog.entity_type == "invoice_line",
            AuditLog.entity_id == str(line.id),
        )
    ).all()
    assert [a.action for a in line_audits] == [
        AuditAction.CREATE,
        AuditAction.UPDATE,
        AuditAction.UPDATE,
    ]
    assert line_audits[1].old_value == "500.00"
    assert line_audits[1].new_value == "1000.00"


def test_approve_blocked_with_errors_allowed_with_override_and_locks_invoice(
    review_env: dict[str, object],
) -> None:
    """Approval requires >=10-char override when errors exist, and locks the invoice."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    bad_gstin = corrupt_checksum(generate_fake_gstin("24"))
    inv = _seed_invoice(db, client=client1, fy=fy1, supplier_gstin=bad_gstin)

    with pytest.raises(ReviewValidationError, match="at least 10 characters"):
        approve_invoice(db, inv.id, expected_version=inv.version, user=staff1)

    with pytest.raises(ReviewValidationError, match="at least 10 characters"):
        approve_invoice(
            db,
            inv.id,
            expected_version=inv.version,
            user=staff1,
            override_reason="too short",
        )

    approved = approve_invoice(
        db,
        inv.id,
        expected_version=inv.version,
        user=staff1,
        override_reason="Verified supplier portal screenshot; GSTIN typo accepted.",
    )
    assert approved.status == InvoiceStatus.APPROVED
    assert approved.document.status == DocumentStatus.APPROVED
    assert approved.approved_by == staff1.id
    assert approved.approved_at is not None
    assert approved.override_reason == "Verified supplier portal screenshot; GSTIN typo accepted."

    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "invoice",
            AuditLog.entity_id == str(inv.id),
            AuditLog.action == AuditAction.APPROVE,
        )
    )
    assert audit is not None
    assert "SUPPLIER_GSTIN_CHECKSUM" in (audit.new_value or "")

    # Approved invoice is locked for edits
    with pytest.raises(ReviewValidationError, match="approved and locked"):
        update_invoice_field(
            db,
            inv.id,
            "supplier_name",
            "Changed",
            expected_version=approved.version,
            user=staff1,
            settings=TEST_SETTINGS,
        )


def test_reject_and_reopen_exported_vs_unexported(review_env: dict[str, object]) -> None:
    """Reject requires reason; reopen preserves exported_at + adds REEXPORT_NEEDED if exported."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    inv = _seed_invoice(db, client=client1, fy=fy1, supplier_gstin=generate_fake_gstin("24"))

    with pytest.raises(ReviewValidationError, match="Rejection reason is required"):
        reject_invoice(db, inv.id, "   ", user=staff1)

    rejected = reject_invoice(db, inv.id, "Proforma invoice, not tax invoice", user=staff1)
    assert rejected.status == InvoiceStatus.REJECTED
    assert rejected.rejected_reason == "Proforma invoice, not tax invoice"

    reopened = reopen_invoice(db, inv.id, "Confirmed valid tax invoice", user=staff1)
    assert reopened.status == InvoiceStatus.NEEDS_REVIEW
    assert reopened.exported_at is None
    assert not any(r.rule_code == "REEXPORT_NEEDED" for r in reopened.validation_results)

    # Approve, simulate export, then reopen -> exported_at kept + warning added
    approved = approve_invoice(db, inv.id, expected_version=reopened.version, user=staff1)
    export_ts = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    approved.exported_at = export_ts
    db.commit()

    reopened_after_export = reopen_invoice(db, inv.id, "Fix HSN code", user=staff1)
    assert reopened_after_export.exported_at is not None
    assert any(
        r.rule_code == "REEXPORT_NEEDED" and r.severity == ValidationSeverity.WARNING
        for r in reopened_after_export.validation_results
    )


def test_edit_invoice_number_collision_toggles_duplicate_flag(
    review_env: dict[str, object],
) -> None:
    """Editing invoice_number into a collision flags the later invoice; reverting clears it."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    sup_gstin = generate_fake_gstin("24")
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    earlier = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=sup_gstin,
        invoice_number="INV/26-27/0100",
        invoice_date=date(2026, 5, 10),
        sha_char="1",
        created_at=t0,
    )
    later = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=sup_gstin,
        invoice_number="INV/26-27/0101",
        invoice_date=date(2026, 5, 11),
        sha_char="2",
        created_at=t0 + timedelta(hours=1),
    )
    assert not any(r.rule_code == "DUPLICATE_INVOICE" for r in later.validation_results)

    # Collide later with earlier
    collided = update_invoice_field(
        db,
        later.id,
        "invoice_number",
        "INV-26-27-0100",
        expected_version=later.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    assert any(r.rule_code == "DUPLICATE_INVOICE" for r in collided.validation_results)
    db.refresh(earlier)
    assert not any(r.rule_code == "DUPLICATE_INVOICE" for r in earlier.validation_results)

    # Revert later back -> DUPLICATE_INVOICE disappears
    reverted = update_invoice_field(
        db,
        later.id,
        "invoice_number",
        "INV/26-27/0101",
        expected_version=collided.version,
        user=staff1,
        settings=TEST_SETTINGS,
    )
    assert not any(r.rule_code == "DUPLICATE_INVOICE" for r in reverted.validation_results)


def test_cross_client_access_returns_404_not_403(review_env: dict[str, object]) -> None:
    """Staff without membership on owning client receives 404 (not 403)."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client2: Client = review_env["client2"]  # type: ignore[assignment]
    fy2: FinancialYear = review_env["fy2"]  # type: ignore[assignment]

    foreign_inv = _seed_invoice(
        db,
        client=client2,
        fy=fy2,
        supplier_gstin=generate_fake_gstin("29"),
        sha_char="9",
    )

    with pytest.raises(HTTPException) as exc_info:
        update_invoice_field(
            db,
            foreign_inv.id,
            "supplier_name",
            "Hack",
            expected_version=foreign_inv.version,
            user=staff1,
            settings=TEST_SETTINGS,
        )
    assert exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as exc_approve:
        approve_invoice(db, foreign_inv.id, expected_version=foreign_inv.version, user=staff1)
    assert exc_approve.value.status_code == 404

    with pytest.raises(HTTPException) as exc_next:
        next_in_queue(db, foreign_inv.id, user=staff1)
    assert exc_next.value.status_code == 404


def test_bulk_approve_and_next_in_queue_ordering(review_env: dict[str, object]) -> None:
    """bulk_approve skips errors/warnings; next_in_queue orders by errors desc, upload asc."""
    db: Session = review_env["db"]  # type: ignore[assignment]
    staff1: User = review_env["staff1"]  # type: ignore[assignment]
    client1: Client = review_env["client1"]  # type: ignore[assignment]
    fy1: FinancialYear = review_env["fy1"]  # type: ignore[assignment]

    t0 = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    clean_inv = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=generate_fake_gstin("24"),
        invoice_number="CLEAN/001",
        sha_char="3",
        created_at=t0,
    )
    warn_inv = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=generate_fake_gstin("24"),
        invoice_number="WARN/001",
        sha_char="4",
        created_at=t0 + timedelta(minutes=5),
        with_line=False,  # triggers LINES_NOT_EXTRACTED warning
    )
    err_low = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=corrupt_checksum(generate_fake_gstin("24")),
        invoice_number="ERR/001",
        sha_char="5",
        created_at=t0 + timedelta(minutes=1),
    )
    err_high = _seed_invoice(
        db,
        client=client1,
        fy=fy1,
        supplier_gstin=corrupt_checksum(generate_fake_gstin("24")),
        invoice_number="ERR/002",
        sha_char="6",
        created_at=t0 + timedelta(minutes=10),
    )
    # Add a second error to err_high so it outranks err_low despite newer upload time
    db.add(
        ValidationResult(
            invoice_id=err_high.id,
            run_id="extra",
            rule_code="GRAND_TOTAL_WRONG",
            severity=ValidationSeverity.ERROR,
            field="total_amount",
            message="Mismatch",
        )
    )
    db.commit()

    # Check next_in_queue before bulk_approve: err_high (2 errors) beats err_low (1 error)
    nxt = next_in_queue(db, warn_inv.id, user=staff1)
    assert nxt is not None and nxt.id == err_high.id

    outcomes = bulk_approve(db, [clean_inv.id, warn_inv.id, err_low.id], user=staff1)
    by_id = {item.invoice_id: item for item in outcomes}
    assert by_id[clean_inv.id].approved is True
    assert by_id[warn_inv.id].approved is False
    assert "warning" in by_id[warn_inv.id].reason.lower()
    assert by_id[err_low.id].approved is False
    assert "error" in by_id[err_low.id].reason.lower()
