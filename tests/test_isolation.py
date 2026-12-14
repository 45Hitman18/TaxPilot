"""Structural client-isolation, AST query-helper enforcement, and cross-client tests."""

import ast
import re
from collections.abc import Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from lxml import etree
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.exports.csv_export import generate_csv_export
from app.exports.register import build_purchase_register
from app.exports.tally_xml import generate_tally_xml_export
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
    InvoiceLine,
    InvoiceStatus,
    User,
    UserRole,
)
from app.services.auth import hash_password
from app.services.review import (
    approve_invoice,
    delete_line,
    reject_invoice,
    reopen_invoice,
    update_invoice_field,
    update_line,
)
from app.validation.duplicates import revalidate_invoice
from app.web.auth import validate_safe_stored_path


def test_no_direct_scoped_model_queries_outside_auth_helper() -> None:
    """AST lint: routes and services must not query Invoice/Document/Export/AuditLog directly."""
    restricted = {"Invoice", "Document", "Export", "AuditLog"}
    allowed = {Path("app/web/auth.py")}
    violations: list[str] = []

    for root in ("app/web", "app/services"):
        for path in sorted(Path(root).rglob("*.py")):
            if path in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if (
                        node.func.attr == "get"
                        and node.args
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id in restricted
                    ):
                        violations.append(f"{path}:{node.lineno} db.get({node.args[0].id})")
                    if node.func.attr in {"scalar", "scalars", "execute"}:
                        call_src = ast.unparse(node)
                        for model_name in restricted:
                            if f"select({model_name}" in call_src:
                                violations.append(
                                    f"{path}:{node.lineno} {node.func.attr} -> select({model_name})"
                                )
    assert not violations, "Direct scoped DB queries found outside app/web/auth.py:\n" + "\n".join(
        violations
    )


@pytest.fixture()
def iso_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create two isolated clients (A, B), two staff users, an admin, and sample invoices."""
    db_path = tmp_path / "isolation.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        SECRET_KEY="isolation-test-secret-key",
        LLM_PROVIDER="rule",
    )
    engine = create_app_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    pdf_buf_path = tmp_path / "sample.pdf"
    c = canvas.Canvas(str(pdf_buf_path), pagesize=A4)
    c.drawString(72, 750, "TAX INVOICE")
    c.save()
    pdf_bytes = pdf_buf_path.read_bytes()
    db = SessionFactory()
    try:
        admin = User(
            email="admin@demo.local",
            full_name="Admin",
            password_hash=hash_password("AdminSecret#2026"),
            role=UserRole.ADMIN,
        )
        user_a = User(
            email="usera@demo.local",
            full_name="User A",
            password_hash=hash_password("UserASecret#2026"),
            role=UserRole.STAFF,
        )
        user_b = User(
            email="userb@demo.local",
            full_name="User B",
            password_hash=hash_password("UserBSecret#2026"),
            role=UserRole.STAFF,
        )
        client_a = Client(name="Alpha Client A", gstin="24AABCT1234F1ZW", state_code="24")
        client_b = Client(name="Beta Client B", gstin="29AABCK1234M1Z1", state_code="29")
        db.add_all([admin, user_a, user_b, client_a, client_b])
        db.flush()

        db.add_all(
            [
                ClientMember(user_id=user_a.id, client_id=client_a.id),
                ClientMember(user_id=user_b.id, client_id=client_b.id),
                ClientSettings(client_id=client_a.id, tally_company_name="Alpha A"),
                ClientSettings(client_id=client_b.id, tally_company_name="Beta B"),
            ]
        )
        fy_a = FinancialYear(
            client_id=client_a.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        fy_b = FinancialYear(
            client_id=client_b.id,
            label="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        db.add_all([fy_a, fy_b])
        db.flush()

        shared_sup_gstin = generate_fake_gstin("24")
        path_a = storage_dir / str(client_a.id) / ("a" * 64 + ".pdf")
        path_b = storage_dir / str(client_b.id) / ("b" * 64 + ".pdf")
        path_a.parent.mkdir(parents=True, exist_ok=True)
        path_b.parent.mkdir(parents=True, exist_ok=True)
        path_a.write_bytes(pdf_bytes)
        path_b.write_bytes(pdf_bytes)

        doc_a = Document(
            client_id=client_a.id,
            financial_year_id=fy_a.id,
            original_filename="alpha_doc.pdf",
            stored_path=str(path_a),
            sha256="a" * 64,
            mime_type="application/pdf",
            size_bytes=len(pdf_bytes),
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.APPROVED,
        )
        doc_b = Document(
            client_id=client_b.id,
            financial_year_id=fy_b.id,
            original_filename="secret_beta_doc.pdf",
            stored_path=str(path_b),
            sha256="b" * 64,
            mime_type="application/pdf",
            size_bytes=len(pdf_bytes),
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.APPROVED,
        )
        db.add_all([doc_a, doc_b])
        db.flush()

        inv_a = Invoice(
            document_id=doc_a.id,
            client_id=client_a.id,
            financial_year_id=fy_a.id,
            supplier_name="Alpha Supplier",
            supplier_gstin=shared_sup_gstin,
            supplier_state_code="24",
            buyer_name=client_a.name,
            buyer_gstin=client_a.gstin,
            invoice_number="SHARED/001",
            invoice_number_normalized="SHARED001",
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
            status=InvoiceStatus.APPROVED,
            approved_by=admin.id,
            approved_at=datetime(2026, 5, 11, 10, 0, tzinfo=UTC),
        )
        inv_b = Invoice(
            document_id=doc_b.id,
            client_id=client_b.id,
            financial_year_id=fy_b.id,
            supplier_name="SECRET_BETA_SUPPLIER",
            supplier_gstin=shared_sup_gstin,
            supplier_state_code="24",
            buyer_name=client_b.name,
            buyer_gstin=client_b.gstin,
            invoice_number="SHARED/001",
            invoice_number_normalized="SHARED001",
            invoice_date=date(2026, 5, 10),
            place_of_supply_code="29",
            reverse_charge=False,
            taxable_value=Decimal("5000.00"),
            cgst=Decimal("0.00"),
            sgst=Decimal("0.00"),
            igst=Decimal("900.00"),
            cess=Decimal("0.00"),
            round_off=Decimal("0.00"),
            total_amount=Decimal("5900.00"),
            extraction_method=ExtractionMethod.TEXT,
            extractor=ExtractorProvider.RULE,
            status=InvoiceStatus.APPROVED,
            approved_by=admin.id,
            approved_at=datetime(2026, 5, 11, 10, 0, tzinfo=UTC),
        )
        db.add_all([inv_a, inv_b])
        db.flush()

        line_b = InvoiceLine(
            invoice_id=inv_b.id,
            line_no=1,
            description="Beta Item",
            hsn_sac="5205",
            quantity=Decimal("1.000"),
            unit="NOS",
            rate=Decimal("5000.00"),
            taxable_value=Decimal("5000.00"),
            gst_rate=Decimal("18.00"),
            cgst=Decimal("0.00"),
            sgst=Decimal("0.00"),
            igst=Decimal("900.00"),
            amount=Decimal("5900.00"),
        )
        db.add(line_b)
        db.flush()

        exp_b, _, _ = generate_csv_export(db, user_b, client_b.id, settings=settings)

        app = create_app()
        app.state.settings = settings
        app.state.session_factory = SessionFactory

        def _override_get_db() -> Generator[Session, None, None]:
            s = SessionFactory()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = _override_get_db
        yield {
            "app": app,
            "db": db,
            "SessionFactory": SessionFactory,
            "settings": settings,
            "admin": admin,
            "user_a": user_a,
            "user_b": user_b,
            "client_a": client_a,
            "client_b": client_b,
            "inv_a": inv_a,
            "inv_b": inv_b,
            "line_b": line_b,
            "exp_b": exp_b,
        }
    finally:
        db.close()
        engine.dispose()


def _login_as(client: TestClient, email: str, password: str) -> str:
    """Log in via /login and return session CSRF token."""
    page = client.get("/login")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert m is not None
    resp = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": m.group(1)},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    dash = client.get("/clients")
    m2 = re.search(r'<meta name="csrf-token" content="([^"]+)"', dash.text)
    assert m2 is not None
    return m2.group(1)


def test_cross_client_reads_and_writes_return_404_with_zero_leak(
    iso_env: dict[str, object],
) -> None:
    """User A gets 404 on every Client B resource and cannot mutate B's data."""
    app = iso_env["app"]
    db: Session = iso_env["db"]  # type: ignore[assignment]
    user_a: User = iso_env["user_a"]  # type: ignore[assignment]
    client_a: Client = iso_env["client_a"]  # type: ignore[assignment]
    client_b: Client = iso_env["client_b"]  # type: ignore[assignment]
    inv_a: Invoice = iso_env["inv_a"]  # type: ignore[assignment]
    inv_b: Invoice = iso_env["inv_b"]  # type: ignore[assignment]
    line_b: InvoiceLine = iso_env["line_b"]  # type: ignore[assignment]
    exp_b = iso_env["exp_b"]

    with TestClient(app) as http:
        csrf = _login_as(http, "usera@demo.local", "UserASecret#2026")

        # Switcher & search isolation on A's pages
        inbox_a = http.get(f"/clients/{client_a.id}/inbox?q=SECRET_BETA")
        assert inbox_a.status_code == 200
        assert "Beta Client B" not in inbox_a.text
        assert "SECRET_BETA_SUPPLIER" not in inbox_a.text

        # Cache-Control on own preview & original download
        own_prev = http.get(f"/invoices/{inv_a.id}/preview")
        assert own_prev.headers.get("Cache-Control") == "private, no-store"
        own_dl = http.get(f"/invoices/{inv_a.id}/download")
        assert own_dl.status_code == 200
        assert own_dl.headers.get("Cache-Control") == "private, no-store"

        # Every Client B GET endpoint returns 404 with zero B data
        b_urls = [
            f"/invoices/{inv_b.id}",
            f"/invoices/{inv_b.id}/preview",
            f"/invoices/{inv_b.id}/download",
            f"/invoices/{inv_b.id}/next",
            f"/clients/{client_b.id}/review",
            f"/clients/{client_b.id}/inbox",
            f"/clients/{client_b.id}/inbox/rows",
            f"/clients/{client_b.id}/dashboard",
            f"/clients/{client_b.id}/register",
            f"/clients/{client_b.id}/register/csv",
            f"/clients/{client_b.id}/register/print",
            f"/clients/{client_b.id}/exports",
            f"/clients/{client_b.id}/exports/preview",
            f"/clients/{client_b.id}/audit-log",
            f"/clients/{client_b.id}/settings",
            f"/exports/{exp_b.id}/download",  # type: ignore[attr-defined]
        ]
        for url in b_urls:
            resp = http.get(url, follow_redirects=False)
            assert resp.status_code == 404, f"Expected 404 for {url}, got {resp.status_code}"
            assert "SECRET_BETA_SUPPLIER" not in resp.text
            assert "Beta Client B" not in resp.text

        # Every HTTP write action against B returns 404
        b_posts = [
            (
                f"/invoices/{inv_b.id}/fields",
                {"csrf_token": csrf, "field": "supplier_name", "value": "Hacked", "version": "1"},
            ),
            (
                f"/invoices/{inv_b.id}/approve",
                {"csrf_token": csrf, "version": "1"},
            ),
            (
                f"/invoices/{inv_b.id}/reject",
                {"csrf_token": csrf, "reason": "Hack"},
            ),
            (
                f"/invoices/{inv_b.id}/reopen",
                {"csrf_token": csrf, "reason": "Hack"},
            ),
            (
                f"/clients/{client_b.id}/bulk-approve",
                {"csrf_token": csrf, "invoice_ids": str(inv_b.id)},
            ),
            (
                f"/clients/{client_b.id}/settings",
                {"csrf_token": csrf, "tally_company_name": "Hacked"},
            ),
        ]
        audits_before = db.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.client_id == client_b.id)
        )
        for url, data in b_posts:
            resp = http.post(url, data=data, follow_redirects=False)
            assert resp.status_code == 404, f"Expected 404 for POST {url}, got {resp.status_code}"

    # Direct service-level write checks against B also raise 404
    for fn in (
        lambda: update_invoice_field(db, inv_b.id, "supplier_name", "Hack", 1, user_a),
        lambda: update_line(db, inv_b.id, line_b.id, "description", "Hack", 1, user_a),
        lambda: delete_line(db, inv_b.id, line_b.id, 1, user_a),
        lambda: approve_invoice(db, inv_b.id, 1, user_a),
        lambda: reject_invoice(db, inv_b.id, "Hack", user_a),
        lambda: reopen_invoice(db, inv_b.id, "Hack", user_a),
    ):
        with pytest.raises(HTTPException) as exc_info:
            fn()
        assert exc_info.value.status_code == 404

    db.refresh(inv_b)
    assert inv_b.supplier_name == "SECRET_BETA_SUPPLIER"
    audits_after = db.scalar(
        select(func.count(AuditLog.id)).where(AuditLog.client_id == client_b.id)
    )
    assert audits_after == audits_before


def test_duplicate_upload_export_and_path_traversal_isolation(
    iso_env: dict[str, object],
) -> None:
    """Same invoice/file across A and B do not collide; exports contain only A; '..' rejected."""
    db: Session = iso_env["db"]  # type: ignore[assignment]
    settings: Settings = iso_env["settings"]  # type: ignore[assignment]
    user_a: User = iso_env["user_a"]  # type: ignore[assignment]
    client_a: Client = iso_env["client_a"]  # type: ignore[assignment]
    inv_a: Invoice = iso_env["inv_a"]  # type: ignore[assignment]
    inv_b: Invoice = iso_env["inv_b"]  # type: ignore[assignment]

    # Duplicate check with identical supplier GSTIN + invoice_number in A vs B -> zero duplicates
    revalidate_invoice(db, inv_a, settings=settings)
    revalidate_invoice(db, inv_b, settings=settings)
    db.commit()
    assert not any(r.rule_code == "DUPLICATE_INVOICE" for r in inv_a.validation_results)
    assert not any(r.rule_code == "DUPLICATE_INVOICE" for r in inv_b.validation_results)

    # Exports & Register for A contain ONLY A (1180.00), never B (5900.00)
    _, _, xml_bytes = generate_tally_xml_export(db, user_a, client_a.id, settings=settings)
    root = etree.fromstring(xml_bytes)
    assert len(root.findall(".//VOUCHER")) == 1
    assert "SECRET_BETA_SUPPLIER" not in xml_bytes.decode("utf-8")

    reg = build_purchase_register(db, user_a, client_a.id)
    assert len(reg.rows) == 1
    assert reg.totals.total_amount == Decimal("1180.00")

    # Path traversal '..' rejected
    with pytest.raises(HTTPException) as exc_info:
        validate_safe_stored_path("../secrets.txt", base_dir=settings.STORAGE_DIR)
    assert exc_info.value.status_code == 400
