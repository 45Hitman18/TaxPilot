"""Tests for InvoiceExtraction strict schema, GSTIN checksums, and seed idempotency."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.db import Base, create_app_engine
from app.gst.gstin import is_valid_gstin
from app.models import Client, ClientMember, FinancialYear, User
from app.schemas import InvoiceExtraction, InvoiceLineExtraction
from scripts.seed import seed_database


def test_invoice_extraction_valid_payload() -> None:
    """Verify InvoiceExtraction accepts Decimal money, valid GSTINs, and date."""
    payload = InvoiceExtraction(
        supplier_name="Bharat Components Pvt Ltd",
        supplier_gstin="24aabct1234f1zw",
        supplier_state_code="24",
        buyer_name="Sahyadri Precision Engineering LLP",
        buyer_gstin="27AAACM3025E1ZZ",
        invoice_number="BC/26-27/101",
        invoice_date="2026-04-15",
        place_of_supply_code="27",
        taxable_value=Decimal("1000.00"),
        igst=Decimal("180.00"),
        total_amount="1180.00",
        lines=[
            InvoiceLineExtraction(
                line_no=1,
                description="CNC Flange",
                hsn_sac="7307",
                quantity="2.500",
                unit="NOS",
                rate=Decimal("400.00"),
                taxable_value=Decimal("1000.00"),
                gst_rate=Decimal("18.00"),
                igst=Decimal("180.00"),
                amount=Decimal("1180.00"),
            )
        ],
    )
    assert payload.supplier_gstin == "24AABCT1234F1ZW"
    assert payload.invoice_date == date(2026, 4, 15)
    assert isinstance(payload.total_amount, Decimal)
    assert payload.lines[0].quantity == Decimal("2.500")


def test_invoice_extraction_rejects_float_money() -> None:
    """Verify InvoiceExtraction rejects Python floats on monetary fields."""
    with pytest.raises(ValidationError) as exc_info:
        InvoiceExtraction(
            supplier_name="Bharat Components Pvt Ltd",
            supplier_gstin="24AABCT1234F1ZW",
            invoice_number="BC/01",
            invoice_date=date(2026, 4, 15),
            taxable_value=1000.0,  # type: ignore[arg-type]
            total_amount=Decimal("1000.00"),
        )
    assert "float" in str(exc_info.value).lower()


def test_invoice_extraction_rejects_invalid_gstin_pattern() -> None:
    """Verify InvoiceExtraction rejects malformed GSTIN strings."""
    with pytest.raises(ValidationError) as exc_info:
        InvoiceExtraction(
            supplier_name="Bad GSTIN Vendor",
            supplier_gstin="24INVALID",
            invoice_number="INV-1",
            invoice_date=date(2026, 4, 15),
            taxable_value=Decimal("100.00"),
            total_amount=Decimal("100.00"),
        )
    assert "gstin" in str(exc_info.value).lower()


def test_seed_database_is_idempotent_and_uses_valid_gstins(tmp_path: Path) -> None:
    """Verify seed_database creates 3 users, 3 valid-GSTIN clients, and FY 2026-27 idempotently."""
    db_path = tmp_path / "seed_test.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    try:
        with SessionFactory() as session:
            seed_database(session, demo_mode=False)
            assert session.scalar(select(func.count(User.id)).where(User.is_active.is_(True))) == 0

            seed_database(session, demo_mode=True)
            seed_database(session, demo_mode=True)

            assert session.scalar(select(func.count(User.id)).where(User.is_active.is_(True))) == 3
            assert session.scalar(select(func.count(Client.id))) == 3
            assert session.scalar(select(func.count(FinancialYear.id))) == 3
            assert session.scalar(select(func.count(ClientMember.user_id))) == 3

            clients = session.scalars(select(Client).order_by(Client.state_code)).all()
            assert [c.state_code for c in clients] == ["24", "27", "29"]
            assert all(is_valid_gstin(c.gstin) for c in clients)

            staff_west = session.scalar(select(User).where(User.email == "staff.west@demo.local"))
            staff_south = session.scalar(select(User).where(User.email == "staff.south@demo.local"))
            assert staff_west is not None and len(staff_west.client_memberships) == 2
            assert staff_south is not None and len(staff_south.client_memberships) == 1
    finally:
        engine.dispose()
