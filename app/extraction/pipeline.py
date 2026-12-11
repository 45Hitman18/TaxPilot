"""Document processing pipeline mapping extracted fields into Invoice ORM rows."""

import logging
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.extraction.base import ExtractionHints, Extractor
from app.extraction.llm_extractor import LLMExtractor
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
)
from app.schemas.extraction import InvoiceExtraction

logger = logging.getLogger(__name__)

OcrHandler = Callable[[Path], tuple[str, list[list[list[str | None]]]]]


def normalize_invoice_number(invoice_number: str) -> str:
    """Uppercase invoice_number and strip spaces, dashes, and slashes for dup matching."""
    return re.sub(r"[\s\-/]+", "", invoice_number.strip().upper())


def resolve_financial_year(
    db: Session,
    client_id: int,
    invoice_date: date,
) -> FinancialYear | None:
    """Find the FinancialYear row covering invoice_date for the given client."""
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


def _map_extraction_to_invoice(
    *,
    document: Document,
    fy: FinancialYear | None,
    extraction: InvoiceExtraction,
    extraction_method: ExtractionMethod,
    extractor_name: str,
    raw_text: str,
) -> Invoice:
    """Create an Invoice and InvoiceLine ORM graph from a validated InvoiceExtraction."""
    try:
        provider_enum = ExtractorProvider(extractor_name)
    except ValueError:
        provider_enum = ExtractorProvider.RULE

    invoice = Invoice(
        document_id=document.id,
        client_id=document.client_id,
        financial_year_id=fy.id if fy else None,
        supplier_name=extraction.supplier_name,
        supplier_gstin=extraction.supplier_gstin,
        supplier_state_code=extraction.supplier_state_code,
        buyer_name=extraction.buyer_name,
        buyer_gstin=extraction.buyer_gstin,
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
        field_confidence={k: str(v) for k, v in extraction.field_confidence.items()},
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


def process_document(
    document_id: int,
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
    extractor: Extractor | None = None,
    settings: Settings | None = None,
    ocr_handler: OcrHandler | None = None,
) -> Document | None:
    """Process an uploaded document: extract text/tables, structure invoice, and persist rows."""
    app_settings = settings or get_settings()
    with session_factory() as db:
        document = db.get(Document, document_id)
        if document is None:
            logger.warning("process_document called for missing document_id=%d", document_id)
            return None

        previous_status = document.status.value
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

        try:
            file_path = Path(document.stored_path)
            if not file_path.exists():
                raise FileNotFoundError(
                    f"Stored document file is missing: expected '{file_path}', file not found."
                )

            is_pdf = (
                document.mime_type.lower() == "application/pdf"
                or file_path.suffix.lower() == ".pdf"
            )
            tables: list[list[list[str | None]]] = []

            if is_pdf:
                pdf_result = extract_pdf_text(file_path)
                document.page_count = pdf_result.page_count
                if pdf_result.has_text_layer:
                    extraction_method = ExtractionMethod.TEXT
                    raw_text = pdf_result.text
                    tables = pdf_result.tables
                elif ocr_handler is not None:
                    extraction_method = ExtractionMethod.OCR
                    raw_text, tables = ocr_handler(file_path)
                else:
                    raise ValueError(
                        f"PDF '{document.original_filename}' has no embedded text layer "
                        "(expected >= 50 meaningful characters, found "
                        f"{pdf_result.meaningful_chars}); OCR processing is required."
                    )
            else:
                document.page_count = 1
                if ocr_handler is not None:
                    extraction_method = ExtractionMethod.OCR
                    raw_text, tables = ocr_handler(file_path)
                else:
                    raise ValueError(
                        f"Image file '{document.original_filename}' ({document.mime_type}) "
                        "requires OCR processing, which is not enabled yet."
                    )

            client = db.get(Client, document.client_id)
            hints = ExtractionHints(
                client_gstin=client.gstin if client else None,
                client_name=client.name if client else None,
                client_state_code=client.state_code if client else None,
                filename=document.original_filename,
                tables=tables,
            )

            active_extractor = extractor or build_extractor(app_settings)
            extraction = active_extractor.extract(raw_text, hints=hints)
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
                extractor_name=active_extractor.name,
                raw_text=raw_text,
            )
            db.add(invoice)
            db.flush()

            document.status = DocumentStatus.EXTRACTED
            document.error_message = None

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
                    new_value=DocumentStatus.EXTRACTED.value,
                )
            )
            db.commit()
            db.refresh(document)
            logger.info(
                "Processed document_id=%d -> invoice_id=%d (status=%s)",
                document.id,
                invoice.id,
                document.status.value,
            )
            return document

        except Exception as exc:
            db.rollback()
            logger.exception("Failed processing document_id=%d: %s", document_id, exc)
            failed_doc = db.get(Document, document_id)
            if failed_doc is not None:
                failed_doc.status = DocumentStatus.FAILED
                failed_doc.error_message = str(exc)
                db.add(
                    AuditLog(
                        user_id=None,
                        client_id=failed_doc.client_id,
                        entity_type="document",
                        entity_id=str(failed_doc.id),
                        action=AuditAction.UPDATE,
                        field="status",
                        old_value=DocumentStatus.PROCESSING.value,
                        new_value=DocumentStatus.FAILED.value,
                    )
                )
                db.commit()
                db.refresh(failed_doc)
            return failed_doc


def enqueue_document_processing(
    background_tasks: BackgroundTasks,
    document_id: int,
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> None:
    """Schedule process_document inside FastAPI BackgroundTasks."""
    background_tasks.add_task(process_document, document_id, session_factory=session_factory)
