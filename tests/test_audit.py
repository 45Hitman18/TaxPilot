"""Tests for audit trail coverage, SHA-256 hash chain, append-only triggers, and UI."""

import ast
import importlib
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.gst.gstin import generate_fake_gstin
from app.main import create_app
from app.models import (
    AuditLog,
    Client,
    ClientMember,
    ClientSettings,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceStatus,
    User,
    UserRole,
)
from app.services.audit import verify_audit_chain
from app.services.auth import hash_password
from app.services.review import approve_invoice, update_invoice_field


def test_every_mutating_service_function_is_decorated_with_audited() -> None:
    """Scan app/services/ to ensure every DB-mutating service function has @audited."""
    mutating_calls = {"add", "delete", "commit", "flush"}
    violations: list[str] = []

    for py_path in sorted(Path("app/services").glob("*.py")):
        if py_path.name in {"__init__.py", "audit.py"}:
            continue
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path))
        module_name = f"app.services.{py_path.stem}"
        mod = importlib.import_module(module_name)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_") and node.name != "_process_watch_file":
                continue

            mutates = False
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in mutating_calls
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id in {"db", "session"}
                ):
                    mutates = True
                    break
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Name)
                    and child.func.id == "ingest_uploads_per_file"
                ):
                    mutates = True
                    break

            if not mutates:
                continue

            has_decorator = any(
                (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "audited"
                )
                for dec in node.decorator_list
            )
            if not has_decorator:
                violations.append(f"{py_path}:{node.lineno} {node.name}")
                continue

            # Also verify runtime attribute on top-level service functions
            if hasattr(mod, node.name):
                fn = getattr(mod, node.name)
                if not hasattr(fn, "_audited_action"):
                    violations.append(
                        f"{py_path}:{node.lineno} {node.name} missing _audited_action"
                    )

    assert not violations, f"Mutating service functions missing @audited: {violations}"


@pytest.fixture()
def audit_env(tmp_path: Path):
    """Create isolated DB, TestClient, users, client, and invoice for audit tests."""
    db_path = tmp_path / "audit.db"
    storage_dir = tmp_path / "uploads"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=storage_dir,
        SECRET_KEY="audit-test-secret-key-0123456789",
        WATCH_DIR=tmp_path / "watch",
    )

    with SessionFactory() as db:
        admin = User(
            email="admin@audit.local",
            full_name="Audit Admin",
            password_hash=hash_password("AdminPass#2026"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        staff = User(
            email="staff@audit.local",
            full_name="Audit Staff",
            password_hash=hash_password("StaffPass#2026"),
            role=UserRole.STAFF,
            is_active=True,
        )
        client = Client(
            name="Audit Client Co",
            gstin=generate_fake_gstin("24"),
            state_code="24",
        )
        db.add_all([admin, staff, client])
        db.flush()
        db.add(ClientMember(user_id=staff.id, client_id=client.id))
        db.add(ClientSettings(client_id=client.id, tally_company_name=client.name))
        fy = FinancialYear(
            client_id=client.id,
            label="2026-27",
            start_date=Decimal and __import__("datetime").date(2026, 4, 1),
            end_date=__import__("datetime").date(2027, 3, 31),
        )
        db.add(fy)
        db.flush()

        doc = Document(
            client_id=client.id,
            financial_year_id=fy.id,
            original_filename="inv.pdf",
            stored_path=str(storage_dir / "1" / "inv.pdf"),
            sha256="a" * 64,
            mime_type="application/pdf",
            size_bytes=100,
            page_count=1,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.EXTRACTED,
            uploaded_by=staff.id,
        )
        db.add(doc)
        db.flush()
        inv = Invoice(
            document_id=doc.id,
            client_id=client.id,
            financial_year_id=fy.id,
            supplier_name="Old Supplier",
            supplier_gstin=generate_fake_gstin("24"),
            supplier_state_code="24",
            buyer_name=client.name,
            buyer_gstin=client.gstin,
            invoice_number="INV-100",
            invoice_number_normalized="INV100",
            invoice_date=__import__("datetime").date(2026, 6, 1),
            place_of_supply_code="24",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            igst=Decimal("0.00"),
            cess=Decimal("0.00"),
            round_off=Decimal("0.00"),
            total_amount=Decimal("1180.00"),
            extraction_method=ExtractionMethod.TEXT,
            extractor=ExtractorProvider.RULE,
            field_confidence={},
            status=InvoiceStatus.EXTRACTED,
        )
        db.add(inv)
        db.commit()
        ids = {
            "admin_id": admin.id,
            "staff_id": staff.id,
            "client_id": client.id,
            "invoice_id": inv.id,
        }

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_db():
        with SessionFactory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as http_client:
            yield {
                "http": http_client,
                "SessionFactory": SessionFactory,
                **ids,
            }
    finally:
        engine.dispose()


def _login(http: TestClient, email: str, password: str) -> str:
    """Log in via /login and return the active CSRF token."""
    import re

    resp = http.get("/login")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.text)
    assert m is not None
    login_resp = http.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": m.group(1)},
        follow_redirects=True,
    )
    assert login_resp.status_code == 200
    m2 = re.search(r'<meta name="csrf-token" content="([^"]+)"', login_resp.text)
    assert m2 is not None
    return m2.group(1)


def test_hash_chain_verification_triggers_and_tamper_detection(audit_env: dict) -> None:
    """Verify hash chain passes, triggers block UPDATE/DELETE, and tampering is detected."""
    SessionFactory: sessionmaker[Session] = audit_env["SessionFactory"]
    staff_id: int = audit_env["staff_id"]
    invoice_id: int = audit_env["invoice_id"]

    with SessionFactory() as db:
        staff = db.get(User, staff_id)
        assert staff is not None
        inv = update_invoice_field(
            db,
            invoice_id=invoice_id,
            field="supplier_name",
            new_value="New Supplier Pvt Ltd",
            expected_version=1,
            user=staff,
        )
        approve_invoice(
            db,
            invoice_id=invoice_id,
            expected_version=inv.version,
            user=staff,
        )

        # 1. Chain verification passes
        ok_res = verify_audit_chain(db)
        assert ok_res.ok is True
        assert ok_res.total_rows >= 2

        first_row = db.scalar(select(AuditLog).order_by(AuditLog.id.asc()).limit(1))
        assert first_row is not None

        # 2. SQLite triggers block UPDATE and DELETE
        with pytest.raises(IntegrityError, match="append-only"):
            db.execute(
                text("UPDATE audit_log SET new_value = 'hacked' WHERE id = :id"),
                {"id": first_row.id},
            )
        db.rollback()

        with pytest.raises(IntegrityError, match="append-only"):
            db.execute(
                text("DELETE FROM audit_log WHERE id = :id"),
                {"id": first_row.id},
            )
        db.rollback()

        # 3. Simulate DB owner dropping trigger and altering row -> verify_audit_chain detects it
        db.execute(text("DROP TRIGGER trg_audit_log_no_update"))
        db.execute(
            text("UPDATE audit_log SET new_value = 'tampered' WHERE id = :id"),
            {"id": first_row.id},
        )
        db.commit()

        broken_res = verify_audit_chain(db)
        assert broken_res.ok is False
        assert broken_res.first_broken_id == first_row.id


def test_audit_pages_filters_links_verify_and_csv_export(audit_env: dict) -> None:
    """Verify /clients/{id}/audit, /admin/audit, invoice links, verify button, and CSV export."""
    http: TestClient = audit_env["http"]
    SessionFactory: sessionmaker[Session] = audit_env["SessionFactory"]
    client_id: int = audit_env["client_id"]
    invoice_id: int = audit_env["invoice_id"]
    staff_id: int = audit_env["staff_id"]

    with SessionFactory() as db:
        staff = db.get(User, staff_id)
        assert staff is not None
        update_invoice_field(
            db,
            invoice_id=invoice_id,
            field="supplier_name",
            new_value="Verified Supplier",
            expected_version=1,
            user=staff,
        )

    # Staff can view client audit page, see invoice links, verify & export; 403 on /admin/audit
    csrf = _login(http, "staff@audit.local", "StaffPass#2026")
    client_page = http.get(f"/clients/{client_id}/audit?action=update&field=supplier_name")
    assert client_page.status_code == 200
    assert "Verified Supplier" in client_page.text
    assert f'/invoices/{invoice_id}"' in client_page.text

    verify_resp = http.post(
        f"/clients/{client_id}/audit/verify",
        data={"csrf_token": csrf},
    )
    assert verify_resp.status_code == 200
    assert "verified intact" in verify_resp.text

    csv_resp = http.get(f"/clients/{client_id}/audit/export.csv")
    assert csv_resp.status_code == 200
    assert "Verified Supplier" in csv_resp.text

    assert http.get("/admin/audit").status_code == 403

    # Admin can view /admin/audit
    _login(http, "admin@audit.local", "AdminPass#2026")
    admin_page = http.get("/admin/audit")
    assert admin_page.status_code == 200
    assert "Firm-Wide Audit Log" in admin_page.text
    assert "audit_csv" in admin_page.text
