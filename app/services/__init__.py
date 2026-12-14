"""Application business logic and service layer."""

from app.services.uploads import (
    UploadFileResult,
    UploadValidationError,
    detect_magic_format,
    ingest_uploads,
    ingest_uploads_per_file,
    validate_upload_bytes,
)
from app.services.watch_folder import (
    WatchFolderService,
    WatchScanResult,
    WatchStatusSnapshot,
    client_slug,
    client_watch_path,
    ensure_watch_folders,
)

__all__ = [
    "UploadFileResult",
    "UploadValidationError",
    "WatchFolderService",
    "WatchScanResult",
    "WatchStatusSnapshot",
    "client_slug",
    "client_watch_path",
    "detect_magic_format",
    "ensure_watch_folders",
    "ingest_uploads",
    "ingest_uploads_per_file",
    "validate_upload_bytes",
]
