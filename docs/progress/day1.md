# Day 1 Progress Report

## What Was Built

1. **Project Scaffold & Configuration**
   - Pinned dependencies in `requirements.txt` / `requirements-dev.txt`, `pyproject.toml` (pytest & ruff config), `.env.example`, `.gitignore`, `README.md`, and PowerShell bootstrap script `scripts/dev.ps1`.
   - `app/config.py` (`pydantic-settings`), `app/logging_config.py` (structured logs), `app/db.py` (SQLAlchemy 2.x + SQLite `PRAGMA foreign_keys=ON`), and `app/main.py` (`GET /health`).

2. **Data Model, Migrations, Schemas & Seed**
   - SQLAlchemy 2.x `Mapped[]` models in `app/models/`: `users`, `clients`, `client_members`, `financial_years`, `documents`, `invoices`, `invoice_lines`, `validation_results`, and `audit_log`, using `Numeric(14, 2)` / `Numeric(14, 3)` / `Numeric(5, 2)` (`Decimal` only, zero floats).
   - Initial Alembic migration (`ce0e078839d2_create_initial_schema.py`).
   - Strict `InvoiceExtraction` and `InvoiceLineExtraction` Pydantic v2 schemas in `app/schemas/extraction.py`.
   - Idempotent seed script `scripts/seed.py` creating `admin@demo.local`, `staff.west@demo.local`, `staff.south@demo.local`, 3 valid-GSTIN clients (`24` Gujarat, `27` Maharashtra, `29` Karnataka), and FY `2026-27`.

3. **Pure-Python GST Package (`app/gst/`)**
   - `state_codes.py`: 37 Indian GST state/UT codes and name/code resolution.
   - `gstin.py`: format regex, mod-36 checksum calculation/verification, explicit positional validator (`validate_gstin`), synthetic generator (`generate_fake_gstin`), and checksum corrupter (`corrupt_checksum`).
   - `money.py`: `ROUND_HALF_UP` `Decimal` rounding (`to_money`) and nearest-rupee `round_to_nearest_rupee` / `calculate_round_off` (`±0.50`).
   - `rates.py`: config-backed GST rate slabs (`0, 0.25, 3, 5, 12, 18, 28, 40`) and ₹1.00 tolerances.

4. **Multi-Format Synthetic Sample Corpus (`app/samples/`, `scripts/generate_samples.py`)**
   - Generated 150 reproducible invoices (`seed=20261211`, April–November 2026) across the 3 seeded clients and 4 ReportLab layouts (`classic_boxed`, `modern_banner`, `compact_grid`, `split_header`):
     - `90` text PDFs, `27` image-only scanned PDFs (`pypdfium2` 200 DPI + `±1.5°` tilt, paper tint, noise, mild blur), and `33` photo JPG/PNG images (`±4°` rotation, perspective skew, uneven lighting, optional shadow band, JPEG compression).
     - `90` clean invoices and `60` invoices with `64` planted errors across all 11 error categories, recorded in `sample_data/manifest.json`.

5. **Text-PDF Extraction & Upload Pipeline (`app/extraction/`, `app/services/uploads.py`)**
   - `pdf_text.py` (`pdfplumber` text + table extraction and `has_text_layer` detection).
   - `rule_extractor.py` (generic label + block-context party classification + header-mapped table parser).
   - `llm_extractor.py` (`gemini` / `openai` / `ollama` via `httpx`, `temperature=0`, strict schema, 1 retry on validation error, fallback to `RuleExtractor`, zero API key logging).
   - `pipeline.py` (`process_document` via FastAPI `BackgroundTasks`, FY assignment, invoice number normalization, audit logging).
   - `uploads.py`: multi-file validation (extension, `MAX_UPLOAD_MB`, magic-byte check), SHA-256 storage under `STORAGE_DIR/<client_id>/<sha256>.<ext>`.

6. **Day 1 Server-Rendered UI (`app/web/`)**
   - `base.html`, `styles.css`, and vendored `htmx.min.js`: top bar with `"GST Invoice Inbox"`, client switcher, and nav.
   - `/clients` directory + client creation form validating GSTIN and deriving `state_code`.
   - `/clients/{id}/inbox` with multi-file drag-and-drop upload, per-file accepted/rejected results, empty state, and 3-second HTMX polling while documents are `uploaded` or `processing`.
   - `/invoices/{id}` two-column read-only detail view with `pypdfium2` PNG preview (`/invoices/{id}/preview`), extraction method/provider badges, and `< 0.80` low-confidence highlighting.
   - Centralized Day 1 `get_current_user` stub and client-isolation helpers in `app/web/auth.py`.

## Verification & Extraction Accuracy

- **Test Suite (`pytest -v -s`)**: `52 passed` (`ruff check .`: `All checks passed!`).
- **RuleExtractor Clean Text-PDF Accuracy (`tests/test_extraction_corpus.py`, 55 clean text PDFs out of 90 text PDFs)**:
  - `supplier_gstin`: **55/55 (100.0%)**
  - `invoice_number`: **55/55 (100.0%)**
  - `invoice_date`: **55/55 (100.0%)**
  - `taxable_value`: **55/55 (100.0%)**
  - `total_amount`: **55/55 (100.0%)**
  - `place_of_supply_code`: **55/55 (100.0%)**
  - `line_count`: **55/55 (100.0%)**
- **Live Server E2E Check**:
  - Uploaded 5 clean text PDFs for `navrang-textiles`; all 5 transitioned to `extracted` and rendered accurate fields and PNG previews on `/invoices/{id}`.
  - Uploaded a `.exe` disguised as `.pdf` (rejected HTTP `400` on magic-byte mismatch) and a 25 MB PDF (rejected HTTP `413` on size limit).

## Known Limitations
- **No OCR yet for scans/photos**: Documents without an embedded text layer (`scanned_pdf` and `photo_image`) fail cleanly with an explicit message requesting OCR; `tesseract` is also not yet installed on the local Windows dev machine (`GET /health` reports `tesseract: missing`).
- **No user login/session auth yet**: `app/web/auth.py` returns the seeded admin user (`admin@demo.local`) until real session cookies and login routes are added on Day 4.
- **No GST rule validation or review editing yet**: Extracted invoices remain at `extracted` status without running GST rule checks (`validation_results`) or editable review queue forms.
- **No exports or watched folder yet**: CSV, Tally XML, monthly purchase register, and watched-folder ingestion are scheduled for Days 3–4.

## Plan for Day 2
1. **OCR Ingestion & Preprocessing (`app/extraction/ocr.py`)**:
   - Rasterize scanned PDFs via `pypdfium2` at 200+ DPI and preprocess images (`Pillow` grayscale/contrast/deskew) before invoking `pytesseract`.
   - Wire `ocr_handler` into `app/extraction/pipeline.py` so `scanned_pdf` and `photo_image` documents run through OCR + `RuleExtractor`/`LLMExtractor` automatically.
2. **GST Validation Engine (`app/gst/validator.py`)**:
   - Implement all 11 GST validation rules (`GSTIN_CHECKSUM`, `GSTIN_FORMAT`, `TAX_TYPE_MISMATCH`, `CGST_SGST_UNEQUAL`, `LINE_AMOUNT_WRONG`, `TAXABLE_TOTAL_WRONG`, `TAX_AMOUNT_WRONG`, `GRAND_TOTAL_WRONG`, `ROUND_OFF_EXCESSIVE`, `POS_STATE_MISMATCH`, `DUPLICATE`) returning structured findings (`severity`, `field`, `message`, `expected`, `actual`).
   - Persist `validation_results` in `process_document` and automatically route invoices with validation errors or low confidence to `needs_review`.
3. **Day 2 Validation Benchmark**:
   - Run the validator against the full 150-invoice `sample_data/manifest.json` corpus to verify precision/recall against all planted error codes.
