"""Multi-file upload validation, magic-byte inspection, storage, and queueing."""

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from fastapi import BackgroundTasks, UploadFile
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.extraction.pipeline import enqueue_document_processing
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
)

logger = logging.getLogger(__name__)

_EXTENSION_MIME_MAP: dict[str, str] = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}


class UploadValidationError(ValueError):
    """Raised when an uploaded file fails extension, size, or magic-byte checks."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        """Initialize with an explicit user-facing message and HTTP status code."""
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class UploadFileResult:
    """Per-file outcome for multi-file upload ingestion."""

    filename: str
    accepted: bool
    message: str
    status_code: int
    document: Document | None = None


def detect_magic_format(header: bytes) -> str | None:
    """Detect real file format ('pdf', 'png', 'jpeg', 'tiff') from leading magic bytes."""
    if header.startswith(b"%PDF-"):
        return "pdf"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header.startswith(b"II*\x00") or header.startswith(b"MM\x00*"):
        return "tiff"
    return None


def _expected_magic_group(ext: str) -> str:
    """Map an allowed file extension to its canonical magic-byte format group."""
    if ext in ("jpg", "jpeg"):
        return "jpeg"
    if ext in ("tif", "tiff"):
        return "tiff"
    return ext


def validate_upload_bytes(
    *,
    filename: str | None,
    content: bytes,
    settings: Settings,
) -> tuple[str, str, str]:
    """Validate filename extension, size limit, and magic bytes.

    Returns (sanitized_filename, lowercase_ext, canonical_mime_type).
    """
    safe_name = Path(filename).name if filename else ""
    if not safe_name or "." not in safe_name:
        raise UploadValidationError(
            "Invalid upload filename: expected a filename with an allowed extension "
            f"({', '.join(settings.ALLOWED_EXTENSIONS)}), got '{filename or ''}'."
        )

    ext = safe_name.rsplit(".", 1)[-1].lower()
    if ext not in settings.ALLOWED_EXTENSIONS:
        raise UploadValidationError(
            f"Unsupported file extension '.{ext}' for '{safe_name}': "
            f"expected one of {', '.join(settings.ALLOWED_EXTENSIONS)}, got '.{ext}'."
        )

    size_bytes = len(content)
    if size_bytes == 0:
        raise UploadValidationError(
            f"Empty upload file '{safe_name}': expected at least 1 byte, got 0 bytes."
        )

    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    if size_bytes > max_bytes:
        raise UploadValidationError(
            f"Upload file '{safe_name}' exceeds maximum size: "
            f"expected <= {settings.MAX_UPLOAD_MB} MB ({max_bytes} bytes), "
            f"got {size_bytes} bytes.",
            status_code=413,
        )

    detected_group = detect_magic_format(content[:16])
    expected_group = _expected_magic_group(ext)
    if detected_group != expected_group:
        actual_hex = content[:8].hex(" ")
        raise UploadValidationError(
            f"File content signature mismatch for '{safe_name}': "
            f"expected {expected_group.upper()} magic bytes matching '.{ext}', "
            f"got {detected_group or 'unknown'} (header: {actual_hex})."
        )

    mime_type = _EXTENSION_MIME_MAP[ext]
    return safe_name, ext, mime_type


async def _read_bounded_upload(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an UploadFile without buffering unbounded oversized payloads into memory."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 256 * 1024
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UploadValidationError(
                f"Upload file '{upload.filename or 'unknown'}' exceeds maximum size: "
                f"expected <= {max_bytes} bytes, received > {total} bytes.",
                status_code=413,
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def ingest_uploads(
    db: Session,
    *,
    client_id: int,
    user_id: int | None,
    files: Sequence[UploadFile],
    background_tasks: BackgroundTasks | None = None,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] = SessionLocal,
    source: DocumentSource = DocumentSource.UPLOAD,
) -> list[Document]:
    """Validate, hash, store under STORAGE_DIR/<client_id>/<sha256>.<ext>, and queue files."""
    if not files:
        raise UploadValidationError(
            "No files supplied: expected at least 1 invoice file, got 0 files."
        )

    client = db.get(Client, client_id)
    if client is None:
        raise UploadValidationError(
            f"Unknown client_id={client_id}: expected an existing client record, got None.",
            status_code=404,
        )

    app_settings = settings or get_settings()
    max_bytes = app_settings.MAX_UPLOAD_MB * 1024 * 1024

    prepared: list[tuple[str, str, str, bytes, str]] = []
    for upload in files:
        content = await _read_bounded_upload(upload, max_bytes=max_bytes)
        safe_name, ext, mime_type = validate_upload_bytes(
            filename=upload.filename,
            content=content,
            settings=app_settings,
        )
        sha256 = hashlib.sha256(content).hexdigest()
        prepared.append((safe_name, ext, mime_type, content, sha256))

    client_storage_dir = app_settings.STORAGE_DIR / str(client_id)
    client_storage_dir.mkdir(parents=True, exist_ok=True)

    created_docs: list[Document] = []
    for safe_name, ext, mime_type, content, sha256 in prepared:
        target_path = client_storage_dir / f"{sha256}.{ext}"
        if not target_path.exists():
            target_path.write_bytes(content)

        doc = Document(
            client_id=client_id,
            financial_year_id=None,
            original_filename=safe_name,
            stored_path=str(target_path),
            sha256=sha256,
            mime_type=mime_type,
            size_bytes=len(content),
            page_count=None,
            source=source,
            status=DocumentStatus.UPLOADED,
            uploaded_by=user_id,
        )
        db.add(doc)
        db.flush()

        db.add(
            AuditLog(
                user_id=user_id,
                client_id=client_id,
                entity_type="document",
                entity_id=str(doc.id),
                action=AuditAction.UPLOAD,
                field="original_filename",
                old_value=None,
                new_value=safe_name,
            )
        )
        created_docs.append(doc)

    db.commit()

    for doc in created_docs:
        db.refresh(doc)
        if background_tasks is not None:
            enqueue_document_processing(
                background_tasks,
                doc.id,
                session_factory=session_factory,
            )

    logger.info(
        "Ingested %d document(s) for client_id=%d by user_id=%s",
        len(created_docs),
        client_id,
        user_id,
    )
    return created_docs


async def ingest_uploads_per_file(
    db: Session,
    *,
    client_id: int,
    user_id: int | None,
    files: Sequence[UploadFile],
    background_tasks: BackgroundTasks | None = None,
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] = SessionLocal,
    source: DocumentSource = DocumentSource.UPLOAD,
) -> list[UploadFileResult]:
    """Validate and ingest each uploaded file independently, returning per-file outcomes."""
    if not files:
        return [
            UploadFileResult(
                filename="(none)",
                accepted=False,
                message="No files supplied: expected at least 1 invoice file, got 0 files.",
                status_code=400,
            )
        ]

    client = db.get(Client, client_id)
    if client is None:
        raise UploadValidationError(
            f"Unknown client_id={client_id}: expected an existing client record, got None.",
            status_code=404,
        )

    app_settings = settings or get_settings()
    max_bytes = app_settings.MAX_UPLOAD_MB * 1024 * 1024
    client_storage_dir = app_settings.STORAGE_DIR / str(client_id)
    client_storage_dir.mkdir(parents=True, exist_ok=True)

    results: list[UploadFileResult] = []
    accepted_docs: list[Document] = []

    for upload in files:
        display_name = Path(upload.filename).name if upload.filename else "(unnamed)"
        try:
            content = await _read_bounded_upload(upload, max_bytes=max_bytes)
            safe_name, ext, mime_type = validate_upload_bytes(
                filename=upload.filename,
                content=content,
                settings=app_settings,
            )
        except UploadValidationError as exc:
            results.append(
                UploadFileResult(
                    filename=display_name,
                    accepted=False,
                    message=str(exc),
                    status_code=exc.status_code,
                )
            )
            continue

        sha256 = hashlib.sha256(content).hexdigest()
        target_path = client_storage_dir / f"{sha256}.{ext}"
        if not target_path.exists():
            target_path.write_bytes(content)

        doc = Document(
            client_id=client_id,
            financial_year_id=None,
            original_filename=safe_name,
            stored_path=str(target_path),
            sha256=sha256,
            mime_type=mime_type,
            size_bytes=len(content),
            page_count=None,
            source=source,
            status=DocumentStatus.UPLOADED,
            uploaded_by=user_id,
        )
        db.add(doc)
        db.flush()
        db.add(
            AuditLog(
                user_id=user_id,
                client_id=client_id,
                entity_type="document",
                entity_id=str(doc.id),
                action=AuditAction.UPLOAD,
                field="original_filename",
                old_value=None,
                new_value=safe_name,
            )
        )
        accepted_docs.append(doc)
        results.append(
            UploadFileResult(
                filename=safe_name,
                accepted=True,
                message="accepted",
                status_code=200,
                document=doc,
            )
        )

    if accepted_docs:
        db.commit()
        for doc in accepted_docs:
            db.refresh(doc)
            if background_tasks is not None:
                enqueue_document_processing(
                    background_tasks,
                    doc.id,
                    session_factory=session_factory,
                )

    return results
