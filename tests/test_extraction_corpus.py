"""Corpus accuracy test for RuleExtractor across all text PDFs in sample_data/manifest.json."""

import json
from decimal import Decimal
from pathlib import Path

from app.extraction import ExtractionHints, RuleExtractor, extract_pdf_text

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"
MANIFEST_PATH = SAMPLE_ROOT / "manifest.json"


def test_rule_extractor_text_pdf_corpus_accuracy(capsys) -> None:
    """Run RuleExtractor on every text_pdf in manifest and verify >= 90% clean field accuracy."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"), parse_float=Decimal)
    entries: list[dict[str, object]] = manifest["invoices"]  # type: ignore[assignment]
    text_pdfs = [e for e in entries if e["format"] == "text_pdf"]
    assert len(text_pdfs) >= 70

    extractor = RuleExtractor()
    clean_total = 0
    fields = (
        "supplier_gstin",
        "invoice_number",
        "invoice_date",
        "taxable_value",
        "total_amount",
        "place_of_supply_code",
    )
    matches = {field: 0 for field in fields}
    line_count_matches = 0

    for entry in text_pdfs:
        pdf_path = SAMPLE_ROOT / str(entry["relative_path"])
        pdf_res = extract_pdf_text(pdf_path)
        assert pdf_res.has_text_layer is True

        gt: dict[str, object] = entry["ground_truth"]  # type: ignore[assignment]
        hints = ExtractionHints(
            client_gstin=str(gt["buyer_gstin"]),
            client_name=str(gt["buyer_name"]),
            client_state_code=str(gt["buyer_state_code"]),
            filename=str(entry["file_name"]),
            tables=pdf_res.tables,
        )
        extracted = extractor.extract(pdf_res.text, hints=hints)

        is_clean = not entry["planted_errors"]
        if not is_clean:
            continue

        clean_total += 1
        if extracted.supplier_gstin == gt["supplier_gstin"]:
            matches["supplier_gstin"] += 1
        if extracted.invoice_number == gt["invoice_number"]:
            matches["invoice_number"] += 1
        if extracted.invoice_date.isoformat() == gt["invoice_date"]:
            matches["invoice_date"] += 1
        if extracted.taxable_value == Decimal(str(gt["taxable_value"])):
            matches["taxable_value"] += 1
        if extracted.total_amount == Decimal(str(gt["total_amount"])):
            matches["total_amount"] += 1
        if extracted.place_of_supply_code == gt["place_of_supply_code"]:
            matches["place_of_supply_code"] += 1
        if len(extracted.lines) == len(gt["lines"]):  # type: ignore[arg-type]
            line_count_matches += 1

    assert clean_total >= 40
    print(
        f"\nRuleExtractor text-PDF accuracy across {clean_total} clean invoices "
        f"(of {len(text_pdfs)} text PDFs):"
    )
    for field in fields:
        pct = (matches[field] / clean_total) * 100
        print(f"  {field:<22}: {matches[field]}/{clean_total} ({pct:.1f}%)")
    line_pct = (line_count_matches / clean_total) * 100
    print(f"  {'line_count':<22}: {line_count_matches}/{clean_total} ({line_pct:.1f}%)")

    for required in (
        "supplier_gstin",
        "invoice_number",
        "invoice_date",
        "taxable_value",
        "total_amount",
    ):
        accuracy = matches[required] / clean_total
        assert accuracy >= 0.90, (
            f"Field '{required}' accuracy {accuracy:.1%} below required 90.0% threshold."
        )


def test_rule_extractor_generic_indian_invoice_labels_without_tables() -> None:
    """Verify RuleExtractor handles alternate generic labels ('GSTIN/UIN', 'Inv. No.', 'Dated')."""
    raw_text = """
    TAX INVOICE
    Sold By: Apex Industrial Traders
    GSTIN/UIN: 27AAACM3025E1ZZ
    Inv. No.: AIT-2026-088
    Dated: 14-05-2026
    Place of Supply: Gujarat (24)

    Bill to:
    Navrang Textiles Pvt Ltd
    GSTIN/UIN: 24AABCT1234F1ZW

    Taxable Value: Rs. 5,000.00
    IGST: Rs. 900.00
    Round Off: (0.00)
    Grand Total: Rs. 5,900.00
    """
    extractor = RuleExtractor()
    result = extractor.extract(
        raw_text,
        hints=ExtractionHints(client_gstin="24AABCT1234F1ZW"),
    )

    assert result.supplier_gstin == "27AAACM3025E1ZZ"
    assert result.buyer_gstin == "24AABCT1234F1ZW"
    assert result.invoice_number == "AIT-2026-088"
    assert result.invoice_date.isoformat() == "2026-05-14"
    assert result.place_of_supply_code == "24"
    assert result.taxable_value == Decimal("5000.00")
    assert result.igst == Decimal("900.00")
    assert result.total_amount == Decimal("5900.00")
