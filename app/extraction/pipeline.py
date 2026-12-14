"""Document text extraction, OCR routing, and structured Invoice persistence."""

import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.extraction.base import ExtractionHints, Extractor
from app.extraction.llm_extractor import LLMExtractor
from app.extraction.ocr import (
    OcrDocumentResult,
    TesseractUnavailableError,
    extract_ocr_text,
)
from app.extraction.pdf_text import extract_pdf_text
from app.extraction.rule_extractor import RuleExtractor
from app.models import (
    AuditAction,
    AuditLog,
    Client,
    Document,
    DocumentStatus,
    ExtractionMethod,
    ExtractorProvider,
    FinancialYear,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    ValidationResult,
)
from app.schemas.extraction import FieldConfidenceEntry, InvoiceExtraction
from app.validation import (
    ValidationContext,
    capture_duplicate_scope,
    recheck_related_duplicates,
    run_validation,
    should_route_to_review,
)

logger = logging.getLogger(__name__)
_DB_WRITE_LOCK = threading.Lock()

OcrHandler = Callable[[Path], OcrDocumentResult | tuple[str, list[list[list[str | None]]]]]


def normalize_invoice_number(invoice_number: str | None) -> str | None:
    """Uppercase invoice_number and strip spaces, dashes, and slashes for dup matching."""
    if not invoice_number or not invoice_number.strip():
        return None
    cleaned = re.sub(r"[\s\-/]+", "", invoice_number.strip().upper())
    return cleaned or None


def resolve_financial_year(
    db: Session,
    client_id: int,
    invoice_date: date | None,
) -> FinancialYear | None:
    """Find the FinancialYear row covering invoice_date for the given client."""
    if invoice_date is None:
        return None
    return db.scalar(
        select(FinancialYear).where(
            FinancialYear.client_id == client_id,
            FinancialYear.start_date <= invoice_date,
            FinancialYear.end_date >= invoice_date,
        )
    )


def build_extractor(settings: Settings) -> Extractor:
    """Instantiate the configured extractor backend."""
    if settings.LLM_PROVIDER == "rule":
        return RuleExtractor()
    return LLMExtractor(settings=settings)


def _serialize_field_confidence(
    field_confidence: dict[str, object],
) -> dict[str, object]:
    """Serialize confidence scores and OCR/hybrid metadata for JSON column storage."""
    serialized: dict[str, object] = {}
    for key, val in field_confidence.items():
        if isinstance(val, FieldConfidenceEntry):
            entry_dict: dict[str, object] = {
                "value": val.value,
                "confidence": str(val.confidence),
            }
            if val.ocr_corrected_from is not None:
                entry_dict["ocr_corrected_from"] = val.ocr_corrected_from
            if val.llm_value is not None or val.rule_value is not None:
                entry_dict["llm_value"] = val.llm_value
                entry_dict["rule_value"] = val.rule_value
            serialized[key] = entry_dict
        else:
            serialized[key] = str(val)
    return serialized


def _map_extraction_to_invoice(
    *,
    document: Document,
    fy: FinancialYear | None,
    extraction: InvoiceExtraction,
    extraction_method: ExtractionMethod,
    extractor_name: str,
    raw_text: str,
    ocr_confidence: Decimal | None,
) -> Invoice:
    """Create an Invoice and InvoiceLine ORM graph from a validated InvoiceExtraction."""
    try:
        provider_enum = ExtractorProvider(extractor_name)
    except ValueError:
        provider_enum = ExtractorProvider.RULE

    sup_gstin = extraction.supplier_gstin
    if sup_gstin is None:
        sup_meta = extraction.field_confidence.get("supplier_gstin")
        if isinstance(sup_meta, FieldConfidenceEntry) and sup_meta.value:
            sup_gstin = sup_meta.value.strip()[:15]

    buy_gstin = extraction.buyer_gstin
    if buy_gstin is None:
        buy_meta = extraction.field_confidence.get("buyer_gstin")
        if isinstance(buy_meta, FieldConfidenceEntry) and buy_meta.value:
            buy_gstin = buy_meta.value.strip()[:15]

    invoice = Invoice(
        document_id=document.id,
        client_id=document.client_id,
        financial_year_id=fy.id if fy else None,
        supplier_name=extraction.supplier_name,
        supplier_gstin=sup_gstin,
        supplier_state_code=extraction.supplier_state_code,
        buyer_name=extraction.buyer_name,
        buyer_gstin=buy_gstin,
        invoice_number=extraction.invoice_number,
        invoice_number_normalized=normalize_invoice_number(extraction.invoice_number),
        invoice_date=extraction.invoice_date,
        place_of_supply_code=extraction.place_of_supply_code,
        reverse_charge=extraction.reverse_charge,
        taxable_value=extraction.taxable_value,
        cgst=extraction.cgst,
        sgst=extraction.sgst,
        igst=extraction.igst,
        cess=extraction.cess,
        round_off=extraction.round_off,
        total_amount=extraction.total_amount,
        extraction_method=extraction_method,
        extractor=provider_enum,
        field_confidence=_serialize_field_confidence(extraction.field_confidence),
        ocr_confidence=ocr_confidence,
        raw_text=raw_text,
    )

    for line in extraction.lines:
        invoice.lines.append(
            InvoiceLine(
                line_no=line.line_no,
                description=line.description,
                hsn_sac=line.hsn_sac,
                quantity=line.quantity,
                unit=line.unit,
                rate=line.rate,
                taxable_value=line.taxable_value,
                gst_rate=line.gst_rate,
                cgst=line.cgst,
                sgst=line.sgst,
                igst=line.igst,
                amount=line.amount,
            )
        )
    return invoice


def _mark_document_failed(
    session_factory: sessionmaker[Session],
    document_id: int,
    error_message: str,
) -> Document | None:
    """Persist FAILED status and AuditLog entry for a document inside a short lock."""
    with _DB_WRITE_LOCK:
        with session_factory() as db:
            failed_doc = db.get(Document, document_id)
            if failed_doc is None:
                return None
            previous_status = failed_doc.status.value
            failed_doc.status = DocumentStatus.FAILED
            failed_doc.error_message = error_message
            db.add(
                AuditLog(
                    user_id=None,
                    client_id=failed_doc.client_id,
                    entity_type="document",
                    entity_id=str(failed_doc.id),
                    action=AuditAction.UPDATE,
                    field="status",
                    old_value=previous_status,
                    new_value=DocumentStatus.FAILED.value,
                )
            )
            db.commit()
            db.refresh(failed_doc)
            return failed_doc


def process_document(
    document_id: int,
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
    extractor: Extractor | None = None,
    settings: Settings | None = None,
    ocr_handler: OcrHandler | None = None,
) -> Document | None:
    """Process an uploaded document: route text vs OCR, extract fields, and persist rows."""
    app_settings = settings or get_settings()

    with _DB_WRITE_LOCK:
        with session_factory() as db:
            document = db.get(Document, document_id)
            if document is None:
                logger.warning("process_document called for missing document_id=%d", document_id)
                return None

            previous_status = document.status.value
            if document.status != DocumentStatus.PROCESSING:
                document.status = DocumentStatus.PROCESSING
                document.error_message = None
                db.add(
                    AuditLog(
                        user_id=None,
                        client_id=document.client_id,
                        entity_type="document",
                        entity_id=str(document.id),
                        action=AuditAction.UPDATE,
                        field="status",
                        old_value=previous_status,
                        new_value=DocumentStatus.PROCESSING.value,
                    )
                )
                db.commit()

            client = db.get(Client, document.client_id)
            stored_path = Path(document.stored_path)
            mime_type = document.mime_type
            original_filename = document.original_filename
            doc_sha256 = document.sha256
            doc_page_count = document.page_count
            client_gstin = client.gstin if client else None
            client_name = client.name if client else None
            client_state_code = client.state_code if client else None

    try:
        if not stored_path.exists():
            raise FileNotFoundError(
                f"Stored document file is missing: expected '{stored_path}', file not found."
            )

        is_pdf = mime_type.lower() == "application/pdf" or stored_path.suffix.lower() == ".pdf"

        def _run_extraction_stage() -> tuple[
            ExtractionMethod,
            str,
            Decimal | None,
            int | None,
            float,
            float,
            float,
            float,
            object,
            str,
            str | None,
        ]:
            nonlocal doc_page_count
            tables: list[list[list[str | None]]] = []
            header_blocks: list[str] = []
            ocr_confidence: Decimal | None = None
            render_s = 0.0
            preprocess_s = 0.0
            ocr_s = 0.0
            raw_text = ""
            extraction_method = ExtractionMethod.TEXT

            need_ocr = not is_pdf
            if is_pdf:
                t_pdf_start = time.perf_counter()
                pdf_result = extract_pdf_text(stored_path)
                render_s = time.perf_counter() - t_pdf_start
                doc_page_count = pdf_result.page_count
                if pdf_result.has_text_layer and (
                    not pdf_result.has_images or pdf_result.has_valid_gstin
                ):
                    extraction_method = ExtractionMethod.TEXT
                    raw_text = pdf_result.text
                    tables = pdf_result.tables
                    header_blocks = pdf_result.header_blocks
                else:
                    need_ocr = True

            if need_ocr:
                extraction_method = ExtractionMethod.OCR
                if ocr_handler is not None:
                    custom_res = ocr_handler(stored_path)
                    if isinstance(custom_res, OcrDocumentResult):
                        raw_text = custom_res.text
                        ocr_confidence = custom_res.mean_confidence
                        doc_page_count = custom_res.page_count
                        render_s = custom_res.render_seconds
                        preprocess_s = custom_res.preprocess_seconds
                        ocr_s = custom_res.ocr_seconds
                    else:
                        raw_text, tables = custom_res
                        doc_page_count = doc_page_count or 1
                else:
                    ocr_res = extract_ocr_text(stored_path, settings=app_settings)
                    raw_text = ocr_res.text
                    ocr_confidence = ocr_res.mean_confidence
                    doc_page_count = ocr_res.page_count
                    render_s = ocr_res.render_seconds
                    preprocess_s = ocr_res.preprocess_seconds
                    ocr_s = ocr_res.ocr_seconds

            hints = ExtractionHints(
                client_gstin=client_gstin,
                client_name=client_name,
                client_state_code=client_state_code,
                filename=original_filename,
                document_sha256=doc_sha256,
                ocr_confidence=ocr_confidence,
                tables=tables,
                header_blocks=header_blocks,
            )

            t_extract_start = time.perf_counter()
            active_extractor = extractor or build_extractor(app_settings)
            extraction = active_extractor.extract(raw_text, hints=hints)
            extract_s = time.perf_counter() - t_extract_start
            fallback_notice = getattr(active_extractor, "last_error", None)
            return (
                extraction_method,
                raw_text,
                ocr_confidence,
                doc_page_count,
                render_s,
                preprocess_s,
                ocr_s,
                extract_s,
                extraction,
                active_extractor.name,
                fallback_notice,
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_run_extraction_stage)
            (
                extraction_method,
                raw_text,
                ocr_confidence,
                doc_page_count,
                render_s,
                preprocess_s,
                ocr_s,
                extract_s,
                extraction,
                extractor_name,
                fallback_notice,
            ) = future.result(timeout=app_settings.PROCESS_TIMEOUT_SECONDS)

    except FuturesTimeoutError:
        logger.error(
            "Processing timed out after %ds for document_id=%d",
            app_settings.PROCESS_TIMEOUT_SECONDS,
            document_id,
        )
        return _mark_document_failed(session_factory, document_id, "Processing took too long")
    except TesseractUnavailableError as exc:
        logger.error("OCR unavailable for document_id=%d: %s", document_id, exc)
        return _mark_document_failed(session_factory, document_id, str(exc))
    except Exception as exc:
        logger.exception("Failed processing document_id=%d: %s", document_id, exc)
        return _mark_document_failed(session_factory, document_id, str(exc))

    try:
        with _DB_WRITE_LOCK:
            with session_factory() as db:
                document = db.get(Document, document_id)
                if document is None:
                    logger.warning(
                        "Document id=%d was deleted before extraction completed", document_id
                    )
                    return None

                document.page_count = doc_page_count
                fy = resolve_financial_year(db, document.client_id, extraction.invoice_date)
                document.financial_year_id = fy.id if fy else None

                if document.invoice is not None:
                    db.delete(document.invoice)
                    db.flush()

                invoice = _map_extraction_to_invoice(
                    document=document,
                    fy=fy,
                    extraction=extraction,
                    extraction_method=extraction_method,
                    extractor_name=extractor_name,
                    raw_text=raw_text,
                    ocr_confidence=ocr_confidence,
                )
                db.add(invoice)
                db.flush()

                client = db.get(Client, document.client_id)
                ctx_fy = fy or db.scalar(
                    select(FinancialYear)
                    .where(FinancialYear.client_id == document.client_id)
                    .order_by(FinancialYear.end_date.desc())
                )
                db.execute(
                    delete(ValidationResult).where(ValidationResult.invoice_id == invoice.id)
                )
                val_context = ValidationContext(
                    client_gstin=client.gstin if client else "",
                    client_state_code=client.state_code if client else "",
                    financial_year_start=ctx_fy.start_date if ctx_fy else None,
                    financial_year_end=ctx_fy.end_date if ctx_fy else None,
                    allowed_gst_rates=app_settings.GST_ALLOWED_RATES,
                    line_tolerance=app_settings.GST_LINE_TOLERANCE,
                    invoice_tolerance=app_settings.GST_INVOICE_TOLERANCE,
                    confidence_threshold=app_settings.CONFIDENCE_THRESHOLD,
                    db=db,
                )
                val_results = run_validation(invoice, val_context, db=db)
                db.add_all(val_results)

                target_status = (
                    DocumentStatus.NEEDS_REVIEW
                    if should_route_to_review(val_results)
                    else DocumentStatus.EXTRACTED
                )
                document.status = target_status
                invoice.status = InvoiceStatus(target_status.value)
                document.error_message = fallback_notice

                db.add(
                    AuditLog(
                        user_id=None,
                        client_id=document.client_id,
                        entity_type="invoice",
                        entity_id=str(invoice.id),
                        action=AuditAction.CREATE,
                        field="invoice_number",
                        old_value=None,
                        new_value=invoice.invoice_number,
                    )
                )
                db.add(
                    AuditLog(
                        user_id=None,
                        client_id=document.client_id,
                        entity_type="document",
                        entity_id=str(document.id),
                        action=AuditAction.UPDATE,
                        field="status",
                        old_value=DocumentStatus.PROCESSING.value,
                        new_value=target_status.value,
                    )
                )

                recheck_related_duplicates(
                    db,
                    scopes=[capture_duplicate_scope(invoice)],
                    exclude_invoice_id=invoice.id,
                    settings=app_settings,
                )

                db.commit()
                db.refresh(document)
                logger.info(
                    "Processed document_id=%d -> invoice_id=%d (method=%s, ocr_conf=%s) "
                    "timings: render=%.3fs preprocess=%.3fs ocr=%.3fs extract=%.3fs",
                    document.id,
                    invoice.id,
                    extraction_method.value,
                    ocr_confidence,
                    render_s,
                    preprocess_s,
                    ocr_s,
                    extract_s,
                )
                return document
    except Exception as exc:
        logger.exception("Failed persisting extracted document_id=%d: %s", document_id, exc)
        return _mark_document_failed(session_factory, document_id, str(exc))
