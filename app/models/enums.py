"""Enumerations for TaxPilot ORM models."""

from enum import StrEnum


class UserRole(StrEnum):
    """Staff role determining client access scope."""

    ADMIN = "admin"
    STAFF = "staff"


class DocumentSource(StrEnum):
    """Origin channel from which a document entered the inbox."""

    UPLOAD = "upload"
    WATCH_FOLDER = "watch_folder"


class DocumentStatus(StrEnum):
    """Processing lifecycle state of an ingested document."""

    UPLOADED = "uploaded"
    PROCESSING = "processing"
    EXTRACTED = "extracted"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"


class ExtractionMethod(StrEnum):
    """Mechanism used to obtain text from the source document."""

    TEXT = "text"
    OCR = "ocr"


class ExtractorProvider(StrEnum):
    """Extractor backend that produced structured invoice fields."""

    RULE = "rule"
    GEMINI = "gemini"
    OPENAI = "openai"
    OLLAMA = "ollama"
    HYBRID = "hybrid"


class ValidationSeverity(StrEnum):
    """Severity level for a GST validation rule finding."""

    ERROR = "error"
    WARNING = "warning"


class AuditAction(StrEnum):
    """Audited user or system actions recorded in the audit log."""

    CREATE = "create"
    UPDATE = "update"
    APPROVE = "approve"
    REJECT = "reject"
    EXPORT = "export"
    UPLOAD = "upload"
    LOGIN = "login"


class InvoiceStatus(StrEnum):
    """Review lifecycle state of an extracted invoice, synced with DocumentStatus."""

    EXTRACTED = "extracted"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class ExportKind(StrEnum):
    """Supported export output formats generated for approved invoices."""

    CSV = "csv"
    TALLY_XML = "tally_xml"
    REGISTER_CSV = "register_csv"
    REGISTER_HTML = "register_html"
