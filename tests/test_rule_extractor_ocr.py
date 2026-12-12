"""Unit tests for OCR-resilient RuleExtractor enhancements."""

from datetime import date
from decimal import Decimal

from app.extraction import ExtractionHints, RuleExtractor
from app.gst.gstin import compute_checksum, is_valid_checksum
from app.schemas import FieldConfidenceEntry


def test_fuzzy_labels_indian_currency_and_ocr_number_artefacts() -> None:
    """Verify fuzzy labels, Indian digit grouping, Rs./INR/₹, and stray number artefacts."""
    ocr_text = """
    TAX INVOICE
    Supplier (Billed From):
    Navdurga Brass Fittings
    GSTlN: 24AABCN1234F1Z2

    Bill To:
    Navrang Textiles Pvt Ltd
    GSTIN: 24AABCT1234F1ZW

    lnvoice No: NBF/26-27/0091
    Dated: 14.08.26
    Place of Supply: Gujarat (24)

    Taxab1e Total: ₹ 1,23, 456.00
    CGST @ 9%: Rs. 11,111.04,
    SGST @ 9%: Rs. 11,111.04
    Round Off: INR -0.08
    Grand Tota1: INR 1,45,678.00
    """
    extractor = RuleExtractor()
    res = extractor.extract(
        ocr_text,
        hints=ExtractionHints(
            client_gstin="24AABCT1234F1ZW",
            ocr_confidence=Decimal("82.00"),
        ),
    )

    assert res.invoice_number == "NBF/26-27/0091"
    assert res.invoice_date == date(2026, 8, 14)
    assert res.taxable_value == Decimal("123456.00")
    assert res.cgst == Decimal("11111.04")
    assert res.sgst == Decimal("11111.04")
    assert res.round_off == Decimal("-0.08")
    assert res.total_amount == Decimal("145678.00")
    # Fuzzy label + 82% OCR yields < 0.80 confidence on total_amount
    assert isinstance(res.field_confidence["total_amount"], Decimal)
    assert res.field_confidence["total_amount"] < Decimal("0.80")
    # Unparseable OCR lines keep header totals and mark lines confidence 0
    assert res.lines == []
    assert res.field_confidence["lines"] == Decimal("0.00")


def test_positional_gstin_cleanup_records_correction_and_never_fixes_checksum() -> None:
    """Verify positional GSTIN OCR cleanup never modifies pos 15 checksum."""
    # Construct a GSTIN with a WRONG checksum, then inject OCR errors at positions 1, 3, 8, 12, 14
    clean_14 = "24AABCT1234O1Z"
    real_check = compute_checksum(clean_14)
    wrong_check = "X" if real_check != "X" else "Y"
    # OCR-damaged: pos 1 '2'->'2', pos 2 '4'->'4', pos 3 'A', pos 8 '1'->'I',
    # pos 12 'O'->'0' (10th PAN char!), pos 14 'Z'->'2', pos 15 kept as wrong_check!
    damaged_gstin = f"24AABCTI234012{wrong_check}"
    # Also test pos 1 O->0 and pos 4 0->O
    clean_14_b = "07AOBCS4321D1Z"
    real_check_b = compute_checksum(clean_14_b)
    wrong_check_b = "Q" if real_check_b != "Q" else "R"
    damaged_b = f"O7A0BC54321D12{wrong_check_b}"
    # Expected cleaned: pos 1 O->0, pos 4 0->O, pos 7 5->S, pos 14 2->Z, pos 15 untouched!
    expected_cleaned_b = f"07AOBCS4321D1Z{wrong_check_b}"

    for damaged, expected in (
        (damaged_gstin, f"24AABCT1234O1Z{wrong_check}"),
        (damaged_b, expected_cleaned_b),
    ):
        text = (
            f"Supplier GSTIN: {damaged}\n"
            "Buyer GSTIN: 24AABCT1234F1ZW\n"
            "Invoice No: INV-1\n"
            "Invoice Date: 10/05/2026\n"
            "Taxable Total: 100.00\n"
            "Grand Total: 100.00\n"
        )
        res = RuleExtractor().extract(
            text,
            hints=ExtractionHints(
                client_gstin="24AABCT1234F1ZW",
                ocr_confidence=Decimal("80.00"),
            ),
        )
        assert res.supplier_gstin == expected
        assert not is_valid_checksum(res.supplier_gstin)

        entry = res.field_confidence["supplier_gstin"]
        assert isinstance(entry, FieldConfidenceEntry)
        assert entry.value == expected
        assert entry.ocr_corrected_from == damaged
        assert entry.confidence < Decimal("0.80")


def test_expanded_date_formats() -> None:
    """Verify dd-mm-yyyy, dd/mm/yyyy, dd.mm.yyyy, dd-Mon-yyyy, and 2-digit year parsing."""
    samples = [
        ("15-04-2026", date(2026, 4, 15)),
        ("15/04/2026", date(2026, 4, 15)),
        ("15.04.2026", date(2026, 4, 15)),
        ("15-Apr-2026", date(2026, 4, 15)),
        ("15-04-26", date(2026, 4, 15)),
        ("15/04/26", date(2026, 4, 15)),
        ("15.04.26", date(2026, 4, 15)),
        ("15-Apr-26", date(2026, 4, 15)),
    ]
    extractor = RuleExtractor()
    for raw_date, expected_date in samples:
        text = (
            "Supplier GSTIN: 27AAACM3025E1ZZ\n"
            "Invoice No: INV-99\n"
            f"Invoice Date: {raw_date}\n"
            "Taxable Total: 100.00\n"
            "Grand Total: 100.00\n"
        )
        res = extractor.extract(text)
        assert res.invoice_date == expected_date


def test_ocr_line_items_parsed_by_numeric_column_pattern() -> None:
    """Verify OCR text lines with numeric column patterns parse into InvoiceLineExtraction."""
    ocr_text = """
    Supplier GSTIN: 27AAACM3025E1ZZ
    Buyer GSTIN: 24AABCT1234F1ZW
    Invoice No: GT-501
    Invoice Date: 12-06-2026
    Place of Supply: Gujarat (24)
    # Description HSN/SAC Qty Unit Rate Taxable GST% CGST SGST IGST Amount
    1 CNC Machined Flange 7307 4.000 NOS 500.00 2000.00 18.00 0.00 0.00 360.00 2360.00
    2 Copper Busbar 7407 2.000 KG 1000.00 2000.00 18.00 0.00 0.00 360.00 2360.00
    Taxable Total: 4000.00
    IGST: 720.00
    Grand Total: 4720.00
    """
    res = RuleExtractor().extract(
        ocr_text,
        hints=ExtractionHints(client_gstin="24AABCT1234F1ZW", ocr_confidence=Decimal("88.00")),
    )
    assert len(res.lines) == 2
    assert res.lines[0].hsn_sac == "7307"
    assert res.lines[0].amount == Decimal("2360.00")
    assert isinstance(res.field_confidence["lines"], Decimal)
    assert res.field_confidence["lines"] > Decimal("0.00")
