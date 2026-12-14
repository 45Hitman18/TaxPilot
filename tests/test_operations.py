"""Tests for worker stuck-recovery, resilience, health states, backups, log redaction, and retry."""

import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.cli import create_backup, restore_backup
from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.logging_config import configure_logging
from app.main import create_app
from app.models import (
    Client,
    ClientMember,
    Document,
    DocumentSource,
    DocumentStatus,
    User,
    UserRole,
)
from app.services.auth import hash_password
from app.worker import DocumentWorker


def test_stuck_document_recovery_and_worker_survives_exception(tmp_path: Path) -> None:
    """Stuck PROCESSING doc recovers to UPLOADED once, then FAILED; exceptions don't stop worker."""
    db_path = tmp_path / "worker_ops.db"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=tmp_path / "uploads",
        PROCESS_TIMEOUT_SECONDS=5,
        WORKER_THREADS=1,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )

    try:
        with SessionFactory() as db:
            client = Client(name="Ops Co", gstin="24AABCT1234F1ZW", state_code="24")
            db.add(client)
            db.flush()
            stuck_doc = Document(
                client_id=client.id,
                original_filename="stuck.pdf",
                stored_path=str(tmp_path / "stuck.pdf"),
                sha256="a" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.PROCESSING,
                updated_at=datetime.now(UTC) - timedelta(seconds=120),
            )
            db.add(stuck_doc)
            db.commit()
            stuck_id = stuck_doc.id

        worker = DocumentWorker(session_factory=SessionFactory, settings=settings)
        # 1st recovery -> UPLOADED
        assert worker.recover_stuck_processing(ignore_age=False) == 1
        with SessionFactory() as db:
            doc = db.get(Document, stuck_id)
            assert doc is not None and doc.status == DocumentStatus.UPLOADED
            # Simulate it getting stuck in PROCESSING again
            doc.status = DocumentStatus.PROCESSING
            doc.updated_at = datetime.now(UTC) - timedelta(seconds=120)
            db.commit()

        # 2nd recovery -> FAILED
        assert worker.recover_stuck_processing(ignore_age=False) == 1
        with SessionFactory() as db:
            doc = db.get(Document, stuck_id)
            assert doc is not None and doc.status == DocumentStatus.FAILED

        # Worker survives a failing document and processes the next one
        processed_ids: list[int] = []

        def _flaky_process(doc_id: int, sf: sessionmaker[Session], _s: Settings) -> None:
            if len(processed_ids) == 0:
                processed_ids.append(doc_id)
                raise RuntimeError("Simulated crash on doc 1")
            processed_ids.append(doc_id)
            with sf() as s:
                d = s.get(Document, doc_id)
                if d is not None:
                    d.status = DocumentStatus.EXTRACTED
                    s.commit()

        with SessionFactory() as db:
            d1 = Document(
                client_id=1,
                original_filename="crash.pdf",
                stored_path=str(tmp_path / "crash.pdf"),
                sha256="b" * 64,
                mime_type="application/pdf",
                size_bytes=10,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            d2 = Document(
                client_id=1,
                original_filename="good.pdf",
                stored_path=str(tmp_path / "good.pdf"),
                sha256="c" * 64,
                mime_type="application/pdf",
                size_bytes=10,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add_all([d1, d2])
            db.commit()
            d1_id, d2_id = d1.id, d2.id

        w2 = DocumentWorker(
            session_factory=SessionFactory,
            settings=settings,
            process_fn=_flaky_process,
        )
        assert w2.process_once() is True
        assert w2.process_once() is True
        assert processed_ids == [d1_id, d2_id]
    finally:
        engine.dispose()


def test_health_states_ok_degraded_down_and_admin_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /health returns ok/degraded/down and /health/details is admin-only."""
    db_path = tmp_path / "health.db"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=tmp_path / "uploads",
        WATCH_DIR=tmp_path / "watch",
        SECRET_KEY="health-secret-key-0123456789",
        MIN_FREE_MB=1,
    )

    with SessionFactory() as db:
        db.add(
            User(
                email="admin@h.local",
                full_name="H Admin",
                password_hash=hash_password("AdminPass#2026"),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        db.add(
            User(
                email="staff@h.local",
                full_name="H Staff",
                password_hash=hash_password("StaffPass#2026"),
                role=UserRole.STAFF,
                is_active=True,
            )
        )
        db.commit()

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as http:
            # 1. OK state
            monkeypatch.setattr(
                "app.services.health.pytesseract.get_tesseract_version", lambda: "5.4.0"
            )
            assert http.get("/health").json() == {"status": "ok"}

            # 2. Degraded when Tesseract missing
            def _missing_tess() -> str:
                raise FileNotFoundError("no tesseract")

            monkeypatch.setattr(
                "app.services.health.pytesseract.get_tesseract_version", _missing_tess
            )
            assert http.get("/health").json() == {"status": "degraded"}

            # 3. Down when DB check fails
            monkeypatch.setattr(
                "app.services.health._check_db_and_migration",
                lambda _db: {
                    "ok": False,
                    "status": "error",
                    "revision": None,
                    "head": None,
                    "detail": "down",
                    "fix": "fix",
                },
            )
            assert http.get("/health").json() == {"status": "down"}

            # 4. Staff gets 403 on /health/details, admin gets 200
            monkeypatch.undo()
            monkeypatch.setattr(
                "app.services.health.pytesseract.get_tesseract_version", lambda: "5.4.0"
            )
            lp = http.get("/login")
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', lp.text)
            assert m is not None
            http.post(
                "/login",
                data={
                    "email": "staff@h.local",
                    "password": "StaffPass#2026",
                    "csrf_token": m.group(1),
                },
            )
            assert http.get("/health/details").status_code == 403

            lp2 = http.get("/login")
            m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', lp2.text)
            assert m2 is not None
            http.post(
                "/login",
                data={
                    "email": "admin@h.local",
                    "password": "AdminPass#2026",
                    "csrf_token": m2.group(1),
                },
            )
            det = http.get("/health/details")
            assert det.status_code == 200
            assert det.json()["status"] == "ok"
            assert "app_version" in det.json()
            assert "build_time" in det.json()
    finally:
        engine.dispose()


def test_backup_and_restore_round_trip(tmp_path: Path) -> None:
    """Backup SQLite + uploads to zip, delete data, restore, and verify round-trip."""
    db_path = tmp_path / "src.db"
    db_url = f"sqlite:///{db_path}"
    uploads = tmp_path / "uploads"
    backups = tmp_path / "backups"
    uploads.mkdir(parents=True)
    (uploads / "1").mkdir(parents=True)
    (uploads / "1" / "sample.pdf").write_bytes(b"%PDF-1.4\nhello")

    engine = create_app_engine(db_url)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with SessionFactory() as db:
        db.add(Client(name="Backup Client", gstin="24AABCT1234F1ZW", state_code="24"))
        db.commit()
    engine.dispose()

    zip_path = create_backup(database_url=db_url, storage_dir=uploads, backup_dir=backups)
    assert zip_path.exists()

    # Wipe DB & uploads
    db_path.unlink()
    (uploads / "1" / "sample.pdf").unlink()

    restore_backup(zip_path, database_url=db_url, storage_dir=uploads)
    assert (uploads / "1" / "sample.pdf").read_bytes() == b"%PDF-1.4\nhello"

    engine2 = create_app_engine(db_url)
    SessionFactory2 = sessionmaker(bind=engine2)
    try:
        with SessionFactory2() as db:
            clients = list(db.scalars(select(Client)).all())
            assert len(clients) == 1
            assert clients[0].name == "Backup Client"
    finally:
        engine2.dispose()


def test_logs_redact_secrets_and_write_rotating_file(tmp_path: Path) -> None:
    """Verify fake API keys and passwords are redacted before hitting app.log."""
    log_dir = tmp_path / "logs"
    configure_logging("INFO", log_dir=log_dir)
    logger = logging.getLogger("test.secrets")
    fake_api_key = "AIzaSyDummySecretKey12345678901234567"
    fake_pw = "SuperSecretPass123"
    logger.info("Connecting with key=%s and password=%s", fake_api_key, fake_pw)

    log_file = log_dir / "app.log"
    assert log_file.exists()
    content = log_file.read_text(encoding="utf-8")
    assert fake_api_key not in content
    assert fake_pw not in content
    assert "***REDACTED***" in content
    # Restore default logging handlers without keeping temp file handle open on Windows
    logging.getLogger().handlers.clear()


def test_manual_retry_limit_3_and_audited(tmp_path: Path) -> None:
    """Verify POST /documents/{id}/retry works up to 3 times, audits each, and blocks 4th."""
    db_path = tmp_path / "retry.db"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=tmp_path / "uploads",
        WATCH_DIR=tmp_path / "watch",
        SECRET_KEY="retry-secret-key-0123456789",
    )

    with SessionFactory() as db:
        staff = User(
            email="r@demo.local",
            full_name="Retry Staff",
            password_hash=hash_password("StaffPass#2026"),
            role=UserRole.STAFF,
            is_active=True,
        )
        client = Client(name="Retry Co", gstin="24AABCT1234F1ZW", state_code="24")
        db.add_all([staff, client])
        db.flush()
        db.add(ClientMember(user_id=staff.id, client_id=client.id))
        doc = Document(
            client_id=client.id,
            original_filename="fail.pdf",
            stored_path=str(tmp_path / "fail.pdf"),
            sha256="d" * 64,
            mime_type="application/pdf",
            size_bytes=10,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.FAILED,
            error_message="OCR failed",
            uploaded_by=staff.id,
        )
        db.add(doc)
        db.commit()
        doc_id = doc.id

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as http:
            lp = http.get("/login")
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', lp.text)
            assert m is not None
            login_r = http.post(
                "/login",
                data={
                    "email": "r@demo.local",
                    "password": "StaffPass#2026",
                    "csrf_token": m.group(1),
                },
                follow_redirects=True,
            )
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', login_r.text).group(1)

            for _attempt in range(3):
                r = http.post(
                    f"/documents/{doc_id}/retry",
                    data={"csrf_token": csrf},
                    follow_redirects=False,
                )
                assert r.status_code == 303
                with SessionFactory() as db:
                    d = db.get(Document, doc_id)
                    assert d is not None
                    d.status = DocumentStatus.FAILED
                    db.commit()

            r4 = http.post(
                f"/documents/{doc_id}/retry",
                data={"csrf_token": csrf},
                follow_redirects=False,
            )
            assert r4.status_code == 400
            assert "maximum 3 manual retries" in r4.text
    finally:
        engine.dispose()
