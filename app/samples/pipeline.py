"""End-to-end sample corpus pipeline writing multi-format invoices and manifest.json."""

import json
import random
import shutil
from collections.abc import Callable
from pathlib import Path

from app.samples.dataset import build_synthetic_dataset
from app.samples.image_renderer import (
    render_pdf_bytes_to_pil_pages,
    render_photo_image,
    render_scanned_pdf,
)
from app.samples.models import ManifestEntry, SyntheticInvoiceSpec
from app.samples.pdf_renderer import render_invoice_pdf


def _render_by_format(
    spec: SyntheticInvoiceSpec,
    target_path: Path,
    rng: random.Random,
) -> Path:
    """Dispatch rendering according to spec.artifact_format."""
    if spec.artifact_format == "text_pdf":
        return render_invoice_pdf(spec, target_path)
    if spec.artifact_format == "scanned_pdf":
        return render_scanned_pdf(spec, target_path, rng)
    if spec.artifact_format == "photo_image":
        return render_photo_image(spec, target_path, rng)
    raise ValueError(
        "Unknown invoice artifact format: expected 'text_pdf', 'scanned_pdf', or "
        f"'photo_image', got '{spec.artifact_format}'."
    )


def generate_sample_corpus(
    output_root: Path = Path("sample_data"),
    *,
    seed: int = 20261211,
    total_count: int = 150,
    clean: bool = False,
    renderer: Callable[[SyntheticInvoiceSpec, Path], Path] | None = None,
) -> dict[str, object]:
    """Generate synthetic invoices into sample_data/invoices/<client_slug>/ and manifest.json."""
    invoices_root = output_root / "invoices"
    manifest_path = output_root / "manifest.json"

    if clean:
        if invoices_root.exists():
            shutil.rmtree(invoices_root)
        if manifest_path.exists():
            manifest_path.unlink()

    invoices_root.mkdir(parents=True, exist_ok=True)
    invoices = build_synthetic_dataset(seed=seed, total_count=total_count)
    render_rng = random.Random(seed + 10007)

    manifest_entries: list[dict[str, object]] = []
    for spec in invoices:
        client_dir = invoices_root / spec.buyer.slug
        target_path = client_dir / spec.file_name
        per_doc_rng = random.Random(render_rng.randint(0, 2**31 - 1))

        if renderer is not None:
            renderer(spec, target_path)
        else:
            _render_by_format(spec, target_path, per_doc_rng)

        rel_path = f"invoices/{spec.buyer.slug}/{spec.file_name}"
        entry = ManifestEntry(
            client=spec.buyer.slug,
            client_name=spec.buyer.name,
            client_gstin=spec.buyer.gstin,
            file_name=spec.file_name,
            relative_path=rel_path,
            format=spec.artifact_format,
            file_type=spec.file_type,
            template=spec.template,
            planted_errors=spec.planted_errors,
            error_details=spec.error_details,
            duplicate_of=spec.duplicate_of,
            ground_truth=spec.to_ground_truth_dict(),
        )
        manifest_entries.append(entry.to_dict())

    format_counts: dict[str, int] = {}
    error_counts: dict[str, int] = {}
    client_summary: dict[str, dict[str, object]] = {}
    error_invoice_count = 0

    for item in manifest_entries:
        fmt = str(item["format"])
        format_counts[fmt] = format_counts.get(fmt, 0) + 1

        client_slug = str(item["client"])
        c_stats = client_summary.setdefault(
            client_slug,
            {
                "total": 0,
                "clean": 0,
                "with_errors": 0,
                "formats": {"text_pdf": 0, "scanned_pdf": 0, "photo_image": 0},
            },
        )
        c_stats["total"] = int(c_stats["total"]) + 1  # type: ignore[arg-type]
        fmt_map: dict[str, int] = c_stats["formats"]  # type: ignore[assignment]
        fmt_map[fmt] = fmt_map.get(fmt, 0) + 1

        errs: list[str] = item["planted_errors"]  # type: ignore[assignment]
        if errs:
            error_invoice_count += 1
            c_stats["with_errors"] = int(c_stats["with_errors"]) + 1  # type: ignore[arg-type]
        else:
            c_stats["clean"] = int(c_stats["clean"]) + 1  # type: ignore[arg-type]
        for code in errs:
            error_counts[code] = error_counts.get(code, 0) + 1

    manifest_payload: dict[str, object] = {
        "seed": seed,
        "total_invoices": len(manifest_entries),
        "clean_invoices": len(manifest_entries) - error_invoice_count,
        "error_invoices": error_invoice_count,
        "format_counts": dict(sorted(format_counts.items())),
        "planted_error_counts": dict(sorted(error_counts.items())),
        "client_summary": client_summary,
        "invoices": manifest_entries,
    }

    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return manifest_payload


def save_format_previews(
    sample_root: Path,
    preview_dir: Path,
    manifest: dict[str, object],
) -> dict[str, Path]:
    """Save one PNG/JPG preview for each generated format into preview_dir."""
    preview_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]
    saved: dict[str, Path] = {}

    for fmt in ("text_pdf", "scanned_pdf", "photo_image"):
        match = next((item for item in entries if item["format"] == fmt), None)
        if match is None:
            continue
        source_path = sample_root / str(match["relative_path"])
        if fmt in ("text_pdf", "scanned_pdf"):
            pages = render_pdf_bytes_to_pil_pages(source_path.read_bytes(), dpi=150)
            dest = preview_dir / f"{fmt}_example.png"
            pages[0].save(dest, format="PNG")
            saved[fmt] = dest
        else:
            dest = preview_dir / f"{fmt}_example{source_path.suffix.lower()}"
            shutil.copy2(source_path, dest)
            saved[fmt] = dest

    return saved
