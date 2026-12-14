# TaxPilot Architecture

## 1. System Overview & Components

TaxPilot is a server-rendered FastAPI monolith structured into clear layers:

- **Web & Presentation (`app/web/`):** FastAPI routes (`clients`, `inbox`, `invoices`, `exports`, `register`, `auth`, `ui_extras`), Jinja2 templates, HTMX partial polling, and self-hosted CSS/JS/fonts.
- **Security & Isolation (`app/web/auth.py`, `app/services/auth.py`):** Argon2id password hashing, signed cookie sessions with `session_version` revocation, CSRF validation, brute-force rate limiting (`login_attempts`), and centralized client-scoped query helpers.
- **Intake & Worker (`app/services/uploads.py`, `app/services/watch_folder.py`, `app/worker.py`):** Streaming upload validation (magic bytes, size/page/pixel limits, SHA-256 deduplication), polling watched-folder intake, and a persistent multi-threaded background worker (`DocumentWorker`) with heartbeat and stuck-document recovery.
- **Extraction (`app/extraction/`):** Routes text PDFs to `pdfplumber` (`has_text_layer=True`) and scans/photos to `pypdfium2` + Tesseract OCR (`ocr.py`), then structures `InvoiceExtraction` via deterministic `RuleExtractor` or optional LLM/hybrid extractors (`llm_extractor.py`).
- **GST Domain & Validation (`app/gst/`, `app/validation/`):** Pure-Python GSTIN checksum, state-code, and `Decimal` money utilities feeding a 27-rule registry (`RULE_REGISTRY`) and financial-year-scoped duplicate detector (`duplicates.py`).
- **Review & Exports (`app/services/review.py`, `app/exports/`):** Optimistic-concurrency field/line editing, override-reason approvals, UTF-8 BOM CSV exports, XSD-validated Tally XML vouchers, and reconciled Monthly Purchase Registers.

## 2. Data Flow: Upload to Export

```text
  [Web Upload] or [Watched Folder (2-scan stable)]
                        |
                        v
        app/services/uploads.py (stream + magic bytes + SHA-256)
                        |  creates Document(status=UPLOADED) + AuditLog
                        v
        app/worker.py (DocumentWorker claims oldest UPLOADED)
                        |
          +-------------+-------------+
          | text layer                | scan / photo
          v                           v
    pdfplumber (text/tables)    pypdfium2 + Tesseract OCR
          +-------------+-------------+
                        |
                        v
     RuleExtractor / LLM / Hybrid -> Invoice + InvoiceLine rows
                        |
                        v
     app/validation/ (27 GST rules + FY duplicate check)
          |                                   |
          | no errors & conf >= 0.80          | error or LOW_CONFIDENCE
          v                                   v
      EXTRACTED                         NEEDS_REVIEW
          |                                   |
          +--------> Side-by-Side Review <----+
                        |  (human edits + override reason -> AuditLog)
                        v
                    APPROVED
                        |
          +-------------+-------------+
          v             v             v
      CSV Export    Tally XML    Purchase Register
                    (XSD check)  (SQL reconciliation)
```

## 3. Data Model Overview

- `users`, `clients`, `client_members`, `client_settings`, `financial_years`, `login_attempts`: Multi-tenant access control (staff isolated via `client_members`), FY boundaries (`1 Apr`–`31 Mar`), and Tally ledger mappings.
- `documents`: Tracks original filename, SHA-256-keyed `stored_path`, `source` (`upload` | `watch_folder`), and lifecycle `status`.
- `invoices` & `invoice_lines`: Store `Numeric(14, 2)` monetary amounts (`Numeric(14, 3)` quantities), `invoice_number_normalized`, `field_confidence` JSON, `edited_fields`, and `version` for optimistic concurrency. Duplicate invoices are stored and flagged rather than blocked by a unique constraint.
- `validation_results`: Versioned per `run_id` with `severity` (`error` | `warning`), `rule_code`, `expected`, and `actual`.
- `exports` & `audit_log`: Immutable export history and SHA-256 hash-chained (`prev_hash`, `row_hash`) audit records protected by DB `BEFORE UPDATE` / `BEFORE DELETE` triggers.

## 4. Key Design Choices & Trade-offs

1. **Rule-based extraction by default (`LLM_PROVIDER=rule`):** Guarantees offline, zero-cost, deterministic operation suitable for sensitive CA client data. *Trade-off:* lower recall on unseen or heavily skewed photo layouts compared to cloud vision/LLM models (`hybrid` mode).
2. **`Decimal` / `Numeric(14, 2)` everywhere:** Eliminates binary floating-point rounding drift in tax splits and register totals. *Trade-off:* slightly more verbose arithmetic and explicit serialization.
3. **Structural client isolation (`app/web/auth.py`):** Centralizing scoped queries and returning `404` on unauthorized IDs prevents cross-client data leaks and existence probing, verified by AST lint tests.
4. **Hash-chained append-only `audit_log`:** Detects out-of-band tampering via `verify-audit`, while keeping operations simple on SQLite. *Trade-off:* a host administrator with raw OS/SQLite file access can rewrite the entire database, and SQLite writes serialize under a lock (sufficient for small/medium CA offices; switch `DATABASE_URL` to PostgreSQL for larger teams).
