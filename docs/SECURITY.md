# TaxPilot Security Architecture

## Client isolation: where it is enforced

Every tenant-scoped read, write, preview, download, and export is structurally isolated by `client_id` and user membership through `app/web/auth.py`. Staff users without a `ClientMember` row for the target `client_id` receive HTTP `404` (not `403`) so resource existence is never leaked.

### 1. Centralized Enforcement Module (`app/web/auth.py`)
- `require_client_access(db, user, client_id)` / `require_client_access_dep`: verifies client existence and `ClientMember(user_id, client_id)` for non-admin users; returns `404` otherwise.
- `get_accessible_clients(db, user)`: returns only clients joined to `ClientMember` for staff, or all clients for admins (used by the sidebar/topbar client switcher and `/clients`).
- `get_scoped_document`, `get_scoped_invoice`, `get_scoped_export`, `get_scoped_client_settings`: resolve entity by ID and enforce `require_client_access` on its owning `client_id`.
- `list_client_documents`, `list_client_exports`, `list_client_invoices_for_dashboard`, `list_client_invoice_counts`, `list_client_audit_logs`, `get_next_review_invoice`, `get_next_in_queue_invoice`, `get_processing_queue_depth`: centralize all `Invoice`, `Document`, `Export`, and `AuditLog` queries with explicit `client_id` filtering.
- `validate_safe_stored_path`: rejects `..` path traversal and enforces storage-directory containment.
- `audit_admin_client_access`: records admin cross-client inspection in `AuditLog`.

### 2. Web Routes (`app/web/routes/`)
- **Clients & Settings (`clients.py`)**: `/clients`, `/clients/{client_id}/settings` (GET/POST; checks `require_client_access` before `_require_admin`).
- **Inbox, HTMX Polling & Upload (`inbox.py`)**: `/clients/{client_id}/inbox`, `/clients/{client_id}/inbox/rows`, `/clients/{client_id}/upload`, search (`?q=`), and status filter (`?status=`) all pass through `require_client_access` and `list_client_documents(db, client.id)`.
- **Review, Edits, Preview & Original Download (`invoices.py`)**: `/clients/{client_id}/review`, `/invoices/{invoice_id}`, `/invoices/{invoice_id}/fields`, `/invoices/{invoice_id}/approve`, `/invoices/{invoice_id}/reject`, `/invoices/{invoice_id}/reopen`, `/invoices/{invoice_id}/next`, `/clients/{client_id}/bulk-approve`, `/invoices/{invoice_id}/preview`, and `/invoices/{invoice_id}/download` all resolve through `get_scoped_invoice` / `require_client_access` and serve previews/originals with `Cache-Control: private, no-store`.
- **Dashboard, Exports Hub, Audit Log & Health (`ui_extras.py`)**: `/clients/{client_id}/dashboard`, `/clients/{client_id}/exports`, `/clients/{client_id}/audit-log`, and `/health/ui` queue depth are scoped to `get_accessible_clients` / `require_client_access`.
- **Exports & Register (`exports.py`, `register.py`)**: `/clients/{client_id}/exports/preview`, `/clients/{client_id}/exports`, `/exports/{export_id}/download`, `/clients/{client_id}/register`, `/clients/{client_id}/register/csv`, and `/clients/{client_id}/register/print` resolve through `require_client_access` and `get_scoped_export`.

### 3. Services, Exports, Validation & Background Worker
- **Review Service (`app/services/review.py`)**: every mutation (`update_invoice_field`, `update_line`, `add_line`, `delete_line`, `approve_invoice`, `reject_invoice`, `reopen_invoice`, `bulk_approve`, `next_in_queue`) resolves via `get_scoped_invoice` / `get_next_in_queue_invoice`.
- **Upload Storage (`app/services/uploads.py`)**: stores files by `<STORAGE_DIR>/<client_id>/<sha256>.<ext>` (never user filenames); identical `sha256` uploads across different clients are stored separately and never collide.
- **CSV, Tally XML & Register (`app/exports/`)**: query only `Invoice.client_id == client_id` and `Invoice.status == InvoiceStatus.APPROVED` after `require_client_access`.
- **Duplicate Detection (`app/validation/duplicates.py`)**: `DUPLICATE_INVOICE`, `DUPLICATE_FILE`, and `POSSIBLE_DUPLICATE` filter strictly by `Invoice.client_id == invoice.client_id` / `Document.client_id == invoice.client_id`.
- **Background Worker (`app/worker.py` / `app/extraction/pipeline.py`)**: processes each `Document` strictly within its own `document.client_id` and `resolve_financial_year(db, document.client_id, ...)`. (No separate watched-folder daemon is active in this build; all ingestion enters via `app/services/uploads.py`.)
