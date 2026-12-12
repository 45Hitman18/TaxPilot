"""End-to-end Day 3 flow test through real HTTP routes with TestClient and worker."""

import csv
import io
import json
import time
from collections.abc import Generator
from decimal import Decimal
from pathlib import Path

from fastapi import Depends
from fastapi.testclient import TestClient
from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import Base, create_app_engine, get_db
from app.exports.tally_xml import validate_tally_xml_bytes
from app.gst.gstin import compute_checksum
from app.main import create_app
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentStatus,
    Invoice,
    InvoiceStatus,
    User,
    UserRole,
)
from app.web.auth import get_current_user

MANIFEST_PATH = Path(__file__).resolve().parent.parent / "sample_data" / "manifest.json"
SAMPLE_DATA_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def _load_six_samples() -> tuple[dict[str, object], ...]:
    """Select 6 representative sample invoices for client 24AABCT1234F1ZW from manifest."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    entries = manifest["invoices"]
    client_entries = [
        e for e in entries if e.get("client_gstin") == "24AABCT1234F1ZW"
    ]

    # Pick a clean invoice that has a DUPLICATE entry pointing to it, if available
    by_rel = {e["relative_path"]: e for e in client_entries}
    dup_entry = next(
        (
            e
            for e in client_entries
            if "DUPLICATE" in e.get("planted_errors", [])
            and e.get("duplicate_of") in by_rel
            and not by_rel[e["duplicate_of"]].get("planted_errors")
        ),
        None,
    )
    if dup_entry is not None:
        clean_entry = by_rel[dup_entry["duplicate_of"]]
    else:
        clean_entry = next(
            e
            for e in client_entries
            if e.get("format") == "text_pdf" and not e.get("planted_errors")
        )
        dup_entry = next(
            e for e in client_entries if "DUPLICATE" in e.get("planted_errors", [])
        )

    def _pick(error_code: str, *, exclude: set[str]) -> dict[str, object]:
        for prefer_text in (True, False):
            for e in client_entries:
                if e["relative_path"] in exclude:
                    continue
                if prefer_text and e.get("format") != "text_pdf":
                    continue
                if error_code in e.get("planted_errors", []):
                    exclude.add(e["relative_path"])
                    return e
        raise AssertionError(f"No sample with {error_code} found for 24AABCT1234F1ZW")

    used = {clean_entry["relative_path"], dup_entry["relative_path"]}
    checksum_entry = _pick("GSTIN_CHECKSUM", exclude=used)
    igst_entry = _pick("TAX_TYPE_MISMATCH", exclude=used)
    total_entry = _pick("GRAND_TOTAL_WRONG", exclude=used)
    photo_entry = next(
        e
        for e in client_entries
        if e.get("format") == "photo_image"
        and e.get("relative_path") not in used
    )
    return (
        clean_entry,
        checksum_entry,
        igst_entry,
        total_entry,
        dup_entry,
        photo_entry,
    )


def _wait_for_processing(
    client: TestClient,
    client_id: int,
    expected_docs: int,
    timeout_sec: float = 45.0,
) -> None:
    """Poll the inbox rows partial until all documents finish processing."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        resp = client.get(f"/clients/{client_id}/inbox/rows")
        assert resp.status_code == 200
        body = resp.text
        still_busy = ("badge-uploaded" in body) or ("badge-processing" in body)
        if not still_busy and body.count("/invoices/") >= expected_docs - 1:
            return
        time.sleep(0.25)
    raise AssertionError("Timed out waiting for background worker to process 6 invoices.")


def test_end_to_end_day3_http_flow(tmp_path: Path) -> None:
    """Full HTTP flow: create client, upload 6 samples, edit, approve/override/reject, export."""
    db_path = tmp_path / "flow_day3.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)

    base_settings = get_settings()
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        TESSERACT_CMD=base_settings.TESSERACT_CMD,
        LLM_PROVIDER="rule",
        WORKER_THREADS=2,
    )
    engine = create_app_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionFactory() as db:
        admin = User(
            email="admin@demo.local",
            full_name="Admin User",
            password_hash="hash",
            role=UserRole.ADMIN,
        )
        db.add(admin)
        db.commit()
        admin_id = admin.id

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_get_db() -> Generator[Session, None, None]:
        session = SessionFactory()
        try:
            yield session
        finally:
            session.close()

    def _as_admin(db_sess: Session = Depends(get_db)) -> User:
        u = db_sess.get(User, admin_id)
        assert u is not None
        return u

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _as_admin

    samples = _load_six_samples()
    clean_s, checksum_s, igst_s, total_s, dup_s, photo_s = samples

    try:
        with TestClient(app) as client:
            # 1. Create client via HTTP POST /clients
            create_resp = client.post(
                "/clients",
                data={"name": "Navrang Textiles Pvt Ltd", "gstin": "24AABCT1234F1ZW"},
                follow_redirects=False,
            )
            assert create_resp.status_code == 303
            with SessionFactory() as db:
                c_row = db.scalar(
                    select(Client).where(Client.gstin == "24AABCT1234F1ZW")
                )
                assert c_row is not None
                client_id = c_row.id

            # 2. Upload all 6 sample files via HTTP POST /clients/{id}/upload
            files_payload = []
            for idx, entry in enumerate(samples):
                fpath = SAMPLE_DATA_DIR / str(entry["relative_path"])
                assert fpath.exists(), f"Missing sample file: {fpath}"
                mime = (
                    "application/pdf"
                    if fpath.suffix.lower() == ".pdf"
                    else "image/jpeg"
                )
                files_payload.append(
                    ("files", (f"s{idx}_{fpath.name}", fpath.read_bytes(), mime))
                )

            up_resp = client.post(f"/clients/{client_id}/upload", files=files_payload)
            assert up_resp.status_code == 200
            assert "accepted" in up_resp.text.lower()

            # 3. Wait for background worker to finish processing all 6
            _wait_for_processing(client, client_id, expected_docs=6)

            with SessionFactory() as db:
                docs = list(
                    db.scalars(
                        select(Document)
                        .where(Document.client_id == client_id)
                        .order_by(Document.id.asc())
                    ).all()
                )
                assert len(docs) == 6
                for d in docs:
                    assert d.status in {
                        DocumentStatus.EXTRACTED,
                        DocumentStatus.NEEDS_REVIEW,
                    }, f"Unexpected status {d.status} for {d.original_filename}: {d.error_message}"

                invoices_by_idx = {
                    idx: db.scalar(
                        select(Invoice).where(Invoice.document_id == docs[idx].id)
                    )
                    for idx in range(6)
                }
                assert all(inv is not None for inv in invoices_by_idx.values())

                clean_inv_id = invoices_by_idx[0].id  # type: ignore[union-attr]
                checksum_inv_id = invoices_by_idx[1].id  # type: ignore[union-attr]
                checksum_ver = invoices_by_idx[1].version  # type: ignore[union-attr]
                igst_inv_id = invoices_by_idx[2].id  # type: ignore[union-attr]
                igst_ver = invoices_by_idx[2].version  # type: ignore[union-attr]
                total_inv_id = invoices_by_idx[3].id  # type: ignore[union-attr]
                total_ver = invoices_by_idx[3].version  # type: ignore[union-attr]

            # 4. Fix wrong-checksum GSTIN via HTTP POST /invoices/{id}/fields
            gt_checksum = checksum_s["ground_truth"]
            bad_gstin_str = str(gt_checksum["supplier_gstin"])  # type: ignore[index]
            fixed_gstin = bad_gstin_str[:14] + compute_checksum(bad_gstin_str[:14])
            edit_resp = client.post(
                f"/invoices/{checksum_inv_id}/fields",
                data={
                    "field": "supplier_gstin",
                    "value": fixed_gstin,
                    "version": str(checksum_ver),
                },
                follow_redirects=False,
            )
            assert edit_resp.status_code == 303

            # 5. Approve clean invoice and fixed-checksum invoice
            with SessionFactory() as db:
                c_inv = db.get(Invoice, clean_inv_id)
                f_inv = db.get(Invoice, checksum_inv_id)
                assert c_inv is not None and f_inv is not None
                clean_ver = c_inv.version
                fixed_ver = f_inv.version

            # Clean invoice (may have override if clean had warnings, or clean approve)
            app_clean = client.post(
                f"/invoices/{clean_inv_id}/approve",
                data={
                    "version": str(clean_ver),
                    "override_reason": "Clean invoice verified against PDF",
                },
                follow_redirects=False,
            )
            assert app_clean.status_code == 303

            app_fixed = client.post(
                f"/invoices/{checksum_inv_id}/approve",
                data={
                    "version": str(fixed_ver),
                    "override_reason": "GSTIN checksum corrected and verified",
                },
                follow_redirects=False,
            )
            assert app_fixed.status_code == 303

            # 6. Approve IGST mismatch invoice with override reason
            app_override = client.post(
                f"/invoices/{igst_inv_id}/approve",
                data={
                    "version": str(igst_ver),
                    "override_reason": "Supplier issued debit note for IGST adjustment",
                },
                follow_redirects=False,
            )
            assert app_override.status_code == 303

            # 7. Reject wrong-total invoice
            rej_resp = client.post(
                f"/invoices/{total_inv_id}/reject",
                data={
                    "version": str(total_ver),
                    "reason": "Grand total arithmetic mismatch; request revised bill",
                },
                follow_redirects=False,
            )
            assert rej_resp.status_code == 303

            # 8. Export CSV and Tally XML via HTTP POST /clients/{id}/exports
            csv_resp = client.post(
                f"/clients/{client_id}/exports",
                data={"kind": "csv_invoices"},
            )
            assert csv_resp.status_code == 200
            assert csv_resp.content.startswith(b"\xef\xbb\xbf")
            csv_rows = list(
                csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig")))
            )
            assert len(csv_rows) == 4  # header + 3 approved invoices
            csv_total = sum(Decimal(r[16]) for r in csv_rows[1:])

            tally_resp = client.post(
                f"/clients/{client_id}/exports",
                data={"kind": "tally_xml"},
            )
            assert tally_resp.status_code == 200
            validate_tally_xml_bytes(tally_resp.content)
            xml_root = etree.fromstring(tally_resp.content)
            vouchers = xml_root.findall(".//VOUCHER")
            assert len(vouchers) == 3
            for vch in vouchers:
                signed_sum = sum(
                    Decimal(entry.findtext("AMOUNT") or "0.00")
                    for entry in vch.findall("ALLLEDGERENTRIES.LIST")
                )
                assert signed_sum == Decimal("0.00")

            # 9. Open Purchase Register HTML & CSV
            reg_html = client.get(f"/clients/{client_id}/register")
            assert reg_html.status_code == 200
            assert "Register total equals the sum of 3 approved invoice(s)" in reg_html.text

            reg_csv = client.get(f"/clients/{client_id}/register/csv")
            assert reg_csv.status_code == 200
            reg_rows = list(
                csv.reader(io.StringIO(reg_csv.content.decode("utf-8-sig")))
            )
            assert reg_rows[-1][0] == "TOTAL"
            register_total = Decimal(reg_rows[-1][-1])

            # 10. Assert DB statuses, totals reconciliation, and AuditLog rows
            with SessionFactory() as db:
                approved_invs = list(
                    db.scalars(
                        select(Invoice).where(
                            Invoice.client_id == client_id,
                            Invoice.status == InvoiceStatus.APPROVED,
                        )
                    ).all()
                )
                assert len(approved_invs) == 3
                db_total = sum(
                    (inv.total_amount or Decimal("0.00") for inv in approved_invs),
                    Decimal("0.00"),
                )
                assert register_total == csv_total == db_total

                rejected_inv = db.get(Invoice, total_inv_id)
                assert rejected_inv is not None
                assert rejected_inv.status == InvoiceStatus.REJECTED

                audits = list(
                    db.scalars(
                        select(AuditLog).where(AuditLog.client_id == client_id)
                    ).all()
                )
                actions = {a.action for a in audits}
                assert AuditAction.UPDATE in actions
                assert AuditAction.APPROVE in actions
                assert AuditAction.REJECT in actions
                assert AuditAction.EXPORT in actions
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
