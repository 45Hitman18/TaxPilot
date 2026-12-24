"""Import all synthetic invoices from sample_data/manifest.json via the upload service."""

import argparse
import asyncio
import gc
import json
import sys
from collections import Counter
from io import BytesIO
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import Settings, get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.logging_config import configure_logging  # noqa: E402
from app.models import Client, Document, DocumentSource, DocumentStatus, User, UserRole  # noqa: E402
from app.services.uploads import ingest_uploads_per_file  # noqa: E402
from app.worker import DocumentWorker  # noqa: E402

DEFAULT_MANIFEST_PATH = REPO_ROOT / "sample_data" / "manifest.json"


async def enqueue_manifest_samples(
    manifest_path: Path,
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
    settings: Settings | None = None,
    limit: int | None = None,
) -> tuple[int, int]:
    """Upload every file in manifest_path into its matching client through ingest_uploads."""
    app_settings = settings or get_settings()
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"Sample manifest not found: expected '{manifest_path}'. "
            "Run 'python scripts/generate_samples.py' first."
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries: list[dict[str, object]] = list(manifest.get("invoices", []))
    if limit is not None:
        entries = entries[:limit]

    sample_root = manifest_path.parent
    accepted = 0
    rejected = 0

    with session_factory() as db:
        clients_by_gstin = {
            c.gstin.upper(): c for c in db.scalars(select(Client)).all()
        }
        admin_user = db.scalar(
            select(User).where(User.role == UserRole.ADMIN).order_by(User.id.asc())
        )
        uploader_id = admin_user.id if admin_user is not None else None

        if not clients_by_gstin:
            raise RuntimeError(
                "No clients exist in database. Run 'python scripts/seed.py' before importing."
            )

        grouped_uploads: dict[int, list[UploadFile]] = {}
        for entry in entries:
            gt = entry.get("ground_truth", {})
            buyer_gstin = str(gt.get("buyer_gstin", "")).strip().upper()
            client = clients_by_gstin.get(buyer_gstin)
            if client is None:
                raise RuntimeError(
                    f"No seeded client matches buyer_gstin={buyer_gstin!r} "
                    f"for sample '{entry.get('file_name')}'. Run 'python scripts/seed.py' first."
                )

            rel_path = Path(str(entry["relative_path"]))
            file_path = sample_root / rel_path
            if not file_path.exists():
                raise FileNotFoundError(
                    f"Sample file missing: expected '{file_path}', file not found."
                )

            payload = file_path.read_bytes()
            upload = UploadFile(filename=file_path.name, file=BytesIO(payload))
            batch = grouped_uploads.setdefault(client.id, [])
            batch.append(upload)
            if len(batch) >= 15:
                results = await ingest_uploads_per_file(
                    db,
                    client_id=client.id,
                    user_id=uploader_id,
                    files=batch,
                    settings=app_settings,
                    source=DocumentSource.UPLOAD,
                )
                for item in results:
                    if item.accepted:
                        accepted += 1
                    else:
                        rejected += 1
                        print(f"[REJECTED] client_id={client.id} {item.filename}: {item.message}")
                grouped_uploads[client.id] = []
                gc.collect()

        for client_id, uploads in grouped_uploads.items():
            if not uploads:
                continue
            results = await ingest_uploads_per_file(
                db,
                client_id=client_id,
                user_id=uploader_id,
                files=uploads,
                settings=app_settings,
                source=DocumentSource.UPLOAD,
            )
            for item in results:
                if item.accepted:
                    accepted += 1
                else:
                    rejected += 1
                    print(f"[REJECTED] client_id={client_id} {item.filename}: {item.message}")
        grouped_uploads.clear()
        gc.collect()

    return accepted, rejected


def summarize_status_counts(
    session_factory: sessionmaker[Session] = SessionLocal,
) -> dict[str, int]:
    """Query DB and return Document counts keyed by status string."""
    with session_factory() as db:
        rows = db.execute(
            select(Document.status, func.count(Document.id)).group_by(Document.status)
        ).all()
        counts = {status.value: 0 for status in DocumentStatus}
        for status, count in rows:
            counts[status.value] = int(count)
        return counts


def run_sample_import(
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    session_factory: sessionmaker[Session] = SessionLocal,
    settings: Settings | None = None,
    limit: int | None = None,
    timeout: float = 600.0,
) -> dict[str, int]:
    """Import manifest samples, run DocumentWorker until queue drains, and return status counts."""
    app_settings = settings or get_settings()
    accepted, rejected = asyncio.run(
        enqueue_manifest_samples(
            manifest_path,
            session_factory=session_factory,
            settings=app_settings,
            limit=limit,
        )
    )
    print(f"Queued {accepted} sample file(s) via upload service ({rejected} rejected).")

    worker = DocumentWorker(session_factory=session_factory, settings=app_settings)
    worker.start()
    try:
        worker.notify()
        completed = worker.wait_until_empty(timeout=timeout)
        if not completed:
            raise TimeoutError(
                f"Timed out after {timeout:.1f}s waiting for DocumentWorker to drain queue."
            )
    finally:
        worker.stop()

    counts = summarize_status_counts(session_factory)
    client_counts: Counter[tuple[str, str]] = Counter()
    with session_factory() as db:
        rows = db.execute(
            select(Client.name, Document.status, func.count(Document.id))
            .join(Client, Document.client_id == Client.id)
            .group_by(Client.name, Document.status)
            .order_by(Client.name.asc())
        ).all()
        for client_name, status, count in rows:
            client_counts[(client_name, status.value)] = int(count)

    print("\n=== Document Counts by Status ===")
    for status_name, count in counts.items():
        if count > 0:
            print(f"  {status_name:14s}: {count}")
    print(f"  {'TOTAL':14s}: {sum(counts.values())}")

    if client_counts:
        print("\n=== Counts by Client and Status ===")
        for (client_name, status_name), count in sorted(client_counts.items()):
            print(f"  {client_name:40s} | {status_name:12s} | {count}")

    return counts


def main() -> None:
    """CLI entrypoint to import sample_data/ through the upload service and wait for OCR/rules."""
    parser = argparse.ArgumentParser(
        description="Import sample_data/ invoices via the upload service and wait for worker."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to manifest.json generated by scripts/generate_samples.py",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional cap on number of manifest entries to import (default: all).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Max seconds to wait for background processing to complete (default: 600).",
    )
    args = parser.parse_args()

    app_settings = get_settings()
    configure_logging(app_settings.LOG_LEVEL)
    run_sample_import(
        manifest_path=args.manifest,
        session_factory=SessionLocal,
        settings=app_settings,
        limit=args.limit,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    main()
