"""Tests for synthetic invoice dataset, planted errors, PDF rendering, and manifest."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pdfplumber

from app.gst.gstin import is_valid_checksum, is_valid_format, is_valid_gstin
from app.gst.money import is_valid_round_off, to_money
from app.samples.dataset import (
    ERROR_TARGET_COUNTS,
    LAYOUT_TEMPLATE_NAMES,
    build_synthetic_dataset,
)
from app.samples.pipeline import generate_sample_corpus
from app.samples.words import amount_in_words


def test_amount_in_words_indian_numbering() -> None:
    """Verify Indian numbering words for zero, lakhs, crores, and paise."""
    assert amount_in_words(Decimal("0.00")) == "INR Zero Only"
    assert amount_in_words(Decimal("1180.00")) == "INR One Thousand One Hundred and Eighty Only"
    assert amount_in_words(Decimal("125430.50")) == (
        "INR One Lakh Twenty Five Thousand Four Hundred and Thirty and Fifty Paise Only"
    )
    assert amount_in_words(Decimal("10000000.00")) == "INR One Crore Only"


def test_dataset_reproducibility_and_counts() -> None:
    """Verify fixed seed produces identical 150 invoices with exact planted error counts."""
    first = build_synthetic_dataset(seed=20261211, total_count=150)
    second = build_synthetic_dataset(seed=20261211, total_count=150)

    assert len(first) == 150
    assert [inv.to_ground_truth_dict() for inv in first] == [
        inv.to_ground_truth_dict() for inv in second
    ]

    by_client = Counter(inv.buyer.slug for inv in first)
    assert by_client == {
        "navrang-textiles": 50,
        "sahyadri-precision": 50,
        "kaveri-cloud": 50,
    }

    templates_used = {inv.template for inv in first}
    assert templates_used == set(LAYOUT_TEMPLATE_NAMES)

    supplier_states = {inv.supplier.state_code for inv in first}
    assert len(supplier_states) >= 8

    for inv in first:
        assert date(2026, 4, 1) <= inv.invoice_date <= date(2026, 11, 30)
        assert 1 <= len(inv.lines) <= 8

    error_counter: Counter[str] = Counter()
    error_invoices = 0
    for inv in first:
        if inv.planted_errors:
            error_invoices += 1
        for code in inv.planted_errors:
            error_counter[code] += 1

    assert error_invoices == 60
    assert dict(error_counter) == ERROR_TARGET_COUNTS


def test_clean_invoices_satisfy_all_gst_and_arithmetic_invariants() -> None:
    """Verify every clean invoice has valid GSTINs, tax splits, and exact arithmetic."""
    invoices = build_synthetic_dataset(seed=20261211, total_count=150)
    clean_invoices = [inv for inv in invoices if not inv.planted_errors]
    assert len(clean_invoices) == 90

    for inv in clean_invoices:
        assert is_valid_gstin(inv.supplier_gstin)
        assert is_valid_gstin(inv.buyer.gstin)
        assert inv.place_of_supply_code == inv.buyer.state_code

        is_intra = inv.supplier.state_code == inv.place_of_supply_code
        if is_intra:
            assert inv.igst == Decimal("0.00")
            assert inv.cgst == inv.sgst
        else:
            assert inv.cgst == Decimal("0.00")
            assert inv.sgst == Decimal("0.00")

        for line in inv.lines:
            assert line.taxable_value == to_money(line.quantity * line.rate)
            expected_tax = to_money(line.taxable_value * line.gst_rate / Decimal("100"))
            if is_intra:
                half_tax = to_money(
                    line.taxable_value * (line.gst_rate / Decimal("2")) / Decimal("100")
                )
                assert line.cgst == half_tax
                assert line.sgst == half_tax
                assert line.igst == Decimal("0.00")
            else:
                assert line.igst == expected_tax
                assert line.cgst == Decimal("0.00")
                assert line.sgst == Decimal("0.00")
            assert line.amount == to_money(line.taxable_value + line.cgst + line.sgst + line.igst)

        assert inv.taxable_value == to_money(sum(ln.taxable_value for ln in inv.lines))
        assert inv.cgst == to_money(sum(ln.cgst for ln in inv.lines))
        assert inv.sgst == to_money(sum(ln.sgst for ln in inv.lines))
        assert inv.igst == to_money(sum(ln.igst for ln in inv.lines))
        assert is_valid_round_off(inv.round_off)
        assert inv.total_amount == to_money(
            inv.taxable_value + inv.cgst + inv.sgst + inv.igst + inv.cess + inv.round_off
        )


def test_planted_errors_manifest_defects() -> None:
    """Verify planted error invoices genuinely exhibit their recorded error codes."""
    invoices = build_synthetic_dataset(seed=20261211, total_count=150)

    for inv in invoices:
        errs = set(inv.planted_errors)
        if "GSTIN_CHECKSUM" in errs:
            assert is_valid_format(inv.supplier_gstin)
            assert not is_valid_checksum(inv.supplier_gstin)
        if "GSTIN_FORMAT" in errs:
            assert not is_valid_format(inv.supplier_gstin)
        if "CGST_SGST_UNEQUAL" in errs:
            assert inv.cgst != inv.sgst
        if "ROUND_OFF_EXCESSIVE" in errs:
            assert not is_valid_round_off(inv.round_off)
        if "POS_STATE_MISMATCH" in errs:
            assert inv.place_of_supply_code != inv.buyer.state_code
        if "DUPLICATE" in errs:
            assert inv.duplicate_of is not None


def test_pdf_rendering_and_manifest_round_trip(tmp_path: Path) -> None:
    """Render one sample per template to PDF and verify pdfplumber extracts key text."""
    invoices = build_synthetic_dataset(seed=20261211, total_count=150)

    # Pick 4 invoices covering all 4 layout templates
    seen_templates: set[str] = set()
    chosen = []
    for inv in invoices:
        if inv.template not in seen_templates:
            seen_templates.add(inv.template)
            chosen.append(inv)
        if len(chosen) == len(LAYOUT_TEMPLATE_NAMES):
            break

    def _subset_renderer(spec, path: Path) -> Path:
        if spec in chosen:
            from app.samples.pdf_renderer import render_invoice_pdf

            return render_invoice_pdf(spec, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n%stub\n")
        return path

    summary = generate_sample_corpus(output_root=tmp_path, renderer=_subset_renderer)
    assert summary["total_invoices"] == 150

    manifest_path = tmp_path / "manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"), parse_float=Decimal)
    assert manifest["total_invoices"] == 150
    assert len(manifest["invoices"]) == 150

    for spec in chosen:
        pdf_path = tmp_path / "invoices" / spec.buyer.slug / spec.file_name
        with pdfplumber.open(pdf_path) as pdf:
            extracted_text = "\n".join((page.extract_text() or "") for page in pdf.pages)
        assert "TAX INVOICE" in extracted_text
        assert spec.supplier_gstin in extracted_text
        assert spec.buyer.gstin in extracted_text
        assert spec.invoice_number in extracted_text
        assert str(spec.total_amount) in extracted_text
