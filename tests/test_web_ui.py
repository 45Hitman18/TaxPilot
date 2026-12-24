"""Web UI route tests for /clients, /clients/{id}/inbox, /upload, and /invoices/{id}."""

import json
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.main import app
from app.models import (
    Client,
    ClientMember,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    User,
    UserRole,
)
from app.web.auth import get_current_user

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"
MANIFEST_PATH = SAMPLE_ROOT / "manifest.json"


@pytest.fixture()
def web_client(
    tmp_path: Path,
) -> Generator[tuple[TestClient, sessionmaker[Session], Settings], None, None]:
    """Provide a FastAPI TestClient wired to an isolated SQLite DB and storage dir."""
    db_path = tmp_path / "web_test.db"
    storage_dir = tmp_path / "uploads"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    test_settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        MAX_UPLOAD_MB=1,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )

    with SessionFactory() as db:
        admin = User(
            email="admin@demo.local",
            full_name="Firm Administrator",
            password_hash="hashed",
            role=UserRole.ADMIN,
        )
        staff = User(
            email="staff.west@demo.local",
            full_name="West Staff",
            password_hash="hashed",
            role=UserRole.STAFF,
        )
        client_gj = Client(
            name="Navrang Textiles Pvt Ltd",
            gstin="24AABCT1234F1ZW",
            state_code="24",
        )
        client_ka = Client(
            name="Kaveri Cloud Components Pvt Ltd",
            gstin="29AABCK5123D1ZV",
            state_code="29",
        )
        db.add_all([admin, staff, client_gj, client_ka])
        db.flush()

        db.add(ClientMember(user_id=staff.id, client_id=client_gj.id))
        db.add_all(
            [
                FinancialYear(
                    client_id=client_gj.id,
                    label="2026-27",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                ),
                FinancialYear(
                    client_id=client_ka.id,
                    label="2026-27",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                ),
            ]
        )
        db.commit()
        admin_id = admin.id

    def _override_get_db() -> Generator[Session, None, None]:
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def _as_admin(db: Session = Depends(get_db)) -> User:
        user = db.get(User, admin_id)
        assert user is not None
        return user

    orig_factory = app.state.session_factory
    orig_settings = app.state.settings
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _as_admin
    app.state.session_factory = SessionFactory
    app.state.settings = test_settings

    try:
        with TestClient(app) as client:
            yield client, SessionFactory, test_settings
    finally:
        app.dependency_overrides.clear()
        app.state.session_factory = orig_factory
        app.state.settings = orig_settings
        engine.dispose()


def _first_clean_text_pdf() -> tuple[Path, dict[str, object]]:
    """Load the first clean Navrang Textiles text PDF from sample_data."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), parse_float=Decimal)
    for entry in manifest["invoices"]:
        if (
            entry["client"] == "navrang-textiles"
            and entry["format"] == "text_pdf"
            and not entry["planted_errors"]
        ):
            return SAMPLE_ROOT / str(entry["relative_path"]), entry
    raise AssertionError("No clean Navrang text_pdf found in manifest.json")


def test_clients_list_and_creation_validation(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """Verify /clients lists clients and validates GSTIN on creation."""
    client, _, _ = web_client

    resp = client.get("/clients")
    assert resp.status_code == 200
    assert "GST Invoice Inbox" in resp.text
    assert "Navrang Textiles Pvt Ltd" in resp.text
    assert "24AABCT1234F1ZW" in resp.text

    # Invalid GSTIN rejected with explicit error
    bad_resp = client.post(
        "/clients",
        data={"name": "Bad GSTIN Co", "gstin": "24BADGSTIN"},
        follow_redirects=False,
    )
    assert bad_resp.status_code == 400
    assert "Wrong GSTIN length" in bad_resp.text

    # Valid GSTIN creates client and redirects to its inbox
    ok_resp = client.post(
        "/clients",
        data={"name": "Indraprastha Paper", "gstin": "07AAACB2894G1ZP"},
        follow_redirects=False,
    )
    assert ok_resp.status_code == 303
    assert ok_resp.headers["location"].endswith("/inbox")


def test_inbox_empty_state_upload_mixed_files_and_invoice_detail(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """Verify empty inbox, mixed accepted/rejected upload, background tasks, and detail."""
    client, SessionFactory, _ = web_client
    pdf_path, manifest_entry = _first_clean_text_pdf()
    gt: dict[str, object] = manifest_entry["ground_truth"]  # type: ignore[assignment]

    empty_resp = client.get("/clients/1/inbox")
    assert empty_resp.status_code == 200
    assert "No invoices uploaded for Navrang Textiles Pvt Ltd yet" in empty_resp.text
    assert 'id="selected-files-preview"' in empty_resp.text
    assert "/static/js/app.js?v=" in empty_resp.text
    assert "/static/css/pages.css?v=" in empty_resp.text

    # Mixed multi-file upload: 1 valid text PDF + 1 .exe disguised as .pdf + 1 oversized > 1MB
    oversized_bytes = b"%PDF-1.4\n" + (b"X" * (1024 * 1024 + 32))
    exe_bytes = b"MZ\x90\x00\x03\x00\x00\x00"

    upload_resp = client.post(
        "/clients/1/upload",
        headers={"HX-Request": "true"},
        files=[
            ("files", ("clean_invoice.pdf", pdf_path.read_bytes(), "application/pdf")),
            ("files", ("malware.pdf", exe_bytes, "application/pdf")),
            ("files", ("huge.pdf", oversized_bytes, "application/pdf")),
        ],
    )
    assert upload_resp.status_code == 200
    assert "accepted" in upload_resp.text
    assert "rejected" in upload_resp.text
    assert "not a PDF" in upload_resp.text
    assert "exceeds maximum size" in upload_resp.text

    # Background worker picks up the accepted UPLOADED document
    assert app.state.worker is not None
    assert app.state.worker.wait_until_empty(timeout=15.0)
    rows_resp = client.get("/clients/1/inbox/rows")
    assert rows_resp.status_code == 200
    assert "extracted" in rows_resp.text
    assert str(gt["invoice_number"]) in rows_resp.text
    assert "every 3s" not in rows_resp.text

    with SessionFactory() as db:
        inv_id = db.query(Invoice.id).filter(Invoice.client_id == 1).scalar()
        assert inv_id is not None

    detail_resp = client.get(f"/invoices/{inv_id}")
    assert detail_resp.status_code == 200
    assert str(gt["invoice_number"]) in detail_resp.text
    assert str(gt["supplier_gstin"]) in detail_resp.text
    assert str(gt["total_amount"]) in detail_resp.text
    assert f"/invoices/{inv_id}/preview?page=1" in detail_resp.text

    preview_resp = client.get(f"/invoices/{inv_id}/preview?page=1")
    assert preview_resp.status_code == 200
    assert preview_resp.headers["content-type"] == "image/png"
    assert preview_resp.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_inbox_polling_enabled_while_processing_and_low_conf_highlight(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """Verify HTMX 3s polling triggers when processing and low-confidence fields highlight."""
    client, SessionFactory, settings = web_client
    sample_png = settings.STORAGE_DIR / "1" / "dummy.png"
    sample_png.parent.mkdir(parents=True, exist_ok=True)
    sample_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    with SessionFactory() as db:
        doc1 = Document(
            client_id=1,
            original_filename="queued.pdf",
            stored_path=str(sample_png),
            sha256="1" * 64,
            mime_type="application/pdf",
            size_bytes=100,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.PROCESSING,
        )
        doc2 = Document(
            client_id=1,
            original_filename="scan.png",
            stored_path=str(sample_png),
            sha256="2" * 64,
            mime_type="image/png",
            size_bytes=100,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.EXTRACTED,
        )
        db.add_all([doc1, doc2])
        db.flush()

        inv = Invoice(
            document_id=doc2.id,
            client_id=1,
            supplier_name="Low Conf Supplier",
            invoice_number="LC-1",
            invoice_date=date(2026, 5, 1),
            taxable_value=Decimal("100.00"),
            total_amount=Decimal("118.00"),
            extraction_method=ExtractionMethod.OCR,
            extractor=ExtractorProvider.RULE,
            field_confidence={"invoice_number": "0.62", "total_amount": "0.95"},
        )
        db.add(inv)
        db.commit()
        inv_id = inv.id

    rows_resp = client.get("/clients/1/inbox/rows")
    assert rows_resp.status_code == 200
    assert 'hx-trigger="every 3s"' in rows_resp.text

    detail_resp = client.get(f"/invoices/{inv_id}")
    assert detail_resp.status_code == 200
    assert "low-confidence" in detail_resp.text
    assert "conf 0.62" in detail_resp.text


def test_client_isolation_blocks_staff_access_to_other_client(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """Verify centralized client isolation helper blocks staff from unassigned clients."""
    client, SessionFactory, _ = web_client

    with SessionFactory() as db:
        staff = db.query(User).filter(User.email == "staff.west@demo.local").one()
        doc = Document(
            client_id=2,
            original_filename="ka_only.pdf",
            stored_path="missing.pdf",
            sha256="3" * 64,
            mime_type="application/pdf",
            size_bytes=10,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.EXTRACTED,
        )
        db.add(doc)
        db.flush()
        inv = Invoice(
            document_id=doc.id,
            client_id=2,
            supplier_name="KA Vendor",
            invoice_number="KA-1",
            invoice_date=date(2026, 6, 1),
            taxable_value=Decimal("100.00"),
            total_amount=Decimal("100.00"),
            extraction_method=ExtractionMethod.TEXT,
            extractor=ExtractorProvider.RULE,
        )
        db.add(inv)
        db.commit()
        ka_inv_id = inv.id
        staff_id = staff.id

    def _as_staff(db: Session = Depends(get_db)) -> User:
        user = db.get(User, staff_id)
        assert user is not None
        return user

    app.dependency_overrides[get_current_user] = _as_staff
    try:
        assert client.get("/clients/1/inbox").status_code == 200
        assert client.get("/clients/2/inbox").status_code == 404
        assert client.get(f"/invoices/{ka_inv_id}").status_code == 404
        assert client.get(f"/invoices/{ka_inv_id}/preview").status_code == 404
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_inbox_paginates_ten_items_per_page(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """Inbox shows 10 documents on page 1 and paginates remaining documents to page 2."""
    client, SessionFactory, _ = web_client
    with SessionFactory() as db:
        for idx in range(1, 13):
            db.add(
                Document(
                    client_id=1,
                    original_filename=f"paged_doc_{idx:02d}.pdf",
                    stored_path=f"1/paged_{idx:02d}.pdf",
                    sha256=f"{idx:064x}",
                    mime_type="application/pdf",
                    size_bytes=512,
                    page_count=1,
                    source=DocumentSource.UPLOAD,
                    status=DocumentStatus.EXTRACTED,
                    uploaded_by=1,
                )
            )
        db.commit()

    page1 = client.get("/clients/1/inbox")
    assert page1.status_code == 200
    assert "Page 1 of 2 (12 invoices)" in page1.text
    assert "/clients/1/inbox?page=2" in page1.text
    assert page1.text.count('<td class="cell-filename"') == 10

    page2 = client.get("/clients/1/inbox?page=2")
    assert page2.status_code == 200
    assert "Page 2 of 2 (12 invoices)" in page2.text
    assert "/clients/1/inbox?page=1" in page2.text
    assert page2.text.count('<td class="cell-filename"') == 2


def test_pwa_manifest_service_worker_and_icons_served(
    web_client: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    """PWA manifest, root service worker, and app icons are served with 200 OK."""
    client, _, _ = web_client
    manifest = client.get("/static/manifest.webmanifest")
    assert manifest.status_code == 200
    assert "TaxPilot" in manifest.text

    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert sw.headers.get("service-worker-allowed") == "/"

    for icon_path in (
        "/static/icons/icon-192.png",
        "/static/icons/icon-512.png",
        "/static/icons/apple-touch-icon.png",
    ):
        resp = client.get(icon_path)
        assert resp.status_code == 200
        assert resp.content.startswith(b"\x89PNG")
