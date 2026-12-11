"""Verification tests for the multi-format generated sample corpus and manifest."""

import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pdfplumber
from PIL import Image

from app.gst.money import is_valid_round_off, to_money
from app.samples.dataset import ERROR_TARGET_COUNTS
from app.samples.pipeline import generate_sample_corpus

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"
MANIFEST_PATH = SAMPLE_ROOT / "manifest.json"


def _normalize_invoice_no(value: str) -> str:
    """Strip non-alphanumeric separators and uppercase an invoice number."""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _load_manifest() -> dict[str, object]:
    """Load sample_data/manifest.json with exact Decimal parsing."""
    assert MANIFEST_PATH.exists(), (
        f"Missing manifest at {MANIFEST_PATH}; run scripts/generate_samples.py first."
    )
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), parse_float=Decimal)


def test_manifest_has_150_entries_and_every_file_exists() -> None:
    """Verify manifest has 150 entries, valid format labels, and every referenced file exists."""
    manifest = _load_manifest()
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]
    assert manifest["total_invoices"] == 150
    assert len(entries) == 150

    format_counts: Counter[str] = Counter()
    checked_scanned = False
    checked_text = False
    checked_photo = False

    for entry in entries:
        rel_path = str(entry["relative_path"])
        file_path = SAMPLE_ROOT / rel_path
        assert file_path.exists(), f"Missing generated sample file: {file_path}"
        assert file_path.stat().st_size > 0

        fmt = str(entry["format"])
        format_counts[fmt] += 1

        if fmt == "text_pdf" and not checked_text:
            with pdfplumber.open(file_path) as pdf:
                text = "\n".join((p.extract_text() or "") for p in pdf.pages)
            assert "TAX INVOICE" in text
            checked_text = True
        elif fmt == "scanned_pdf" and not checked_scanned:
            with pdfplumber.open(file_path) as pdf:
                text = "".join((p.extract_text() or "").strip() for p in pdf.pages)
            assert text == "", "Scanned PDF must be image-only with no text layer"
            checked_scanned = True
        elif fmt == "photo_image" and not checked_photo:
            with Image.open(file_path) as img:
                assert img.width > 1000 and img.height > 1000
            checked_photo = True

    assert checked_text and checked_scanned and checked_photo
    # Seeded probabilistic split around 95 / 30 / 25
    assert 80 <= format_counts["text_pdf"] <= 110
    assert 18 <= format_counts["scanned_pdf"] <= 42
    assert 15 <= format_counts["photo_image"] <= 35


def test_manifest_error_counts_match_plan() -> None:
    """Verify planted error counts in manifest.json match the planned targets."""
    manifest = _load_manifest()
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]

    error_counter: Counter[str] = Counter()
    error_invoice_count = 0
    for entry in entries:
        errs: list[str] = entry["planted_errors"]  # type: ignore[assignment]
        if errs:
            error_invoice_count += 1
        for code in errs:
            error_counter[code] += 1

    assert error_invoice_count == 60
    assert dict(error_counter) == ERROR_TARGET_COUNTS


def test_manifest_clean_invoices_recompute_arithmetic_from_lines() -> None:
    """Verify every clean invoice recomputes line, tax, round-off, and grand totals accurately."""
    manifest = _load_manifest()
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]
    clean_entries = [entry for entry in entries if not entry["planted_errors"]]
    assert len(clean_entries) == 90

    for entry in clean_entries:
        gt: dict[str, object] = entry["ground_truth"]  # type: ignore[assignment]
        lines: list[dict[str, object]] = gt["lines"]  # type: ignore[assignment]
        assert len(lines) >= 1

        is_intra = gt["supplier_state_code"] == gt["place_of_supply_code"]

        sum_taxable = Decimal("0.00")
        sum_cgst = Decimal("0.00")
        sum_sgst = Decimal("0.00")
        sum_igst = Decimal("0.00")

        for line in lines:
            qty = Decimal(str(line["quantity"]))
            rate = Decimal(str(line["rate"]))
            gst_rate = Decimal(str(line["gst_rate"]))
            taxable = Decimal(str(line["taxable_value"]))
            cgst = Decimal(str(line["cgst"]))
            sgst = Decimal(str(line["sgst"]))
            igst = Decimal(str(line["igst"]))
            amount = Decimal(str(line["amount"]))

            assert taxable == to_money(qty * rate)
            if is_intra:
                half = to_money(taxable * (gst_rate / Decimal("2")) / Decimal("100"))
                assert cgst == half
                assert sgst == half
                assert igst == Decimal("0.00")
            else:
                assert cgst == Decimal("0.00")
                assert sgst == Decimal("0.00")
                assert igst == to_money(taxable * gst_rate / Decimal("100"))

            assert amount == to_money(taxable + cgst + sgst + igst)
            sum_taxable += taxable
            sum_cgst += cgst
            sum_sgst += sgst
            sum_igst += igst

        assert Decimal(str(gt["taxable_value"])) == to_money(sum_taxable)
        assert Decimal(str(gt["cgst"])) == to_money(sum_cgst)
        assert Decimal(str(gt["sgst"])) == to_money(sum_sgst)
        assert Decimal(str(gt["igst"])) == to_money(sum_igst)

        round_off = Decimal(str(gt["round_off"]))
        cess = Decimal(str(gt["cess"]))
        assert is_valid_round_off(round_off)

        expected_grand = to_money(sum_taxable + sum_cgst + sum_sgst + sum_igst + cess + round_off)
        assert Decimal(str(gt["total_amount"])) == expected_grand


def test_every_duplicate_points_to_existing_original() -> None:
    """Verify every DUPLICATE entry points to an existing original for the same client."""
    manifest = _load_manifest()
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]
    by_client_and_name = {
        (str(entry["client"]), str(entry["file_name"])): entry for entry in entries
    }

    duplicates = [entry for entry in entries if "DUPLICATE" in entry["planted_errors"]]  # type: ignore[operator]
    assert len(duplicates) == 7

    for dup in duplicates:
        orig_name = dup["duplicate_of"]
        assert isinstance(orig_name, str) and orig_name
        orig = by_client_and_name.get((str(dup["client"]), orig_name))
        assert orig is not None, (
            f"Duplicate {dup['file_name']} points to missing original '{orig_name}'."
        )
        assert (SAMPLE_ROOT / str(orig["relative_path"])).exists()

        dup_gt: dict[str, object] = dup["ground_truth"]  # type: ignore[assignment]
        orig_gt: dict[str, object] = orig["ground_truth"]  # type: ignore[assignment]
        assert dup_gt["supplier_gstin"] == orig_gt["supplier_gstin"]
        assert _normalize_invoice_no(str(dup_gt["invoice_number"])) == _normalize_invoice_no(
            str(orig_gt["invoice_number"])
        )


def test_clean_flag_and_custom_count_in_temp_dir(tmp_path: Path) -> None:
    """Verify --clean removes stale files and --count generates the exact requested count."""
    stale_file = tmp_path / "invoices" / "stale.pdf"
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_bytes(b"stale")

    summary = generate_sample_corpus(
        output_root=tmp_path,
        seed=99,
        total_count=9,
        clean=True,
    )
    assert not stale_file.exists()
    assert summary["total_invoices"] == 9
    assert len(list((tmp_path / "invoices").rglob("*.*"))) == 9
