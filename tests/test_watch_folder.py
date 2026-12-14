"""Tests for polling watched-folder intake, stability, safety, and lifecycle."""

import logging
import os
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine
from app.models import Client, Document, DocumentSource, User, UserRole
from app.services.watch_folder import (
    WatchFolderService,
    client_slug,
    ensure_watch_folders,
)


def _make_pdf_bytes(text: str = "TAX INVOICE GSTIN 24AABCT1234F1ZW") -> bytes:
    """Create a minimal valid single-page PDF in memory."""
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.drawString(72, 750, text)
    c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture()
def watch_env(tmp_path: Path):
    """Create an isolated SQLite DB, seeded client, system user, and Settings."""
    db_path = tmp_path / "watch.db"
    storage_dir = tmp_path / "uploads"
    watch_dir = tmp_path / "watch"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=storage_dir,
        WATCH_ENABLED=True,
        WATCH_DIR=watch_dir,
        WATCH_INTERVAL_SECONDS=0.05,
        MIN_FREE_MB=1,
    )

    with SessionFactory() as db:
        client = Client(
            name="Navrang Textiles Pvt Ltd",
            gstin="24AABCT1234F1ZW",
            state_code="24",
        )
        watch_user = User(
            email="watched-folder@system.local",
            full_name="Watched folder",
            password_hash="not-for-login",
            role=UserRole.STAFF,
            is_active=False,
        )
        db.add_all([client, watch_user])
        db.commit()
        ensure_watch_folders(db, watch_dir)
        client_id = client.id
        watch_user_id = watch_user.id
        slug = client_slug(client)

    try:
        yield {
            "SessionFactory": SessionFactory,
            "settings": settings,
            "client_id": client_id,
            "watch_user_id": watch_user_id,
            "slug": slug,
            "client_dir": watch_dir / slug,
            "watch_dir": watch_dir,
            "tmp_path": tmp_path,
        }
    finally:
        engine.dispose()


def test_valid_pdf_imported_and_moved_with_collision_suffix(watch_env: dict) -> None:
    """Valid PDF waits for two stable scans, then ingests and moves to processed/YYYY-MM."""
    SessionFactory: sessionmaker[Session] = watch_env["SessionFactory"]
    settings: Settings = watch_env["settings"]
    client_dir: Path = watch_env["client_dir"]
    watcher = WatchFolderService(session_factory=SessionFactory, settings=settings)

    pdf_bytes = _make_pdf_bytes("TAX INVOICE #1")
    drop_file = client_dir / "inv_001.pdf"
    drop_file.write_bytes(pdf_bytes)

    # Scan 1: newly seen -> waits for stability
    r1 = watcher.scan_once()
    assert r1.picked_up == 0
    assert r1.waiting == 1
    assert drop_file.exists()

    # Scan 2: unchanged -> picked up and moved to processed/YYYY-MM/
    r2 = watcher.scan_once()
    assert r2.picked_up == 1
    assert r2.accepted == 1
    assert not drop_file.exists()

    month_dir = client_dir / "processed" / datetime.now(UTC).strftime("%Y-%m")
    assert (month_dir / "inv_001.pdf").exists()

    with SessionFactory() as db:
        docs = list(db.scalars(select(Document)).all())
        assert len(docs) == 1
        assert docs[0].source == DocumentSource.WATCH_FOLDER
        assert docs[0].uploaded_by == watch_env["watch_user_id"]

    # Drop a second file with the same name (duplicate sha256 too) -> collision suffix _1
    drop_file.write_bytes(pdf_bytes)
    assert watcher.scan_once().picked_up == 0
    r4 = watcher.scan_once()
    assert r4.picked_up == 1
    assert r4.accepted == 1
    assert (month_dir / "inv_001.pdf").exists()
    assert (month_dir / "inv_001_1.pdf").exists()

    # Duplicate sha256 must not store a second copy on disk in STORAGE_DIR
    client_uploads = list((settings.STORAGE_DIR / str(watch_env["client_id"])).glob("*.pdf"))
    assert len(client_uploads) == 1


def test_half_written_file_and_temp_files_are_skipped(watch_env: dict) -> None:
    """Files changing between scans wait until stable; hidden/temp files are ignored."""
    SessionFactory: sessionmaker[Session] = watch_env["SessionFactory"]
    settings: Settings = watch_env["settings"]
    client_dir: Path = watch_env["client_dir"]
    watcher = WatchFolderService(session_factory=SessionFactory, settings=settings)

    # Hidden and temp files must always be ignored
    for ignored_name in (".hidden.pdf", "~lock.pdf", "part.pdf.tmp", "dl.crdownload", "x.part"):
        (client_dir / ignored_name).write_bytes(_make_pdf_bytes())

    growing = client_dir / "copying.pdf"
    growing.write_bytes(b"%PDF-1.4\npartial")

    r1 = watcher.scan_once()
    assert r1.picked_up == 0
    assert r1.waiting == 1

    # Simulate ongoing write (size changes)
    growing.write_bytes(_make_pdf_bytes("complete invoice"))
    r2 = watcher.scan_once()
    assert r2.picked_up == 0
    assert r2.waiting == 1

    # Next scan: stable -> still needs one more scan with same size+mtime
    # Wait, scan 2 recorded new signature (count=1), so scan 3 sees count=2 and picks up!
    r3 = watcher.scan_once()
    assert r3.picked_up == 1
    assert r3.accepted == 1
    assert not growing.exists()

    # Ignored temp files were never touched
    for ignored_name in (".hidden.pdf", "~lock.pdf", "part.pdf.tmp", "dl.crdownload", "x.part"):
        assert (client_dir / ignored_name).exists()


def test_bad_file_goes_to_rejected_with_reason(watch_env: dict) -> None:
    """Invalid files move to rejected/ with a sibling <name>.reason.txt file."""
    SessionFactory: sessionmaker[Session] = watch_env["SessionFactory"]
    settings: Settings = watch_env["settings"]
    client_dir: Path = watch_env["client_dir"]
    watcher = WatchFolderService(session_factory=SessionFactory, settings=settings)

    bad_pdf = client_dir / "malware.pdf"
    bad_pdf.write_bytes(b"MZ\x90\x00not-a-pdf")

    assert watcher.scan_once().picked_up == 0
    r2 = watcher.scan_once()
    assert r2.picked_up == 1
    assert r2.rejected == 1
    assert not bad_pdf.exists()

    rejected_file = client_dir / "rejected" / "malware.pdf"
    reason_file = client_dir / "rejected" / "malware.pdf.reason.txt"
    assert rejected_file.exists()
    assert reason_file.exists()
    assert "not a PDF" in reason_file.read_text(encoding="utf-8")


def test_unknown_folder_ignored_once_and_escaping_symlink_ignored(
    watch_env: dict,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown client folders are logged once; symlinks pointing outside WATCH_DIR are ignored."""
    SessionFactory: sessionmaker[Session] = watch_env["SessionFactory"]
    settings: Settings = watch_env["settings"]
    watch_dir: Path = watch_env["watch_dir"]
    client_dir: Path = watch_env["client_dir"]
    tmp_path: Path = watch_env["tmp_path"]
    watcher = WatchFolderService(session_factory=SessionFactory, settings=settings)

    unknown_dir = watch_dir / "mystery-client"
    unknown_dir.mkdir(parents=True, exist_ok=True)
    (unknown_dir / "inv.pdf").write_bytes(_make_pdf_bytes())

    outside_pdf = tmp_path / "outside_secret.pdf"
    outside_pdf.write_bytes(_make_pdf_bytes("OUTSIDE"))
    symlink_path = client_dir / "escape.pdf"
    try:
        os.symlink(outside_pdf, symlink_path)
    except OSError:
        # Windows without Developer Mode / admin privileges may disallow os.symlink
        symlink_path = None

    with caplog.at_level(logging.WARNING):
        watcher.scan_once()
        watcher.scan_once()

    unknown_warnings = [
        rec.message for rec in caplog.records if "mystery-client" in rec.message
    ]
    assert len(unknown_warnings) == 1
    assert (unknown_dir / "inv.pdf").exists()

    with SessionFactory() as db:
        assert db.scalars(select(Document)).all() == []

    if symlink_path is not None:
        assert symlink_path.is_symlink()


def test_watcher_start_and_stop_clean(watch_env: dict) -> None:
    """Starting and stopping the background watcher thread is clean."""
    watcher = WatchFolderService(
        session_factory=watch_env["SessionFactory"],
        settings=watch_env["settings"],
    )
    assert not watcher.is_running
    watcher.start()
    assert watcher.is_running
    time.sleep(0.1)
    watcher.stop(timeout=5.0)
    assert not watcher.is_running
