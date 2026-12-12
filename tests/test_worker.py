"""Tests for the persistent multi-threaded DocumentWorker and bulk sample importer."""

import json
import random
import threading
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.gst.gstin import generate_fake_gstin
from app.models import Client, Document, DocumentSource, DocumentStatus, FinancialYear, Invoice
from app.samples.models import (
    SyntheticBuyer,
    SyntheticInvoiceSpec,
    SyntheticLineSpec,
    SyntheticSupplier,
)
from app.samples.pdf_renderer import render_invoice_pdf
from app.samples.words import amount_in_words
from app.worker import DocumentWorker
from scripts.import_samples import run_sample_import


def _build_worker_test_pdf(
    pdf_path: Path,
    *,
    supplier_gstin: str,
    buyer_gstin: str,
    invoice_number: str,
    invoice_date: date,
) -> None:
    """Write a clean valid text PDF for worker integration tests."""
    render_invoice_pdf(
        SyntheticInvoiceSpec(
            buyer=SyntheticBuyer(
                slug="navrang-textiles",
                name="Navrang Textiles Pvt Ltd",
                gstin=buyer_gstin,
                state_code=buyer_gstin[:2],
                address="Naroda, Ahmedabad",
            ),
            supplier=SyntheticSupplier(
                name="Kaveri Industrial Supplies",
                gstin=supplier_gstin,
                state_code=supplier_gstin[:2],
                address="Peenya Phase 2, Bengaluru",
            ),
            supplier_gstin=supplier_gstin,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            place_of_supply_name="Gujarat",
            place_of_supply_code="24",
            reverse_charge=False,
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            igst=Decimal("0.00"),
            cess=Decimal("0.00"),
            round_off=Decimal("0.00"),
            total_amount=Decimal("1180.00"),
            amount_in_words=amount_in_words(Decimal("1180.00")),
            lines=[
                SyntheticLineSpec(
                    line_no=1,
                    description="Cotton Yarn",
                    hsn_sac="5205",
                    quantity=Decimal("10.000"),
                    unit="KG",
                    rate=Decimal("100.00"),
                    taxable_value=Decimal("1000.00"),
                    gst_rate=Decimal("18"),
                    cgst=Decimal("90.00"),
                    sgst=Decimal("90.00"),
                    igst=Decimal("0.00"),
                    amount=Decimal("1180.00"),
                )
            ],
            template="classic_boxed",
            file_name=pdf_path.name,
        ),
        pdf_path,
    )


def test_worker_processes_oldest_first_and_survives_restart(tmp_path: Path) -> None:
    """Verify UPLOADED docs process oldest-first and stale PROCESSING docs recover on start."""
    db_path = tmp_path / "worker_order.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=tmp_path / "uploads",
        WORKER_THREADS=1,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )

    processed_order: list[int] = []
    t0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    try:
        with SessionFactory() as db:
            client = Client(name="Navrang Textiles", gstin="24AABCT1234F1ZW", state_code="24")
            db.add(client)
            db.flush()
            # Inserted out of timestamp order to prove created_at ASC determines order
            d_newer = Document(
                client_id=client.id,
                original_filename="newer.pdf",
                stored_path=str(tmp_path / "newer.pdf"),
                sha256="2" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
                created_at=t0 + timedelta(minutes=5),
            )
            d_stale_proc = Document(
                client_id=client.id,
                original_filename="interrupted.pdf",
                stored_path=str(tmp_path / "interrupted.pdf"),
                sha256="3" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.PROCESSING,
                created_at=t0 + timedelta(minutes=1),
            )
            d_oldest = Document(
                client_id=client.id,
                original_filename="oldest.pdf",
                stored_path=str(tmp_path / "oldest.pdf"),
                sha256="1" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
                created_at=t0,
            )
            db.add_all([d_newer, d_stale_proc, d_oldest])
            db.commit()
            expected_ids = [d_oldest.id, d_stale_proc.id, d_newer.id]

        def _fake_process(doc_id: int, sf: sessionmaker[Session], _cfg: Settings) -> None:
            processed_order.append(doc_id)
            with sf() as db:
                doc = db.get(Document, doc_id)
                assert doc is not None
                doc.status = DocumentStatus.EXTRACTED
                db.commit()

        worker = DocumentWorker(
            session_factory=SessionFactory,
            settings=settings,
            process_fn=_fake_process,
        )
        worker.start(recover_stale_processing=True)
        try:
            assert worker.is_running
            assert worker.wait_until_empty(timeout=5.0)
        finally:
            worker.stop(timeout=5.0)

        assert not worker.is_running
        assert processed_order == expected_ids
    finally:
        engine.dispose()


def test_worker_runs_configured_threads_concurrently_without_double_claim(tmp_path: Path) -> None:
    """Verify two worker threads claim distinct documents and execute in parallel."""
    db_path = tmp_path / "worker_parallel.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=tmp_path / "uploads",
        WORKER_THREADS=2,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )

    supplier_gj = generate_fake_gstin("24", random.Random(301))
    pdf1 = tmp_path / "p1.pdf"
    pdf2 = tmp_path / "p2.pdf"
    _build_worker_test_pdf(
        pdf1,
        supplier_gstin=supplier_gj,
        buyer_gstin="24AABCT1234F1ZW",
        invoice_number="W-001",
        invoice_date=date(2026, 5, 10),
    )
    _build_worker_test_pdf(
        pdf2,
        supplier_gstin=supplier_gj,
        buyer_gstin="24AABCT1234F1ZW",
        invoice_number="W-002",
        invoice_date=date(2026, 5, 11),
    )

    barrier = threading.Barrier(2, timeout=5.0)
    claimed_ids: list[int] = []
    lock = threading.Lock()

    try:
        with SessionFactory() as db:
            client = Client(
                name="Navrang Textiles Pvt Ltd",
                gstin="24AABCT1234F1ZW",
                state_code="24",
            )
            db.add(client)
            db.flush()
            db.add(
                FinancialYear(
                    client_id=client.id,
                    label="2026-27",
                    start_date=date(2026, 4, 1),
                    end_date=date(2027, 3, 31),
                )
            )
            d1 = Document(
                client_id=client.id,
                original_filename="p1.pdf",
                stored_path=str(pdf1),
                sha256="a" * 64,
                mime_type="application/pdf",
                size_bytes=pdf1.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            d2 = Document(
                client_id=client.id,
                original_filename="p2.pdf",
                stored_path=str(pdf2),
                sha256="b" * 64,
                mime_type="application/pdf",
                size_bytes=pdf2.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add_all([d1, d2])
            db.commit()

        from app.extraction.pipeline import process_document

        def _sync_process(doc_id: int, sf: sessionmaker[Session], cfg: Settings) -> None:
            with lock:
                claimed_ids.append(doc_id)
            barrier.wait()
            time.sleep(0.02)
            process_document(doc_id, session_factory=sf, settings=cfg)

        worker = DocumentWorker(
            session_factory=SessionFactory,
            settings=settings,
            process_fn=_sync_process,
        )
        worker.start()
        try:
            assert worker.wait_until_empty(timeout=10.0)
        finally:
            worker.stop()

        assert len(claimed_ids) == 2
        assert len(set(claimed_ids)) == 2
        with SessionFactory() as db:
            statuses = db.scalars(select(Document.status).order_by(Document.id.asc())).all()
            assert statuses == [DocumentStatus.EXTRACTED, DocumentStatus.EXTRACTED]
            assert len(db.scalars(select(Invoice)).all()) == 2
    finally:
        engine.dispose()


def test_import_samples_helper_processes_clean_and_error_subset(tmp_path: Path) -> None:
    """Verify run_sample_import imports manifest entries via upload service and worker."""
    sample_root = Path(__file__).resolve().parent.parent / "sample_data"
    manifest = json.loads((sample_root / "manifest.json").read_text(encoding="utf-8"))
    subset = [
        e for e in manifest["invoices"] if e["format"] == "text_pdf"
    ][:6]

    subset_dir = tmp_path / "samples_subset"
    subset_dir.mkdir(parents=True, exist_ok=True)
    # Point subset manifest relative_path back to original sample_data files using copies
    for entry in subset:
        src = sample_root / str(entry["relative_path"])
        dst = subset_dir / str(entry["relative_path"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())

    subset_manifest = subset_dir / "manifest.json"
    subset_manifest.write_text(json.dumps({"invoices": subset}), encoding="utf-8")

    db_path = tmp_path / "import_test.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=tmp_path / "uploads",
        WORKER_THREADS=2,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )

    try:
        with SessionFactory() as db:
            clients = [
                Client(name="Navrang Textiles Pvt Ltd", gstin="24AABCT1234F1ZW", state_code="24"),
                Client(
                    name="Sahyadri Precision Engineering LLP",
                    gstin="27AAACM3025E1ZZ",
                    state_code="27",
                ),
                Client(
                    name="Kaveri Cloud Components Pvt Ltd",
                    gstin="29AABCK5123D1ZV",
                    state_code="29",
                ),
            ]
            db.add_all(clients)
            db.flush()
            for client in clients:
                db.add(
                    FinancialYear(
                        client_id=client.id,
                        label="2026-27",
                        start_date=date(2026, 4, 1),
                        end_date=date(2027, 3, 31),
                    )
                )
            db.commit()

        counts = run_sample_import(
            manifest_path=subset_manifest,
            session_factory=SessionFactory,
            settings=settings,
            timeout=30.0,
        )
        assert sum(counts.values()) == len(subset)
        assert counts[DocumentStatus.UPLOADED.value] == 0
        assert counts[DocumentStatus.PROCESSING.value] == 0
        assert counts[DocumentStatus.FAILED.value] == 0
        total_processed = (
            counts[DocumentStatus.EXTRACTED.value] + counts[DocumentStatus.NEEDS_REVIEW.value]
        )
        assert total_processed == len(subset)
    finally:
        engine.dispose()
