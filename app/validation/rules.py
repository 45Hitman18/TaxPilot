"""Registered GST purchase-invoice validation rules."""

import re
from decimal import Decimal

from app.gst.gstin import (
    compute_checksum,
    is_valid_checksum,
    is_valid_format,
    validate_gstin,
)
from app.gst.money import is_valid_round_off, parse_amount_in_words, to_money
from app.gst.rates import is_allowed_gst_rate
from app.gst.state_codes import is_valid_state_code, state_name_of
from app.models import Invoice, ValidationSeverity
from app.validation.registry import ValidationContext, ValidationFinding, register_rule

_INVOICE_NUMBER_RE = re.compile(r"^[A-Za-z0-9\-/]+$")
_KEY_CONFIDENCE_FIELDS = (
    "supplier_name",
    "supplier_gstin",
    "invoice_number",
    "invoice_date",
    "place_of_supply_code",
    "taxable_value",
    "cgst",
    "sgst",
    "igst",
    "total_amount",
)


def _fmt_inr(amount: Decimal) -> str:
    """Format a Decimal amount with ₹ currency symbol and comma grouping."""
    rounded = to_money(amount)
    sign = "-" if rounded < Decimal("0.00") else ""
    return f"{sign}₹{abs(rounded):,.2f}"


def _state_label(code: str | None) -> str:
    """Return '<code> (<State Name>)' when known, or raw code."""
    if not code:
        return "missing"
    name = state_name_of(code)
    return f"{code} ({name})" if name else code


def _has_reliable_lines(invoice: Invoice) -> bool:
    """Return True if invoice has extracted lines and lines confidence is not zero."""
    if not invoice.lines:
        return False
    if invoice.field_confidence and "lines" in invoice.field_confidence:
        raw_conf = invoice.field_confidence["lines"]
        conf_val = raw_conf.get("confidence") if isinstance(raw_conf, dict) else raw_conf
        try:
            if Decimal(str(conf_val)) <= Decimal("0.00"):
                return False
        except Exception:
            pass
    return True


def _supplier_state(invoice: Invoice) -> str | None:
    """Resolve supplier state code from explicit state field or supplier GSTIN prefix."""
    if invoice.supplier_state_code and is_valid_state_code(invoice.supplier_state_code):
        return invoice.supplier_state_code
    if invoice.supplier_gstin and len(invoice.supplier_gstin) >= 2:
        prefix = invoice.supplier_gstin[:2]
        if is_valid_state_code(prefix):
            return prefix
    return None


@register_rule(
    code="REQUIRED_FIELD_MISSING",
    severity=ValidationSeverity.ERROR,
    field="header",
    description=(
        "Checks that mandatory header fields (supplier GSTIN, invoice number, "
        "invoice date, taxable value, and total amount) are present."
    ),
    example_message=(
        "Required field 'supplier_gstin' is missing: expected a 15-character supplier GSTIN, "
        "found empty."
    ),
)
def check_required_fields(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify required header fields are populated."""
    findings: list[ValidationFinding] = []

    if not invoice.supplier_gstin or not invoice.supplier_gstin.strip():
        findings.append(
            ValidationFinding(
                rule_code="REQUIRED_FIELD_MISSING",
                severity=ValidationSeverity.ERROR,
                field="supplier_gstin",
                message=(
                    "Required field 'supplier_gstin' is missing: expected a 15-character "
                    "supplier GSTIN, found empty."
                ),
                expected="non-empty 15-character GSTIN",
                actual="empty",
            )
        )

    if (
        not invoice.invoice_number
        or not invoice.invoice_number.strip()
        or invoice.invoice_number.strip().upper() == "UNKNOWN"
    ):
        findings.append(
            ValidationFinding(
                rule_code="REQUIRED_FIELD_MISSING",
                severity=ValidationSeverity.ERROR,
                field="invoice_number",
                message=(
                    "Required field 'invoice_number' is missing: expected a printed invoice "
                    f"number, found '{invoice.invoice_number or ''}'."
                ),
                expected="non-empty invoice number",
                actual=invoice.invoice_number or "empty",
            )
        )

    if invoice.invoice_date is None:
        findings.append(
            ValidationFinding(
                rule_code="REQUIRED_FIELD_MISSING",
                severity=ValidationSeverity.ERROR,
                field="invoice_date",
                message=(
                    "Required field 'invoice_date' is missing: expected a valid date, found None."
                ),
                expected="YYYY-MM-DD date",
                actual="None",
            )
        )

    if invoice.taxable_value is None:
        findings.append(
            ValidationFinding(
                rule_code="REQUIRED_FIELD_MISSING",
                severity=ValidationSeverity.ERROR,
                field="taxable_value",
                message=(
                    "Required field 'taxable_value' is missing: expected a monetary amount, "
                    "found None."
                ),
                expected="Decimal >= 0.00",
                actual="None",
            )
        )

    if invoice.total_amount is None or (
        invoice.taxable_value == Decimal("0.00") and invoice.total_amount <= Decimal("0.00")
    ):
        findings.append(
            ValidationFinding(
                rule_code="REQUIRED_FIELD_MISSING",
                severity=ValidationSeverity.ERROR,
                field="total_amount",
                message=(
                    "Required field 'total_amount' is missing or zero: expected total amount "
                    f"> ₹0.00, found '{invoice.total_amount}'."
                ),
                expected="> ₹0.00",
                actual=str(invoice.total_amount),
            )
        )

    return findings


@register_rule(
    code="SUPPLIER_GSTIN_FORMAT",
    severity=ValidationSeverity.ERROR,
    field="supplier_gstin",
    description="Validates that supplier GSTIN matches the 15-character GSTIN format pattern.",
    example_message=(
        "Supplier GSTIN '24AABCT1234F1Z' has invalid format: expected 15 characters "
        "(^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$), found 14 characters."
    ),
)
def check_supplier_gstin_format(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate supplier GSTIN regex structure when present."""
    gstin = invoice.supplier_gstin
    if not gstin or not gstin.strip() or is_valid_format(gstin):
        return []
    problems = [p for p in validate_gstin(gstin) if "checksum" not in p.lower()]
    detail = "; ".join(problems) if problems else "Invalid GSTIN format."
    return [
        ValidationFinding(
            rule_code="SUPPLIER_GSTIN_FORMAT",
            severity=ValidationSeverity.ERROR,
            field="supplier_gstin",
            message=f"Supplier GSTIN '{gstin}' has invalid format: {detail}",
            expected="15-character uppercase GSTIN",
            actual=gstin,
        )
    ]


@register_rule(
    code="SUPPLIER_GSTIN_CHECKSUM",
    severity=ValidationSeverity.ERROR,
    field="supplier_gstin",
    description="Verifies the mod-36 check digit (15th character) of the supplier GSTIN.",
    example_message=(
        "Supplier GSTIN '24AABCT1234F1ZX' failed checksum validation: expected check digit "
        "'W', found 'X'."
    ),
)
def check_supplier_gstin_checksum(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate supplier GSTIN checksum when format is valid."""
    gstin = invoice.supplier_gstin
    if not gstin or not is_valid_format(gstin) or is_valid_checksum(gstin):
        return []
    expected_digit = compute_checksum(gstin[:14])
    return [
        ValidationFinding(
            rule_code="SUPPLIER_GSTIN_CHECKSUM",
            severity=ValidationSeverity.ERROR,
            field="supplier_gstin",
            message=(
                f"Supplier GSTIN '{gstin}' failed checksum validation: expected check digit "
                f"'{expected_digit}', found '{gstin[14]}'."
            ),
            expected=expected_digit,
            actual=gstin[14],
        )
    ]


@register_rule(
    code="SUPPLIER_GSTIN_STATE_UNKNOWN",
    severity=ValidationSeverity.ERROR,
    field="supplier_gstin",
    description="Checks that the 2-digit state prefix of the supplier GSTIN is a valid GST state.",
    example_message=(
        "Supplier GSTIN '25AABCT1234F1Z2' uses an unknown GST state code: expected a valid "
        "Indian GST state code, found '25'."
    ),
)
def check_supplier_gstin_state(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate the leading 2-digit state code of the supplier GSTIN."""
    gstin = invoice.supplier_gstin
    if not gstin or len(gstin) < 2 or not gstin[:2].isdigit():
        return []
    code = gstin[:2]
    if is_valid_state_code(code):
        return []
    return [
        ValidationFinding(
            rule_code="SUPPLIER_GSTIN_STATE_UNKNOWN",
            severity=ValidationSeverity.ERROR,
            field="supplier_gstin",
            message=(
                f"Supplier GSTIN '{gstin}' uses an unknown GST state code: expected a valid "
                f"Indian GST state code, found '{code}'."
            ),
            expected="valid 2-digit GST state code",
            actual=code,
        )
    ]


@register_rule(
    code="BUYER_GSTIN_FORMAT",
    severity=ValidationSeverity.ERROR,
    field="buyer_gstin",
    description="Validates that buyer GSTIN (when present) matches the 15-character GSTIN format.",
    example_message=(
        "Buyer GSTIN '24BAD' has invalid format: expected 15-character uppercase GSTIN."
    ),
)
def check_buyer_gstin_format(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate buyer GSTIN regex structure when present."""
    gstin = invoice.buyer_gstin
    if not gstin or not gstin.strip() or is_valid_format(gstin):
        return []
    problems = [p for p in validate_gstin(gstin) if "checksum" not in p.lower()]
    detail = "; ".join(problems) if problems else "Invalid GSTIN format."
    return [
        ValidationFinding(
            rule_code="BUYER_GSTIN_FORMAT",
            severity=ValidationSeverity.ERROR,
            field="buyer_gstin",
            message=f"Buyer GSTIN '{gstin}' has invalid format: {detail}",
            expected="15-character uppercase GSTIN",
            actual=gstin,
        )
    ]


@register_rule(
    code="BUYER_GSTIN_CHECKSUM",
    severity=ValidationSeverity.ERROR,
    field="buyer_gstin",
    description="Verifies the mod-36 check digit of the buyer GSTIN when present and format-valid.",
    example_message=(
        "Buyer GSTIN '24AABCT1234F1ZX' failed checksum validation: expected 'W', found 'X'."
    ),
)
def check_buyer_gstin_checksum(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate buyer GSTIN checksum when format is valid."""
    gstin = invoice.buyer_gstin
    if not gstin or not is_valid_format(gstin) or is_valid_checksum(gstin):
        return []
    expected_digit = compute_checksum(gstin[:14])
    return [
        ValidationFinding(
            rule_code="BUYER_GSTIN_CHECKSUM",
            severity=ValidationSeverity.ERROR,
            field="buyer_gstin",
            message=(
                f"Buyer GSTIN '{gstin}' failed checksum validation: expected check digit "
                f"'{expected_digit}', found '{gstin[14]}'."
            ),
            expected=expected_digit,
            actual=gstin[14],
        )
    ]


@register_rule(
    code="BUYER_NOT_CLIENT",
    severity=ValidationSeverity.WARNING,
    field="buyer_gstin",
    description="Warns when the extracted buyer GSTIN differs from the client's registered GSTIN.",
    example_message=(
        "Buyer GSTIN '27AAACM3025E1ZZ' does not match the client's GSTIN '24AABCT1234F1ZW'."
    ),
)
def check_buyer_not_client(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Warn if buyer GSTIN does not match the owning client's GSTIN."""
    if not invoice.buyer_gstin:
        return []
    actual = invoice.buyer_gstin.strip().upper()
    expected = ctx.client_gstin.strip().upper()
    if actual == expected:
        return []
    return [
        ValidationFinding(
            rule_code="BUYER_NOT_CLIENT",
            severity=ValidationSeverity.WARNING,
            field="buyer_gstin",
            message=(
                f"Buyer GSTIN '{actual}' does not match the client's registered GSTIN "
                f"'{expected}'."
            ),
            expected=expected,
            actual=actual,
        )
    ]


@register_rule(
    code="POS_INVALID",
    severity=ValidationSeverity.ERROR,
    field="place_of_supply_code",
    description="Checks that Place of Supply is present and corresponds to a valid GST state code.",
    example_message=(
        "Place of supply is invalid: expected a valid 2-digit GST state code, found '99'."
    ),
)
def check_pos_invalid(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate place_of_supply_code is present and known."""
    pos = invoice.place_of_supply_code
    if pos and is_valid_state_code(pos):
        return []
    return [
        ValidationFinding(
            rule_code="POS_INVALID",
            severity=ValidationSeverity.ERROR,
            field="place_of_supply_code",
            message=(
                "Place of supply is missing or invalid: expected a valid 2-digit Indian GST "
                f"state code, found '{pos or 'missing'}'."
            ),
            expected="valid 2-digit GST state code",
            actual=pos or "missing",
        )
    ]


@register_rule(
    code="POS_STATE_MISMATCH",
    severity=ValidationSeverity.WARNING,
    field="place_of_supply_code",
    description="Warns when Place of Supply state code differs from the buyer GSTIN's state code.",
    example_message=(
        "Place of supply 27 (Maharashtra) differs from buyer state code 24 (Gujarat)."
    ),
)
def check_pos_state_mismatch(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Warn if valid Place of Supply differs from the buyer's state code."""
    pos = invoice.place_of_supply_code
    if not pos or not is_valid_state_code(pos):
        return []

    buyer_state = (
        invoice.buyer_gstin[:2]
        if (
            invoice.buyer_gstin
            and len(invoice.buyer_gstin) >= 2
            and invoice.buyer_gstin[:2].isdigit()
        )
        else ctx.client_state_code
    )
    if not buyer_state or pos == buyer_state:
        return []

    return [
        ValidationFinding(
            rule_code="POS_STATE_MISMATCH",
            severity=ValidationSeverity.WARNING,
            field="place_of_supply_code",
            message=(
                f"Place of supply {_state_label(pos)} differs from buyer GSTIN state code "
                f"{_state_label(buyer_state)}."
            ),
            expected=buyer_state,
            actual=pos,
        )
    ]


@register_rule(
    code="TAX_TYPE_MISMATCH",
    severity=ValidationSeverity.ERROR,
    field="igst",
    description=(
        "Verifies CGST+SGST is charged on intra-state supplies (supplier state == POS) "
        "and IGST is charged on inter-state supplies (supplier state != POS)."
    ),
    example_message=(
        "IGST charged on an intra-state supply: supplier state 24 (Gujarat) equals place of "
        "supply 24. Expected CGST + SGST (IGST ₹0.00), found IGST ₹1,800.00."
    ),
)
def check_tax_type_mismatch(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate CGST+SGST vs IGST tax regime against supplier state and place of supply."""
    sup_state = _supplier_state(invoice)
    pos = invoice.place_of_supply_code
    if not sup_state or not pos or not is_valid_state_code(pos):
        return []

    if invoice.cgst is None and invoice.sgst is None and invoice.igst is None:
        return []

    cgst = to_money(invoice.cgst) if invoice.cgst is not None else Decimal("0.00")
    sgst = to_money(invoice.sgst) if invoice.sgst is not None else Decimal("0.00")
    igst = to_money(invoice.igst) if invoice.igst is not None else Decimal("0.00")

    if sup_state == pos:
        if igst > Decimal("0.00"):
            return [
                ValidationFinding(
                    rule_code="TAX_TYPE_MISMATCH",
                    severity=ValidationSeverity.ERROR,
                    field="igst",
                    message=(
                        f"IGST charged on an intra-state supply: supplier state "
                        f"{_state_label(sup_state)} equals place of supply {pos}. "
                        f"Expected CGST + SGST (IGST ₹0.00), found IGST {_fmt_inr(igst)}."
                    ),
                    expected="CGST + SGST only (IGST ₹0.00)",
                    actual=f"IGST {_fmt_inr(igst)}",
                )
            ]
    else:
        if cgst > Decimal("0.00") or sgst > Decimal("0.00"):
            return [
                ValidationFinding(
                    rule_code="TAX_TYPE_MISMATCH",
                    severity=ValidationSeverity.ERROR,
                    field="cgst",
                    message=(
                        f"CGST/SGST charged on an inter-state supply: supplier state "
                        f"{_state_label(sup_state)} differs from place of supply "
                        f"{_state_label(pos)}. Expected IGST only (CGST/SGST ₹0.00), "
                        f"found CGST {_fmt_inr(cgst)} and SGST {_fmt_inr(sgst)}."
                    ),
                    expected="IGST only (CGST ₹0.00, SGST ₹0.00)",
                    actual=f"CGST {_fmt_inr(cgst)}, SGST {_fmt_inr(sgst)}",
                )
            ]
    return []


@register_rule(
    code="CGST_SGST_UNEQUAL",
    severity=ValidationSeverity.ERROR,
    field="cgst",
    description="Checks that CGST equals SGST on intra-state supplies.",
    example_message=(
        "CGST and SGST must be equal: expected CGST == SGST, found CGST ₹95.00 vs SGST ₹85.00."
    ),
)
def check_cgst_sgst_unequal(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify CGST and SGST amounts match within 1 paisa rounding."""
    if invoice.cgst is None and invoice.sgst is None:
        return []
    cgst = to_money(invoice.cgst) if invoice.cgst is not None else Decimal("0.00")
    sgst = to_money(invoice.sgst) if invoice.sgst is not None else Decimal("0.00")
    if abs(cgst - sgst) <= Decimal("0.01"):
        return []
    return [
        ValidationFinding(
            rule_code="CGST_SGST_UNEQUAL",
            severity=ValidationSeverity.ERROR,
            field="cgst",
            message=(
                f"CGST and SGST do not match: expected equal CGST and SGST amounts, "
                f"found CGST {_fmt_inr(cgst)} vs SGST {_fmt_inr(sgst)}."
            ),
            expected=f"CGST == SGST ({_fmt_inr(cgst)})",
            actual=f"CGST {_fmt_inr(cgst)}, SGST {_fmt_inr(sgst)}",
        )
    ]


@register_rule(
    code="RATE_NOT_ALLOWED",
    severity=ValidationSeverity.ERROR,
    field="lines",
    description="Verifies every line item's GST rate belongs to the configured allowed GST slabs.",
    example_message=(
        "Line 1 GST rate 14.00% is not an allowed slab "
        "(expected one of 0, 0.25, 3, 5, 12, 18, 28, 40)."
    ),
)
def check_rate_not_allowed(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Check each line's gst_rate against allowed slabs (skipped if no reliable lines)."""
    if not _has_reliable_lines(invoice) or invoice.taxable_value is None:
        return []
    findings: list[ValidationFinding] = []
    allowed_str = ", ".join(str(r) for r in ctx.allowed_gst_rates)
    for line in invoice.lines:
        if not is_allowed_gst_rate(line.gst_rate, ctx.allowed_gst_rates):
            findings.append(
                ValidationFinding(
                    rule_code="RATE_NOT_ALLOWED",
                    severity=ValidationSeverity.ERROR,
                    field="lines",
                    message=(
                        f"Line {line.line_no} GST rate {line.gst_rate}% is not an allowed GST "
                        f"slab: expected one of [{allowed_str}]%, found {line.gst_rate}%."
                    ),
                    expected=f"one of {allowed_str}%",
                    actual=f"{line.gst_rate}%",
                )
            )
    return findings


@register_rule(
    code="LINE_AMOUNT_WRONG",
    severity=ValidationSeverity.ERROR,
    field="lines",
    description="Checks that quantity * rate matches line taxable_value within line tolerance.",
    example_message=(
        "Line 1 taxable amount mismatch: qty 2.000 * rate ₹500.00 = ₹1,000.00, "
        "found ₹1,050.00 (tolerance ₹1.00)."
    ),
)
def check_line_amount_wrong(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Check qty * rate == line.taxable_value within line_tolerance."""
    if not _has_reliable_lines(invoice) or invoice.taxable_value is None:
        return []
    findings: list[ValidationFinding] = []
    for line in invoice.lines:
        expected_taxable = to_money(line.quantity * line.rate)
        actual_taxable = to_money(line.taxable_value)
        if abs(expected_taxable - actual_taxable) > ctx.line_tolerance:
            findings.append(
                ValidationFinding(
                    rule_code="LINE_AMOUNT_WRONG",
                    severity=ValidationSeverity.ERROR,
                    field="lines",
                    message=(
                        f"Line {line.line_no} taxable amount mismatch: qty {line.quantity} * rate "
                        f"{_fmt_inr(line.rate)} = {_fmt_inr(expected_taxable)}, found "
                        f"{_fmt_inr(actual_taxable)} (tolerance {_fmt_inr(ctx.line_tolerance)})."
                    ),
                    expected=_fmt_inr(expected_taxable),
                    actual=_fmt_inr(actual_taxable),
                )
            )
    return findings


@register_rule(
    code="LINE_TAX_WRONG",
    severity=ValidationSeverity.ERROR,
    field="lines",
    description=(
        "Checks that line taxable_value * gst_rate% matches line tax within line tolerance."
    ),
    example_message=(
        "Line 1 tax amount mismatch: ₹1,000.00 * 18.00% = ₹180.00, found ₹200.00 "
        "(tolerance ₹1.00)."
    ),
)
def check_line_tax_wrong(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Check line.taxable_value * line.gst_rate / 100 == (cgst + sgst + igst)."""
    if not _has_reliable_lines(invoice) or invoice.taxable_value is None:
        return []
    findings: list[ValidationFinding] = []
    for line in invoice.lines:
        expected_tax = to_money(line.taxable_value * line.gst_rate / Decimal("100"))
        actual_tax = to_money(line.cgst + line.sgst + line.igst)
        if abs(expected_tax - actual_tax) > ctx.line_tolerance:
            findings.append(
                ValidationFinding(
                    rule_code="LINE_TAX_WRONG",
                    severity=ValidationSeverity.ERROR,
                    field="lines",
                    message=(
                        f"Line {line.line_no} tax mismatch: {_fmt_inr(line.taxable_value)} * "
                        f"{line.gst_rate}% = {_fmt_inr(expected_tax)}, found "
                        f"{_fmt_inr(actual_tax)} (tolerance {_fmt_inr(ctx.line_tolerance)})."
                    ),
                    expected=_fmt_inr(expected_tax),
                    actual=_fmt_inr(actual_tax),
                )
            )
    return findings


@register_rule(
    code="TAXABLE_TOTAL_WRONG",
    severity=ValidationSeverity.ERROR,
    field="taxable_value",
    description="Checks that the sum of line taxable values matches header taxable_value.",
    example_message=(
        "Header taxable value mismatch: sum of lines is ₹1,000.00, found header ₹1,050.00 "
        "(tolerance ₹1.00)."
    ),
)
def check_taxable_total_wrong(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Compare sum(line.taxable_value) against invoice.taxable_value."""
    if not _has_reliable_lines(invoice) or invoice.taxable_value is None:
        return []
    expected = to_money(sum((line.taxable_value for line in invoice.lines), Decimal("0.00")))
    actual = to_money(invoice.taxable_value)
    if abs(expected - actual) <= ctx.invoice_tolerance:
        return []
    return [
        ValidationFinding(
            rule_code="TAXABLE_TOTAL_WRONG",
            severity=ValidationSeverity.ERROR,
            field="taxable_value",
            message=(
                f"Header taxable value does not match sum of lines: expected {_fmt_inr(expected)}, "
                f"found {_fmt_inr(actual)} (tolerance {_fmt_inr(ctx.invoice_tolerance)})."
            ),
            expected=_fmt_inr(expected),
            actual=_fmt_inr(actual),
        )
    ]


@register_rule(
    code="TAX_TOTAL_WRONG",
    severity=ValidationSeverity.ERROR,
    field="cgst",
    description="Checks that sum of line CGST, SGST, and IGST values match header tax totals.",
    example_message=(
        "Header IGST total mismatch: sum of line IGST is ₹180.00, found header ₹210.00 "
        "(tolerance ₹1.00)."
    ),
)
def check_tax_total_wrong(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Compare line tax sums against header cgst, sgst, and igst."""
    if not _has_reliable_lines(invoice) or invoice.taxable_value is None:
        return []
    findings: list[ValidationFinding] = []
    checks = (
        ("cgst", "CGST", sum((ln.cgst for ln in invoice.lines), Decimal("0.00")), invoice.cgst),
        ("sgst", "SGST", sum((ln.sgst for ln in invoice.lines), Decimal("0.00")), invoice.sgst),
        ("igst", "IGST", sum((ln.igst for ln in invoice.lines), Decimal("0.00")), invoice.igst),
    )
    for field_name, label, line_sum, header_val in checks:
        expected = to_money(line_sum)
        actual = to_money(header_val) if header_val is not None else Decimal("0.00")
        if abs(expected - actual) > ctx.invoice_tolerance:
            findings.append(
                ValidationFinding(
                    rule_code="TAX_TOTAL_WRONG",
                    severity=ValidationSeverity.ERROR,
                    field=field_name,
                    message=(
                        f"Header {label} total does not match sum of lines: expected "
                        f"{_fmt_inr(expected)}, found {_fmt_inr(actual)} "
                        f"(tolerance {_fmt_inr(ctx.invoice_tolerance)})."
                    ),
                    expected=_fmt_inr(expected),
                    actual=_fmt_inr(actual),
                )
            )
    return findings


@register_rule(
    code="GRAND_TOTAL_WRONG",
    severity=ValidationSeverity.ERROR,
    field="total_amount",
    description=(
        "Checks that taxable_value + CGST + SGST + IGST + cess + round_off matches total_amount."
    ),
    example_message=(
        "Grand total mismatch: components sum to ₹1,180.00, found ₹1,280.00 "
        "(tolerance ₹1.00)."
    ),
)
def check_grand_total_wrong(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify invoice grand total equals sum of taxable, taxes, cess, and round-off."""
    if invoice.taxable_value is None or invoice.total_amount is None:
        return []
    expected = to_money(
        invoice.taxable_value
        + (invoice.cgst if invoice.cgst is not None else Decimal("0.00"))
        + (invoice.sgst if invoice.sgst is not None else Decimal("0.00"))
        + (invoice.igst if invoice.igst is not None else Decimal("0.00"))
        + (invoice.cess if invoice.cess is not None else Decimal("0.00"))
        + (invoice.round_off if invoice.round_off is not None else Decimal("0.00"))
    )
    actual = to_money(invoice.total_amount)
    if abs(expected - actual) <= ctx.invoice_tolerance:
        return []
    return [
        ValidationFinding(
            rule_code="GRAND_TOTAL_WRONG",
            severity=ValidationSeverity.ERROR,
            field="total_amount",
            message=(
                f"Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = "
                f"{_fmt_inr(expected)}, found {_fmt_inr(actual)} "
                f"(tolerance {_fmt_inr(ctx.invoice_tolerance)})."
            ),
            expected=_fmt_inr(expected),
            actual=_fmt_inr(actual),
        )
    ]


@register_rule(
    code="ROUND_OFF_EXCESSIVE",
    severity=ValidationSeverity.ERROR,
    field="round_off",
    description="Checks that invoice round-off does not exceed +-₹0.50.",
    example_message="Excessive round-off: expected round-off within +-₹0.50, found ₹1.85.",
)
def check_round_off_excessive(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify |round_off| <= 0.50."""
    if invoice.round_off is None:
        return []
    round_off = to_money(invoice.round_off)
    if is_valid_round_off(round_off):
        return []
    return [
        ValidationFinding(
            rule_code="ROUND_OFF_EXCESSIVE",
            severity=ValidationSeverity.ERROR,
            field="round_off",
            message=(
                f"Round-off exceeds allowed nearest-rupee limit: expected within +-₹0.50, "
                f"found {_fmt_inr(round_off)}."
            ),
            expected="within [-₹0.50, +₹0.50]",
            actual=_fmt_inr(round_off),
        )
    ]


@register_rule(
    code="INVOICE_NUMBER_INVALID",
    severity=ValidationSeverity.ERROR,
    field="invoice_number",
    description=(
        "Checks GST invoice numbering rules: at most 16 characters containing only "
        "letters, digits, '-' and '/'."
    ),
    example_message=(
        "Invoice number 'INV 2026/001/EXTRA' violates GST format rules: expected <= 16 chars "
        "using only A-Z, 0-9, '-', '/', found 18 characters."
    ),
)
def check_invoice_number_invalid(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Validate invoice_number length <= 16 and allowed characters [A-Za-z0-9-/]."""
    inv_no = invoice.invoice_number
    if not inv_no or not inv_no.strip() or inv_no.strip().upper() == "UNKNOWN":
        return []
    cleaned = inv_no.strip()
    if len(cleaned) <= 16 and _INVOICE_NUMBER_RE.fullmatch(cleaned):
        return []
    return [
        ValidationFinding(
            rule_code="INVOICE_NUMBER_INVALID",
            severity=ValidationSeverity.ERROR,
            field="invoice_number",
            message=(
                f"Invoice number '{cleaned}' violates GST numbering rules: expected at most 16 "
                f"characters containing only letters, digits, '-' and '/', found '{cleaned}' "
                f"(length {len(cleaned)})."
            ),
            expected="<= 16 chars matching [A-Za-z0-9-/]+",
            actual=cleaned,
        )
    ]


@register_rule(
    code="DATE_OUTSIDE_FY",
    severity=ValidationSeverity.ERROR,
    field="invoice_date",
    description="Checks that invoice_date falls within the client's configured financial year.",
    example_message=(
        "Invoice date 2026-02-15 falls outside client financial year (expected 2026-04-01 "
        "to 2027-03-31)."
    ),
)
def check_date_outside_fy(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify invoice_date falls inside [financial_year_start, financial_year_end]."""
    if invoice.invoice_date is None:
        return []
    if ctx.financial_year_start is None or ctx.financial_year_end is None:
        return []
    if ctx.financial_year_start <= invoice.invoice_date <= ctx.financial_year_end:
        return []
    expected_range = (
        f"{ctx.financial_year_start.isoformat()} to {ctx.financial_year_end.isoformat()}"
    )
    return [
        ValidationFinding(
            rule_code="DATE_OUTSIDE_FY",
            severity=ValidationSeverity.ERROR,
            field="invoice_date",
            message=(
                f"Invoice date {invoice.invoice_date.isoformat()} falls outside the client's "
                f"financial year ({expected_range})."
            ),
            expected=expected_range,
            actual=invoice.invoice_date.isoformat(),
        )
    ]


@register_rule(
    code="DATE_IN_FUTURE",
    severity=ValidationSeverity.ERROR,
    field="invoice_date",
    description="Checks that invoice_date is not in the future relative to today's date.",
    example_message="Invoice date 2027-01-10 is in the future (expected <= 2026-12-11).",
)
def check_date_in_future(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Verify invoice_date <= ctx.today."""
    if invoice.invoice_date is None or invoice.invoice_date <= ctx.today:
        return []
    return [
        ValidationFinding(
            rule_code="DATE_IN_FUTURE",
            severity=ValidationSeverity.ERROR,
            field="invoice_date",
            message=(
                f"Invoice date {invoice.invoice_date.isoformat()} is in the future: expected "
                f"date on or before {ctx.today.isoformat()}, found "
                f"{invoice.invoice_date.isoformat()}."
            ),
            expected=f"<= {ctx.today.isoformat()}",
            actual=invoice.invoice_date.isoformat(),
        )
    ]


@register_rule(
    code="LOW_CONFIDENCE",
    severity=ValidationSeverity.WARNING,
    field="field_confidence",
    description="Warns when any key header field has extraction confidence below threshold.",
    example_message=(
        "Low extraction confidence on 'supplier_gstin': expected >= 0.80, found 0.65."
    ),
)
def check_low_confidence(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Flag key header fields with confidence below ctx.confidence_threshold."""
    if not invoice.field_confidence:
        return []
    findings: list[ValidationFinding] = []
    for field_name in _KEY_CONFIDENCE_FIELDS:
        if field_name not in invoice.field_confidence:
            continue
        # Do not warn for an intentionally omitted GST component under the opposite tax regime
        if field_name == "igst" and invoice.igst is None and (
            invoice.cgst is not None and invoice.sgst is not None
        ):
            continue
        if field_name in ("cgst", "sgst") and getattr(invoice, field_name) is None and (
            invoice.igst is not None
        ):
            continue
        raw_val = invoice.field_confidence[field_name]
        raw_score = raw_val.get("confidence") if isinstance(raw_val, dict) else raw_val
        try:
            score = Decimal(str(raw_score))
        except Exception:
            continue
        if score < ctx.confidence_threshold:
            findings.append(
                ValidationFinding(
                    rule_code="LOW_CONFIDENCE",
                    severity=ValidationSeverity.WARNING,
                    field=field_name,
                    message=(
                        f"Low extraction confidence on '{field_name}': expected >= "
                        f"{ctx.confidence_threshold}, found {score:.2f}."
                    ),
                    expected=f">= {ctx.confidence_threshold}",
                    actual=f"{score:.2f}",
                )
            )
    return findings


@register_rule(
    code="LINES_NOT_EXTRACTED",
    severity=ValidationSeverity.WARNING,
    field="lines",
    description=(
        "Warns when line items could not be reliably extracted and line rules were skipped."
    ),
    example_message=(
        "Line items were not reliably extracted: expected >= 1 line item, found 0. "
        "Line-level GST checks were skipped."
    ),
)
def check_lines_not_extracted(
    invoice: Invoice,
    _ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Emit a warning instead of false line-item errors when no reliable lines exist."""
    if _has_reliable_lines(invoice):
        return []
    return [
        ValidationFinding(
            rule_code="LINES_NOT_EXTRACTED",
            severity=ValidationSeverity.WARNING,
            field="lines",
            message=(
                "Line items could not be reliably extracted: expected >= 1 line item, found "
                f"{len(invoice.lines)}. Line-level GST rules were skipped."
            ),
            expected=">= 1 reliable line item",
            actual=f"{len(invoice.lines)} reliable line(s)",
        )
    ]


@register_rule(
    code="TOTAL_WORDS_MISMATCH",
    severity=ValidationSeverity.WARNING,
    field="total_amount",
    description=(
        "Warns when printed 'Amount in words' disagrees with the extracted total_amount "
        "without altering the extracted numeric total."
    ),
    example_message=(
        "Amount in words disagrees with extracted Grand Total: words read ₹47,809.00, "
        "found ₹48,309.00 (tolerance ₹1.00)."
    ),
)
def check_total_words_mismatch(
    invoice: Invoice,
    ctx: ValidationContext,
) -> list[ValidationFinding]:
    """Warn when Amount in words in raw_text disagrees with invoice.total_amount."""
    if invoice.total_amount is None or not invoice.raw_text:
        return []
    words_amount = parse_amount_in_words(invoice.raw_text)
    if words_amount is None:
        return []
    actual = to_money(invoice.total_amount)
    if abs(words_amount - actual) <= ctx.invoice_tolerance:
        return []
    return [
        ValidationFinding(
            rule_code="TOTAL_WORDS_MISMATCH",
            severity=ValidationSeverity.WARNING,
            field="total_amount",
            message=(
                f"Amount in words disagrees with extracted Grand Total: words read "
                f"{_fmt_inr(words_amount)}, found {_fmt_inr(actual)} "
                f"(tolerance {_fmt_inr(ctx.invoice_tolerance)})."
            ),
            expected=_fmt_inr(words_amount),
            actual=_fmt_inr(actual),
        )
    ]
