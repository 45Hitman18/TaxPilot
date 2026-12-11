"""Application configuration loaded from environment variables."""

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
    ALLOWED_EXTENSIONS: Annotated[tuple[str, ...], NoDecode] = (
        "pdf",
        "png",
        "jpg",
        "jpeg",
        "tif",
        "tiff",
    )

    TESSERACT_CMD: str | None = None

    LLM_PROVIDER: Literal["rule", "gemini", "openai", "ollama"] = "rule"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""
    OLLAMA_URL: str = "http://localhost:11434"

    SECRET_KEY: str = ""
    LOG_LEVEL: str = "INFO"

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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
