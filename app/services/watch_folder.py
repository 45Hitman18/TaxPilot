"""Polling watched-folder intake service for per-client invoice drop directories."""

import asyncio
import logging
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import AuditAction, Client, DocumentSource, User
from app.services.audit import audited
from app.services.uploads import UploadValidationError, ingest_uploads_per_file
from app.worker import DocumentWorker

logger = logging.getLogger(__name__)

_KNOWN_GSTIN_SLUGS: dict[str, str] = {
    "24AABCT1234F1ZW": "navrang-textiles",
    "27AAACM3025E1ZZ": "sahyadri-precision",
    "29AABCK5123D1ZV": "kaveri-cloud",
}

_WATCH_SYSTEM_EMAIL = "watched-folder@system.local"
_WATCH_SYSTEM_NAME = "Watched folder"
_TEMP_SUFFIXES = (".tmp", ".crdownload", ".part")


def client_slug(client: Client) -> str:
    """Return a stable filesystem-safe folder slug for a client."""
    known = _KNOWN_GSTIN_SLUGS.get((client.gstin or "").strip().upper())
    if known:
        return known
    slug = re.sub(r"[^a-z0-9]+", "-", (client.name or "").strip().lower()).strip("-")
    return slug or f"client-{client.id}"


def client_watch_path(watch_dir: Path, client: Client) -> Path:
    """Return the watched-folder path for the given client."""
    return watch_dir / client_slug(client)


def ensure_watch_folders(db: Session, watch_dir: Path) -> list[Path]:
    """Create the watch root and per-client drop directories if they do not exist."""
    watch_dir.mkdir(parents=True, exist_ok=True)
    clients = list(db.scalars(select(Client).order_by(Client.id.asc())).all())
    created: list[Path] = []
    for client in clients:
        folder = client_watch_path(watch_dir, client)
        folder.mkdir(parents=True, exist_ok=True)
        created.append(folder)
    return created


def is_ignored_watch_filename(name: str) -> bool:
    """Return True for hidden, temporary, or partial-download filenames."""
    if not name:
        return True
    if name.startswith(".") or name.startswith("~"):
        return True
    lower = name.lower()
    return lower.endswith(_TEMP_SUFFIXES)


def _is_safe_within(path: Path, allowed_root: Path) -> bool:
    """Return True only when resolved path exists safely inside allowed_root."""
    try:
        resolved_root = allowed_root.resolve()
        resolved_path = path.resolve(strict=False)
        return resolved_path.is_relative_to(resolved_root)
    except OSError:
        return False


def _unique_destination(dest_dir: Path, filename: str) -> Path:
    """Return a non-colliding destination path inside dest_dir using numeric suffixes."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 1
    while True:
        numbered = dest_dir / f"{stem}_{counter}{suffix}"
        if not numbered.exists():
            return numbered
        counter += 1


@dataclass(slots=True)
class WatchScanResult:
    """Summary of a single watched-folder polling pass."""

    picked_up: int = 0
    accepted: int = 0
    rejected: int = 0
    waiting: int = 0


@dataclass(slots=True)
class WatchStatusSnapshot:
    """Current watched-folder status for health and dashboard displays."""

    enabled: bool
    running: bool
    watch_dir: Path
    last_scan_at: datetime | None
    files_waiting: int


class WatchFolderService:
    """Background polling watcher that ingests stable files from per-client folders."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] = SessionLocal,
        settings: Settings | None = None,
        worker: DocumentWorker | None = None,
    ) -> None:
        """Initialize the watched-folder service."""
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._worker = worker
        self._watch_dir = self._settings.WATCH_DIR
        self._interval = max(0.05, float(self._settings.WATCH_INTERVAL_SECONDS))

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._started = False

        # Maps file Path -> (size_bytes, mtime_ns, consecutive_stable_scans)
        self._seen_files: dict[Path, tuple[int, int, int]] = {}
        self._logged_unknown_dirs: set[str] = set()
        self._logged_unsafe_paths: set[str] = set()
        self._last_scan_at: datetime | None = None
        self._files_waiting: int = 0

    @property
    def is_running(self) -> bool:
        """Return True when the background watcher thread is alive."""
        with self._state_lock:
            return self._started and self._thread is not None and self._thread.is_alive()

    def status_snapshot(self) -> WatchStatusSnapshot:
        """Return a thread-safe snapshot of watched-folder status."""
        with self._state_lock:
            return WatchStatusSnapshot(
                enabled=bool(self._settings.WATCH_ENABLED),
                running=self._started and self._thread is not None and self._thread.is_alive(),
                watch_dir=self._watch_dir,
                last_scan_at=self._last_scan_at,
                files_waiting=self._files_waiting,
            )

    def start(self) -> None:
        """Start the background watched-folder polling thread."""
        with self._state_lock:
            if self._started:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._watch_loop,
                name="taxpilot-watch-folder",
                daemon=True,
            )
            self._started = True
            self._thread.start()
        logger.info(
            "Watched-folder service started (dir=%s, interval=%.2fs)",
            self._watch_dir,
            self._interval,
        )

    def stop(self, timeout: float = 10.0) -> None:
        """Signal the watcher thread to stop and wait for clean shutdown."""
        with self._state_lock:
            thread = self._thread
            if not self._started and thread is None:
                return
            self._stop_event.set()
            self._started = False
            self._thread = None

        if thread is not None:
            thread.join(timeout=timeout)
        logger.info("Watched-folder service stopped cleanly")

    def _watch_loop(self) -> None:
        """Poll watched folders until stop is requested."""
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception as exc:
                logger.exception("Watched-folder scan failed unexpectedly: %s", exc)
            self._stop_event.wait(timeout=self._interval)

    def scan_once(self) -> WatchScanResult:
        """Scan client watch directories once, ingesting files stable for two scans."""
        result = WatchScanResult()
        self._watch_dir.mkdir(parents=True, exist_ok=True)
        watch_root = self._watch_dir.resolve()

        with self._session_factory() as db:
            clients = list(db.scalars(select(Client).order_by(Client.id.asc())).all())
            slug_map = {client_slug(c): c for c in clients}
            watch_user = db.scalar(
                select(User).where(
                    (User.email == _WATCH_SYSTEM_EMAIL) | (User.full_name == _WATCH_SYSTEM_NAME)
                )
            )
            watch_user_id = watch_user.id if watch_user is not None else None

        active_paths: set[Path] = set()
        ready_items: list[tuple[Path, Client, str, Path]] = []

        for entry in sorted(self._watch_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith((".", "~")):
                continue
            if not _is_safe_within(entry, watch_root):
                self._log_unsafe_once(entry)
                continue
            if not entry.is_dir():
                continue

            client = slug_map.get(entry.name)
            if client is None:
                if entry.name not in self._logged_unknown_dirs:
                    self._logged_unknown_dirs.add(entry.name)
                    logger.warning(
                        "Ignoring unknown watched-folder directory '%s' (no matching client)",
                        entry.name,
                    )
                continue

            client_root = entry.resolve()
            for item in sorted(entry.iterdir(), key=lambda p: p.name):
                if is_ignored_watch_filename(item.name):
                    continue
                if item.is_symlink() and not _is_safe_within(item, client_root):
                    self._log_unsafe_once(item)
                    continue
                if not _is_safe_within(item, client_root):
                    self._log_unsafe_once(item)
                    continue
                if item.is_dir():
                    continue
                if not item.is_file():
                    continue

                active_paths.add(item)
                try:
                    stat = item.stat()
                except OSError:
                    continue

                prev = self._seen_files.get(item)
                if prev is not None and prev[0] == stat.st_size and prev[1] == stat.st_mtime_ns:
                    count = prev[2] + 1
                else:
                    count = 1
                self._seen_files[item] = (stat.st_size, stat.st_mtime_ns, count)

                if count >= 2:
                    ready_items.append((item, client, entry.name, entry))
                else:
                    result.waiting += 1

        # Prune disappeared files from stability tracker
        for stale in list(self._seen_files.keys()):
            if stale not in active_paths:
                self._seen_files.pop(stale, None)

        for file_path, client, slug, client_dir in ready_items:
            self._seen_files.pop(file_path, None)
            accepted = self._process_watch_file(
                file_path=file_path,
                client=client,
                slug=slug,
                client_dir=client_dir,
                watch_user_id=watch_user_id,
            )
            result.picked_up += 1
            if accepted:
                result.accepted += 1
            else:
                result.rejected += 1

        with self._state_lock:
            self._last_scan_at = datetime.now(UTC)
            self._files_waiting = result.waiting

        return result

    def _log_unsafe_once(self, path: Path) -> None:
        """Log a path-safety warning once per offending path."""
        key = str(path)
        if key not in self._logged_unsafe_paths:
            self._logged_unsafe_paths.add(key)
            logger.warning(
                "Ignoring unsafe watched-folder path outside WATCH_DIR: '%s'",
                path,
            )

    @audited(action=AuditAction.UPLOAD)
    def _process_watch_file(
        self,
        *,
        file_path: Path,
        client: Client,
        slug: str,
        client_dir: Path,
        watch_user_id: int | None,
    ) -> bool:
        """Ingest one stable file via the upload service and move it to processed/rejected."""
        accepted = False
        reason_text = ""

        try:
            with self._session_factory() as db:
                with file_path.open("rb") as fh:
                    upload = UploadFile(filename=file_path.name, file=fh)
                    outcomes = asyncio.run(
                        ingest_uploads_per_file(
                            db,
                            client_id=client.id,
                            user_id=watch_user_id,
                            files=[upload],
                            settings=self._settings,
                            source=DocumentSource.WATCH_FOLDER,
                        )
                    )
                res = outcomes[0]
                accepted = res.accepted
                reason_text = res.message
        except UploadValidationError as exc:
            accepted = False
            reason_text = str(exc)
        except Exception as exc:
            accepted = False
            reason_text = f"Unexpected watched-folder intake error: {exc}"
            logger.exception(
                "Error processing watched-folder file '%s' for client '%s': %s",
                file_path.name,
                slug,
                exc,
            )

        logger.info(
            "Watched folder picked up '%s' for client '%s' (accepted=%s)",
            file_path.name,
            slug,
            accepted,
        )

        if accepted:
            month_label = datetime.now(UTC).strftime("%Y-%m")
            dest_dir = client_dir / "processed" / month_label
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = _unique_destination(dest_dir, file_path.name)
            shutil.move(str(file_path), str(dest_path))
            if self._worker is not None:
                self._worker.notify()
        else:
            dest_dir = client_dir / "rejected"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = _unique_destination(dest_dir, file_path.name)
            shutil.move(str(file_path), str(dest_path))
            reason_path = dest_path.with_name(f"{dest_path.name}.reason.txt")
            reason_path.write_text(
                reason_text or "Rejected by upload validation.", encoding="utf-8"
            )

        return accepted
