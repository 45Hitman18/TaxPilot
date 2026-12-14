"""Comprehensive unit and pipeline tests for the GST validation rule engine."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.db import Base, create_app_engine
from app.extraction import process_document
from app.gst.gstin import compute_checksum, corrupt_checksum, generate_fake_gstin
from app.models import (
    Client,
    Document,
    DocumentSource,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceLine,
    ValidationResult,
    ValidationSeverity,
)
from app.validation import (
    RULE_REGISTRY,
    ValidationContext,
    run_validation,
    should_route_to_review,
)
from scripts.gen_rules_doc import render_validation_rules_markdown

_CLIENT_GSTIN = "24AABCT1234F1ZW"
_INTRA_SUPPLIER_GSTIN = "24HXXHN3448CYZL"
_INTER_SUPPLIER_GSTIN = "27AAACM3025E1ZZ"


def _make_context(**overrides: object) -> ValidationContext:
    """Create a default ValidationContext for FY 2026-27."""
    defaults: dict[str, object] = {
        "client_gstin": _CLIENT_GSTIN,
        "client_state_code": "24",
        "financial_year_start": date(2026, 4, 1),
        "financial_year_end": date(2027, 3, 31),
        "today": date(2026, 12, 11),
    }
    defaults.update(overrides)
    return ValidationContext(**defaults)  # type: ignore[arg-type]


def _make_clean_invoice(*, intra: bool = True, **overrides: object) -> Invoice:
    """Create an in-memory clean Invoice + InvoiceLine that passes all 23 rules."""
    sup_gstin = _INTRA_SUPPLIER_GSTIN if intra else _INTER_SUPPLIER_GSTIN
    sup_state = "24" if intra else "27"
    cgst = Decimal("90.00") if intra else Decimal("0.00")
    sgst = Decimal("90.00") if intra else Decimal("0.00")
    igst = Decimal("0.00") if intra else Decimal("180.00")

    inv = Invoice(
        id=1,
        document_id=1,
        client_id=1,
        financial_year_id=1,
        supplier_name="Clean Supplier Pvt Ltd",
        supplier_gstin=sup_gstin,
        supplier_state_code=sup_state,
        buyer_name="Navrang Textiles Pvt Ltd",
        buyer_gstin=_CLIENT_GSTIN,
        invoice_number="INV/26-27/001",
        invoice_number_normalized="INV2627001",
        invoice_date=date(2026, 6, 15),
        place_of_supply_code="24",
        reverse_charge=False,
        taxable_value=Decimal("1000.00"),
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        cess=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total_amount=Decimal("1180.00"),
        extraction_method=ExtractionMethod.TEXT,
        extractor=ExtractorProvider.RULE,
        field_confidence={
            "supplier_gstin": "0.95",
            "invoice_number": "0.95",
            "invoice_date": "0.95",
            "place_of_supply_code": "0.95",
            "taxable_value": "0.95",
            "total_amount": "0.95",
        },
        lines=[
            InvoiceLine(
                line_no=1,
                description="Steel Flange",
                hsn_sac="7307",
                quantity=Decimal("2.000"),
                unit="NOS",
                rate=Decimal("500.00"),
                taxable_value=Decimal("1000.00"),
                gst_rate=Decimal("18.00"),
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                amount=Decimal("1180.00"),
            )
        ],
    )
    for k, v in overrides.items():
        setattr(inv, k, v)
    return inv


def _codes(results: list[ValidationResult]) -> set[str]:
    """Return set of rule_code values from ValidationResult rows."""
    return {r.rule_code for r in results}


def test_clean_intra_and_inter_state_invoices_pass_all_rules() -> None:
    """Verify clean intra-state and inter-state invoices produce zero findings."""
    ctx = _make_context()
    assert run_validation(_make_clean_invoice(intra=True), ctx) == []
    assert run_validation(_make_clean_invoice(intra=False), ctx) == []


def test_required_field_missing_rule() -> None:
    """Verify REQUIRED_FIELD_MISSING flags missing supplier_gstin, invoice_number, date, totals."""
    ctx = _make_context()
    inv = _make_clean_invoice(
        supplier_gstin=None,
        invoice_number="UNKNOWN",
        invoice_date=None,
        taxable_value=Decimal("0.00"),
        total_amount=Decimal("0.00"),
    )
    results = run_validation(inv, ctx)
    missing_fields = {r.field for r in results if r.rule_code == "REQUIRED_FIELD_MISSING"}
    assert missing_fields == {"supplier_gstin", "invoice_number", "invoice_date", "total_amount"}


def test_supplier_and_buyer_gstin_rules() -> None:
    """Verify format, checksum, unknown state, and buyer-not-client GSTIN rules."""
    ctx = _make_context()

    # SUPPLIER_GSTIN_FORMAT
    res_fmt = run_validation(_make_clean_invoice(supplier_gstin="24BAD"), ctx)
    assert "SUPPLIER_GSTIN_FORMAT" in _codes(res_fmt)

    # SUPPLIER_GSTIN_CHECKSUM
    bad_sup = corrupt_checksum(_INTRA_SUPPLIER_GSTIN)
    res_chk = run_validation(_make_clean_invoice(supplier_gstin=bad_sup), ctx)
    assert "SUPPLIER_GSTIN_CHECKSUM" in _codes(res_chk)

    # SUPPLIER_GSTIN_STATE_UNKNOWN (state code 25 does not exist)
    unknown_state_gstin = generate_fake_gstin("24").replace("24", "25", 1)
    res_state = run_validation(_make_clean_invoice(supplier_gstin=unknown_state_gstin), ctx)
    assert "SUPPLIER_GSTIN_STATE_UNKNOWN" in _codes(res_state)

    # BUYER_GSTIN_FORMAT
    res_bfmt = run_validation(_make_clean_invoice(buyer_gstin="24SHORT"), ctx)
    assert "BUYER_GSTIN_FORMAT" in _codes(res_bfmt)

    # BUYER_GSTIN_CHECKSUM
    bad_buyer = corrupt_checksum(_CLIENT_GSTIN)
    res_bchk = run_validation(_make_clean_invoice(buyer_gstin=bad_buyer), ctx)
    assert "BUYER_GSTIN_CHECKSUM" in _codes(res_bchk)

    # BUYER_NOT_CLIENT (warning only)
    other_valid_buyer = "24HXXHN3448CYZL"
    res_not_client = run_validation(_make_clean_invoice(buyer_gstin=other_valid_buyer), ctx)
    bnc = [r for r in res_not_client if r.rule_code == "BUYER_NOT_CLIENT"]
    assert len(bnc) == 1
    assert bnc[0].severity == ValidationSeverity.WARNING


def test_pos_and_tax_type_mismatch_intra_and_inter_state() -> None:
    """Verify POS_INVALID, POS_STATE_MISMATCH, and intra/inter-state TAX_TYPE_MISMATCH."""
    ctx = _make_context()

    # POS_INVALID
    res_pos_inv = run_validation(_make_clean_invoice(place_of_supply_code="99"), ctx)
    assert "POS_INVALID" in _codes(res_pos_inv)

    # POS_STATE_MISMATCH (warning when valid POS != buyer state 24)
    res_pos_mis = run_validation(
        _make_clean_invoice(intra=False, place_of_supply_code="27"),
        ctx,
    )
    pos_warns = [r for r in res_pos_mis if r.rule_code == "POS_STATE_MISMATCH"]
    assert len(pos_warns) == 1
    assert pos_warns[0].severity == ValidationSeverity.WARNING

    # TAX_TYPE_MISMATCH intra-state: supplier 24, POS 24, but IGST charged
    intra_wrong_inv = _make_clean_invoice(
        intra=True,
        cgst=Decimal("0.00"),
        sgst=Decimal("0.00"),
        igst=Decimal("180.00"),
    )
    intra_wrong_inv.lines[0].cgst = Decimal("0.00")
    intra_wrong_inv.lines[0].sgst = Decimal("0.00")
    intra_wrong_inv.lines[0].igst = Decimal("180.00")
    res_intra = run_validation(intra_wrong_inv, ctx)
    ttm_intra = [r for r in res_intra if r.rule_code == "TAX_TYPE_MISMATCH"]
    assert len(ttm_intra) == 1
    assert "intra-state" in ttm_intra[0].message.lower()

    # TAX_TYPE_MISMATCH inter-state: supplier 27, POS 24, but CGST+SGST charged
    inter_wrong_inv = _make_clean_invoice(
        intra=False,
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
    )
    inter_wrong_inv.lines[0].cgst = Decimal("90.00")
    inter_wrong_inv.lines[0].sgst = Decimal("90.00")
    inter_wrong_inv.lines[0].igst = Decimal("0.00")
    res_inter = run_validation(inter_wrong_inv, ctx)
    ttm_inter = [r for r in res_inter if r.rule_code == "TAX_TYPE_MISMATCH"]
    assert len(ttm_inter) == 1
    assert "inter-state" in ttm_inter[0].message.lower()


def test_cgst_sgst_unequal_and_rate_not_allowed() -> None:
    """Verify CGST_SGST_UNEQUAL and RATE_NOT_ALLOWED rules."""
    ctx = _make_context()

    unequal = _make_clean_invoice(intra=True, cgst=Decimal("95.00"), sgst=Decimal("85.00"))
    unequal.lines[0].cgst = Decimal("95.00")
    unequal.lines[0].sgst = Decimal("85.00")
    assert "CGST_SGST_UNEQUAL" in _codes(run_validation(unequal, ctx))

    bad_rate = _make_clean_invoice(intra=False)
    bad_rate.lines[0].gst_rate = Decimal("14.00")
    assert "RATE_NOT_ALLOWED" in _codes(run_validation(bad_rate, ctx))


def test_tolerance_edges_099_passes_and_101_fails() -> None:
    """Verify Rs 0.99 passes and Rs 1.01 fails across all tolerance-based arithmetic rules."""
    ctx = _make_context(line_tolerance=Decimal("1.00"), invoice_tolerance=Decimal("1.00"))

    # 1. LINE_AMOUNT_WRONG + TAXABLE_TOTAL_WRONG isolated via line.taxable_value & header adjustment
    for delta, should_fail in ((Decimal("0.99"), False), (Decimal("1.01"), True)):
        inv = _make_clean_invoice(intra=False)
        inv.lines[0].taxable_value = Decimal("1000.00") + delta
        # Keep header taxable matching line so only LINE_AMOUNT_WRONG is tested
        inv.taxable_value = Decimal("1000.00") + delta
        inv.total_amount = Decimal("1180.00") + delta
        codes = _codes(run_validation(inv, ctx))
        assert ("LINE_AMOUNT_WRONG" in codes) is should_fail

    # 2. LINE_TAX_WRONG
    for delta, should_fail in ((Decimal("0.99"), False), (Decimal("1.01"), True)):
        inv = _make_clean_invoice(intra=False)
        inv.lines[0].igst = Decimal("180.00") + delta
        inv.igst = Decimal("180.00") + delta
        inv.total_amount = Decimal("1180.00") + delta
        codes = _codes(run_validation(inv, ctx))
        assert ("LINE_TAX_WRONG" in codes) is should_fail

    # 3. TAXABLE_TOTAL_WRONG
    for delta, should_fail in ((Decimal("0.99"), False), (Decimal("1.01"), True)):
        inv = _make_clean_invoice(intra=False)
        inv.taxable_value = Decimal("1000.00") + delta
        inv.total_amount = Decimal("1180.00") + delta
        codes = _codes(run_validation(inv, ctx))
        assert ("TAXABLE_TOTAL_WRONG" in codes) is should_fail

    # 4. TAX_TOTAL_WRONG
    for delta, should_fail in ((Decimal("0.99"), False), (Decimal("1.01"), True)):
        inv = _make_clean_invoice(intra=False)
        inv.igst = Decimal("180.00") + delta
        inv.total_amount = Decimal("1180.00") + delta
        codes = _codes(run_validation(inv, ctx))
        assert ("TAX_TOTAL_WRONG" in codes) is should_fail

    # 5. GRAND_TOTAL_WRONG
    for delta, should_fail in ((Decimal("0.99"), False), (Decimal("1.01"), True)):
        inv = _make_clean_invoice(intra=False)
        inv.total_amount = Decimal("1180.00") + delta
        codes = _codes(run_validation(inv, ctx))
        assert ("GRAND_TOTAL_WRONG" in codes) is should_fail


def test_round_off_invoice_number_dates_and_low_confidence() -> None:
    """Verify ROUND_OFF_EXCESSIVE, INVOICE_NUMBER_INVALID, DATE_* and LOW_CONFIDENCE."""
    ctx = _make_context()

    # ROUND_OFF_EXCESSIVE
    ro_inv = _make_clean_invoice(
        round_off=Decimal("0.75"),
        total_amount=Decimal("1180.75"),
    )
    assert "ROUND_OFF_EXCESSIVE" in _codes(run_validation(ro_inv, ctx))

    # INVOICE_NUMBER_INVALID (space or >16 chars)
    assert "INVOICE_NUMBER_INVALID" in _codes(
        run_validation(_make_clean_invoice(invoice_number="INV 2026 001"), ctx)
    )
    assert "INVOICE_NUMBER_INVALID" in _codes(
        run_validation(_make_clean_invoice(invoice_number="INV/2026-27/000001"), ctx)
    )

    # DATE_OUTSIDE_FY
    assert "DATE_OUTSIDE_FY" in _codes(
        run_validation(_make_clean_invoice(invoice_date=date(2026, 3, 31)), ctx)
    )

    # DATE_IN_FUTURE
    assert "DATE_IN_FUTURE" in _codes(
        run_validation(_make_clean_invoice(invoice_date=date(2027, 1, 15)), ctx)
    )

    # LOW_CONFIDENCE (warning)
    low_inv = _make_clean_invoice(
        field_confidence={"supplier_gstin": {"confidence": "0.65", "ocr_corrected_from": "O"}}
    )
    res_low = run_validation(low_inv, ctx)
    low_items = [r for r in res_low if r.rule_code == "LOW_CONFIDENCE"]
    assert len(low_items) == 1
    assert low_items[0].severity == ValidationSeverity.WARNING
    assert should_route_to_review(res_low) is True


def test_missing_lines_skips_line_rules_and_emits_lines_not_extracted_warning() -> None:
    """Verify empty/unreliable lines emit LINES_NOT_EXTRACTED warning without false errors."""
    ctx = _make_context()
    no_lines_inv = _make_clean_invoice(lines=[])
    results = run_validation(no_lines_inv, ctx)

    codes = _codes(results)
    assert codes == {"LINES_NOT_EXTRACTED"}
    assert results[0].severity == ValidationSeverity.WARNING
    # LINES_NOT_EXTRACTED alone does not block extracted status
    assert should_route_to_review(results) is False


def test_pipeline_validation_persistence_reruns_and_routing(tmp_path: Path) -> None:
    """Verify process_document persists validation_results, replaces old runs, and routes status."""
    db_path = tmp_path / "val_pipeline.db"
    engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    from app.samples.models import SyntheticBuyer, SyntheticInvoiceSpec, SyntheticSupplier
    from app.samples.pdf_renderer import render_invoice_pdf
    from app.samples.words import amount_in_words

    buyer = SyntheticBuyer(
        slug="navrang",
        name="Navrang Textiles Pvt Ltd",
        gstin=_CLIENT_GSTIN,
        state_code="24",
        address="Ahmedabad",
    )
    supplier = SyntheticSupplier(
        name="Vendor",
        gstin=corrupt_checksum(_INTRA_SUPPLIER_GSTIN),  # invalid checksum!
        state_code="24",
        address="Surat",
    )
    spec = SyntheticInvoiceSpec(
        buyer=buyer,
        supplier=supplier,
        supplier_gstin=supplier.gstin,
        invoice_number="VAL/001",
        invoice_date=date(2026, 6, 15),
        place_of_supply_code="24",
        place_of_supply_name="Gujarat",
        reverse_charge=False,
        taxable_value=Decimal("1000.00"),
        cgst=Decimal("90.00"),
        sgst=Decimal("90.00"),
        igst=Decimal("0.00"),
        cess=Decimal("0.00"),
        round_off=Decimal("0.00"),
        total_amount=Decimal("1180.00"),
        amount_in_words=amount_in_words(Decimal("1180.00")),
        lines=[],
        template="classic_boxed",
        file_name="bad_checksum.pdf",
    )
    pdf_path = tmp_path / "bad_checksum.pdf"
    render_invoice_pdf(spec, pdf_path)

    try:
        with SessionFactory() as db:
            client = Client(name=buyer.name, gstin=buyer.gstin, state_code="24")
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
            doc = Document(
                client_id=client.id,
                original_filename="bad_checksum.pdf",
                stored_path=str(pdf_path),
                sha256="d" * 64,
                mime_type="application/pdf",
                size_bytes=pdf_path.stat().st_size,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.UPLOADED,
            )
            db.add(doc)
            db.commit()
            doc_id = doc.id

        # Run 1 -> routed to needs_review because of SUPPLIER_GSTIN_CHECKSUM
        res1 = process_document(doc_id, session_factory=SessionFactory)
        assert res1 is not None and res1.status == DocumentStatus.NEEDS_REVIEW

        with SessionFactory() as db:
            rows1 = db.scalars(select(ValidationResult)).all()
            assert "SUPPLIER_GSTIN_CHECKSUM" in {r.rule_code for r in rows1}
            run_id_1 = rows1[0].run_id

        # Run 2 (reprocess) -> replaces old validation_results with a new run_id
        res2 = process_document(doc_id, session_factory=SessionFactory)
        assert res2 is not None and res2.status == DocumentStatus.NEEDS_REVIEW
        with SessionFactory() as db:
            rows2 = db.scalars(select(ValidationResult)).all()
            assert len({r.run_id for r in rows2}) == 1
            assert rows2[0].run_id != run_id_1
    finally:
        engine.dispose()


def test_rules_doc_is_up_to_date() -> None:
    """Verify docs/VALIDATION_RULES.md matches the live RULE_REGISTRY output."""
    doc_path = Path(__file__).resolve().parent.parent / "docs" / "VALIDATION_RULES.md"
    assert doc_path.exists()
    assert len(RULE_REGISTRY) == 27
    assert doc_path.read_text(encoding="utf-8") == render_validation_rules_markdown()


def _build_rule_case(rule_code: str, *, mode: str) -> tuple[Invoice, ValidationContext]:
    """Build pass/fail/boundary Invoice + ValidationContext for non-duplicate rules."""
    inv = _make_clean_invoice()
    ctx = _make_context()

    if rule_code == "REQUIRED_FIELD_MISSING":
        if mode == "fail":
            inv.invoice_number = None
    elif rule_code == "SUPPLIER_GSTIN_FORMAT":
        if mode == "fail":
            inv.supplier_gstin = "INVALIDGSTIN"
    elif rule_code == "SUPPLIER_GSTIN_CHECKSUM":
        if mode == "fail":
            inv.supplier_gstin = corrupt_checksum(_INTRA_SUPPLIER_GSTIN)
    elif rule_code == "SUPPLIER_GSTIN_STATE_UNKNOWN":
        if mode == "fail":
            body = "99" + _INTRA_SUPPLIER_GSTIN[2:14]
            inv.supplier_gstin = body + compute_checksum(body)
    elif rule_code == "BUYER_GSTIN_FORMAT":
        if mode == "fail":
            inv.buyer_gstin = "BADFORMAT"
    elif rule_code == "BUYER_GSTIN_CHECKSUM":
        if mode == "fail":
            inv.buyer_gstin = corrupt_checksum(_CLIENT_GSTIN)
    elif rule_code == "BUYER_NOT_CLIENT":
        if mode == "fail":
            inv.buyer_gstin = generate_fake_gstin("24")
    elif rule_code == "POS_INVALID":
        if mode == "fail":
            inv.place_of_supply_code = "99"
    elif rule_code == "POS_STATE_MISMATCH":
        if mode == "fail":
            inv.place_of_supply_code = "27"
    elif rule_code == "TAX_TYPE_MISMATCH":
        if mode == "fail":
            inv.cgst = Decimal("0.00")
            inv.sgst = Decimal("0.00")
            inv.igst = Decimal("180.00")
    elif rule_code == "CGST_SGST_UNEQUAL":
        if mode == "fail":
            inv.cgst = Decimal("95.00")
            inv.sgst = Decimal("85.00")
    elif rule_code == "RATE_NOT_ALLOWED":
        if mode == "fail":
            inv.lines[0].gst_rate = Decimal("14.00")
    elif rule_code == "LINE_AMOUNT_WRONG":
        if mode == "fail":
            inv.lines[0].taxable_value = Decimal("1001.01")
        elif mode == "boundary":
            inv.lines[0].taxable_value = Decimal("1000.99")
            inv.taxable_value = Decimal("1000.99")
            inv.total_amount = Decimal("1180.99")
    elif rule_code == "LINE_TAX_WRONG":
        if mode == "fail":
            inv.lines[0].cgst = Decimal("91.01")
        elif mode == "boundary":
            inv.lines[0].cgst = Decimal("90.99")
            inv.cgst = Decimal("90.99")
            inv.total_amount = Decimal("1180.99")
    elif rule_code == "TAXABLE_TOTAL_WRONG":
        if mode == "fail":
            inv.taxable_value = Decimal("1001.01")
        elif mode == "boundary":
            inv.taxable_value = Decimal("1000.99")
            inv.total_amount = Decimal("1180.99")
    elif rule_code == "TAX_TOTAL_WRONG":
        if mode == "fail":
            inv.cgst = Decimal("91.01")
            inv.sgst = Decimal("91.01")
        elif mode == "boundary":
            inv.cgst = Decimal("90.99")
            inv.sgst = Decimal("90.99")
            inv.total_amount = Decimal("1181.98")
    elif rule_code == "GRAND_TOTAL_WRONG":
        if mode == "fail":
            inv.total_amount = Decimal("1181.01")
        elif mode == "boundary":
            inv.total_amount = Decimal("1180.99")
    elif rule_code == "ROUND_OFF_EXCESSIVE":
        if mode == "fail":
            inv.round_off = Decimal("0.51")
            inv.total_amount = Decimal("1180.51")
        elif mode == "boundary":
            inv.round_off = Decimal("0.50")
            inv.total_amount = Decimal("1180.50")
    elif rule_code == "INVOICE_NUMBER_INVALID":
        if mode == "fail":
            inv.invoice_number = "INV-2026-TOO-LONG-17"
        elif mode == "boundary":
            inv.invoice_number = "INV/26-27/001234"  # exactly 16 chars
    elif rule_code == "DATE_OUTSIDE_FY":
        if mode == "fail":
            inv.invoice_date = date(2026, 3, 31)
        elif mode == "boundary":
            inv.invoice_date = date(2026, 4, 1)
    elif rule_code == "DATE_IN_FUTURE":
        if mode == "fail":
            inv.invoice_date = ctx.today + timedelta(days=1)
        elif mode == "boundary":
            inv.invoice_date = ctx.today
    elif rule_code == "LOW_CONFIDENCE":
        if mode == "fail":
            inv.field_confidence = {"invoice_number": 0.79}
        elif mode == "boundary":
            inv.field_confidence = {"invoice_number": 0.80}
    elif rule_code == "LINES_NOT_EXTRACTED":
        if mode == "fail":
            inv.lines = []
            inv.field_confidence = {"lines": 0.0}
    elif rule_code == "TOTAL_WORDS_MISMATCH":
        if mode == "fail":
            inv.raw_text = "Total Amount in Words: INR Five Thousand Only"

    return inv, ctx


_NON_DUPLICATE_RULES: tuple[str, ...] = (
    "REQUIRED_FIELD_MISSING",
    "SUPPLIER_GSTIN_FORMAT",
    "SUPPLIER_GSTIN_CHECKSUM",
    "SUPPLIER_GSTIN_STATE_UNKNOWN",
    "BUYER_GSTIN_FORMAT",
    "BUYER_GSTIN_CHECKSUM",
    "BUYER_NOT_CLIENT",
    "POS_INVALID",
    "POS_STATE_MISMATCH",
    "TAX_TYPE_MISMATCH",
    "CGST_SGST_UNEQUAL",
    "RATE_NOT_ALLOWED",
    "LINE_AMOUNT_WRONG",
    "LINE_TAX_WRONG",
    "TAXABLE_TOTAL_WRONG",
    "TAX_TOTAL_WRONG",
    "GRAND_TOTAL_WRONG",
    "ROUND_OFF_EXCESSIVE",
    "INVOICE_NUMBER_INVALID",
    "DATE_OUTSIDE_FY",
    "DATE_IN_FUTURE",
    "LOW_CONFIDENCE",
    "LINES_NOT_EXTRACTED",
    "TOTAL_WORDS_MISMATCH",
)

_DUPLICATE_RULES: tuple[str, ...] = (
    "DUPLICATE_INVOICE",
    "DUPLICATE_FILE",
    "POSSIBLE_DUPLICATE",
)


@pytest.mark.parametrize("rule_code", _NON_DUPLICATE_RULES)
def test_rule_pass_fail_and_boundary(rule_code: str) -> None:
    """Every non-duplicate rule must pass on clean, fail on violation, and respect boundaries."""
    pass_inv, pass_ctx = _build_rule_case(rule_code, mode="pass")
    pass_codes = {r.rule_code for r in run_validation(pass_inv, pass_ctx)}
    assert rule_code not in pass_codes

    fail_inv, fail_ctx = _build_rule_case(rule_code, mode="fail")
    fail_codes = {r.rule_code for r in run_validation(fail_inv, fail_ctx)}
    assert rule_code in fail_codes

    bnd_inv, bnd_ctx = _build_rule_case(rule_code, mode="boundary")
    bnd_codes = {r.rule_code for r in run_validation(bnd_inv, bnd_ctx)}
    assert rule_code not in bnd_codes


@pytest.mark.parametrize("rule_code", _DUPLICATE_RULES)
def test_duplicate_rules_registered_and_covered(rule_code: str, tmp_path: Path) -> None:
    """Every duplicate rule must pass on unique invoices and fire on duplicate scenarios."""
    from app.validation.duplicates import (
        check_duplicate_file,
        check_duplicate_invoice,
        check_possible_duplicate,
    )

    db_path = tmp_path / f"{rule_code.lower()}.db"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    try:
        with SessionFactory() as db:
            client = Client(name="Dup Buyer", gstin=_CLIENT_GSTIN, state_code="24")
            db.add(client)
            db.flush()
            fy = FinancialYear(
                client_id=client.id,
                label="2026-27",
                start_date=date(2026, 4, 1),
                end_date=date(2027, 3, 31),
            )
            db.add(fy)
            db.flush()

            doc1 = Document(
                client_id=client.id,
                financial_year_id=fy.id,
                original_filename="d1.pdf",
                stored_path=str(tmp_path / "d1.pdf"),
                sha256="1" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.EXTRACTED,
                created_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            )
            doc2 = Document(
                client_id=client.id,
                financial_year_id=fy.id,
                original_filename="d2.pdf",
                stored_path=str(tmp_path / "d2.pdf"),
                sha256="1" * 64 if rule_code == "DUPLICATE_FILE" else "2" * 64,
                mime_type="application/pdf",
                size_bytes=100,
                source=DocumentSource.UPLOAD,
                status=DocumentStatus.EXTRACTED,
                created_at=datetime(2026, 6, 1, 10, 5, tzinfo=UTC),
            )
            db.add_all([doc1, doc2])
            db.flush()

            inv1 = Invoice(
                document_id=doc1.id,
                client_id=client.id,
                financial_year_id=fy.id,
                supplier_name="Supp",
                supplier_gstin=_INTRA_SUPPLIER_GSTIN,
                supplier_state_code="24",
                buyer_name=client.name,
                buyer_gstin=client.gstin,
                invoice_number="INV-001",
                invoice_number_normalized="INV001",
                invoice_date=date(2026, 6, 1),
                place_of_supply_code="24",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("90.00"),
                sgst=Decimal("90.00"),
                igst=Decimal("0.00"),
                cess=Decimal("0.00"),
                round_off=Decimal("0.00"),
                total_amount=Decimal("1180.00"),
                extraction_method=ExtractionMethod.TEXT,
                extractor=ExtractorProvider.RULE,
                field_confidence={},
            )
            inv2_num = "INV-002" if rule_code == "POSSIBLE_DUPLICATE" else "INV/001"
            inv2_norm = "INV002" if rule_code == "POSSIBLE_DUPLICATE" else "INV001"
            inv2 = Invoice(
                document_id=doc2.id,
                client_id=client.id,
                financial_year_id=fy.id,
                supplier_name="Supp",
                supplier_gstin=_INTRA_SUPPLIER_GSTIN,
                supplier_state_code="24",
                buyer_name=client.name,
                buyer_gstin=client.gstin,
                invoice_number=inv2_num,
                invoice_number_normalized=inv2_norm,
                invoice_date=date(2026, 6, 1),
                place_of_supply_code="24",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("90.00"),
                sgst=Decimal("90.00"),
                igst=Decimal("0.00"),
                cess=Decimal("0.00"),
                round_off=Decimal("0.00"),
                total_amount=Decimal("1180.00"),
                extraction_method=ExtractionMethod.TEXT,
                extractor=ExtractorProvider.RULE,
                field_confidence={},
            )
            db.add_all([inv1, inv2])
            db.flush()

            checker = {
                "DUPLICATE_INVOICE": check_duplicate_invoice,
                "DUPLICATE_FILE": check_duplicate_file,
                "POSSIBLE_DUPLICATE": check_possible_duplicate,
            }[rule_code]
            ctx = _make_context(db=db)
            assert checker(inv1, ctx) == []
            findings = checker(inv2, ctx)
            assert any(f.rule_code == rule_code for f in findings)
    finally:
        engine.dispose()


def test_every_registered_rule_is_covered_by_validation_tests() -> None:
    """Meta-test: fail if any rule in RULE_REGISTRY lacks pass/fail/boundary test coverage."""
    covered = set(_NON_DUPLICATE_RULES) | set(_DUPLICATE_RULES)
    missing = sorted(set(RULE_REGISTRY.keys()) - covered)
    assert not missing, f"Registered rules missing from validation test suite: {missing}"
