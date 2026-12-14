# Day 5 Progress Report

## What Was Built
1. **Installation, CLI & Operations (`app/cli.py`, `Dockerfile`, `docker-compose.yml`, `scripts/`)**:
   - Added `python -m app.cli` (`migrate`, `seed`, `import-samples`, `create-admin`, `check`, `verify-audit`, `backup`, `restore`, `--version`).
   - Added `Dockerfile` (`python:3.12-slim` + `tesseract-ocr`), `docker/entrypoint.sh`, `docker-compose.yml`, `.dockerignore`, and native installers (`scripts/install.ps1`, `run.ps1`, `uninstall.ps1`, `install.sh`, `run.sh`).
   - Verified the fresh Windows native install end-to-end in a clean temporary folder (`107.7s` for migration/seed/150-sample import/check, `4m16s` full cold install + verify-audit + backup/restore + uninstall).
2. **Observability, Recovery & Backups (`app/logging_config.py`, `app/services/health.py`, `app/worker.py`)**:
   - Added rotating file logs (`data/logs/app.log`, 10 MB × 5) with correlation IDs and secret redaction, minimal public `/health` (`ok` | `degraded` | `down`), admin-only `/health/details`, worker heartbeat + 60s stuck-document recovery, and 3-attempt audited `POST /documents/{id}/retry`.
3. **Test Suite, Accuracy Pass & Held-Out Report (`docs/ACCURACY_REPORT.md`, `tests/`)**:
   - Added Hypothesis property tests (`test_properties.py`), full 27-rule pass/fail/boundary + meta-test (`test_validation.py`), parameterless GET smoke test (`test_smoke.py`), secret-scan test (`test_no_secrets.py`), and `pytest-cov` (`85%` coverage on `app/` excluding templates).
   - Generated 60 held-out synthetic samples (`seed=999`) and improved `supplier_name`, `buyer_name`, `invoice_number`, and OCR line parsing (`supplier_name` improved from `84.0%` to `92.7%` on main 150, `86.7%` on held-out 60; planted-error recall `64/64 = 100.00%` main, `22/26 = 84.62%` held-out).
4. **Final UI/Wording Polish & Release Metadata (`1.0.0`)**:
   - Polished `/admin/users` UI, `/login` Quick Demo Sign-In (`DEMO_MODE=true`), review focus preservation, zoom scroll stability, HTMX error toasts, and expired-session notices.
   - Added `VERSION` (`1.0.0`), `README.md`, `CHANGELOG.md`, `THIRD_PARTY_NOTICES.md`, `LICENSE`, and `docs/ARCHITECTURE.md`.

## Known Limitations
- Docker Desktop daemon was not running on the local Windows machine during verification, so `docker compose up --build` was not executed locally (the native install path was verified end-to-end).
- Tally XML is validated against `schemas/tally_import.xsd` and checked for `0.00` balance, but was not test-imported into a live TallyPrime desktop instance.
- All accuracy numbers are measured on 100% synthetic invoices.
