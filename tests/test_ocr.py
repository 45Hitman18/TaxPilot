"""Tests for OCR preprocessing, Tesseract fallback/error handling, and corpus OCR."""

import json
import logging
from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import Base, create_app_engine
from app.extraction import (
    TESSERACT_MISSING_MESSAGE,
    TesseractUnavailableError,
    extract_ocr_text,
    preprocess_page_for_ocr,
    process_document,
)
from app.extraction.ocr import _estimate_small_skew_angle, _upscale_if_small
from app.models import (
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    FinancialYear,
)

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"
MANIFEST_PATH = SAMPLE_ROOT / "manifest.json"


@pytest.fixture()
def ocr_db(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Settings], None, None]:
    """Provide isolated DB session factory for OCR pipeline tests."""
    db_path = tmp_path / "ocr_test.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    app_settings = get_settings()
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=tmp_path / "uploads",
        TESSERACT_CMD=app_settings.TESSERACT_CMD,
    )
    try:
        yield SessionFactory, settings
    finally:
        engine.dispose()


def _tesseract_available() -> bool:
    """Return True if Tesseract OCR binary is accessible under current settings."""
    try:
        from app.extraction.ocr import configure_tesseract

        configure_tesseract(get_settings())
        return True
    except TesseractUnavailableError:
        return False


def test_upscale_and_adaptive_threshold_preprocessing() -> None:
    """Verify small images upscale to 2000px and adaptive thresholding produces binary output."""
    small = Image.new("L", (1000, 1400), 235)
    draw = ImageDraw.Draw(small)
    draw.rectangle((100, 200, 900, 230), fill=25)

    upscaled = _upscale_if_small(small)
    assert upscaled.size == (2000, 2800)

    processed = preprocess_page_for_ocr(small, use_osd=False)
    assert processed.mode == "L"
    assert processed.size == (2000, 2800)
    unique_vals = set(np.unique(np.asarray(processed)).tolist())
    assert unique_vals.issubset({0, 255})


def test_small_skew_estimation_recovers_tilt() -> None:
    """Verify projection-profile deskew estimates a planted 2.5-degree tilt."""
    canvas = Image.new("L", (1000, 1200), 255)
    draw = ImageDraw.Draw(canvas)
    for y in range(150, 1000, 60):
        draw.rectangle((120, y, 880, y + 12), fill=15)

    tilted = canvas.rotate(-2.5, resample=Image.Resampling.BICUBIC, fillcolor=255)
    estimated = _estimate_small_skew_angle(tilted)
    # Rotating by +estimated brings -2.5 tilt back toward 0
    assert 1.8 <= estimated <= 3.2


def test_exif_orientation_is_applied(tmp_path: Path) -> None:
    """Verify _load_source_pages applies EXIF Orientation tag 6 (90 deg CW)."""
    from app.extraction.ocr import _load_source_pages

    wide = Image.new("RGB", (400, 200), (255, 255, 255))
    exif = wide.getexif()
    exif[274] = 6  # Orientation: Rotate 90 CW -> transposed becomes (200, 400)
    img_path = tmp_path / "exif_rotated.jpg"
    wide.save(img_path, format="JPEG", exif=exif)

    loaded = _load_source_pages(img_path)
    assert len(loaded) == 1
    assert loaded[0].size == (200, 400)


def test_missing_tesseract_marks_document_failed_without_crashing(
    ocr_db: tuple[sessionmaker[Session], Settings],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify missing Tesseract sets status=failed with exact guidance message."""
    SessionFactory, _ = ocr_db
    monkeypatch.setattr("pytesseract.pytesseract.tesseract_cmd", "tesseract")
    bad_settings = Settings(
        _env_file=None,
        TESSERACT_CMD=str(tmp_path / "missing_tesseract.exe"),
    )
    img_path = tmp_path / "invoice.png"
    Image.new("RGB", (400, 400), (255, 255, 255)).save(img_path, format="PNG")

    with SessionFactory() as db:
        client = Client(name="Demo Co", gstin="24AABCT1234F1ZW", state_code="24")
        db.add(client)
        db.flush()
        doc = Document(
            client_id=client.id,
            original_filename="invoice.png",
            stored_path=str(img_path),
            sha256="a" * 64,
            mime_type="image/png",
            size_bytes=img_path.stat().st_size,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.UPLOADED,
        )
        db.add(doc)
        db.commit()
        doc_id = doc.id

    result = process_document(doc_id, session_factory=SessionFactory, settings=bad_settings)
    assert result is not None
    assert result.status == DocumentStatus.FAILED
    assert result.error_message == TESSERACT_MISSING_MESSAGE


def test_psm6_falls_back_to_psm4_and_joins_multipage_with_markers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify PSM 6 -> PSM 4 fallback when <100 chars and multi-page marker joining."""
    tiff_path = tmp_path / "multipage.tif"
    p1 = Image.new("RGB", (600, 400), (255, 255, 255))
    p2 = Image.new("RGB", (600, 400), (255, 255, 255))
    p1.save(tiff_path, format="TIFF", save_all=True, append_images=[p2])

    monkeypatch.setattr("app.extraction.ocr.configure_tesseract", lambda _s: None)
    monkeypatch.setattr("app.extraction.ocr.preprocess_page_for_ocr", lambda img: img.convert("L"))

    calls: list[str] = []

    def _fake_string(_img, lang: str = "eng", config: str = "", timeout: int = 60) -> str:
        calls.append(config)
        if config == "--psm 6":
            return "short"  # < 100 chars triggers --psm 4 fallback
        return "TAX INVOICE " + ("X" * 120)

    def _fake_data(
        _img,
        lang: str = "eng",
        config: str = "",
        output_type=None,
        timeout: int = 60,
    ) -> dict[str, list]:
        return {"text": ["TAX", "", "INVOICE"], "conf": ["91", "-1", "85"]}

    monkeypatch.setattr("app.extraction.ocr.pytesseract.image_to_string", _fake_string)
    monkeypatch.setattr("app.extraction.ocr.pytesseract.image_to_data", _fake_data)

    res = extract_ocr_text(tiff_path, settings=Settings(_env_file=None))
    assert res.page_count == 2
    assert "--- Page 1 ---" in res.text
    assert "--- Page 2 ---" in res.text
    assert res.mean_confidence == Decimal("88.00")
    assert all(p.psm_used == 4 for p in res.pages)
    assert "--psm 6" in calls and "--psm 4" in calls


@pytest.mark.slow
@pytest.mark.skipif(not _tesseract_available(), reason="Tesseract binary not installed on host")
def test_ocr_on_5_scanned_pdfs_and_5_photos_from_manifest(
    ocr_db: tuple[sessionmaker[Session], Settings],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Run real Tesseract OCR on 5 scanned PDFs and 5 photos, plus pipeline persistence."""
    SessionFactory, settings = ocr_db
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), parse_float=Decimal)

    scans = [
        e for e in manifest["invoices"] if e["format"] == "scanned_pdf" and not e["planted_errors"]
    ][:5]
    photos = [
        e for e in manifest["invoices"] if e["format"] == "photo_image" and not e["planted_errors"]
    ][:5]
    assert len(scans) == 5 and len(photos) == 5

    print("\nOCR results on 5 scanned PDFs and 5 photo samples:")
    with caplog.at_level(logging.INFO):
        for group_name, entries in (("scanned_pdf", scans), ("photo_image", photos)):
            for entry in entries:
                file_path = SAMPLE_ROOT / str(entry["relative_path"])
                ocr_res = extract_ocr_text(file_path, settings=settings)
                gt: dict[str, object] = entry["ground_truth"]  # type: ignore[assignment]
                compact = "".join(ocr_res.text.split())
                has_gstin = str(gt["supplier_gstin"]) in compact
                has_inv = str(gt["invoice_number"]).replace(" ", "") in compact
                has_total = str(gt["total_amount"]) in compact

                print(
                    f"  [{group_name}] {entry['file_name']} | conf={ocr_res.mean_confidence}% | "
                    f"supplier_gstin={has_gstin} | invoice_number={has_inv} | "
                    f"total_amount={has_total}"
                )
                assert ocr_res.mean_confidence > Decimal("50.00")
                assert len(ocr_res.text) >= 100

    # Verify full pipeline persistence on one scanned PDF and one photo image
    scan_entry = scans[0]
    photo_entry = photos[0]
    with SessionFactory() as db:
        client = Client(
            name=str(scan_entry["client_name"]),
            gstin=str(scan_entry["client_gstin"]),
            state_code=str(scan_entry["client_gstin"])[:2],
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
        scan_path = SAMPLE_ROOT / str(scan_entry["relative_path"])
        photo_path = SAMPLE_ROOT / str(photo_entry["relative_path"])
        d_scan = Document(
            client_id=client.id,
            original_filename=str(scan_entry["file_name"]),
            stored_path=str(scan_path),
            sha256="b" * 64,
            mime_type="application/pdf",
            size_bytes=scan_path.stat().st_size,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.UPLOADED,
        )
        d_photo = Document(
            client_id=client.id,
            original_filename=str(photo_entry["file_name"]),
            stored_path=str(photo_path),
            sha256="c" * 64,
            mime_type="image/jpeg",
            size_bytes=photo_path.stat().st_size,
            source=DocumentSource.UPLOAD,
            status=DocumentStatus.UPLOADED,
        )
        db.add_all([d_scan, d_photo])
        db.commit()
        scan_id, photo_id = d_scan.id, d_photo.id

    with caplog.at_level(logging.INFO):
        res_scan = process_document(scan_id, session_factory=SessionFactory, settings=settings)
        res_photo = process_document(photo_id, session_factory=SessionFactory, settings=settings)

    assert res_scan is not None and res_scan.status in (
        DocumentStatus.EXTRACTED,
        DocumentStatus.NEEDS_REVIEW,
    )
    assert res_photo is not None and res_photo.status in (
        DocumentStatus.EXTRACTED,
        DocumentStatus.NEEDS_REVIEW,
    )
    assert "timings: render=" in caplog.text

    with SessionFactory() as db:
        doc1 = db.get(Document, scan_id)
        doc2 = db.get(Document, photo_id)
        assert doc1 is not None and doc1.invoice is not None
        assert doc2 is not None and doc2.invoice is not None
        assert doc1.invoice.extraction_method == ExtractionMethod.OCR
        assert doc2.invoice.extraction_method == ExtractionMethod.OCR
        assert doc1.invoice.ocr_confidence is not None
        assert doc1.invoice.ocr_confidence > Decimal("0")
        assert doc2.invoice.ocr_confidence is not None
        assert doc2.invoice.ocr_confidence > Decimal("0")
        assert doc1.invoice.raw_text and len(doc1.invoice.raw_text) > 100
        assert doc2.invoice.raw_text and len(doc2.invoice.raw_text) > 100
