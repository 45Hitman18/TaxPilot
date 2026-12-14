"""Centralized logging configuration with correlation IDs, rotating file, and secret redaction."""

import logging
import re
import sys
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
user_id_var: ContextVar[str] = ContextVar("user_id", default="-")
client_id_var: ContextVar[str] = ContextVar("client_id", default="-")

LOG_FORMAT = (
    "%(asctime)s | %(levelname)-8s | %(request_id)s | "
    "user=%(user_id)s | client=%(client_id)s | %(module)s | %(message)s"
)
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)(password|api_key|secret_key|token|cookie)=([^&\s,;]+)"),
)


def redact_secrets(text: str) -> str:
    """Mask API-key, token, and password-like substrings in log messages."""
    masked = text
    for pat in _SECRET_PATTERNS[:3]:
        masked = pat.sub("***REDACTED***", masked)
    masked = _SECRET_PATTERNS[3].sub(r"\1=***REDACTED***", masked)
    return masked


class ContextAndRedactionFilter(logging.Filter):
    """Inject request_id, user_id, client_id and redact secret patterns from log text."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Attach contextvar IDs and scrub any secret-like strings."""
        record.request_id = request_id_var.get()
        record.user_id = user_id_var.get()
        record.client_id = client_id_var.get()
        try:
            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def configure_logging(log_level: str = "INFO", *, log_dir: Path | None = None) -> None:
    """Configure stdout and rotating file logging (10 MB x 5) with structured format."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    ctx_filter = ContextAndRedactionFilter()

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(numeric_level)
    stdout_handler.setFormatter(formatter)
    stdout_handler.addFilter(ctx_filter)

    handlers: list[logging.Handler] = [stdout_handler]

    target_dir = log_dir or Path("data") / "logs"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            target_dir / "app.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(ctx_filter)
        handlers.append(file_handler)
    except OSError:
        pass

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(numeric_level)
    for h in handlers:
        root_logger.addHandler(h)

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine"):
        target_logger = logging.getLogger(logger_name)
        target_logger.handlers.clear()
        target_logger.propagate = True
