# Day 4 Progress Report

## What Was Built
1. **Session Authentication & RBAC (`app/services/auth.py`, `app/web/auth.py`, `app/web/routes/auth.py`)**:
   - Replaced the placeholder `get_current_user` with Argon2id password hashing, `itsdangerous` signed `HttpOnly` `SameSite=Lax` sessions (`session_version` revocation), brute-force rate limiting (`login_attempts`), CSRF protection, `POST /login/demo` (only when `DEMO_MODE=true`), and `/admin/users` user management.
   - Added security headers (strict CSP without `'unsafe-inline'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`) and `data/.secret_key` auto-generation.
2. **Structural Client Isolation (`app/web/auth.py`, `docs/SECURITY.md`, `tests/test_isolation.py`)**:
   - Centralized all `Invoice`, `Document`, `Export`, and `AuditLog` queries in `app/web/auth.py` with `require_client_access` returning `404` on cross-client access and an AST lint test enforcing no direct scoped queries outside the helper.
3. **Hardened Uploads & Processing (`app/services/uploads.py`, `app/extraction/pipeline.py`)**:
   - Enforced magic-byte vs. extension agreement, streaming temp-file size/batch limits (`MAX_UPLOAD_MB`, `MAX_BATCH_FILES`, `MAX_BATCH_MB`), `MIN_FREE_MB` disk check, encrypted/corrupt/page-limit PDF checks, Pillow `MAX_IMAGE_PIXELS` bomb guard, EXIF GPS stripping on previews, and `PROCESS_TIMEOUT_SECONDS` timeouts.
4. **Watched-Folder Intake (`app/services/watch_folder.py`)**:
   - Added polling `WATCH_DIR/<client-slug>/` intake with 2-scan stability, symlink/path-safety checks, `"Watched folder"` system user, and `processed/YYYY-MM/` + `rejected/` routing.
5. **Tamper-Evident Audit Chain (`app/models/audit.py`, `app/services/audit.py`, `scripts/verify_audit.py`)**:
   - Added `@audited(action=...)` decorator + AST coverage test, `prev_hash`/`row_hash` SHA-256 chaining, SQLite/PostgreSQL append-only `BEFORE UPDATE`/`BEFORE DELETE` triggers, `/clients/{id}/audit`, `/admin/audit`, CSV export, and `Verify integrity`.

## Known Limitations
- Full Day 5 packaging (`Dockerfile`, `docker-compose.yml`, native installers, `app.cli`), accuracy report across a held-out set, and release metadata remain for Day 5.

## Plan for Day 5
- Package Docker and native Windows/Linux/macOS installers, add `python -m app.cli` (`backup`, `restore`, `check`, etc.), generate `docs/ACCURACY_REPORT.md` on main + held-out sets, polish UI/wording, and prepare `1.0.0` release metadata.
