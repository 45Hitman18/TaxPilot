"""Synthetic GST purchase invoice dataset and PDF/image generation package."""

from app.samples.dataset import ERROR_TARGET_COUNTS, build_synthetic_dataset
from app.samples.image_renderer import render_photo_image, render_scanned_pdf
from app.samples.models import (
    ManifestEntry,
    SyntheticBuyer,
    SyntheticInvoiceSpec,
    SyntheticLineSpec,
    SyntheticSupplier,
)
from app.samples.pdf_renderer import LAYOUT_TEMPLATES, render_invoice_pdf
from app.samples.pipeline import generate_sample_corpus, save_format_previews

__all__ = [
    "ERROR_TARGET_COUNTS",
    "LAYOUT_TEMPLATES",
    "ManifestEntry",
    "SyntheticBuyer",
    "SyntheticInvoiceSpec",
    "SyntheticLineSpec",
    "SyntheticSupplier",
    "build_synthetic_dataset",
    "generate_sample_corpus",
    "render_invoice_pdf",
    "render_photo_image",
    "render_scanned_pdf",
    "save_format_previews",
]
