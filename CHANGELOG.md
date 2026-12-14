# Changelog

All notable user-visible changes to TaxPilot are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - 2026-12-14

### Added
- **Multi-client GST purchase-invoice inbox:** Client onboarding with live GSTIN checksum/state validation, FY `2026-27` setup, and per-client invoice inbox with HTMX live status polling.
- **Multi-format document intake:** Single/bulk web uploads and polling watched-folder intake (`WATCH_ENABLED`) with two-scan file stability and `processed/` / `rejected/` routing.
- **Extraction & OCR pipeline:** Direct `pdfplumber` text/table extraction for text PDFs, `pypdfium2` + Tesseract OCR (`--psm 6` / `--psm 4` fallback) with deskewing and adaptive thresholding for scanned PDFs and photos, offline `RuleExtractor`, and optional `gemini` / `openai` / `ollama` / `hybrid` LLM modes.
- **27 GST validation rules:** Checks covering GSTIN format/checksum/state, intra-state CGST+SGST vs. inter-state IGST, line arithmetic, allowed GST rate slabs, header/total tolerances, round-off bounds, FY date bounds, duplicate invoice/file detection, and low-confidence review routing.
- **Side-by-side review queue:** Sticky document preview (zoom, rotate, multi-page) beside grouped editable fields, inline validation hints, optimistic concurrency (`version`), human-edited markers, reject/reopen workflows, bulk approve, and override-reason approvals.
- **Accounting exports & Monthly Purchase Register:** UTF-8 BOM CSV exports (invoices and line items), XSD-validated Tally-compatible XML voucher & party-ledger import, and an HTML/printable/CSV Monthly Purchase Register with independent SQL reconciliation.
- **Operations & administration CLI (`python -m app.cli`):** `migrate`, `seed`, `import-samples`, `create-admin`, `check`, `verify-audit`, `backup`, and `restore`, plus Docker (`Dockerfile`, `docker-compose.yml`) and Windows/Linux/macOS install scripts.
- **150-invoice synthetic corpus & accuracy report:** Reproducible text-PDF, scanned-PDF, and photo-image generator (`scripts/generate_samples.py`) plus main (150) and held-out (60) evaluation in `docs/ACCURACY_REPORT.md`.

### Changed
- **Ledger-paper UI & polish:** Light-only high-contrast design system with self-hosted IBM Plex Sans/Mono fonts, fixed non-scrolling sidebar, dedicated client dashboard with SVG monthly chart, and user administration summary & client-access pills.
- **Extraction accuracy pass:** Improved `supplier_name`, `buyer_name`, `invoice_number`, and OCR line-item parsing using generic border-noise cleanup, two-column party splitting, and 6-column intra-state OCR row support.

### Fixed
- Removed calculated fallbacks for missing printed monetary totals so missing fields return `None` (`0.0` confidence) and are flagged by `REQUIRED_FIELD_MISSING` rather than masked.
- Preserved keyboard focus after inline field edits, stabilized zoom scroll position, and surfaced expired-session notices (`"Your session expired. Sign in again."`) and HTMX network errors.

### Security
- **Session authentication & RBAC:** Argon2id password hashing, signed `HttpOnly` `SameSite=Lax` cookies with `session_version` invalidation, brute-force lockout, CSRF protection, and strict CSP/security headers.
- **Structural client isolation:** Centralized client-scoped queries in `app/web/auth.py` returning `404` on cross-client access, enforced by AST lint tests.
- **Upload & worker hardening:** Magic-byte vs. extension verification, streaming size/batch caps, encrypted/corrupt/oversize PDF rejection, Pillow decompression-bomb limits, subprocess timeouts, stuck-document recovery, and rotating logs with secret redaction.
- **Tamper-evident audit trail:** SHA-256 hash-chained `audit_log` (`prev_hash`, `row_hash`) with SQLite/PostgreSQL `BEFORE UPDATE` / `BEFORE DELETE` triggers and `verify-audit` integrity checks.

## Known Limitations
- **Synthetic data only:** All 150 main and 60 held-out sample invoices are synthetically generated (4 ReportLab templates + Pillow scan/photo degradations); real-world vendor invoices vary more widely in layout and print quality.
- **OCR accuracy on scans and photos:** On `LLM_PROVIDER=rule`, main-set accuracy is `92.7%` for `supplier_name`, `94.0%` for `invoice_number`, `96.7%` for `total_amount`, and `72.7%` for `line_taxable_value` (`63.3%` on the untuned 60-invoice held-out set, with `84.62%` planted-error recall due to OCR character substitutions on degraded photos).
- **Tally XML compatibility:** Generated XML is validated against the bundled `schemas/tally_import.xsd` and checked for exact `0.00` voucher balance, but was **not** test-imported into a live TallyPrime desktop instance; test-import into a sample Tally company before production use.
- **Database sizing:** SQLite is the default and is recommended for small CA offices / single-node deployments; high-concurrency multi-worker deployments should configure PostgreSQL via `DATABASE_URL`.
