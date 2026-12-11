"""Deterministic synthetic purchase-invoice dataset builder with planted GST errors."""

import random
from datetime import date, timedelta
from decimal import Decimal

from app.gst.gstin import corrupt_checksum
from app.gst.money import calculate_round_off, to_money
from app.gst.state_codes import GST_STATE_CODES, state_name_of
from app.samples.catalog import ITEM_CATALOG, SEEDED_BUYERS, build_supplier_pool
from app.samples.models import (
    SyntheticBuyer,
    SyntheticInvoiceSpec,
    SyntheticLineSpec,
    SyntheticSupplier,
)
from app.samples.words import amount_in_words

ERROR_TARGET_COUNTS: dict[str, int] = {
    "GSTIN_CHECKSUM": 8,
    "GSTIN_FORMAT": 5,
    "TAX_TYPE_MISMATCH": 8,
    "CGST_SGST_UNEQUAL": 4,
    "LINE_AMOUNT_WRONG": 6,
    "TAXABLE_TOTAL_WRONG": 5,
    "TAX_AMOUNT_WRONG": 6,
    "GRAND_TOTAL_WRONG": 8,
    "ROUND_OFF_EXCESSIVE": 3,
    "POS_STATE_MISMATCH": 4,
    "DUPLICATE": 7,
}

LAYOUT_TEMPLATE_NAMES: tuple[str, ...] = (
    "classic_boxed",
    "modern_banner",
    "compact_grid",
    "split_header",
)

_MONTH_ABBR = {
    4: "APR",
    5: "MAY",
    6: "JUN",
    7: "JUL",
    8: "AUG",
    9: "SEP",
    10: "OCT",
    11: "NOV",
}


def _build_error_plan(rng: random.Random) -> list[tuple[str, ...]]:
    """Build 60 error assignments (56 single-error, 4 dual-error) matching exact counts."""
    plan: list[tuple[str, ...]] = []
    # 4 dual-error invoices
    plan.extend([("GSTIN_CHECKSUM", "GRAND_TOTAL_WRONG")] * 2)
    plan.append(("GSTIN_FORMAT", "LINE_AMOUNT_WRONG"))
    plan.append(("TAX_TYPE_MISMATCH", "TAXABLE_TOTAL_WRONG"))

    # 56 single-error invoices
    single_counts = {
        "GSTIN_CHECKSUM": 6,
        "GSTIN_FORMAT": 4,
        "TAX_TYPE_MISMATCH": 7,
        "CGST_SGST_UNEQUAL": 4,
        "LINE_AMOUNT_WRONG": 5,
        "TAXABLE_TOTAL_WRONG": 4,
        "TAX_AMOUNT_WRONG": 6,
        "GRAND_TOTAL_WRONG": 6,
        "ROUND_OFF_EXCESSIVE": 3,
        "POS_STATE_MISMATCH": 4,
        "DUPLICATE": 7,
    }
    for code, count in single_counts.items():
        plan.extend([(code,)] * count)

    rng.shuffle(plan)
    return plan


def _format_invoice_number(
    seq: int,
    inv_date: date,
    style_idx: int,
) -> str:
    """Generate varied real-world invoice numbers."""
    month_tag = _MONTH_ABBR[inv_date.month]
    if style_idx == 0:
        return f"INV/26-27/{seq:04d}"
    if style_idx == 1:
        return f"GT-{1000 + seq}"
    if style_idx == 2:
        return f"2026/{month_tag}/{seq:03d}"
    if style_idx == 3:
        return f"TX-2627-{seq:04d}"
    if style_idx == 4:
        return f"BILL/{seq:04d}"
    return f"SI26/{seq:04d}"


def _random_date_apr_to_nov(rng: random.Random) -> date:
    """Return a random date between 2026-04-01 and 2026-11-25."""
    start = date(2026, 4, 1)
    offset = rng.randint(0, 238)
    return start + timedelta(days=offset)


def _pick_catalog_items(
    rng: random.Random,
    line_count: int,
    *,
    require_nonzero_tax: bool,
) -> list[tuple[str, str, str, int, int, Decimal]]:
    """Pick line-item definitions weighted toward 5% and 18% GST slabs."""
    items_18 = [item for item in ITEM_CATALOG if item[5] == Decimal("18.00")]
    items_5 = [item for item in ITEM_CATALOG if item[5] == Decimal("5.00")]
    items_0 = [item for item in ITEM_CATALOG if item[5] == Decimal("0.00")]
    items_40 = [item for item in ITEM_CATALOG if item[5] == Decimal("40.00")]

    chosen: list[tuple[str, str, str, int, int, Decimal]] = []
    for idx in range(line_count):
        roll = rng.random()
        if require_nonzero_tax and idx == 0:
            pool = items_18 if roll < 0.7 else items_5
        elif roll < 0.58:
            pool = items_18
        elif roll < 0.86:
            pool = items_5
        elif roll < 0.94:
            pool = items_0
        else:
            pool = items_40
        chosen.append(rng.choice(pool))
    return chosen


def _build_clean_lines(
    rng: random.Random,
    line_count: int,
    *,
    is_intra: bool,
    require_nonzero_tax: bool,
) -> list[SyntheticLineSpec]:
    """Construct clean invoice lines with exact GST arithmetic."""
    picked = _pick_catalog_items(
        rng,
        line_count,
        require_nonzero_tax=require_nonzero_tax,
    )
    lines: list[SyntheticLineSpec] = []
    for line_no, (desc, hsn, unit, min_rate, max_rate, gst_rate) in enumerate(picked, start=1):
        qty = Decimal(str(rng.randint(1, 25)))
        rate = to_money(Decimal(str(rng.randint(min_rate, max_rate))))
        taxable = to_money(qty * rate)
        if is_intra:
            half_rate = gst_rate / Decimal("2")
            cgst = to_money(taxable * half_rate / Decimal("100"))
            sgst = to_money(taxable * half_rate / Decimal("100"))
            igst = Decimal("0.00")
        else:
            cgst = Decimal("0.00")
            sgst = Decimal("0.00")
            igst = to_money(taxable * gst_rate / Decimal("100"))
        line_total = to_money(taxable + cgst + sgst + igst)
        lines.append(
            SyntheticLineSpec(
                line_no=line_no,
                description=desc,
                hsn_sac=hsn,
                quantity=qty.quantize(Decimal("0.001")),
                unit=unit,
                rate=rate,
                taxable_value=taxable,
                gst_rate=gst_rate,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                amount=line_total,
            )
        )
    return lines


def _recompute_totals_from_lines(
    lines: list[SyntheticLineSpec],
    *,
    preserve_round_off: Decimal | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Aggregate header totals and round-off from line items."""
    taxable_total = to_money(sum((line.taxable_value for line in lines), Decimal("0.00")))
    cgst_total = to_money(sum((line.cgst for line in lines), Decimal("0.00")))
    sgst_total = to_money(sum((line.sgst for line in lines), Decimal("0.00")))
    igst_total = to_money(sum((line.igst for line in lines), Decimal("0.00")))
    cess = Decimal("0.00")
    pre_round = to_money(taxable_total + cgst_total + sgst_total + igst_total + cess)

    if preserve_round_off is not None:
        round_off = to_money(preserve_round_off)
        grand_total = to_money(pre_round + round_off)
    else:
        round_off, grand_total = calculate_round_off(pre_round)

    return taxable_total, cgst_total, sgst_total, igst_total, cess, round_off, grand_total


def _corrupt_gstin_format(gstin: str, variant: int) -> str:
    """Create a malformed GSTIN violating length, case, Z-marker, or digit rules."""
    mode = variant % 5
    if mode == 0:
        return gstin[:14]  # 14 chars
    if mode == 1:
        return gstin.lower()  # lowercase
    if mode == 2:
        return gstin[:13] + "X" + gstin[14]  # missing Z at pos 14
    if mode == 3:
        return gstin[:7] + "A" + gstin[8:]  # letter where digit expected at pos 8
    return gstin + "9"  # 16 chars


def _vary_invoice_number_format(invoice_number: str, variant: int) -> str:
    """Produce a normalization-equivalent variant of an existing invoice number."""
    mode = variant % 4
    if mode == 0 and "/" in invoice_number:
        return invoice_number.replace("/", "-")
    if mode == 1 and "-" in invoice_number:
        return invoice_number.replace("-", "/")
    if mode == 2 and "/" in invoice_number:
        return invoice_number.replace("/", " ")
    return invoice_number.lower()


def _make_clean_invoice(
    *,
    buyer: SyntheticBuyer,
    supplier: SyntheticSupplier,
    inv_num: str,
    inv_date: date,
    template: str,
    file_name: str,
    rng: random.Random,
    force_intra_tax: bool | None = None,
    require_nonzero_tax: bool = False,
) -> SyntheticInvoiceSpec:
    """Construct a clean invoice with valid GST logic and arithmetic."""
    is_intra = (
        supplier.state_code == buyer.state_code
        if force_intra_tax is None
        else force_intra_tax
    )
    line_count = rng.randint(1, 8)
    lines = _build_clean_lines(
        rng,
        line_count,
        is_intra=is_intra,
        require_nonzero_tax=require_nonzero_tax,
    )
    taxable, cgst, sgst, igst, cess, round_off, grand_total = _recompute_totals_from_lines(lines)
    pos_code = buyer.state_code
    pos_name = state_name_of(pos_code) or "Unknown"

    return SyntheticInvoiceSpec(
        buyer=buyer,
        supplier=supplier,
        supplier_gstin=supplier.gstin,
        invoice_number=inv_num,
        invoice_date=inv_date,
        place_of_supply_code=pos_code,
        place_of_supply_name=pos_name,
        reverse_charge=rng.random() < 0.05,
        taxable_value=taxable,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        cess=cess,
        round_off=round_off,
        total_amount=grand_total,
        amount_in_words=amount_in_words(grand_total),
        lines=lines,
        template=template,
        file_name=file_name,
    )


def _apply_planted_errors(
    invoice: SyntheticInvoiceSpec,
    error_codes: tuple[str, ...],
    rng: random.Random,
    variant_seed: int,
) -> None:
    """Mutate a clean invoice in-place to inject the requested GST validation errors."""
    for code in error_codes:
        if code == "GSTIN_CHECKSUM":
            bad = corrupt_checksum(invoice.supplier_gstin)
            invoice.supplier_gstin = bad
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Supplier GSTIN checksum corrupted to '{bad}'."
            )

        elif code == "GSTIN_FORMAT":
            bad = _corrupt_gstin_format(invoice.supplier_gstin, variant_seed)
            invoice.supplier_gstin = bad
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Supplier GSTIN format malformed as '{bad}'."
            )

        elif code == "TAX_TYPE_MISMATCH":
            # Flip CGST+SGST <-> IGST while keeping line/header arithmetic consistent
            is_currently_intra = invoice.supplier.state_code == invoice.buyer.state_code
            for line in invoice.lines:
                if is_currently_intra:
                    line.igst = to_money(line.cgst + line.sgst)
                    line.cgst = Decimal("0.00")
                    line.sgst = Decimal("0.00")
                else:
                    half_rate = line.gst_rate / Decimal("2")
                    half_tax = to_money(line.taxable_value * half_rate / Decimal("100"))
                    line.cgst = half_tax
                    line.sgst = half_tax
                    line.igst = Decimal("0.00")
                line.amount = to_money(line.taxable_value + line.cgst + line.sgst + line.igst)

            (
                invoice.taxable_value,
                invoice.cgst,
                invoice.sgst,
                invoice.igst,
                invoice.cess,
                invoice.round_off,
                invoice.total_amount,
            ) = _recompute_totals_from_lines(invoice.lines)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                "Tax type mismatched against supplier vs place-of-supply state codes."
            )

        elif code == "CGST_SGST_UNEQUAL":
            # Shift part of SGST to CGST on the highest-tax line so total tax stays equal
            target_line = max(invoice.lines, key=lambda ln: ln.cgst)
            shift = min(Decimal("12.00"), to_money(target_line.sgst / Decimal("2")))
            if shift < Decimal("2.00"):
                shift = Decimal("5.00")
            target_line.cgst = to_money(target_line.cgst + shift)
            target_line.sgst = max(Decimal("0.00"), to_money(target_line.sgst - shift))
            target_line.amount = to_money(
                target_line.taxable_value + target_line.cgst + target_line.sgst + target_line.igst
            )
            (
                invoice.taxable_value,
                invoice.cgst,
                invoice.sgst,
                invoice.igst,
                invoice.cess,
                invoice.round_off,
                invoice.total_amount,
            ) = _recompute_totals_from_lines(invoice.lines)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"CGST ({invoice.cgst}) != SGST ({invoice.sgst}) on intra-state supply."
            )

        elif code == "LINE_AMOUNT_WRONG":
            # Alter line 1 taxable_value beyond qty*rate without changing qty or rate,
            # while keeping header totals consistent with line sums
            delta = Decimal(str(rng.choice([25, 45, 75, 110])))
            line = invoice.lines[0]
            line.taxable_value = to_money(line.taxable_value + delta)
            if invoice.supplier.state_code == invoice.buyer.state_code:
                half_rate = line.gst_rate / Decimal("2")
                line.cgst = to_money(line.taxable_value * half_rate / Decimal("100"))
                line.sgst = to_money(line.taxable_value * half_rate / Decimal("100"))
                line.igst = Decimal("0.00")
            else:
                line.cgst = Decimal("0.00")
                line.sgst = Decimal("0.00")
                line.igst = to_money(line.taxable_value * line.gst_rate / Decimal("100"))
            line.amount = to_money(line.taxable_value + line.cgst + line.sgst + line.igst)

            (
                invoice.taxable_value,
                invoice.cgst,
                invoice.sgst,
                invoice.igst,
                invoice.cess,
                invoice.round_off,
                invoice.total_amount,
            ) = _recompute_totals_from_lines(invoice.lines)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Line 1 taxable_value inflated by INR {delta} relative to qty * rate."
            )

        elif code == "TAXABLE_TOTAL_WRONG":
            delta = Decimal(str(rng.choice([35, 60, 120])))
            invoice.taxable_value = to_money(invoice.taxable_value + delta)
            pre_round = to_money(
                invoice.taxable_value + invoice.cgst + invoice.sgst + invoice.igst + invoice.cess
            )
            invoice.round_off, invoice.total_amount = calculate_round_off(pre_round)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Header taxable_value off from sum of lines by INR {delta}."
            )

        elif code == "TAX_AMOUNT_WRONG":
            # Inflate tax on the first non-zero GST line and update header totals
            target_line = next(
                (ln for ln in invoice.lines if ln.gst_rate > Decimal("0.00")),
                invoice.lines[0],
            )
            delta = Decimal(str(rng.choice([20, 36, 54])))
            if target_line.igst > Decimal("0.00") or (
                invoice.supplier.state_code != invoice.buyer.state_code
            ):
                target_line.igst = to_money(target_line.igst + delta)
            else:
                half_delta = to_money(delta / Decimal("2"))
                target_line.cgst = to_money(target_line.cgst + half_delta)
                target_line.sgst = to_money(target_line.sgst + half_delta)
            target_line.amount = to_money(
                target_line.taxable_value
                + target_line.cgst
                + target_line.sgst
                + target_line.igst
            )
            (
                invoice.taxable_value,
                invoice.cgst,
                invoice.sgst,
                invoice.igst,
                invoice.cess,
                invoice.round_off,
                invoice.total_amount,
            ) = _recompute_totals_from_lines(invoice.lines)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Line {target_line.line_no} tax amount inflated by INR {delta}."
            )

        elif code == "GRAND_TOTAL_WRONG":
            delta = Decimal(str(rng.choice([-85, 50, 125, 210])))
            new_total = max(Decimal("10.00"), to_money(invoice.total_amount + delta))
            invoice.total_amount = new_total
            invoice.amount_in_words = amount_in_words(new_total)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Grand total altered by INR {delta} without updating components."
            )

        elif code == "ROUND_OFF_EXCESSIVE":
            bad_round_off = rng.choice([Decimal("1.85"), Decimal("-2.30"), Decimal("3.40")])
            (
                invoice.taxable_value,
                invoice.cgst,
                invoice.sgst,
                invoice.igst,
                invoice.cess,
                invoice.round_off,
                invoice.total_amount,
            ) = _recompute_totals_from_lines(invoice.lines, preserve_round_off=bad_round_off)
            invoice.amount_in_words = amount_in_words(invoice.total_amount)
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Round-off set to {bad_round_off}, exceeding +-0.50 limit."
            )

        elif code == "POS_STATE_MISMATCH":
            # Change POS to a different state than buyer while keeping tax type
            # aligned with supplier vs buyer state
            other_states = [
                code_str
                for code_str in sorted(GST_STATE_CODES.keys())
                if code_str not in {invoice.buyer.state_code, invoice.supplier.state_code}
            ]
            wrong_pos = rng.choice(other_states)
            invoice.place_of_supply_code = wrong_pos
            invoice.place_of_supply_name = state_name_of(wrong_pos) or "Unknown"
            invoice.planted_errors.append(code)
            invoice.error_details.append(
                f"Place of supply '{wrong_pos}' differs from buyer state "
                f"'{invoice.buyer.state_code}', while tax split assumes buyer state."
            )


def _build_scaled_slots(rng: random.Random, total_count: int) -> list[tuple[str, ...]]:
    """Build clean and error slot tuples for any positive total_count."""
    if total_count == 150:
        error_plan = _build_error_plan(rng)
        clean_count = 150 - len(error_plan)
        slot_errors: list[tuple[str, ...]] = [tuple() for _ in range(clean_count)] + error_plan
        tail_slots = slot_errors[21:]
        rng.shuffle(tail_slots)
        return slot_errors[:21] + tail_slots

    full_error_plan = _build_error_plan(rng)
    target_errors = min(round(total_count * 0.4), total_count)
    if total_count >= 6:
        leading_clean = min(3, total_count - target_errors)
    else:
        leading_clean = total_count
        target_errors = 0

    chosen_errors = full_error_plan[:target_errors]
    # Avoid DUPLICATE if there aren't enough clean originals per buyer
    if leading_clean < len(SEEDED_BUYERS):
        chosen_errors = [
            err if err != ("DUPLICATE",) else ("GRAND_TOTAL_WRONG",)
            for err in chosen_errors
        ]

    remaining_clean = max(0, total_count - leading_clean - len(chosen_errors))
    tail: list[tuple[str, ...]] = [tuple() for _ in range(remaining_clean)] + chosen_errors
    rng.shuffle(tail)
    return [tuple() for _ in range(leading_clean)] + tail


def _pick_artifact_format(rng: random.Random) -> tuple[str, str]:
    """Choose (artifact_format, file_extension) per invoice using seeded RNG."""
    fmt = rng.choices(("text_pdf", "scanned_pdf", "photo_image"), weights=(95, 30, 25), k=1)[0]
    if fmt == "photo_image":
        ext = rng.choices(("jpg", "png"), weights=(70, 30), k=1)[0]
        return fmt, ext
    return fmt, "pdf"


def build_synthetic_dataset(
    *,
    seed: int = 20261211,
    total_count: int = 150,
) -> list[SyntheticInvoiceSpec]:
    """Build reproducible synthetic purchase invoices across 3 clients with planted errors."""
    if total_count < 1:
        raise ValueError(
            f"Invalid synthetic dataset size: expected count >= 1, got {total_count}."
        )

    rng = random.Random(seed)
    suppliers = build_supplier_pool(rng)
    suppliers_by_state: dict[str, list[SyntheticSupplier]] = {}
    for sup in suppliers:
        suppliers_by_state.setdefault(sup.state_code, []).append(sup)

    slot_errors = _build_scaled_slots(rng, total_count)

    per_buyer_counters = {buyer.slug: 0 for buyer in SEEDED_BUYERS}
    clean_originals_by_buyer: dict[str, list[SyntheticInvoiceSpec]] = {
        buyer.slug: [] for buyer in SEEDED_BUYERS
    }
    used_inv_keys: set[tuple[str, str, str]] = set()
    invoices: list[SyntheticInvoiceSpec] = []

    for global_idx, errs in enumerate(slot_errors):
        buyer = SEEDED_BUYERS[global_idx % len(SEEDED_BUYERS)]
        per_buyer_counters[buyer.slug] += 1
        client_seq = per_buyer_counters[buyer.slug]
        artifact_format, file_ext = _pick_artifact_format(rng)
        file_name = f"{buyer.slug}_inv_{client_seq:03d}.{file_ext}"
        template = LAYOUT_TEMPLATE_NAMES[global_idx % len(LAYOUT_TEMPLATE_NAMES)]

        if errs == ("DUPLICATE",):
            originals = clean_originals_by_buyer[buyer.slug]
            original = originals[(global_idx // len(SEEDED_BUYERS)) % len(originals)]
            dup_num = _vary_invoice_number_format(original.invoice_number, global_idx)
            later_day = min(
                original.invoice_date + timedelta(days=rng.randint(1, 14)),
                date(2026, 11, 30),
            )
            dup_invoice = SyntheticInvoiceSpec(
                buyer=original.buyer,
                supplier=original.supplier,
                supplier_gstin=original.supplier_gstin,
                invoice_number=dup_num,
                invoice_date=later_day,
                place_of_supply_code=original.place_of_supply_code,
                place_of_supply_name=original.place_of_supply_name,
                reverse_charge=original.reverse_charge,
                taxable_value=original.taxable_value,
                cgst=original.cgst,
                sgst=original.sgst,
                igst=original.igst,
                cess=original.cess,
                round_off=original.round_off,
                total_amount=original.total_amount,
                amount_in_words=original.amount_in_words,
                lines=[
                    SyntheticLineSpec(
                        line_no=ln.line_no,
                        description=ln.description,
                        hsn_sac=ln.hsn_sac,
                        quantity=ln.quantity,
                        unit=ln.unit,
                        rate=ln.rate,
                        taxable_value=ln.taxable_value,
                        gst_rate=ln.gst_rate,
                        cgst=ln.cgst,
                        sgst=ln.sgst,
                        igst=ln.igst,
                        amount=ln.amount,
                    )
                    for ln in original.lines
                ],
                template=template,
                file_name=file_name,
                artifact_format=artifact_format,
                file_type=file_ext,
                planted_errors=["DUPLICATE"],
                error_details=[
                    f"Duplicate of '{original.file_name}' "
                    f"({original.supplier_gstin}, '{original.invoice_number}')."
                ],
                duplicate_of=original.file_name,
            )
            invoices.append(dup_invoice)
            continue

        # Choose supplier: CGST_SGST_UNEQUAL requires intra-state; POS_STATE_MISMATCH works
        # cleanly with either intra or inter-state; others mix ~50% intra / ~50% inter-state.
        if "CGST_SGST_UNEQUAL" in errs:
            want_intra = True
        elif "POS_STATE_MISMATCH" in errs:
            want_intra = rng.random() < 0.5
        else:
            want_intra = rng.random() < 0.45

        if want_intra:
            supplier = rng.choice(suppliers_by_state[buyer.state_code])
        else:
            inter_pool = [s for s in suppliers if s.state_code != buyer.state_code]
            supplier = rng.choice(inter_pool)

        inv_date = _random_date_apr_to_nov(rng)
        seq_counter = 40 + global_idx
        while True:
            inv_num = _format_invoice_number(seq_counter, inv_date, global_idx % 6)
            norm = "".join(ch for ch in inv_num.upper() if ch.isalnum())
            key = (buyer.slug, supplier.gstin, norm)
            if key not in used_inv_keys:
                used_inv_keys.add(key)
                break
            seq_counter += 1

        needs_nonzero_tax = any(
            code in errs
            for code in ("TAX_TYPE_MISMATCH", "CGST_SGST_UNEQUAL", "TAX_AMOUNT_WRONG")
        )
        spec = _make_clean_invoice(
            buyer=buyer,
            supplier=supplier,
            inv_num=inv_num,
            inv_date=inv_date,
            template=template,
            file_name=file_name,
            rng=rng,
            require_nonzero_tax=needs_nonzero_tax,
        )
        spec.artifact_format = artifact_format
        spec.file_type = file_ext

        if errs:
            _apply_planted_errors(spec, errs, rng, variant_seed=global_idx)
        else:
            clean_originals_by_buyer[buyer.slug].append(spec)

        invoices.append(spec)

    return invoices
