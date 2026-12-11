# AGENTS.md — Engineering Rules & Conventions

Every contributor and AI agent working on TaxPilot must strictly follow these rules across all steps.

## 1. Tech Stack
- **Language:** Python 3.11+
- **Web Framework & UI:** FastAPI + Jinja2 + HTMX (server-rendered UI)
- **ORM & Migrations:** SQLAlchemy 2.x (typed using `Mapped[]` / `mapped_column()`) + Alembic
- **Database:** SQLite by default, configured via the `DATABASE_URL` environment variable
- **Validation & Config:** Pydantic v2 and `pydantic-settings`
- **Testing:** `pytest`
- **PDF & OCR:**
  - `pdfplumber` for extracting text from text-based PDFs
  - `pypdfium2` for rendering PDF pages to images (**do NOT use PyMuPDF / `fitz`**)
  - `pytesseract` for OCR on scanned PDFs and images
- **Synthetic Data Generation:** `reportlab` + `Pillow`

## 2. Repository Layout
Maintain this directory structure:
```text
app/
  main.py
  config.py
  db.py
  models/
  schemas/
  services/
  gst/
  extraction/
  web/
    routes/
    templates/
    static/
scripts/
tests/
sample_data/
docs/
```

## 3. Financial Precision
- **All monetary amounts and tax rates/values MUST use `decimal.Decimal` in Python and `Numeric(14, 2)` columns in SQLAlchemy.**
- **Never use `float` for money** anywhere in models, schemas, validation, extraction, exports, or tests.

## 4. Configuration & Secrets
- **No secrets in code** (no hardcoded API keys, passwords, session secrets, or tokens).
- All configuration must be loaded from environment variables via a `pydantic-settings` `Settings` class in `app/config.py`.
- Keep a committed `.env.example` file updated with every supported environment variable and safe placeholder defaults.

## 5. Code Quality & Documentation
- Every module and every public function/class/method must have a concise docstring.
- No dead code, no `TODO` placeholders, and no unused imports.
- Keep functions focused, clean, and well-typed.

## 6. User-Facing Copy & Error Messages
- All user-facing text must be written in plain, precise English.
- Error and validation messages must explicitly state:
  1. What is wrong
  2. The expected value or rule
  3. The actual value observed

## 7. Logging
- Use Python's standard `logging` module with a consistent format across the application.
- **Never use `print()`** in application code (use `logger` instead).

## 8. Cross-Platform & Shell Compatibility
- Primary development OS is **Windows with PowerShell**. Every command documented or shown to the user must work in PowerShell.
- All application code, paths (`pathlib.Path`), file handling, and subprocess calls must also run cleanly in **Linux Docker** (avoid Windows-only assumptions in code).

## 9. Verification & Reporting After Every Task
After completing any implementation task:
1. Run the relevant/full `pytest` suite and verify results.
2. Report the exact test command output / summary to the user.
3. List all files created or modified.
