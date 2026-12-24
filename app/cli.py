"""Command-line administration and verification entrypoint (`python -m app.cli`)."""

from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytesseract
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text

from app.config import get_app_version, get_settings, resolve_secret_key
from app.db import SessionLocal
from app.models import Client, Document, User, UserRole
from app.services.audit import verify_audit_chain
from app.services.auth import create_user_account

REPO_ROOT = Path(__file__).resolve().parent.parent


def _alembic_config() -> Config:
    """Return Alembic Config pointing at the repository alembic.ini."""
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    return cfg


def _cmd_migrate(_args: argparse.Namespace) -> int:
    """Run Alembic migrations up to head."""
    command.upgrade(_alembic_config(), "head")
    print("Database migrated to Alembic head.")
    return 0


def _cmd_seed(_args: argparse.Namespace) -> int:
    """Idempotently seed clients, FY 2026-27, and demo/system users."""
    from scripts.seed import seed_database

    settings = get_settings()
    with SessionLocal() as db:
        result = seed_database(db, demo_mode=settings.DEMO_MODE)

    print(f"Seeded {len(result['clients'])} client(s).")
    for login in result["logins"]:
        print(f"  - {login['email']} ({login['role']}) | password: {login['password']}")
    return 0


def _cmd_import_samples(args: argparse.Namespace) -> int:
    """Generate (if missing) and import synthetic sample invoices idempotently."""
    import asyncio

    from app.samples.pipeline import generate_sample_corpus
    from scripts.import_samples import enqueue_manifest_samples, run_sample_import

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print("Sample manifest missing; generating 150 synthetic sample invoices...")
        generate_sample_corpus(output_dir=manifest_path.parent, count=150, seed=20261211)

    if not args.force:
        with SessionLocal() as db:
            existing_docs = int(db.scalar(select(func.count(Document.id))) or 0)
            if existing_docs > 0:
                print(
                    f"Skipping sample import: database already has {existing_docs} document(s). "
                    "Pass --force to import anyway."
                )
                return 0

    settings = get_settings()
    if args.enqueue_only:
        accepted, rejected = asyncio.run(
            enqueue_manifest_samples(
                manifest_path,
                session_factory=SessionLocal,
                settings=settings,
                limit=args.limit,
            )
        )
        print(f"Sample enqueue complete: accepted={accepted} rejected={rejected}")
        return 0

    counts = run_sample_import(
        manifest_path=manifest_path,
        session_factory=SessionLocal,
        settings=settings,
        limit=args.limit,
    )
    total = sum(counts.values())
    print(f"Sample import complete: total_docs={total} counts={counts}")
    return 0


def _cmd_create_admin(args: argparse.Namespace) -> int:
    """Create an active admin user account."""
    email = (args.email or input("Admin email: ")).strip().lower()
    full_name = (args.name or input("Full name [Firm Administrator]: ")).strip()
    if not full_name:
        full_name = "Firm Administrator"
    password = args.password or getpass.getpass("Password (min 10 chars): ")

    with SessionLocal() as db:
        clients = list(db.scalars(select(Client)).all())
        user = create_user_account(
            db,
            email=email,
            full_name=full_name,
            password=password,
            role=UserRole.ADMIN,
            client_ids=[c.id for c in clients],
            must_change_password=False,
        )
        print(f"Created admin user '{user.email}' (id={user.id}).")
    return 0


def _cmd_verify_audit(_args: argparse.Namespace) -> int:
    """Verify the SHA-256 hash chain on audit_log."""
    with SessionLocal() as db:
        result = verify_audit_chain(db)
    print(result.message)
    if not result.ok and result.reason:
        print(f"Reason: {result.reason}")
        return 1
    return 0


def _cmd_check(_args: argparse.Namespace) -> int:
    """Verify Python, DB, Tesseract, storage, secret key, and sample data."""
    settings = get_settings()
    failures = 0

    def _report(ok: bool, name: str, detail: str, fix: str = "") -> None:
        nonlocal failures
        tag = "OK  " if ok else "FAIL"
        print(f"[{tag}] {name}: {detail}")
        if not ok:
            failures += 1
            if fix:
                print(f"       Fix: {fix}")

    # 1. Python version
    py_ok = sys.version_info >= (3, 11)
    _report(
        py_ok,
        "Python",
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "Install Python 3.11 or newer.",
    )

    # 2. Database connectivity & tables
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            client_count = int(db.scalar(select(func.count(Client.id))) or 0)
            user_count = int(db.scalar(select(func.count(User.id))) or 0)
            doc_count = int(db.scalar(select(func.count(Document.id))) or 0)
        _report(
            True,
            "Database",
            f"connected ({client_count} clients, {user_count} users, {doc_count} documents)",
        )
    except Exception as exc:
        _report(
            False,
            "Database",
            f"unavailable ({exc})",
            "Run 'python -m app.cli migrate' to initialize the database.",
        )

    # 3. Tesseract OCR
    if settings.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = settings.TESSERACT_CMD
    try:
        ver = str(pytesseract.get_tesseract_version())
        _report(True, "Tesseract OCR", f"v{ver}")
    except Exception as exc:
        _report(
            False,
            "Tesseract OCR",
            f"not found ({exc})",
            "Install Tesseract OCR and set TESSERACT_CMD in .env.",
        )

    # 4. Storage directory writable
    try:
        settings.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        probe = settings.STORAGE_DIR / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        _report(True, "Storage", f"writable ({settings.STORAGE_DIR})")
    except Exception as exc:
        _report(
            False,
            "Storage",
            f"not writable ({exc})",
            f"Ensure {settings.STORAGE_DIR} exists and is writable.",
        )

    # 5. Secret key
    try:
        key = resolve_secret_key(settings)
        _report(True, "Secret key", f"configured ({len(key)} chars)")
    except Exception as exc:
        _report(
            False,
            "Secret key",
            f"unavailable ({exc})",
            "Set SECRET_KEY in .env or ensure data/ is writable.",
        )

    # 6. Sample dataset
    manifest_path = REPO_ROOT / "sample_data" / "manifest.json"
    if manifest_path.exists():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            count = len(data.get("invoices", []))
            _report(True, "Samples", f"{count} sample invoice(s) in {manifest_path}")
        except Exception as exc:
            _report(False, "Samples", f"manifest unreadable ({exc})")
    else:
        print(
            "[WARN] Samples: sample_data/manifest.json not found. "
            "Run 'python -m app.cli import-samples' if demo data is desired."
        )

    return 1 if failures else 0


def _resolve_sqlite_path(database_url: str) -> Path:
    """Extract filesystem Path from a sqlite:/// URL."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError(f"Backup/restore only supports SQLite URLs, got '{database_url}'.")
    raw = database_url[len(prefix) :]
    return Path(raw)


def create_backup(
    *,
    database_url: str | None = None,
    storage_dir: Path | None = None,
    backup_dir: Path | None = None,
) -> Path:
    """Create a timestamped zip containing a live SQLite backup and uploads directory."""
    settings = get_settings()
    db_path = _resolve_sqlite_path(database_url or settings.DATABASE_URL)
    uploads_dir = storage_dir or settings.STORAGE_DIR
    out_dir = backup_dir or Path("data") / "backups"
    out_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    zip_path = out_dir / f"taxpilot_backup_{stamp}.zip"

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_copy = Path(tmp_dir) / "gst_inbox.db"
        if db_path.exists():
            src_conn = sqlite3.connect(str(db_path))
            dst_conn = sqlite3.connect(str(db_copy))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
        else:
            db_copy.write_bytes(b"")

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_copy, arcname="gst_inbox.db")
            if uploads_dir.exists():
                for item in sorted(uploads_dir.rglob("*")):
                    if item.is_file():
                        rel = item.relative_to(uploads_dir).as_posix()
                        zf.write(item, arcname=f"uploads/{rel}")

    return zip_path


def restore_backup(
    zip_path: Path,
    *,
    database_url: str | None = None,
    storage_dir: Path | None = None,
) -> None:
    """Restore SQLite database and uploads directory from a backup zip safely."""
    if not zip_path.exists():
        raise FileNotFoundError(f"Backup file not found: '{zip_path}'.")

    settings = get_settings()
    db_path = _resolve_sqlite_path(database_url or settings.DATABASE_URL)
    uploads_dir = storage_dir or settings.STORAGE_DIR

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            pure = PurePosixPath(member.filename)
            if pure.is_absolute() or ".." in pure.parts:
                raise ValueError(f"Unsafe path in backup archive: '{member.filename}'.")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            zf.extractall(tmp_root)
            extracted_db = tmp_root / "gst_inbox.db"
            if not extracted_db.exists():
                raise ValueError("Invalid backup archive: missing 'gst_inbox.db'.")

            db_path.parent.mkdir(parents=True, exist_ok=True)
            src_conn = sqlite3.connect(str(extracted_db))
            dst_conn = sqlite3.connect(str(db_path))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

            extracted_uploads = tmp_root / "uploads"
            uploads_dir.mkdir(parents=True, exist_ok=True)
            if extracted_uploads.exists():
                for src_file in extracted_uploads.rglob("*"):
                    if src_file.is_file():
                        rel = src_file.relative_to(extracted_uploads)
                        target = uploads_dir / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_file, target)


def _cmd_backup(_args: argparse.Namespace) -> int:
    """Run live SQLite + uploads backup into data/backups/."""
    zip_path = create_backup()
    print(f"Backup created: {zip_path}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    """Restore SQLite + uploads from a backup zip after confirmation."""
    zip_path = Path(args.zip_path)
    if not args.yes:
        reply = input(f"Restore from '{zip_path}' and overwrite DB/uploads? Type 'RESTORE': ")
        if reply.strip() != "RESTORE":
            print("Restore cancelled.")
            return 1
    restore_backup(zip_path)
    print(f"Restore complete from: {zip_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for `python -m app.cli`."""
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="TaxPilot GST Invoice Inbox administration CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"TaxPilot {get_app_version()}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_mig = sub.add_parser("migrate", help="Run Alembic migrations to head.")
    p_mig.set_defaults(func=_cmd_migrate)

    p_seed = sub.add_parser("seed", help="Seed demo/system users and clients idempotently.")
    p_seed.set_defaults(func=_cmd_seed)

    p_imp = sub.add_parser(
        "import-samples", help="Generate (if missing) and import 150 sample invoices."
    )
    p_imp.add_argument(
        "--manifest",
        default=str(REPO_ROOT / "sample_data" / "manifest.json"),
        help="Path to manifest.json",
    )
    p_imp.add_argument(
        "--force",
        action="store_true",
        help="Import even if documents already exist in the database.",
    )
    p_imp.add_argument(
        "--enqueue-only",
        action="store_true",
        help="Enqueue samples into DB without running the synchronous worker.",
    )
    p_imp.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of sample invoices to import.",
    )
    p_imp.set_defaults(func=_cmd_import_samples)

    p_adm = sub.add_parser("create-admin", help="Create an active admin user.")
    p_adm.add_argument("--email", default="")
    p_adm.add_argument("--name", default="")
    p_adm.add_argument("--password", default="")
    p_adm.set_defaults(func=_cmd_create_admin)

    p_chk = sub.add_parser("check", help="Run environment and installation health checks.")
    p_chk.set_defaults(func=_cmd_check)

    p_aud = sub.add_parser("verify-audit", help="Verify audit_log SHA-256 hash chain.")
    p_aud.set_defaults(func=_cmd_verify_audit)

    p_bak = sub.add_parser("backup", help="Backup SQLite DB and uploads into data/backups/.")
    p_bak.set_defaults(func=_cmd_backup)

    p_res = sub.add_parser("restore", help="Restore SQLite DB and uploads from a backup zip.")
    p_res.add_argument("zip_path", help="Path to backup zip file.")
    p_res.add_argument("--yes", action="store_true", help="Skip interactive confirmation.")
    p_res.set_defaults(func=_cmd_restore)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
