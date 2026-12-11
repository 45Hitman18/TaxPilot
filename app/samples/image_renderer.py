"""Scanned PDF and photo-style image renderers using pypdfium2 and Pillow."""

import random
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageFilter, ImageOps

from app.samples.models import SyntheticInvoiceSpec
from app.samples.pdf_renderer import render_invoice_pdf_bytes

SCAN_DPI = 200


def render_pdf_bytes_to_pil_pages(
    pdf_bytes: bytes,
    *,
    dpi: int = SCAN_DPI,
) -> list[Image.Image]:
    """Rasterize every page of an in-memory PDF into RGB Pillow images via pypdfium2."""
    doc = pdfium.PdfDocument(pdf_bytes)
    scale = dpi / 72.0
    pages: list[Image.Image] = []
    try:
        for page_index in range(len(doc)):
            page = doc[page_index]
            bitmap = page.render(scale=scale)
            pages.append(bitmap.to_pil().convert("RGB"))
    finally:
        doc.close()
    return pages


def _solve_perspective_coeffs(
    src_points: list[tuple[float, float]],
    dst_points: list[tuple[float, float]],
) -> tuple[float, ...]:
    """Compute the 8 PIL PERSPECTIVE coefficients mapping dst_points -> src_points."""
    matrix: list[list[float]] = []
    rhs: list[float] = []
    for (sx, sy), (dx, dy) in zip(src_points, dst_points, strict=True):
        matrix.append([dx, dy, 1.0, 0.0, 0.0, 0.0, -sx * dx, -sx * dy])
        rhs.append(sx)
        matrix.append([0.0, 0.0, 0.0, dx, dy, 1.0, -sy * dx, -sy * dy])
        rhs.append(sy)

    n = 8
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(matrix[r][col]))
        matrix[col], matrix[pivot_row] = matrix[pivot_row], matrix[col]
        rhs[col], rhs[pivot_row] = rhs[pivot_row], rhs[col]
        pivot = matrix[col][col]
        if abs(pivot) < 1e-12:
            raise ValueError("Singular perspective transform matrix.")
        for j in range(col, n):
            matrix[col][j] /= pivot
        rhs[col] /= pivot
        for row in range(n):
            if row == col:
                continue
            factor = matrix[row][col]
            if factor == 0.0:
                continue
            for j in range(col, n):
                matrix[row][j] -= factor * matrix[col][j]
            rhs[row] -= factor * rhs[col]

    return tuple(rhs)


def _apply_light_noise(image: Image.Image, sigma: float, blend: float) -> Image.Image:
    """Blend subtle Gaussian grayscale sensor/scanner noise into an RGB image."""
    noise = Image.effect_noise(image.size, sigma).convert("RGB")
    return Image.blend(image, noise, blend)


def apply_scan_effects(image: Image.Image, rng: random.Random) -> Image.Image:
    """Apply subtle scanner rotation (+-1.5 deg), grey paper tint, light noise, and mild blur."""
    paper_color = (242, 241, 237)
    angle = rng.uniform(-1.5, 1.5)
    rotated = image.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=False,
        fillcolor=paper_color,
    )

    tint_layer = Image.new("RGB", rotated.size, (242, 242, 239))
    tinted = ImageChops.multiply(rotated, tint_layer)
    noisy = _apply_light_noise(tinted, sigma=14.0, blend=0.045)
    return noisy.filter(ImageFilter.GaussianBlur(radius=0.45))


def apply_photo_effects(image: Image.Image, rng: random.Random) -> Image.Image:
    """Apply smartphone photo skew, lighting gradient, optional shadow band, and rotation."""
    desk_color = (224, 220, 212)
    padded = ImageOps.expand(image, border=40, fill=desk_color)
    width, height = padded.size

    # Stronger rotation (+-4 degrees, keeping clearly non-zero tilt >= 1.5 deg)
    sign = rng.choice((-1.0, 1.0))
    angle = sign * rng.uniform(1.5, 4.0)
    rotated = padded.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=False,
        fillcolor=desk_color,
    )

    # Mild perspective skew (1.5% - 3.0% corner shifts)
    max_dx = width * 0.025
    max_dy = height * 0.022
    src_pts = [
        (0.0, 0.0),
        (float(width), 0.0),
        (float(width), float(height)),
        (0.0, float(height)),
    ]
    dst_pts = [
        (rng.uniform(0.0, max_dx), rng.uniform(0.0, max_dy)),
        (width - rng.uniform(0.0, max_dx), rng.uniform(0.0, max_dy)),
        (width - rng.uniform(0.0, max_dx), height - rng.uniform(0.0, max_dy)),
        (rng.uniform(0.0, max_dx), height - rng.uniform(0.0, max_dy)),
    ]
    coeffs = _solve_perspective_coeffs(src_pts, dst_pts)
    skewed = rotated.transform(
        (width, height),
        Image.Transform.PERSPECTIVE,
        coeffs,
        resample=Image.Resampling.BICUBIC,
        fillcolor=desk_color,
    )

    # Smooth uneven lighting gradient (kept >= 210 so OCR contrast remains strong)
    grad_grid = Image.new("L", (16, 16))
    low_corner = rng.randint(208, 224)
    high_corner = 255
    flip_x = rng.choice((False, True))
    flip_y = rng.choice((False, True))
    pixels: list[int] = []
    for y in range(16):
        ty = (15 - y) / 15.0 if flip_y else y / 15.0
        for x in range(16):
            tx = (15 - x) / 15.0 if flip_x else x / 15.0
            factor = 0.55 * tx + 0.45 * ty
            pixels.append(int(low_corner + (high_corner - low_corner) * factor))
    grad_grid.putdata(pixels)
    gradient = grad_grid.resize((width, height), resample=Image.Resampling.BICUBIC)

    # Optional soft shadow band on roughly half of photo invoices
    if rng.random() < 0.55:
        band_grid = Image.new("L", (16, 24), 255)
        band_start = rng.randint(4, 14)
        band_height = rng.randint(3, 5)
        band_shade = rng.randint(196, 214)
        for by in range(band_start, min(24, band_start + band_height)):
            for bx in range(16):
                band_grid.putpixel((bx, by), band_shade)
        band_layer = band_grid.resize((width, height), resample=Image.Resampling.BICUBIC).filter(
            ImageFilter.GaussianBlur(radius=28)
        )
        gradient = ImageChops.multiply(gradient, band_layer)

    lit = ImageChops.multiply(skewed, gradient.convert("RGB"))
    noisy = _apply_light_noise(lit, sigma=12.0, blend=0.04)
    return noisy.filter(ImageFilter.GaussianBlur(radius=0.35))


def render_scanned_pdf(
    invoice: SyntheticInvoiceSpec,
    output_path: Path,
    rng: random.Random,
) -> Path:
    """Render an invoice as an image-only PDF with no embedded text layer."""
    pdf_bytes = render_invoice_pdf_bytes(invoice)
    pages = render_pdf_bytes_to_pil_pages(pdf_bytes, dpi=SCAN_DPI)
    scanned_pages = [apply_scan_effects(page, rng) for page in pages]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    first_page, *rest_pages = scanned_pages
    first_page.save(
        output_path,
        format="PDF",
        resolution=float(SCAN_DPI),
        save_all=bool(rest_pages),
        append_images=rest_pages,
    )
    return output_path


def render_photo_image(
    invoice: SyntheticInvoiceSpec,
    output_path: Path,
    rng: random.Random,
) -> Path:
    """Render page 1 of an invoice as a photo-style JPG or PNG with JPEG compression."""
    pdf_bytes = render_invoice_pdf_bytes(invoice)
    pages = render_pdf_bytes_to_pil_pages(pdf_bytes, dpi=SCAN_DPI)
    photo = apply_photo_effects(pages[0], rng)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    quality = rng.randint(76, 86)
    suffix = output_path.suffix.lower()

    if suffix in (".jpg", ".jpeg"):
        photo.save(output_path, format="JPEG", quality=quality, optimize=True)
    elif suffix == ".png":
        # Apply realistic JPEG compression artifacts before persisting as PNG
        jpeg_buf = BytesIO()
        photo.save(jpeg_buf, format="JPEG", quality=quality, optimize=True)
        jpeg_buf.seek(0)
        with Image.open(jpeg_buf) as compressed:
            compressed.save(output_path, format="PNG", optimize=True)
    else:
        raise ValueError(
            "Unsupported photo image extension: expected .jpg, .jpeg, or .png, "
            f"got '{output_path.suffix}'."
        )
    return output_path
