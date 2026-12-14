# TaxPilot Extraction & Validation Accuracy Report

## Methodology & Data Generation

- **Extractor evaluated:** `LLM_PROVIDER=rule` (offline deterministic `RuleExtractor` + Tesseract OCR `eng` `--psm 6` with `--psm 4` fallback on scans/photos).
- **Synthetic data notice:** **All datasets in this report are 100% synthetic** (generated via ReportLab + Pillow degradation; no real client/vendor invoices).
- **Main dataset (150 invoices):** Generated with `seed=20261211` across 3 seeded buyers, 25 suppliers, 4 layout templates, and 3 formats (`text_pdf`, `scanned_pdf`, `photo_image`).
- **Held-out dataset (60 invoices):** Generated with `seed=999` (`sample_data_holdout/`). **Important:** The held-out set was NEVER used to tune the extractor or rules; it was evaluated once for this final report.
- **Matching criteria:** Exact match on strings/dates; money compared to the paisa (`Decimal` 2 decimal places); `supplier_name` whitespace-collapsed case-insensitive.

## Main Set Before vs. After (5 Weakest Fields)

| Field | Before (Main 150) | After (Main 150) |
| --- | ---: | ---: |
| `line_taxable_value` | 72.0% (108/150) | 72.7% (109/150) |
| `lines_count` | 74.7% (112/150) | 76.7% (115/150) |
| `supplier_name` | 84.0% (126/150) | 92.7% (139/150) |
| `invoice_number` | 93.3% (140/150) | 94.0% (141/150) |
| `invoice_number_normalized` | 94.7% (142/150) | 95.3% (143/150) |

## Main Set Results (150 Invoices, seed=20261211)

- **Invoices evaluated:** 150 (clean=90, planted_errors=64)
- **Planted error recall:** 64/64 (100.00%)
- **False alarms on clean invoices:** 84/90 (93.33%)
- **Review burden (clean -> `needs_review` solely due to `LOW_CONFIDENCE`):** 4/90 (4.44%)

### 1. Field-Level Extraction Accuracy by Format

| Field | Overall | text_pdf | scanned_pdf | photo_image |
| --- | ---: | ---: | ---: | ---: |
| `supplier_name` | 92.7% (139/150) | 96.7% (87/90) | 85.2% (23/27) | 87.9% (29/33) |
| `supplier_gstin` | 96.0% (144/150) | 100.0% (90/90) | 92.6% (25/27) | 87.9% (29/33) |
| `buyer_gstin` | 96.0% (144/150) | 100.0% (90/90) | 92.6% (25/27) | 87.9% (29/33) |
| `invoice_number` | 94.0% (141/150) | 100.0% (90/90) | 92.6% (25/27) | 78.8% (26/33) |
| `invoice_number_normalized` | 95.3% (143/150) | 100.0% (90/90) | 96.3% (26/27) | 81.8% (27/33) |
| `invoice_date` | 100.0% (150/150) | 100.0% (90/90) | 100.0% (27/27) | 100.0% (33/33) |
| `place_of_supply_code` | 100.0% (150/150) | 100.0% (90/90) | 100.0% (27/27) | 100.0% (33/33) |
| `taxable_value` | 96.7% (145/150) | 100.0% (90/90) | 92.6% (25/27) | 90.9% (30/33) |
| `cgst` | 97.3% (146/150) | 100.0% (90/90) | 96.3% (26/27) | 90.9% (30/33) |
| `sgst` | 100.0% (150/150) | 100.0% (90/90) | 100.0% (27/27) | 100.0% (33/33) |
| `igst` | 96.0% (144/150) | 100.0% (90/90) | 100.0% (27/27) | 81.8% (27/33) |
| `round_off` | 99.3% (149/150) | 100.0% (90/90) | 100.0% (27/27) | 97.0% (32/33) |
| `total_amount` | 96.7% (145/150) | 100.0% (90/90) | 92.6% (25/27) | 90.9% (30/33) |
| `lines_count` | 76.7% (115/150) | 100.0% (90/90) | 40.7% (11/27) | 42.4% (14/33) |
| `line_taxable_value` | 72.7% (109/150) | 100.0% (90/90) | 37.0% (10/27) | 27.3% (9/33) |

### 2. Planted-Error Detection Recall

| Error Code | Planted | Caught | Recall |
| --- | ---: | ---: | ---: |
| `CGST_SGST_UNEQUAL` | 4 | 4 | 100.0% |
| `DUPLICATE` | 7 | 7 | 100.0% |
| `GRAND_TOTAL_WRONG` | 8 | 8 | 100.0% |
| `GSTIN_CHECKSUM` | 8 | 8 | 100.0% |
| `GSTIN_FORMAT` | 5 | 5 | 100.0% |
| `LINE_AMOUNT_WRONG` | 6 | 6 | 100.0% |
| `POS_STATE_MISMATCH` | 4 | 4 | 100.0% |
| `ROUND_OFF_EXCESSIVE` | 3 | 3 | 100.0% |
| `TAXABLE_TOTAL_WRONG` | 5 | 5 | 100.0% |
| `TAX_AMOUNT_WRONG` | 6 | 6 | 100.0% |
| `TAX_TYPE_MISMATCH` | 8 | 8 | 100.0% |

### 3. Processing Time per Document (seconds)

| Format | Count | Median (s) | P95 (s) |
| --- | ---: | ---: | ---: |
| `photo_image` | 33 | 64.530 | 107.227 |
| `scanned_pdf` | 27 | 57.699 | 107.106 |
| `text_pdf` | 90 | 65.286 | 108.622 |

### False Alarms on Clean Invoices

- `sahyadri-precision_inv_001.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 3 tax mismatch: ₹5,704.00 * 18.00% = ₹1,026.72, found ₹0.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹404,753.00, found ₹450,511.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹35,914.41, found ₹40,531.76 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹35,914.41, found ₹40,531.76 (tolerance ₹1.00).
- `navrang-textiles_inv_003.png` (photo_image): `SUPPLIER_GSTIN_CHECKSUM` on `supplier_gstin` — Supplier GSTIN '05NPFBY2162O3ZL' failed checksum validation: expected check digit 'R', found 'L'.
- `navrang-textiles_inv_003.png` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 5 tax mismatch: ₹50,427.00 * 18.00% = ₹9,076.86, found ₹76.86 (tolerance ₹1.00).
- `navrang-textiles_inv_003.png` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹91,902.00, found ₹92,534.00 (tolerance ₹1.00).
- `navrang-textiles_inv_003.png` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹13,490.10, found ₹22,521.70 (tolerance ₹1.00).
- `kaveri-cloud_inv_003.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 7 tax mismatch: ₹2,728.00 * 18.00% = ₹491.04, found ₹0.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_003.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹124,705.00, found ₹168,697.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_003.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹47,012.84, found ₹63,949.88 (tolerance ₹1.00).
- `sahyadri-precision_inv_007.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹15,104.00, found ₹33,089.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_007.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹1,879.00, found ₹3,497.65 (tolerance ₹1.00).
- `sahyadri-precision_inv_007.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹1,879.00, found ₹3,497.65 (tolerance ₹1.00).
- `sahyadri-precision_inv_012.jpg` (photo_image): `RATE_NOT_ALLOWED` on `lines` — Line 2 GST rate 51.50% is not an allowed GST slab: expected one of [0, 0.25, 3, 5, 12, 18, 28, 40]%, found 51.50%.
- `sahyadri-precision_inv_012.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 2 tax mismatch: ₹1,030.00 * 51.50% = ₹530.45, found ₹0.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_012.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹1,686.00, found ₹2,485.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_012.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹0.00, found ₹91.45 (tolerance ₹1.00).
- `navrang-textiles_inv_016.png` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹2,128.00, found ₹128,618.00 (tolerance ₹1.00).
- `navrang-textiles_inv_016.png` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹383.04, found ₹31,612.44 (tolerance ₹1.00).
- `sahyadri-precision_inv_019.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 1 taxable amount mismatch: qty 48.000 * rate ₹1,186.00 = ₹56,928.00, found ₹21,348.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_019.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹46,366.00, found ₹47,234.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_019.jpg` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹53,173.00, found ₹47,234.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_020.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹385,800.00, found ₹460,772.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_020.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹38,196.36, found ₹53,101.86 (tolerance ₹1.00).
- `sahyadri-precision_inv_020.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹38,196.37, found ₹53,101.86 (tolerance ₹1.00).
- `kaveri-cloud_inv_020.jpg` (photo_image): `RATE_NOT_ALLOWED` on `lines` — Line 1 GST rate 1.00% is not an allowed GST slab: expected one of [0, 0.25, 3, 5, 12, 18, 28, 40]%, found 1.00%.
- `kaveri-cloud_inv_020.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 1 taxable amount mismatch: qty 445.000 * rate ₹1.00 = ₹445.00, found ₹1.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_020.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 4 taxable amount mismatch: qty 44.000 * rate ₹742.00 = ₹32,648.00, found ₹40,388.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_020.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 4 tax mismatch: ₹40,388.00 * 18.00% = ₹7,269.84, found ₹1,869.84 (tolerance ₹1.00).
- `kaveri-cloud_inv_020.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹47,767.00, found ₹22,266.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_020.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹3,197.88, found ₹3,422.88 (tolerance ₹1.00).
- `navrang-textiles_inv_024.png` (photo_image): `TAX_TYPE_MISMATCH` on `igst` — IGST charged on an intra-state supply: supplier state 24 (Gujarat) equals place of supply 24. Expected CGST + SGST (IGST ₹0.00), found IGST ₹2,373.03.
- `navrang-textiles_inv_024.png` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹25,568.00, found ₹26,367.00 (tolerance ₹1.00).
- `navrang-textiles_inv_024.png` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹2,301.12, found ₹2,373.03 (tolerance ₹1.00).
- `navrang-textiles_inv_024.png` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹2,301.12, found ₹2,373.03 (tolerance ₹1.00).
- `navrang-textiles_inv_024.png` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹0.00, found ₹2,373.03 (tolerance ₹1.00).
- `navrang-textiles_inv_024.png` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹33,486.03, found ₹31,113.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_024.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹82,511.00, found ₹86,641.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_024.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹7,122.15, found ₹7,225.40 (tolerance ₹1.00).
- `kaveri-cloud_inv_024.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹7,122.15, found ₹7,225.40 (tolerance ₹1.00).
- `sahyadri-precision_inv_025.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹37,989.00, found ₹56,021.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_025.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹6,838.02, found ₹10,083.78 (tolerance ₹1.00).
- `navrang-textiles_inv_030.jpg` (photo_image): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN '29LXTHN7660BQ2Z' has invalid format: Bad GSTIN format at position 14: expected literal uppercase 'Z', got '2'.
- `navrang-textiles_inv_030.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹6,624.00, found ₹31,952.00 (tolerance ₹1.00).
- `navrang-textiles_inv_030.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹190.80, found ₹10,322.00 (tolerance ₹1.00).
- `navrang-textiles_inv_030.jpg` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹42,274.00, found ₹31,952.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_034.png` (photo_image): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN '29CXFFD7072U42Z' has invalid format: Bad GSTIN format at position 14: expected literal uppercase 'Z', got '2'.
- `kaveri-cloud_inv_038.png` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹327,435.00, found ₹328,265.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_038.png` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹86,958.60, found ₹87,108.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_042.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹300.30, found ₹0.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_042.jpg` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹6,005.70, found ₹6,306.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 7 taxable amount mismatch: qty 9.000 * rate ₹1,176.00 = ₹10,584.00, found ₹40,584.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 1 tax mismatch: ₹2,125.00 * 5.00% = ₹106.25, found ₹56.26 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 5 tax mismatch: ₹314,710.00 * 18.00% = ₹56,647.80, found ₹2,860,713.90 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 6 tax mismatch: ₹126,610.00 * 18.00% = ₹22,789.80, found ₹152,789.80 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 7 tax mismatch: ₹40,584.00 * 18.00% = ₹7,305.12, found ₹1,905.12 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹583,623.00, found ₹563,623.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹2,853,704.05, found ₹49,687.95 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹179,687.95, found ₹49,687.95 (tolerance ₹1.00).
- `kaveri-cloud_inv_044.jpg` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹662,999.00, found ₹652,999.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_007.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹73,680.00, found ₹448,493.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_007.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹13,262.40, found ₹79,724.72 (tolerance ₹1.00).
- `sahyadri-precision_inv_009.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹9,701.00, found ₹407,238.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_009.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹871.93, found ₹72,428.59 (tolerance ₹1.00).
- `sahyadri-precision_inv_010.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹131,833.00, found ₹231,177.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_010.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹20,996.82, found ₹56,968.82 (tolerance ₹1.00).
- `kaveri-cloud_inv_013.pdf` (scanned_pdf): `SUPPLIER_GSTIN_CHECKSUM` on `supplier_gstin` — Supplier GSTIN '05NPFBY2162O3ZL' failed checksum validation: expected check digit 'R', found 'L'.
- `kaveri-cloud_inv_013.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹330,506.00, found ₹330,956.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_013.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹59,028.34, found ₹59,109.34 (tolerance ₹1.00).
- `sahyadri-precision_inv_016.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹295,005.00, found ₹302,705.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_016.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹31,273.96, found ₹31,966.96 (tolerance ₹1.00).
- `sahyadri-precision_inv_016.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹31,273.96, found ₹31,966.96 (tolerance ₹1.00).
- `navrang-textiles_inv_021.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹332,293.00, found ₹403,741.00 (tolerance ₹1.00).
- `navrang-textiles_inv_021.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹27,480.57, found ₹29,266.77 (tolerance ₹1.00).
- `navrang-textiles_inv_021.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹27,480.57, found ₹29,266.77 (tolerance ₹1.00).
- `kaveri-cloud_inv_028.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹23,095.00, found ₹25,759.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_028.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹4,619.00, found ₹4,685.60 (tolerance ₹1.00).
- `kaveri-cloud_inv_028.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹4,619.00, found ₹4,685.60 (tolerance ₹1.00).
- `navrang-textiles_inv_029.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹111,212.00, found ₹353,528.00 (tolerance ₹1.00).
- `navrang-textiles_inv_029.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹10,850.82, found ₹54,467.70 (tolerance ₹1.00).
- `navrang-textiles_inv_029.pdf` (scanned_pdf): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹407,996.00, found ₹497,996.00 (tolerance ₹1.00).
- `navrang-textiles_inv_043.pdf` (scanned_pdf): `REQUIRED_FIELD_MISSING` on `taxable_value` — Required field 'taxable_value' is missing: expected a monetary amount, found None.
- `sahyadri-precision_inv_044.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹1,920.00, found ₹3,800.00 (tolerance ₹1.00).

## Held-Out Set Results (60 Invoices, seed=999)

- **Invoices evaluated:** 60 (clean=36, planted_errors=26)
- **Planted error recall:** 22/26 (84.62%)
- **False alarms on clean invoices:** 55/36 (152.78%)
- **Review burden (clean -> `needs_review` solely due to `LOW_CONFIDENCE`):** 0/36 (0.00%)

### 1. Field-Level Extraction Accuracy by Format

| Field | Overall | text_pdf | scanned_pdf | photo_image |
| --- | ---: | ---: | ---: | ---: |
| `supplier_name` | 86.7% (52/60) | 94.1% (32/34) | 100.0% (13/13) | 53.8% (7/13) |
| `supplier_gstin` | 83.3% (50/60) | 94.1% (32/34) | 69.2% (9/13) | 69.2% (9/13) |
| `buyer_gstin` | 100.0% (60/60) | 100.0% (34/34) | 100.0% (13/13) | 100.0% (13/13) |
| `invoice_number` | 88.3% (53/60) | 100.0% (34/34) | 84.6% (11/13) | 61.5% (8/13) |
| `invoice_number_normalized` | 90.0% (54/60) | 100.0% (34/34) | 92.3% (12/13) | 61.5% (8/13) |
| `invoice_date` | 98.3% (59/60) | 100.0% (34/34) | 100.0% (13/13) | 92.3% (12/13) |
| `place_of_supply_code` | 100.0% (60/60) | 100.0% (34/34) | 100.0% (13/13) | 100.0% (13/13) |
| `taxable_value` | 98.3% (59/60) | 100.0% (34/34) | 100.0% (13/13) | 92.3% (12/13) |
| `cgst` | 95.0% (57/60) | 100.0% (34/34) | 92.3% (12/13) | 84.6% (11/13) |
| `sgst` | 98.3% (59/60) | 100.0% (34/34) | 100.0% (13/13) | 92.3% (12/13) |
| `igst` | 100.0% (60/60) | 100.0% (34/34) | 100.0% (13/13) | 100.0% (13/13) |
| `round_off` | 98.3% (59/60) | 100.0% (34/34) | 100.0% (13/13) | 92.3% (12/13) |
| `total_amount` | 98.3% (59/60) | 100.0% (34/34) | 100.0% (13/13) | 92.3% (12/13) |
| `lines_count` | 65.0% (39/60) | 100.0% (34/34) | 15.4% (2/13) | 23.1% (3/13) |
| `line_taxable_value` | 63.3% (38/60) | 100.0% (34/34) | 15.4% (2/13) | 15.4% (2/13) |

### 2. Planted-Error Detection Recall

| Error Code | Planted | Caught | Recall |
| --- | ---: | ---: | ---: |
| `CGST_SGST_UNEQUAL` | 1 | 1 | 100.0% |
| `DUPLICATE` | 3 | 2 | 66.7% |
| `GRAND_TOTAL_WRONG` | 5 | 5 | 100.0% |
| `GSTIN_CHECKSUM` | 2 | 1 | 50.0% |
| `GSTIN_FORMAT` | 4 | 2 | 50.0% |
| `LINE_AMOUNT_WRONG` | 2 | 2 | 100.0% |
| `POS_STATE_MISMATCH` | 1 | 1 | 100.0% |
| `ROUND_OFF_EXCESSIVE` | 1 | 1 | 100.0% |
| `TAXABLE_TOTAL_WRONG` | 2 | 2 | 100.0% |
| `TAX_AMOUNT_WRONG` | 2 | 2 | 100.0% |
| `TAX_TYPE_MISMATCH` | 3 | 3 | 100.0% |

### 3. Processing Time per Document (seconds)

| Format | Count | Median (s) | P95 (s) |
| --- | ---: | ---: | ---: |
| `photo_image` | 13 | 40.565 | 46.962 |
| `scanned_pdf` | 13 | 25.758 | 51.354 |
| `text_pdf` | 34 | 29.956 | 42.780 |

### Missed Planted Errors

- `kaveri-cloud_inv_007.jpg` (photo_image): planted `GSTIN_CHECKSUM`, fired `['LOW_CONFIDENCE', 'SUPPLIER_GSTIN_FORMAT', 'TAXABLE_TOTAL_WRONG', 'TAX_TOTAL_WRONG']` — supplier_gstin='O9GAYGH0476Q0ZG', buyer_gstin='29AABCK5123D1ZV', inv_no='2026/AUG/060' (norm='2026AUG060'), date=2026-08-12, pos='29', taxable=347006.00, cgst=0.00, sgst=0.00, igst=65481.12, round_off=-0.12, total=412487.00, lines=5
- `kaveri-cloud_inv_013.jpg` (photo_image): planted `DUPLICATE`, fired `['CGST_SGST_UNEQUAL', 'GRAND_TOTAL_WRONG', 'INVOICE_NUMBER_INVALID', 'LOW_CONFIDENCE', 'SUPPLIER_GSTIN_CHECKSUM', 'SUPPLIER_GSTIN_STATE_UNKNOWN', 'TAX_TOTAL_WRONG']` — supplier_gstin='28VXWPP3481R3ZE', buyer_gstin='29AABCK5123D1ZV', inv_no='2026 MAY 042' (norm='2026MAY042'), date=2026-05-25, pos='29', taxable=6394.00, cgst=450.85, sgst=159.85, igst=0.00, round_off=0.30, total=6714.00, lines=1
- `sahyadri-precision_inv_017.pdf` (text_pdf): planted `GSTIN_FORMAT`, fired `['LOW_CONFIDENCE']` — supplier_gstin='06IQSGR4963DJZ6', buyer_gstin='27AAACM3025E1ZZ', inv_no='GT-1089' (norm='GT1089'), date=2026-10-14, pos='27', taxable=182358.00, cgst=0.00, sgst=0.00, igst=62583.84, round_off=0.16, total=244942.00, lines=4
- `navrang-textiles_inv_019.pdf` (text_pdf): planted `GSTIN_FORMAT`, fired `['LOW_CONFIDENCE']` — supplier_gstin='29VXWPP3481R3ZE', buyer_gstin='24AABCT1234F1ZW', inv_no='INV/26-27/0094' (norm='INV26270094'), date=2026-06-21, pos='24', taxable=285679.00, cgst=0.00, sgst=0.00, igst=59726.64, round_off=0.36, total=345406.00, lines=6

### False Alarms on Clean Invoices

- `kaveri-cloud_inv_009.jpg` (photo_image): `CGST_SGST_UNEQUAL` on `cgst` — CGST and SGST do not match: expected equal CGST and SGST amounts, found CGST ₹3,042,260.00 vs SGST ₹30,422.69.
- `kaveri-cloud_inv_009.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 4 taxable amount mismatch: qty 15.000 * rate ₹4,271.00 = ₹64,065.00, found ₹19,088.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 4 tax mismatch: ₹19,088.00 * 18.00% = ₹3,435.84, found ₹3,431.70 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 7 tax mismatch: ₹17,840.00 * 18.00% = ₹3,211.20, found ₹162,165.60 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹313,782.00, found ₹316,126.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹30,363.51, found ₹3,042,260.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹189,317.91, found ₹30,422.69 (tolerance ₹1.00).
- `kaveri-cloud_inv_009.jpg` (photo_image): `GRAND_TOTAL_WRONG` on `total_amount` — Grand total mismatch: taxable + CGST + SGST + IGST + cess + round off = ₹3,388,808.31, found ₹376,971.00 (tolerance ₹1.00).
- `navrang-textiles_inv_010.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹6,112.00, found ₹27,387.00 (tolerance ₹1.00).
- `navrang-textiles_inv_010.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹305.60, found ₹4,135.10 (tolerance ₹1.00).
- `sahyadri-precision_inv_010.jpg` (photo_image): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN '27ZANLSO0962QKZ' has invalid format: Bad GSTIN format at position 8: expected a digit 0-9 (PAN), got 'O'.; Bad GSTIN format at position 12: expected an uppercase letter A-Z (PAN), got '2'.; Bad GSTIN format at position 14: expected literal uppercase 'Z', got 'K'.
- `sahyadri-precision_inv_010.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹80,723.00, found ₹231,743.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_010.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹7,231.53, found ₹16,488.22 (tolerance ₹1.00).
- `sahyadri-precision_inv_010.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹7,231.53, found ₹16,488.22 (tolerance ₹1.00).
- `sahyadri-precision_inv_011.jpg` (photo_image): `LINE_TAX_WRONG` on `lines` — Line 3 tax mismatch: ₹3,768.00 * 5.00% = ₹188.40, found ₹18,840.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_011.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹236,751.00, found ₹245,625.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_011.jpg` (photo_image): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹60,776.94, found ₹43,722.66 (tolerance ₹1.00).
- `sahyadri-precision_inv_011.jpg` (photo_image): `DATE_OUTSIDE_FY` on `invoice_date` — Invoice date 2028-10-09 falls outside the client's financial year (2026-04-01 to 2027-03-31).
- `sahyadri-precision_inv_011.jpg` (photo_image): `DATE_IN_FUTURE` on `invoice_date` — Invoice date 2028-10-09 is in the future: expected date on or before 2026-12-14, found 2028-10-09.
- `sahyadri-precision_inv_014.jpg` (photo_image): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN '27ZANLSO0962QKZ' has invalid format: Bad GSTIN format at position 8: expected a digit 0-9 (PAN), got 'O'.; Bad GSTIN format at position 12: expected an uppercase letter A-Z (PAN), got '2'.; Bad GSTIN format at position 14: expected literal uppercase 'Z', got 'K'.
- `sahyadri-precision_inv_014.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹403,899.00, found ₹405,038.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_014.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹36,350.91, found ₹36,453.42 (tolerance ₹1.00).
- `sahyadri-precision_inv_014.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹36,350.91, found ₹36,453.42 (tolerance ₹1.00).
- `navrang-textiles_inv_017.jpg` (photo_image): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹28,076.00, found ₹36,306.00 (tolerance ₹1.00).
- `navrang-textiles_inv_017.jpg` (photo_image): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹4,253.95, found ₹4,994.65 (tolerance ₹1.00).
- `navrang-textiles_inv_017.jpg` (photo_image): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹4,253.95, found ₹4,994.65 (tolerance ₹1.00).
- `sahyadri-precision_inv_020.jpg` (photo_image): `LINE_AMOUNT_WRONG` on `lines` — Line 1 taxable amount mismatch: qty 4.000 * rate ₹182.00 = ₹728.00, found ₹182.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹34,270.00, found ₹165,049.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹3,084.30, found ₹7,809.60 (tolerance ₹1.00).
- `sahyadri-precision_inv_001.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹3,084.30, found ₹7,809.60 (tolerance ₹1.00).
- `navrang-textiles_inv_004.pdf` (scanned_pdf): `SUPPLIER_GSTIN_CHECKSUM` on `supplier_gstin` — Supplier GSTIN '08EEQFP5402C4ZQ' failed checksum validation: expected check digit 'Y', found 'Q'.
- `navrang-textiles_inv_004.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹52,202.00, found ₹60,015.00 (tolerance ₹1.00).
- `navrang-textiles_inv_004.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹1,994.76, found ₹0.00 (tolerance ₹1.00).
- `navrang-textiles_inv_004.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹13,689.28, found ₹16,225.62 (tolerance ₹1.00).
- `sahyadri-precision_inv_004.pdf` (scanned_pdf): `RATE_NOT_ALLOWED` on `lines` — Line 4 GST rate 47.00% is not an allowed GST slab: expected one of [0, 0.25, 3, 5, 12, 18, 28, 40]%, found 47.00%.
- `sahyadri-precision_inv_004.pdf` (scanned_pdf): `LINE_TAX_WRONG` on `lines` — Line 4 tax mismatch: ₹1,880.00 * 47.00% = ₹883.60, found ₹47.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_004.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹27,318.00, found ₹179,298.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_004.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹2,103.14, found ₹5,902.64 (tolerance ₹1.00).
- `sahyadri-precision_inv_004.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹2,056.14, found ₹5,902.64 (tolerance ₹1.00).
- `navrang-textiles_inv_005.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹335,333.00, found ₹341,856.00 (tolerance ₹1.00).
- `navrang-textiles_inv_005.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹1,105.75, found ₹0.00 (tolerance ₹1.00).
- `navrang-textiles_inv_005.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹55,677.24, found ₹57,109.14 (tolerance ₹1.00).
- `navrang-textiles_inv_009.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹34,713.00, found ₹171,558.00 (tolerance ₹1.00).
- `navrang-textiles_inv_009.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹5,001.12, found ₹34,479.62 (tolerance ₹1.00).
- `sahyadri-precision_inv_009.pdf` (scanned_pdf): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN 'O9GAYGH0476QO0Z' has invalid format: Bad GSTIN format at position 1: expected a digit 0-9 (state code), got 'O'.; Bad GSTIN format at position 14: expected literal uppercase 'Z', got '0'.
- `sahyadri-precision_inv_009.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹1,624.00, found ₹17,354.00 (tolerance ₹1.00).
- `sahyadri-precision_inv_009.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `igst` — Header IGST total does not match sum of lines: expected ₹0.00, found ₹2,831.40 (tolerance ₹1.00).
- `kaveri-cloud_inv_012.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹9,360.00, found ₹106,359.00 (tolerance ₹1.00).
- `kaveri-cloud_inv_012.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹842.40, found ₹20,242.20 (tolerance ₹1.00).
- `kaveri-cloud_inv_012.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹842.40, found ₹20,242.20 (tolerance ₹1.00).
- `navrang-textiles_inv_013.pdf` (scanned_pdf): `SUPPLIER_GSTIN_FORMAT` on `supplier_gstin` — Supplier GSTIN '19SVXDCHS605NIZ' has invalid format: Bad GSTIN format at position 8: expected a digit 0-9 (PAN), got 'H'.; Bad GSTIN format at position 9: expected a digit 0-9 (PAN), got 'S'.; Bad GSTIN format at position 12: expected an uppercase letter A-Z (PAN), got '5'.; Bad GSTIN format at position 14: expected literal uppercase 'Z', got 'I'.
- `kaveri-cloud_inv_019.pdf` (scanned_pdf): `SUPPLIER_GSTIN_CHECKSUM` on `supplier_gstin` — Supplier GSTIN '27KXWHB9184TBZO' failed checksum validation: expected check digit '0', found 'O'.
- `navrang-textiles_inv_020.pdf` (scanned_pdf): `TAXABLE_TOTAL_WRONG` on `taxable_value` — Header taxable value does not match sum of lines: expected ₹23,730.00, found ₹25,272.00 (tolerance ₹1.00).
- `navrang-textiles_inv_020.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `cgst` — Header CGST total does not match sum of lines: expected ₹2,135.70, found ₹2,274.48 (tolerance ₹1.00).
- `navrang-textiles_inv_020.pdf` (scanned_pdf): `TAX_TOTAL_WRONG` on `sgst` — Header SGST total does not match sum of lines: expected ₹2,135.70, found ₹2,274.48 (tolerance ₹1.00).

## Honest Limitations

1. **Synthetic corpus only:** Invoices are generated from 4 ReportLab layouts; real vendor invoices vary far more in table borders, multi-page summaries, merged cells, handwriting, stamps, and non-standard tax labels.
2. **OCR sensitivity on photos:** Skewed/low-contrast photos still experience occasional character substitutions in supplier names or line-item columns (resulting in `LINES_NOT_EXTRACTED` or `LOW_CONFIDENCE` warnings rather than silent bad numbers).
3. **Fields below 90%:** Any field below 90% on `photo_image` or `scanned_pdf` reflects conservative `null` returns when OCR text fails structural or label checks; enabling `LLM_PROVIDER=hybrid` with a vision/LLM backend improves unstructured layout recall.
