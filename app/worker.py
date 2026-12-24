"""Persistent multi-threaded background worker for processing uploaded documents."""

import gc
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.extraction.pipeline import _DB_WRITE_LOCK, process_document
from app.models import AuditAction, AuditLog, Document, DocumentStatus

logger = logging.getLogger(__name__)

ProcessDocumentFn = Callable[[int], object]


class DocumentWorker:
    """Multi-threaded worker polling and processing UPLOADED documents oldest-first."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] = SessionLocal,
        settings: Settings | None = None,
        process_fn: Callable[[int, sessionmaker[Session], Settings], object] | None = None,
    ) -> None:
        """Initialize the worker pool with DB session factory and runtime settings."""
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._num_threads = max(1, self._settings.WORKER_THREADS)
        self._poll_interval = max(0.05, float(self._settings.WORKER_POLL_INTERVAL_SECONDS))
        self._process_fn = process_fn

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()
        self._idle_condition = threading.Condition(self._state_lock)
        self._active_count = 0
        self._threads: list[threading.Thread] = []
        self._started = False
        self._last_heartbeat: datetime | None = None
        self._last_recovery_monotonic: float = 0.0

    @property
    def last_heartbeat(self) -> datetime | None:
        """Return UTC timestamp of the worker's most recent heartbeat."""
        with self._state_lock:
            return self._last_heartbeat

    @property
    def is_running(self) -> bool:
        """Return True when worker threads have been started and not stopped."""
        with self._state_lock:
            return self._started and any(thread.is_alive() for thread in self._threads)

    @property
    def thread_count(self) -> int:
        """Return configured worker thread count."""
        return self._num_threads

    def start(self, *, recover_stale_processing: bool = True) -> None:
        """Recover any interrupted PROCESSING documents and start worker threads."""
        with self._state_lock:
            if self._started:
                return
            if recover_stale_processing:
                self._requeue_stale_processing()
            self._last_heartbeat = datetime.now(UTC)
            self._last_recovery_monotonic = time.monotonic()
            self._stop_event.clear()
            self._wake_event.clear()
            self._threads = []
            for idx in range(self._num_threads):
                thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"taxpilot-worker-{idx + 1}",
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)
            self._started = True

        logger.info(
            "DocumentWorker started with %d thread(s) (poll_interval=%.2fs)",
            self._num_threads,
            self._poll_interval,
        )

    def stop(self, timeout: float = 30.0) -> None:
        """Signal worker threads to stop and wait cleanly for active work to finish."""
        with self._state_lock:
            threads = list(self._threads)
            if not self._started and not threads:
                return
            self._stop_event.set()
            self._wake_event.set()

        deadline = time.monotonic() + max(0.1, timeout)
        for thread in threads:
            remaining = max(0.05, deadline - time.monotonic())
            thread.join(timeout=remaining)

        with self._state_lock:
            still_alive = [thread.name for thread in threads if thread.is_alive()]
            self._threads = []
            self._started = False

        if still_alive:
            logger.warning("DocumentWorker timed out waiting for thread(s): %s", still_alive)
        else:
            logger.info("DocumentWorker stopped cleanly")

    def notify(self) -> None:
        """Wake waiting worker threads immediately when new documents are uploaded."""
        self._wake_event.set()

    def _requeue_stale_processing(self) -> int:
        """Reset interrupted PROCESSING rows on startup (or fail on second stuck recovery)."""
        return self.recover_stuck_processing(ignore_age=True)

    def recover_stuck_processing(self, *, ignore_age: bool = False) -> int:
        """Recover documents stuck in PROCESSING past PROCESS_TIMEOUT_SECONDS + 30s."""
        timeout_margin = max(1, int(self._settings.PROCESS_TIMEOUT_SECONDS)) + 30
        cutoff = datetime.now(UTC) - timedelta(seconds=timeout_margin)

        with _DB_WRITE_LOCK:
            with self._session_factory() as db:
                stale_docs = list(
                    db.scalars(
                        select(Document)
                        .where(Document.status == DocumentStatus.PROCESSING)
                        .order_by(Document.created_at.asc(), Document.id.asc())
                    ).all()
                )
                recovered = 0
                for doc in stale_docs:
                    if not ignore_age and doc.updated_at is not None:
                        updated = (
                            doc.updated_at
                            if doc.updated_at.tzinfo is not None
                            else doc.updated_at.replace(tzinfo=UTC)
                        )
                        if updated > cutoff:
                            continue

                    prior_recoveries = int(
                        db.scalar(
                            select(func.count(AuditLog.id)).where(
                                AuditLog.entity_type == "document",
                                AuditLog.entity_id == str(doc.id),
                                AuditLog.field == "stuck_recovery",
                            )
                        )
                        or 0
                    )
                    if prior_recoveries >= 1:
                        doc.status = DocumentStatus.FAILED
                        doc.error_message = (
                            "Processing took too long and failed after automatic recovery."
                        )
                        new_val = "failed"
                    else:
                        doc.status = DocumentStatus.UPLOADED
                        doc.error_message = None
                        new_val = "uploaded (retry 1)"

                    db.add(
                        AuditLog(
                            user_id=None,
                            client_id=doc.client_id,
                            entity_type="document",
                            entity_id=str(doc.id),
                            action=AuditAction.UPDATE,
                            field="stuck_recovery",
                            old_value=DocumentStatus.PROCESSING.value,
                            new_value=new_val,
                        )
                    )
                    recovered += 1

                if recovered:
                    db.commit()
                    logger.warning(
                        "Recovered %d stuck PROCESSING document(s)",
                        recovered,
                    )
                return recovered

    def _claim_next_document(self) -> int | None:
        """Atomically claim the oldest UPLOADED document as PROCESSING."""
        with _DB_WRITE_LOCK:
            with self._session_factory() as db:
                doc = db.scalar(
                    select(Document)
                    .where(Document.status == DocumentStatus.UPLOADED)
                    .order_by(Document.created_at.asc(), Document.id.asc())
                    .limit(1)
                )
                if doc is None:
                    return None
                doc.status = DocumentStatus.PROCESSING
                doc.error_message = None
                db.add(
                    AuditLog(
                        user_id=None,
                        client_id=doc.client_id,
                        entity_type="document",
                        entity_id=str(doc.id),
                        action=AuditAction.UPDATE,
                        field="status",
                        old_value=DocumentStatus.UPLOADED.value,
                        new_value=DocumentStatus.PROCESSING.value,
                    )
                )
                db.commit()
                return doc.id

    def process_once(self) -> bool:
        """Claim and process a single UPLOADED document; return False if queue is empty."""
        with self._state_lock:
            doc_id = self._claim_next_document()
            if doc_id is None:
                return False
            self._active_count += 1

        try:
            if self._process_fn is not None:
                self._process_fn(doc_id, self._session_factory, self._settings)
            else:
                process_document(
                    doc_id,
                    session_factory=self._session_factory,
                    settings=self._settings,
                )
            return True
        except Exception:
            logger.exception("Unhandled error inside DocumentWorker for document_id=%d", doc_id)
            return True
        finally:
            gc.collect()
            with self._idle_condition:
                self._active_count -= 1
                if self._active_count <= 0:
                    self._idle_condition.notify_all()

    def _worker_loop(self) -> None:
        """Poll for UPLOADED documents until shutdown is requested."""
        while not self._stop_event.is_set():
            with self._state_lock:
                self._last_heartbeat = datetime.now(UTC)
                should_recover = (time.monotonic() - self._last_recovery_monotonic) >= 60.0
                if should_recover:
                    self._last_recovery_monotonic = time.monotonic()

            if should_recover:
                try:
                    self.recover_stuck_processing(ignore_age=False)
                except Exception:
                    logger.exception("Stuck-document recovery check failed")

            self._wake_event.clear()
            did_work = self.process_once()
            if did_work:
                continue
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=self._poll_interval)

    def wait_until_empty(self, timeout: float = 300.0) -> bool:
        """Block until no UPLOADED or PROCESSING documents remain and threads are idle."""
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            with self._idle_condition:
                active = self._active_count
            if active == 0:
                with self._session_factory() as db:
                    pending = db.scalar(
                        select(func.count(Document.id)).where(
                            Document.status.in_(
                                [DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]
                            )
                        )
                    )
                    if not pending:
                        return True
            self.notify()
            time.sleep(0.05)
        return False
