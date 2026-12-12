# Day 3 Progress Report

## What Was Built
1. **Data Model & Migration (`5b1c2d3e4f5a`)**:
   - Added `Invoice.status` (`InvoiceStatus`: `extracted`, `needs_review`, `approved`, `rejected`), `version` (optimistic concurrency), `review_note`, `override_reason`, `rejected_reason`, `exported_at`, and `edited_fields`.
   - Added `ClientSettings` (one row per client with Tally company and ledger mappings, auto-created on client creation and in `scripts/seed.py`).
   - Added `Export` (`ExportKind`: `csv`, `tally_xml`, `register_csv`, `register_html`) stored under `STORAGE_DIR/exports/<client_id>/`.
2. **Review Service & Routes (`app/services/review.py`, `app/web/routes/invoices.py`)**:
   - `update_invoice_field`, `update_line`, `add_line`, `delete_line`, `approve_invoice` (with >=10-char override reason when errors remain), `reject_invoice`, `reopen_invoice` (`REEXPORT_NEEDED` warning if already exported), `bulk_approve`, and `next_in_queue`.
   - Optimistic concurrency (`ConflictError`), locked approved invoices, transactional `AuditLog` entries, and 404 isolation for unauthorized clients.
3. **Exports & Purchase Register (`app/exports/`)**:
   - `csv_export.py`: UTF-8 with BOM, plain 2-place decimals, formula-injection guard on text fields, invoice & line-item variants, export preview and history.
   - `tally_xml.py` + `schemas/tally_import.xsd` + `scripts/validate_tally_xml.py`: `lxml`-built party ledger masters + balanced purchase vouchers validated against XSD, plus `/clients/{id}/settings` admin UI.
   - `register.py` + `/clients/{id}/register`: FY/month-filtered register, tax-type/rate/top-supplier summaries, independent SQL `SUM` reconciliation, CSV & A4-landscape printable HTML exports.
4. **UI Polish & Design System**:
   - Modular CSS (`tokens.css`, `base.css`, `components.css`, `pages.css`), SVG sprite (`icons.svg`), Jinja macros (`macros/ui.html`), collapsible sidebar shell, `inr`/`date_table`/`datetime_detail` filters, dark mode, and accessibility improvements.

## Known Limitations
- Full session-based login (`POST /login` authentication) and per-user RBAC enforcement across all endpoints are scheduled for Day 4 (`get_current_user` currently defaults to the seeded admin outside test overrides).

## Plan for Day 4
- Implement cookie/session authentication (`POST /login`, `POST /logout`, `itsdangerous` signed sessions) and password hashing verification.
- Enforce staff per-client isolation across every route and add multi-user end-to-end tests.
- Add watched-folder ingestion, Docker packaging, and final clean-machine README verification.
