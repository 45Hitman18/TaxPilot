"""Hardened multi-file upload validation, streaming, PDF/image safety, and storage."""

import hashlib
import logging
import re
import shutil
import uuid
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import pdfplumber
import pypdfium2 as pdfium
from fastapi import UploadFile
from PIL import Image
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
)
from app.services.audit import audited

logger = logging.getLogger(__name__)

_EXTENSION_MIME_MAP: dict[str, str] = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class UploadValidationError(ValueError):
    """Raised when an uploaded file fails extension, size, magic-byte, or safety checks."""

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


def sanitize_display_filename(filename: str | None) -> str:
    """Strip directory traversal and control chars, and cap display filename at 255 chars."""
    if not filename:
        return ""
    # Extract basename across both POSIX and Windows separators
    name = PureWindowsPath(PurePosixPath(filename).name).name
    name = _CONTROL_CHAR_RE.sub("", name).strip()
    if len(name) > 255:
        if "." in name:
            stem, ext = name.rsplit(".", 1)
            ext_part = f".{ext[:16]}"
            name = f"{stem[: 255 - len(ext_part)]}{ext_part}"
        else:
            name = name[:255]
    return name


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


def check_free_disk_space(storage_dir: Path, min_free_mb: int) -> None:
    """Refuse uploads if available disk space on storage_dir falls below min_free_mb."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(str(storage_dir)).free
    free_mb = free_bytes // (1024 * 1024)
    if free_mb < min_free_mb:
        raise UploadValidationError(
            f"Insufficient free disk space: expected at least {min_free_mb} MB free, "
            f"found {free_mb} MB.",
            status_code=507,
        )


def _validate_filename_and_ext(
    filename: str | None,
    settings: Settings,
) -> tuple[str, str, str]:
    """Validate sanitized filename extension against ALLOWED_EXTENSIONS."""
    safe_name = sanitize_display_filename(filename)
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
    return safe_name, ext, _EXTENSION_MIME_MAP[ext]


def _validate_header_and_size(
    *,
    safe_name: str,
    ext: str,
    size_bytes: int,
    header: bytes,
    settings: Settings,
) -> None:
    """Validate non-empty size, per-file limit, and content-vs-extension magic bytes."""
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
    detected_group = detect_magic_format(header[:16])
    expected_group = _expected_magic_group(ext)
    if detected_group != expected_group:
        raise UploadValidationError(
            f"File content is not a {expected_group.upper()} even though the name ends in '.{ext}' "
            f"(detected {detected_group or 'unknown'})."
        )


def validate_upload_bytes(
    *,
    filename: str | None,
    content: bytes,
    settings: Settings,
) -> tuple[str, str, str]:
    """Validate filename extension, size limit, and magic bytes for in-memory bytes."""
    safe_name, ext, mime_type = _validate_filename_and_ext(filename, settings)
    _validate_header_and_size(
        safe_name=safe_name,
        ext=ext,
        size_bytes=len(content),
        header=content[:16],
        settings=settings,
    )
    return safe_name, ext, mime_type


def _validate_pdf_or_image_file(
    file_path: Path,
    *,
    ext: str,
    display_name: str,
    settings: Settings,
) -> int:
    """Verify PDF/image integrity, encryption status, page count, and decompression-bomb safety."""
    if ext == "pdf":
        try:
            pdf_doc = pdfium.PdfDocument(str(file_path))
        except Exception as exc:
            msg = str(exc).lower()
            if "password" in msg or "encrypt" in msg:
                raise UploadValidationError(
                    f"Encrypted or password-protected PDF '{display_name}' is not supported."
                ) from exc
            raise UploadValidationError(
                f"Corrupted or unreadable PDF '{display_name}': could not open document."
            ) from exc
        try:
            page_count = len(pdf_doc)
        finally:
            pdf_doc.close()

        if page_count <= 0:
            raise UploadValidationError(
                f"Corrupted or empty PDF '{display_name}': expected at least 1 page, got 0."
            )
        if page_count > settings.MAX_PDF_PAGES:
            raise UploadValidationError(
                f"PDF '{display_name}' exceeds maximum page limit: "
                f"expected <= {settings.MAX_PDF_PAGES} pages, got {page_count}."
            )

        try:
            with pdfplumber.open(str(file_path)) as plumbed:
                if len(plumbed.pages) != page_count:
                    raise UploadValidationError(
                        f"Corrupted PDF '{display_name}': inconsistent page structure."
                    )
        except UploadValidationError:
            raise
        except Exception as exc:
            msg = str(exc).lower()
            if "password" in msg or "encrypt" in msg:
                raise UploadValidationError(
                    f"Encrypted or password-protected PDF '{display_name}' is not supported."
                ) from exc
            raise UploadValidationError(
                f"Corrupted or unreadable PDF '{display_name}': failed structural check."
            ) from exc
        return page_count

    # Image safety: enforce Pillow MAX_IMAGE_PIXELS and treat DecompressionBombWarning as error
    prev_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = settings.MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                with Image.open(file_path) as img:
                    img.verify()
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise UploadValidationError(
                    f"Image '{display_name}' exceeds maximum allowed dimensions "
                    f"({settings.MAX_IMAGE_PIXELS} pixels)."
                ) from exc
            except Exception as exc:
                raise UploadValidationError(
                    f"Corrupted or unreadable image '{display_name}'."
                ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max_pixels
    return 1


async def _stream_upload_to_temp(
    upload: UploadFile,
    *,
    temp_path: Path,
    max_file_bytes: int,
    remaining_batch_bytes: int,
    display_name: str,
) -> tuple[int, str, bytes]:
    """Stream UploadFile to temp_path while hashing and enforcing per-file & batch limits."""
    hasher = hashlib.sha256()
    total = 0
    header = bytearray()
    chunk_size = 256 * 1024

    try:
        with temp_path.open("wb") as out:
            while True:
                chunk = await upload.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_file_bytes:
                    raise UploadValidationError(
                        f"Upload file '{display_name}' exceeds maximum size: "
                        f"expected <= {max_file_bytes} bytes, received > {total} bytes.",
                        status_code=413,
                    )
                if total > remaining_batch_bytes:
                    raise UploadValidationError(
                        f"Upload batch exceeds maximum total size while reading '{display_name}'.",
                        status_code=413,
                    )
                if len(header) < 16:
                    header.extend(chunk[: 16 - len(header)])
                hasher.update(chunk)
                out.write(chunk)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    return total, hasher.hexdigest(), bytes(header)


@audited(action=AuditAction.UPLOAD)
async def ingest_uploads(
    db: Session,
    *,
    client_id: int,
    user_id: int | None,
    files: Sequence[UploadFile],
    settings: Settings | None = None,
    source: DocumentSource = DocumentSource.UPLOAD,
) -> list[Document]:
    """Validate and ingest a batch, raising UploadValidationError if any file is rejected."""
    results = await ingest_uploads_per_file(
        db,
        client_id=client_id,
        user_id=user_id,
        files=files,
        settings=settings,
        source=source,
    )
    for res in results:
        if not res.accepted:
            raise UploadValidationError(res.message, status_code=res.status_code)
    return [res.document for res in results if res.document is not None]


@audited(action=AuditAction.UPLOAD)
async def ingest_uploads_per_file(
    db: Session,
    *,
    client_id: int,
    user_id: int | None,
    files: Sequence[UploadFile],
    settings: Settings | None = None,
    source: DocumentSource = DocumentSource.UPLOAD,
) -> list[UploadFileResult]:
    """Stream, validate, deduplicate on disk, and persist each uploaded file independently."""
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
    if len(files) > app_settings.MAX_BATCH_FILES:
        raise UploadValidationError(
            f"Too many files in batch: expected <= {app_settings.MAX_BATCH_FILES} files, "
            f"got {len(files)}.",
            status_code=413,
        )

    check_free_disk_space(app_settings.STORAGE_DIR, app_settings.MIN_FREE_MB)

    max_file_bytes = app_settings.MAX_UPLOAD_MB * 1024 * 1024
    remaining_batch_bytes = app_settings.MAX_BATCH_MB * 1024 * 1024
    client_storage_dir = app_settings.STORAGE_DIR / str(client_id)
    client_storage_dir.mkdir(parents=True, exist_ok=True)

    results: list[UploadFileResult] = []
    accepted_docs: list[Document] = []

    for upload in files:
        display_name = sanitize_display_filename(upload.filename) or "(unnamed)"
        temp_path = client_storage_dir / f".tmp_{uuid.uuid4().hex}"
        try:
            safe_name, ext, mime_type = _validate_filename_and_ext(
                upload.filename, app_settings
            )
            size_bytes, sha256, header = await _stream_upload_to_temp(
                upload,
                temp_path=temp_path,
                max_file_bytes=max_file_bytes,
                remaining_batch_bytes=remaining_batch_bytes,
                display_name=safe_name,
            )
            _validate_header_and_size(
                safe_name=safe_name,
                ext=ext,
                size_bytes=size_bytes,
                header=header,
                settings=app_settings,
            )
            page_count = _validate_pdf_or_image_file(
                temp_path,
                ext=ext,
                display_name=safe_name,
                settings=app_settings,
            )
        except UploadValidationError as exc:
            temp_path.unlink(missing_ok=True)
            results.append(
                UploadFileResult(
                    filename=display_name,
                    accepted=False,
                    message=str(exc),
                    status_code=exc.status_code,
                )
            )
            continue

        remaining_batch_bytes -= size_bytes
        target_path = client_storage_dir / f"{sha256}.{ext}"
        if target_path.exists():
            # Duplicate file content for this client: keep single stored file on disk
            temp_path.unlink(missing_ok=True)
        else:
            temp_path.replace(target_path)

        doc = Document(
            client_id=client_id,
            financial_year_id=None,
            original_filename=safe_name,
            stored_path=str(target_path),
            sha256=sha256,
            mime_type=mime_type,
            size_bytes=size_bytes,
            page_count=page_count,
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

    return results
