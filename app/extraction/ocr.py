"""OCR extraction for scanned PDFs and invoice images via pypdfium2, Pillow, and Tesseract."""

import logging
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import numpy as np
import pypdfium2 as pdfium
import pytesseract
from PIL import Image, ImageOps, ImageSequence
from pytesseract import Output

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

OCR_DPI = 300
MIN_OCR_WIDTH_PX = 2000
PSM_FALLBACK_MIN_CHARS = 100
TESSERACT_MISSING_MESSAGE = (
    "Tesseract OCR is not installed or not found. "
    "Install it and set TESSERACT_CMD in .env."
)


class TesseractUnavailableError(RuntimeError):
    """Raised when the Tesseract OCR binary is missing or cannot be executed."""


@dataclass(frozen=True)
class OcrPageResult:
    """OCR result for a single page."""

    page_number: int
    text: str
    confidence: Decimal
    psm_used: int


@dataclass(frozen=True)
class OcrDocumentResult:
    """Combined OCR text, confidence, and stage timings for a document."""

    text: str
    pages: list[OcrPageResult]
    mean_confidence: Decimal
    page_count: int
    render_seconds: float
    preprocess_seconds: float
    ocr_seconds: float


def configure_tesseract(settings: Settings) -> None:
    """Apply TESSERACT_CMD if configured and verify Tesseract is callable."""
    pytesseract.pytesseract.tesseract_cmd = settings.TESSERACT_CMD or "tesseract"
    try:
        pytesseract.get_tesseract_version()
    except (pytesseract.TesseractNotFoundError, FileNotFoundError, OSError) as exc:
        raise TesseractUnavailableError(TESSERACT_MISSING_MESSAGE) from exc


def _load_source_pages(file_path: Path, *, dpi: int = OCR_DPI) -> list[Image.Image]:
    """Render PDF pages at 300 DPI via pypdfium2 or load image frames with EXIF orientation."""
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        pdf_doc = pdfium.PdfDocument(str(file_path))
        scale = dpi / 72.0
        pages: list[Image.Image] = []
        try:
            for idx in range(len(pdf_doc)):
                bitmap = pdf_doc[idx].render(scale=scale)
                pages.append(bitmap.to_pil().convert("RGB"))
        finally:
            pdf_doc.close()
        return pages

    pages = []
    with Image.open(file_path) as img:
        for frame in ImageSequence.Iterator(img):
            oriented = ImageOps.exif_transpose(frame)
            pages.append(oriented.convert("RGB"))
    return pages


def _upscale_if_small(gray: Image.Image, min_width: int = MIN_OCR_WIDTH_PX) -> Image.Image:
    """Upscale grayscale image proportionally if width is under min_width."""
    width, height = gray.size
    if width >= min_width or width <= 0:
        return gray
    scale = min_width / float(width)
    target_size = (min_width, max(1, round(height * scale)))
    return gray.resize(target_size, resample=Image.Resampling.BICUBIC)


def _apply_osd_rotation(gray: Image.Image) -> Image.Image:
    """Detect 90/180/270-degree orientation via Tesseract OSD and rotate upright."""
    width, height = gray.size
    osd_img = gray
    if width > 1000:
        scale = 1000.0 / float(width)
        target = (1000, max(1, round(height * scale)))
        osd_img = gray.resize(target, resample=Image.Resampling.BILINEAR)
    try:
        osd = pytesseract.image_to_osd(osd_img, output_type=Output.DICT)
        rotate_deg = int(osd.get("rotate", 0))
    except pytesseract.TesseractNotFoundError as exc:
        raise TesseractUnavailableError(TESSERACT_MISSING_MESSAGE) from exc
    except Exception as exc:
        logger.debug("Tesseract OSD skipped (%s): %s", type(exc).__name__, exc)
        return gray

    if rotate_deg in (90, 180, 270):
        logger.debug("OSD detected orientation rotation=%d deg", rotate_deg)
        return gray.rotate(-rotate_deg, expand=True)
    return gray


def _estimate_small_skew_angle(gray: Image.Image) -> float:
    """Estimate small skew angle in [-6.0, +6.0] degrees via projection-profile variance."""
    width, height = gray.size
    if width < 100 or height < 100:
        return 0.0

    # Downscale for fast angle search while preserving text line structure
    probe_width = min(750, width)
    probe_height = max(1, round(height * (probe_width / float(width))))
    small = gray.resize((probe_width, probe_height), resample=Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)

    # Crop 6% border so smartphone desk edges don't dominate horizontal projections
    pad_x = max(1, int(probe_width * 0.06))
    pad_y = max(1, int(probe_height * 0.06))
    cropped = arr[pad_y : probe_height - pad_y, pad_x : probe_width - pad_x]
    if cropped.size == 0:
        return 0.0

    thresh = float(np.mean(cropped) - 0.5 * np.std(cropped))
    ink = (cropped < thresh).astype(np.uint8) * 255
    if int(np.sum(ink > 0)) < 50:
        return 0.0
    ink_img = Image.fromarray(ink, mode="L")

    def _score_angle(angle: float) -> float:
        rotated = ink_img.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        rot_arr = np.asarray(rotated, dtype=np.float32)
        row_sums = rot_arr.sum(axis=1)
        return float(np.var(row_sums))

    coarse_angles = [round(-6.0 + 0.5 * i, 2) for i in range(25)]
    best_coarse = max(coarse_angles, key=_score_angle)

    fine_angles = [round(best_coarse - 0.45 + 0.15 * i, 2) for i in range(7)]
    best_angle = max(fine_angles, key=_score_angle)
    return best_angle if abs(best_angle) >= 0.25 else 0.0


def _adaptive_threshold(gray: Image.Image) -> Image.Image:
    """Apply fast Bradley-Roth integral-image local adaptive thresholding."""
    arr = np.asarray(gray, dtype=np.float32)
    height, width = arr.shape
    radius = max(15, min(40, width // 65))
    win = 2 * radius + 1

    # Edge-pad by radius so slice-based integral window avoids border artifacts
    padded = np.pad(arr, ((radius + 1, radius), (radius + 1, radius)), mode="edge")
    padded[0, :] = 0.0
    padded[:, 0] = 0.0
    integral = padded.cumsum(axis=0, dtype=np.float64).cumsum(axis=1, dtype=np.float64)

    window_sum = (
        integral[win : win + height, win : win + width]
        - integral[0:height, win : win + width]
        - integral[win : win + height, 0:width]
        + integral[0:height, 0:width]
    )
    local_mean = window_sum / float(win * win)
    threshold = np.maximum(local_mean * 0.90, local_mean - 12.0)

    binary = np.where(arr < threshold, 0, 255).astype(np.uint8)
    return Image.fromarray(binary, mode="L")


def preprocess_page_for_ocr(image: Image.Image, *, use_osd: bool = True) -> Image.Image:
    """Preprocess an RGB/L page image: grayscale, upscale, OSD + skew deskew, contrast, binarize."""
    gray = image.convert("L")
    upscaled = _upscale_if_small(gray, MIN_OCR_WIDTH_PX)
    upright = _apply_osd_rotation(upscaled) if use_osd else upscaled

    skew_angle = _estimate_small_skew_angle(upright)
    if skew_angle != 0.0:
        fill_val = int(np.median(np.asarray(upright, dtype=np.uint8)))
        upright = upright.rotate(
            skew_angle,
            resample=Image.Resampling.BICUBIC,
            expand=False,
            fillcolor=fill_val,
        )

    normalized = ImageOps.autocontrast(upright, cutoff=0)
    return _adaptive_threshold(normalized)


def _run_tesseract_page(
    processed: Image.Image,
    *,
    psm: int,
    timeout_seconds: int = 60,
) -> tuple[str, Decimal]:
    """Run Tesseract image_to_string and image_to_data for a single PSM mode."""
    config = f"--psm {psm}"
    try:
        text = pytesseract.image_to_string(
            processed, lang="eng", config=config, timeout=timeout_seconds
        )
        data = pytesseract.image_to_data(
            processed,
            lang="eng",
            config=config,
            output_type=Output.DICT,
            timeout=timeout_seconds,
        )
    except (pytesseract.TesseractNotFoundError, FileNotFoundError, OSError) as exc:
        raise TesseractUnavailableError(TESSERACT_MISSING_MESSAGE) from exc

    confidences: list[Decimal] = []
    texts = data.get("text", [])
    confs = data.get("conf", [])
    for word_text, raw_conf in zip(texts, confs, strict=False):
        if not str(word_text).strip():
            continue
        try:
            conf_val = Decimal(str(raw_conf))
        except Exception:
            continue
        if conf_val >= Decimal("0"):
            confidences.append(conf_val)

    if confidences:
        mean_conf = (sum(confidences) / Decimal(len(confidences))).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )
    else:
        mean_conf = Decimal("0.00")

    return text.strip(), mean_conf


def extract_ocr_text(
    file_path: Path,
    *,
    settings: Settings | None = None,
) -> OcrDocumentResult:
    """Render/load, preprocess, and OCR all pages of a scanned PDF or image file."""
    app_settings = settings or get_settings()
    configure_tesseract(app_settings)

    t_render_start = time.perf_counter()
    raw_pages = _load_source_pages(file_path, dpi=OCR_DPI)
    render_seconds = time.perf_counter() - t_render_start

    t_prep_start = time.perf_counter()
    preprocessed_pages = [preprocess_page_for_ocr(page) for page in raw_pages]
    preprocess_seconds = time.perf_counter() - t_prep_start

    t_ocr_start = time.perf_counter()
    page_results: list[OcrPageResult] = []
    for idx, proc_img in enumerate(preprocessed_pages, start=1):
        text, conf = _run_tesseract_page(proc_img, psm=6)
        psm_used = 6
        if len(text) < PSM_FALLBACK_MIN_CHARS:
            fallback_text, fallback_conf = _run_tesseract_page(proc_img, psm=4)
            if len(fallback_text) > len(text):
                text = fallback_text
                conf = fallback_conf
                psm_used = 4
        page_results.append(
            OcrPageResult(
                page_number=idx,
                text=text,
                confidence=conf,
                psm_used=psm_used,
            )
        )
    ocr_seconds = time.perf_counter() - t_ocr_start

    if len(page_results) == 1:
        combined_text = page_results[0].text
    else:
        combined_text = "\n\n".join(
            f"--- Page {p.page_number} ---\n{p.text}" for p in page_results
        )

    if page_results:
        mean_conf = (
            sum((p.confidence for p in page_results), Decimal("0.00"))
            / Decimal(len(page_results))
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        mean_conf = Decimal("0.00")

    logger.info(
        "OCR stages for '%s' (pages=%d, mean_conf=%s): render=%.3fs, preprocess=%.3fs, ocr=%.3fs",
        file_path.name,
        len(page_results),
        mean_conf,
        render_seconds,
        preprocess_seconds,
        ocr_seconds,
    )

    return OcrDocumentResult(
        text=combined_text,
        pages=page_results,
        mean_confidence=mean_conf,
        page_count=len(page_results),
        render_seconds=render_seconds,
        preprocess_seconds=preprocess_seconds,
        ocr_seconds=ocr_seconds,
    )
