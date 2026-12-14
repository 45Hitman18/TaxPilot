# TaxPilot — GST Purchase-Invoice Inbox

## 1. What This Is

TaxPilot is a multi-client GST purchase-invoice inbox for Chartered Accountant (CA) firms. Staff upload purchase invoice PDFs or images (or drop them into a watched folder), and the app extracts header and line-item fields, validates them against 27 GST rules, routes doubtful invoices to a side-by-side review queue, and exports approved bills as CSV, Tally-compatible XML, and a monthly purchase register.

It is built for CA firm staff (restricted to assigned clients) and firm administrators (full client, user, and audit access). **Out of scope:** TaxPilot does not file returns on the GST portal, does not generate sales invoices, and does not fetch or verify e-invoice IRNs. All bundled sample invoices are 100% synthetic.

---

## 2. Quick Start with Docker

**Requirement:** Docker Desktop (Windows/macOS) or Docker Engine with Compose (Linux) must be installed and running. No `.env` file is required (`DEMO_MODE=true`, `LLM_PROVIDER=rule`, and `WATCH_ENABLED=true` are set in `docker-compose.yml`).

```powershell
cd TaxPilot
docker compose up --build
```

- **Expected output:** The container installs `tesseract-ocr`, runs `alembic upgrade head`, seeds 3 demo clients and 3 demo accounts, imports 150 synthetic sample invoices, and starts Uvicorn on port `8000`.
- **Typical first-run time:** ~3–5 minutes (subsequent starts skip seeding and boot in a few seconds).
- **URL:** `http://127.0.0.1:8000`
- **Demo logins:**
  - Admin (all 3 clients): `admin@demo.local` / `DemoAdmin#2026`
  - Staff West (Gujarat 24 & Maharashtra 27): `staff.west@demo.local` / `DemoStaff#2026`
  - Staff South (Karnataka 29): `staff.south@demo.local` / `DemoStaff#2026`

To stop and remove all container data and volumes:

```powershell
docker compose down -v
```

---

## 3. Quick Start Without Docker

### Windows (PowerShell)

1. Install **Python 3.11+** from `https://www.python.org/downloads/windows/` (check *Add Python to PATH*).
2. Install **Tesseract OCR**:
   ```powershell
   winget install UB-Mannheim.TesseractOCR
   ```
   (Or download from `https://github.com/UB-Mannheim/tesseract/wiki`; default path is `C:\Program Files\Tesseract-OCR\tesseract.exe`.)
3. Run the installer and start the server:
   ```powershell
   .\scripts\install.ps1
   .\scripts\run.ps1
   ```
   Open `http://127.0.0.1:8000`.

### macOS / Linux

1. Install **Python 3.11+** and **Tesseract OCR** (`sudo apt-get install -y tesseract-ocr tesseract-ocr-eng` on Debian/Ubuntu, or `brew install tesseract` on macOS).
2. Run:
   ```bash
   chmod +x scripts/install.sh scripts/run.sh
   ./scripts/install.sh
   ./scripts/run.sh
   ```

---

## 4. First Five Minutes (Demo Walkthrough)

1. Open `http://127.0.0.1:8000/login` and sign in as `staff.west@demo.local` / `DemoStaff#2026` (or click **Staff West (GJ & MH)** under *Quick Demo Sign-In* when `DEMO_MODE=true`).
2. Notice you only see **Navrang Textiles Pvt Ltd** (24) and **Sahyadri Precision Engineering LLP** (27) — Karnataka (29) is hidden.
3. Open **Inbox** and click the **Needs review** stat card to filter flagged invoices.
4. Click an invoice to open the side-by-side **Review** screen. Inspect the red error banner (for example `SUPPLIER_GSTIN_CHECKSUM` or `GRAND_TOTAL_WRONG`), edit the field, and click **Save**.
5. Once errors are resolved (or after entering a 10+ character override reason), click **Approve**.
6. Click **Exports**, preview approved invoices, and download **CSV** or **Tally XML**.
7. Open **Register** to view the monthly Purchase Register, tax-type breakdown, and independent DB reconciliation check.

---

## 5. Configuration

All settings are loaded from environment variables (or `.env`) via `app/config.py`. See `.env.example` for safe defaults.

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./data/gst_inbox.db` | SQLAlchemy database URL |
| `STORAGE_DIR` | `./data/uploads` | Root folder for uploaded files and exports |
| `MAX_UPLOAD_MB` | `20` | Maximum size per uploaded file (MB) |
| `MAX_BATCH_FILES` | `200` | Maximum files per upload request |
| `MAX_BATCH_MB` | `500` | Maximum total size per upload request (MB) |
| `MAX_PDF_PAGES` | `30` | Maximum allowed pages per PDF |
| `PROCESS_TIMEOUT_SECONDS` | `120` | Extraction timeout per document (seconds) |
| `MIN_FREE_MB` | `500` | Minimum free disk space required for uploads (MB) |
| `MAX_IMAGE_PIXELS` | `40000000` | Pillow pixel limit (decompression-bomb guard) |
| `ALLOWED_EXTENSIONS` | `pdf,png,jpg,jpeg,tif,tiff` | Allowed upload extensions (verified by magic bytes) |
| `TESSERACT_CMD` | *(empty)* | Explicit path to `tesseract.exe` on Windows |
| `LLM_PROVIDER` | `rule` | `rule` (offline), `gemini`, `openai`, `ollama`, or `hybrid` |
| `HYBRID_LLM_PROVIDER` | `gemini` | Secondary LLM backend when `LLM_PROVIDER=hybrid` |
| `LLM_API_KEY` | *(empty)* | API key for `gemini` or `openai` (never logged) |
| `LLM_MODEL` | *(empty)* | Optional model override for LLM provider |
| `OLLAMA_URL` | `http://localhost:11434` | Base URL for local Ollama server |
| `LLM_TIMEOUT_SECONDS` | `30.0` | HTTP timeout for LLM calls (seconds) |
| `LLM_CACHE_DIR` | *(empty)* | Optional directory to cache LLM responses by SHA-256 |
| `SECRET_KEY` | *(auto-generated)* | Session signing key (persisted to `data/.secret_key` if unset) |
| `COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS |
| `DEMO_MODE` | `false` | Enables demo seed logins and Quick Demo Sign-In buttons |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `WORKER_THREADS` | `2` | Background extraction worker threads |
| `WORKER_POLL_INTERVAL_SECONDS` | `0.5` | Worker polling interval when queue is idle |
| `WATCH_ENABLED` | `false` | Enable polling watched-folder intake |
| `WATCH_DIR` | `./data/watch` | Root directory for per-client drop folders |
| `WATCH_INTERVAL_SECONDS` | `10.0` | Polling interval for watched folders (seconds) |
| `GST_ALLOWED_RATES` | `0,0.25,3,5,12,18,28,40` | Allowed GST rate slabs (%) |
| `GST_LINE_TOLERANCE` | `1.00` | Rupee tolerance for line-level checks |
| `GST_INVOICE_TOLERANCE` | `1.00` | Rupee tolerance for header/total checks |
| `CONFIDENCE_THRESHOLD` | `0.80` | Confidence below this triggers `LOW_CONFIDENCE` warning |

> **Privacy note:** When `LLM_PROVIDER` is `gemini`, `openai`, or `hybrid`, extracted invoice text is sent to that external API. For real client data that must stay on-premise, keep `LLM_PROVIDER=rule` (100% offline) or use a local `ollama` model.

---

## 6. Using It

- **Clients & Financial Years:** Manage buyer clients on `/clients` (GSTIN format, state code, and checksum are validated on creation, and FY `2026-27` + default settings + watch folder are created automatically).
- **Uploading & Watched Folder:** Upload single or bulk PDFs/images from `/clients/{id}/inbox`, or enable `WATCH_ENABLED=true` and drop files into `data/watch/<client-slug>/`. Files are picked up after 2 stable scans and moved to `processed/YYYY-MM/` or `rejected/` with a `.reason.txt` file.
- **Review Queue & Validation Rules:** `/clients/{id}/review` and `/invoices/{id}` show the document beside editable fields and all 27 GST rules (see [docs/VALIDATION_RULES.md](docs/VALIDATION_RULES.md)).
- **Approving with Override:** Clean invoices approve directly. Invoices with open errors require a 10+ character override reason, which is audited and exported.
- **Exports & Purchase Register:** Download **CSV** (invoices or line items, UTF-8 BOM, CSV-injection safe), **Tally XML**, and the **Monthly Purchase Register** (HTML/print + CSV with independent SQL reconciliation).
- **Dashboard & Audit Log:** `/clients/{id}/dashboard` summarizes statuses, approved totals, monthly volume, and top failing rules. `/clients/{id}/audit` and `/admin/audit` (admin-only) provide filtered, paginated, CSV-exportable audit logs with a **Verify integrity** button.
- **User Administration:** Admins manage staff accounts, client memberships, active status, and password resets at `/admin/users`.

---

## 7. Tally Export

TaxPilot generates Tally-compatible voucher import XML containing:
- `ENVELOPE > HEADER > TALLYREQUEST ("Import Data")` and `REPORTNAME ("Vouchers")`
- Optional `LEDGER` master creation (`Sundry Creditors`) before vouchers when `create_party_ledgers` is enabled
- One `VOUCHER` (`Purchase`) per approved invoice with balanced party credit, purchase debit, Input CGST/SGST/IGST/Cess debits, and Round Off entry (asserted to sum to `0.00`)

Ledger names and company name are configured per client at `/clients/{id}/settings` (admin-only).

**Honest verification status:** Every generated XML file is validated against [schemas/tally_import.xsd](schemas/tally_import.xsd) (which describes the documented Tally import structure generated by this app; Tally Solutions does not publish an official XSD) and tested for exact `0.00` voucher balance. **It has not been test-imported into a live TallyPrime desktop instance** in this environment—always test-import into a sample Tally company before production use. You can validate any XML file manually with:

```powershell
.\.venv\Scripts\python.exe scripts\validate_tally_xml.py path\to\export.xml
```

---

## 8. Data and Security

- **Storage:** SQLite DB at `data/gst_inbox.db`, uploaded/exported files at `data/uploads/<client_id>/<sha256>.<ext>`, logs at `data/logs/app.log` (10 MB × 5 rotating), and backups at `data/backups/`.
- **Per-Client Isolation:** Staff access is enforced centrally through `require_client_access` and `app/web/auth.py` helpers; cross-client IDs return `404` so existence is not leaked. See [docs/SECURITY.md](docs/SECURITY.md).
- **Authentication & CSRF:** Argon2id password hashing (min 10 chars), signed `HttpOnly` `SameSite=Lax` sessions, brute-force lockout (5 failures/email or 20/IP in 10 min), CSRF tokens on mutations, and strict CSP headers.
- **Tamper-Evident Audit Chain:** `audit_log` rows are SHA-256 hash-chained (`prev_hash`, `row_hash`) and protected by SQLite/PostgreSQL `BEFORE UPDATE` and `BEFORE DELETE` triggers. Verify via `/clients/{id}/audit` or:
  ```powershell
  .\.venv\Scripts\python.exe -m app.cli verify-audit
  ```
- **Backups & Restore:**
  ```powershell
  .\.venv\Scripts\python.exe -m app.cli backup
  .\.venv\Scripts\python.exe -m app.cli restore data\backups\taxpilot_backup_YYYYMMDD_HHMMSS.zip
  ```
- **Security Limitations:** Hash chaining detects out-of-band tampering or row deletion, but does not prevent a database owner with full SQL/filesystem access from dropping triggers and rewriting the entire chain.

---

## 9. Accuracy

Evaluated with `LLM_PROVIDER=rule` on **100% synthetic invoices** (ReportLab + Pillow degradation; real-world vendor layouts will vary):

- **Main Set (150 invoices, `seed=20261211`):**
  - Text PDFs: `100.0%` on GSTINs, invoice number, date, place of supply, taxable value, taxes, total, and line items (`96.7%` `supplier_name`)
  - Overall across all 3 formats: `supplier_name` `92.7%`, `invoice_number` `94.0%`, `total_amount` `96.7%`, `lines_count` `76.7%`, `line_taxable_value` `72.7%`
  - Planted-error recall: `64/64 (100.00%)`
- **Held-Out Set (60 invoices, `seed=999`, untuned):**
  - Overall: `supplier_name` `86.7%`, `invoice_number` `88.3%`, `total_amount` `98.3%`, `lines_count` `65.0%`
  - Planted-error recall: `22/26 (84.62%)`

Full breakdown and limitations: [docs/ACCURACY_REPORT.md](docs/ACCURACY_REPORT.md).

---

## 10. Running the Tests

Install dev dependencies (`.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`), then run:

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest -m "not slow"
.\.venv\Scripts\python.exe -m pytest -m slow
.\.venv\Scripts\python.exe -m pytest -m "not slow" --cov=app --cov-report=term-missing
```

---

## 11. Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| Tesseract OCR not found | Tesseract not installed or not on `PATH` | Install Tesseract and set `TESSERACT_CMD` in `.env`, then run `python -m app.cli check` |
| Port `8000` already in use | Another process is bound to `8000` | Stop the other process or run `uvicorn app.main:app --port 8001` |
| Docker fails to connect to daemon | Docker Desktop is not running | Start Docker Desktop and re-run `docker compose up --build` |
| Permission error on `data/` | Volume or folder is read-only | Ensure current user (or container user `taxpilot`) owns `data/` |
| `Too many attempts` on login | 5 failed logins for email or 20 from IP in 10 min | Wait the indicated minutes and retry with the correct password |
| Upload rejected (`not a PDF` / size) | Extension/magic-byte mismatch, encrypted PDF, or > `MAX_UPLOAD_MB` | Upload an unencrypted PDF/PNG/JPG/TIFF within the configured size/page limit |
| Document stuck in `processing` | Worker interrupted mid-OCR | Wait 60s for automatic `stuck_recovery` or restart the app; use **Retry** if marked `Failed` |
| LLM provider unreachable | Invalid `LLM_API_KEY` or Ollama not running | Check `.env` or set `LLM_PROVIDER=rule` for offline extraction |
| Tally XML fails validation | Unbalanced voucher or missing company/ledger name | Fix invoice amounts in Review, verify `/clients/{id}/settings`, and run `validate_tally_xml.py` |
| Reset demo data | Database modified during testing | Stop server, delete `data/`, and run `python -m app.cli migrate`, `seed`, `import-samples` |

---

## 12. Updating and Uninstalling

### Updating

1. Back up first:
   ```powershell
   .\.venv\Scripts\python.exe -m app.cli backup
   ```
2. Pull or extract the updated code and install requirements (`pip install -r requirements.txt`).
3. Run migrations (`python -m app.cli migrate`, or restart the Docker container which runs migrations automatically).

### Uninstalling

- **Docker:**
  ```powershell
  docker compose down -v
  ```
- **Windows (native):**
  ```powershell
  .\scripts\uninstall.ps1
  ```

---

## 13. Project Layout, Licence & Third-Party Notices

```text
TaxPilot/
├── app/                # FastAPI app, config, DB, models, schemas, services, GST rules, extraction, exports, web UI
├── alembic/            # Database migrations
├── docker/             # Container entrypoint script
├── docs/               # Security, validation rules, accuracy report, progress logs
├── sample_data/        # 150 synthetic sample invoices and manifest.json
├── schemas/            # Tally import XSD schema
├── scripts/            # Installers, seed, generator, evaluator, CLI helpers
└── tests/              # Unit, integration, isolation, auth, property, and smoke tests
```

- **Licence:** Assessment / internal CA firm project; see repository root for distribution terms.
- **Third-Party Notices:** See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
