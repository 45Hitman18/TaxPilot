"""Application configuration loaded from environment variables."""

import logging
import os
import secrets
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings sourced from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = "sqlite:///./data/gst_inbox.db"
    STORAGE_DIR: Path = Path("./data/uploads")
    MAX_UPLOAD_MB: int = 20
    MAX_BATCH_FILES: int = 200
    MAX_BATCH_MB: int = 500
    MAX_PDF_PAGES: int = 30
    PROCESS_TIMEOUT_SECONDS: int = 120
    MIN_FREE_MB: int = 500
    MAX_IMAGE_PIXELS: int = 40_000_000
    ALLOWED_EXTENSIONS: Annotated[tuple[str, ...], NoDecode] = (
        "pdf",
        "png",
        "jpg",
        "jpeg",
        "tif",
        "tiff",
    )

    TESSERACT_CMD: str | None = None

    LLM_PROVIDER: Literal["rule", "gemini", "openai", "ollama", "hybrid"] = "rule"
    HYBRID_LLM_PROVIDER: Literal["gemini", "openai", "ollama"] = "gemini"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""
    OLLAMA_URL: str = "http://localhost:11434"
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_CACHE_DIR: Path | None = None

    SECRET_KEY: str = ""
    COOKIE_SECURE: bool = False
    DEMO_MODE: bool = False
    LOG_LEVEL: str = "INFO"

    WORKER_THREADS: int = 2
    WORKER_POLL_INTERVAL_SECONDS: float = 0.5

    WATCH_ENABLED: bool = False
    WATCH_DIR: Path = Path("./data/watch")
    WATCH_INTERVAL_SECONDS: float = 10.0

    GST_ALLOWED_RATES: Annotated[tuple[Decimal, ...], NoDecode] = (
        Decimal("0"),
        Decimal("0.25"),
        Decimal("3"),
        Decimal("5"),
        Decimal("12"),
        Decimal("18"),
        Decimal("28"),
        Decimal("40"),
    )
    GST_LINE_TOLERANCE: Decimal = Decimal("1.00")
    GST_INVOICE_TOLERANCE: Decimal = Decimal("1.00")
    CONFIDENCE_THRESHOLD: Decimal = Decimal("0.80")

    @field_validator("ALLOWED_EXTENSIONS", mode="before")
    @classmethod
    def parse_allowed_extensions(cls, value: object) -> tuple[str, ...]:
        """Parse comma-separated extensions or sequences into lowercase extensions."""
        if isinstance(value, str):
            items = [item.strip().lstrip(".").lower() for item in value.split(",") if item.strip()]
            if not items:
                raise ValueError(
                    "Invalid ALLOWED_EXTENSIONS: expected at least one extension "
                    "(e.g. 'pdf,png'), got empty string."
                )
            return tuple(items)
        if isinstance(value, (list, tuple, set)):
            items = [str(item).strip().lstrip(".").lower() for item in value if str(item).strip()]
            if not items:
                raise ValueError(
                    "Invalid ALLOWED_EXTENSIONS: expected at least one extension, got empty list."
                )
            return tuple(items)
        raise ValueError(
            f"Invalid ALLOWED_EXTENSIONS: expected comma-separated string or list, "
            f"got {type(value).__name__}."
        )

    @field_validator("TESSERACT_CMD", mode="before")
    @classmethod
    def normalize_empty_tesseract_cmd(cls, value: object) -> str | None:
        """Convert blank strings to None so optional env defaults behave cleanly."""
        if isinstance(value, str) and not value.strip():
            return None
        return value  # type: ignore[return-value]

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> str:
        """Normalize log level strings to uppercase."""
        if isinstance(value, str):
            cleaned = value.strip().upper()
            valid_levels = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
            if cleaned not in valid_levels:
                raise ValueError(
                    f"Invalid LOG_LEVEL: expected one of {sorted(valid_levels)}, got '{value}'."
                )
            return cleaned
        raise ValueError(
            f"Invalid LOG_LEVEL: expected a string log level, got {type(value).__name__}."
        )

    @field_validator("GST_ALLOWED_RATES", mode="before")
    @classmethod
    def parse_gst_allowed_rates(cls, value: object) -> tuple[Decimal, ...]:
        """Parse comma-separated GST rate slabs or sequences into Decimal values."""
        raw_items: list[object]
        if isinstance(value, str):
            raw_items = [part.strip() for part in value.split(",") if part.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_items = list(value)
        else:
            raise ValueError(
                "Invalid GST_ALLOWED_RATES: expected comma-separated string or sequence, "
                f"got {type(value).__name__}."
            )

        if not raw_items:
            raise ValueError(
                "Invalid GST_ALLOWED_RATES: expected at least one GST rate slab, got empty value."
            )

        parsed: list[Decimal] = []
        for item in raw_items:
            if isinstance(item, (bool, float)):
                raise ValueError(
                    "Invalid GST_ALLOWED_RATES entry: float and bool values are forbidden; "
                    f"expected Decimal, int, or numeric string, got {type(item).__name__}."
                )
            try:
                rate = item if isinstance(item, Decimal) else Decimal(str(item).strip())
            except InvalidOperation as exc:
                raise ValueError(
                    f"Invalid GST_ALLOWED_RATES entry: expected numeric rate, got {item!r}."
                ) from exc
            if rate < Decimal("0") or rate > Decimal("100"):
                raise ValueError(
                    f"Invalid GST_ALLOWED_RATES entry: expected rate in [0, 100], got {rate}."
                )
            parsed.append(rate)
        return tuple(parsed)

    @field_validator("GST_LINE_TOLERANCE", "GST_INVOICE_TOLERANCE", mode="before")
    @classmethod
    def parse_tolerance_decimal(cls, value: object) -> Decimal:
        """Validate non-negative Decimal tolerance values without accepting floats."""
        if isinstance(value, (bool, float)):
            raise ValueError(
                "Invalid GST tolerance: float and bool values are forbidden; "
                f"expected Decimal, int, or numeric string, got {type(value).__name__}."
            )
        try:
            tol = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(
                f"Invalid GST tolerance: expected non-negative decimal, got {value!r}."
            ) from exc
        if tol < Decimal("0.00"):
            raise ValueError(
                f"Invalid GST tolerance: expected value >= 0.00, got {tol}."
            )
        return tol.quantize(Decimal("0.01"))

    @field_validator("CONFIDENCE_THRESHOLD", mode="before")
    @classmethod
    def parse_confidence_threshold(cls, value: object) -> Decimal:
        """Validate Decimal confidence threshold in [0.00, 1.00] without floats."""
        if isinstance(value, (bool, float)):
            raise ValueError(
                "Invalid CONFIDENCE_THRESHOLD: float and bool values are forbidden; "
                f"expected Decimal, int, or numeric string, got {type(value).__name__}."
            )
        try:
            threshold = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(
                f"Invalid CONFIDENCE_THRESHOLD: expected decimal in [0, 1], got {value!r}."
            ) from exc
        if threshold < Decimal("0.00") or threshold > Decimal("1.00"):
            raise ValueError(
                f"Invalid CONFIDENCE_THRESHOLD: expected value in [0.00, 1.00], got {threshold}."
            )
        return threshold.quantize(Decimal("0.01"))

    @field_validator("WORKER_THREADS")
    @classmethod
    def validate_worker_threads(cls, value: int) -> int:
        """Validate WORKER_THREADS is at least 1."""
        if value < 1:
            raise ValueError(f"Invalid WORKER_THREADS: expected >= 1, got {value}.")
        return value

    @field_validator("WORKER_POLL_INTERVAL_SECONDS")
    @classmethod
    def validate_worker_poll_interval(cls, value: float) -> float:
        """Validate WORKER_POLL_INTERVAL_SECONDS is strictly positive."""
        if value <= 0.0:
            raise ValueError(
                f"Invalid WORKER_POLL_INTERVAL_SECONDS: expected > 0.0, got {value}."
            )
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()


def resolve_secret_key(settings: Settings, key_file: Path | None = None) -> str:
    """Return SECRET_KEY from env, or generate and persist one in data/.secret_key."""
    configured = settings.SECRET_KEY.strip()
    if configured and configured != "replace-with-a-random-64-char-hex-secret":
        return configured

    target = key_file or Path("data/.secret_key")
    if target.exists():
        existing = target.read_text(encoding="utf-8").strip()
        if existing:
            return existing

    target.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_urlsafe(48)
    target.write_text(generated, encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    logging.getLogger(__name__).info(
        "Generated new SECRET_KEY file at %s",
        target,
    )
    return generated


@lru_cache
def get_app_version() -> str:
    """Read application semantic version from the repository VERSION file."""
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    if version_file.exists():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    return "0.1.0"
