# TaxPilot — Project Brief

## Overview
TaxPilot is a multi-client GST purchase-invoice inbox built for a Chartered Accountant (CA) firm as a 5-day assessment project. It automates ingestion, extraction, GST rule validation, human-in-the-loop review, and export of purchase invoices across multiple isolated client workspaces, with an emphasis on fast, clean installation (under 15 minutes from `README` on a clean machine).

## Core Workflow

1. **Ingestion**
   - Staff upload single or bulk PDFs and invoice images via the web UI.
   - Optional watched-folder ingestion for automated batch pickup.

2. **Field Extraction**
   - **Text PDFs:** Parsed directly for embedded text (`pdfplumber`).
   - **Scanned PDFs & Images:** Rendered (`pypdfium2`) and processed via Tesseract OCR (`pytesseract`).
   - **Structuring:** Extracted text is structured into a strict Pydantic schema using an LLM or local model.

3. **GST Rule Validation**
   - GSTIN format and checksum verification.
   - State code vs. Place of Supply consistency.
   - Tax split logic: `CGST + SGST` (intra-state) vs. `IGST` (inter-state).
   - Line-item totals, tax calculations, and rounding checks.
   - Duplicate invoice detection within a client's financial year.

4. **Review Queue**
   - Invoices that fail validation or have low extraction confidence are routed to a review queue.
   - Side-by-side review screen displaying the source document next to editable extracted fields, with clear explanations of every failed validation rule.

5. **Exports**
   - Approved invoices exportable as:
     - CSV
     - Tally-compatible XML voucher import
     - Monthly purchase register

## Platform & Operational Requirements
- **Authentication & Isolation:** Staff logins with strict per-client data isolation.
- **Auditability:** Immutable audit log recording every field edit (who, when, before/after values).
- **Observability:** Processing status dashboard showing ingestion, validation, review, and approval counts/states.
- **Sample Data:** Ships with 150 synthetic invoices containing planted errors to demonstrate extraction and validation behavior out of the box.
- **Setup Target:** Installable and runnable on a clean machine from the `README` in under 15 minutes.

## Out of Scope
- Direct GST portal filing (GSTR-2B reconciliation / uploads).
- Sales / outward invoices.
- E-invoice IRN generation or verification.
