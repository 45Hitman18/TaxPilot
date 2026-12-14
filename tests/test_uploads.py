"""Hardened upload validation, PDF/image safety, disk check, and timeout tests."""

import shutil
import time
from collections.abc import Generator
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import UploadFile
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.extraction.base import ExtractionHints, Extractor
from app.extraction.pipeline import process_document
from app.models import Client, Document, DocumentSource, DocumentStatus
from app.schemas.extraction import InvoiceExtraction
from app.services.uploads import (
    UploadValidationError,
    ingest_uploads_per_file,
    sanitize_display_filename,
)


def _make_pdf_bytes(pages: int = 1) -> bytes:
    """Generate a valid in-memory PDF with the requested number of pages."""
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for idx in range(1, pages + 1):
        c.drawString(
            72,
            750,
            f"TAX INVOICE Page {idx} GSTIN 24AABCT1234F1ZW Total Amount Rs 1180.00 Supplier",
        )
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_encrypted_pdf_bytes() -> bytes:
    """Generate an encrypted/password-protected PDF in memory."""
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setEncrypt("secret123")
    c.drawString(72, 750, "Encrypted")
    c.save()
    return buf.getvalue()


def _make_png_bytes(width: int = 64, height: int = 64) -> bytes:
    """Generate a valid in-memory PNG image."""
    buf = BytesIO()
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    img.save(buf, format="PNG")
    return buf.getvalue()


def _upload_file(name: str, payload: bytes) -> UploadFile:
    """Wrap raw bytes in a FastAPI UploadFile."""
    return UploadFile(filename=name, file=BytesIO(payload))


@pytest.fixture()
def upload_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create isolated DB, client, and storage directory for upload tests."""
    db_path = tmp_path / "uploads_test.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        MAX_UPLOAD_MB=1,
        MAX_PDF_PAGES=30,
        MIN_FREE_MB=10,
        MAX_IMAGE_PIXELS=5000,
    )
    engine = create_app_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionFactory()
    try:
        client = Client(name="Navrang Textiles", gstin="24AABCT1234F1ZW", state_code="24")
        db.add(client)
        db.commit()
        yield {
            "db": db,
            "SessionFactory": SessionFactory,
            "settings": settings,
            "client": client,
        }
    finally:
        db.close()
        engine.dispose()


@pytest.mark.anyio
async def test_rejects_spoofed_exe_text_empty_oversize_encrypted_corrupt_and_31page_pdfs(
    upload_env: dict[str, object],
) -> None:
    """Reject spoofed/malformed/encrypted/oversize/31-page PDFs and decompression-bomb images."""
    db: Session = upload_env["db"]  # type: ignore[assignment]
    settings: Settings = upload_env["settings"]  # type: ignore[assignment]
    client: Client = upload_env["client"]  # type: ignore[assignment]

    files = [
        _upload_file("malware.pdf", b"MZ\x90\x00" + b"\x00" * 100),
        _upload_file("not_png.png", b"Hello plain text masquerading as PNG"),
        _upload_file("empty.pdf", b""),
        _upload_file("oversize.pdf", b"%PDF-1.4\n" + b"0" * (1024 * 1024 + 128)),
        _upload_file("encrypted.pdf", _make_encrypted_pdf_bytes()),
        _upload_file("too_many_pages.pdf", _make_pdf_bytes(pages=31)),
        _upload_file("corrupt.pdf", b"%PDF-1.4\nnot-a-valid-xref-structure"),
        _upload_file("bomb.png", _make_png_bytes(width=100, height=100)),  # 10k > 5k limit
    ]

    results = await ingest_uploads_per_file(
        db, client_id=client.id, user_id=None, files=files, settings=settings
    )
    assert len(results) == len(files)
    assert all(not r.accepted for r in results)

    assert "not a PDF" in results[0].message
    assert "not a PNG" in results[1].message
    assert "Empty upload file" in results[2].message
    assert results[3].status_code == 413
    assert "Encrypted" in results[4].message or "Corrupted" in results[4].message
    assert "30 pages" in results[5].message
    assert "Corrupted" in results[6].message
    assert "maximum allowed dimensions" in results[7].message

    # No partial temp files left on disk
    leftover_tmp = list((settings.STORAGE_DIR / str(client.id)).glob(".tmp_*"))
    assert leftover_tmp == []


@pytest.mark.anyio
async def test_batch_mixed_good_bad_sanitized_names_and_duplicate_dedup(
    upload_env: dict[str, object],
) -> None:
    """Batch of 3 good + 2 bad accepts good ones, sanitizes traversal/HTML, and dedups disk."""
    db: Session = upload_env["db"]  # type: ignore[assignment]
    settings: Settings = upload_env["settings"]  # type: ignore[assignment]
    client: Client = upload_env["client"]  # type: ignore[assignment]

    good_pdf = _make_pdf_bytes(pages=2)
    good_png = _make_png_bytes(width=40, height=40)

    assert sanitize_display_filename("../../evil\x00.pdf") == "evil.pdf"
    xss_name = "<script>.pdf"
    assert sanitize_display_filename(xss_name) == xss_name

    files = [
        _upload_file("../../traversal.pdf", good_pdf),
        _upload_file("<script>.pdf", good_pdf),  # duplicate sha256 -> only 1 file on disk
        _upload_file("valid_scan.png", good_png),
        _upload_file("bad_exec.pdf", b"MZ\x00\x00bad"),
        _upload_file("bad_empty.png", b""),
    ]
    results = await ingest_uploads_per_file(
        db, client_id=client.id, user_id=None, files=files, settings=settings
    )
    assert [r.accepted for r in results] == [True, True, True, False, False]
    assert results[0].filename == "traversal.pdf"
    assert results[1].filename == "<script>.pdf"
    assert results[0].document is not None and results[1].document is not None
    assert results[0].document.stored_path == results[1].document.stored_path
    assert ".." not in results[0].document.stored_path

    stored_files = [
        p for p in (settings.STORAGE_DIR / str(client.id)).iterdir() if p.is_file()
    ]
    assert len(stored_files) == 2  # 1 unique PDF + 1 PNG


@pytest.mark.anyio
async def test_disk_space_check_refuses_upload(
    upload_env: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse upload with 507 when free disk space is below MIN_FREE_MB."""
    db: Session = upload_env["db"]  # type: ignore[assignment]
    settings: Settings = upload_env["settings"]  # type: ignore[assignment]
    client: Client = upload_env["client"]  # type: ignore[assignment]

    def _low_disk(_path: str):
        return shutil._ntuple_diskusage(total=10**9, used=999 * 10**6, free=1024 * 1024)

    monkeypatch.setattr("app.services.uploads.shutil.disk_usage", _low_disk)
    with pytest.raises(UploadValidationError, match="Insufficient free disk space") as exc_info:
        await ingest_uploads_per_file(
            db,
            client_id=client.id,
            user_id=None,
            files=[_upload_file("ok.pdf", _make_pdf_bytes())],
            settings=settings,
        )
    assert exc_info.value.status_code == 507


def test_processing_timeout_marks_document_failed(
    upload_env: dict[str, object],
) -> None:
    """Hung extraction marks document failed with 'Processing took too long'."""
    db: Session = upload_env["db"]  # type: ignore[assignment]
    SessionFactory = upload_env["SessionFactory"]
    client: Client = upload_env["client"]  # type: ignore[assignment]
    settings: Settings = upload_env["settings"]  # type: ignore[assignment]
    fast_timeout = settings.model_copy(update={"PROCESS_TIMEOUT_SECONDS": 1})

    pdf_path = settings.STORAGE_DIR / "slow.pdf"
    pdf_path.write_bytes(_make_pdf_bytes())
    doc = Document(
        client_id=client.id,
        original_filename="slow.pdf",
        stored_path=str(pdf_path),
        sha256="f" * 64,
        mime_type="application/pdf",
        size_bytes=pdf_path.stat().st_size,
        source=DocumentSource.UPLOAD,
        status=DocumentStatus.UPLOADED,
    )
    db.add(doc)
    db.commit()

    class _SlowExtractor(Extractor):
        name = "rule"

        def extract(self, text: str, *, hints: ExtractionHints) -> InvoiceExtraction:
            time.sleep(2.2)
            return InvoiceExtraction()

    res = process_document(
        doc.id,
        session_factory=SessionFactory,
        settings=fast_timeout,
        extractor=_SlowExtractor(),
    )
    assert res is not None
    assert res.status == DocumentStatus.FAILED
    assert res.error_message == "Processing took too long"
