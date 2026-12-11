"""Scaffold tests for configuration, database pragmas, and /health endpoint."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import Settings
from app.db import create_app_engine
from app.main import app


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify default configuration values when optional env vars are unset."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    settings = Settings(_env_file=None)

    assert settings.DATABASE_URL == "sqlite:///./data/gst_inbox.db"
    assert settings.STORAGE_DIR == Path("./data/uploads")
    assert settings.MAX_UPLOAD_MB == 20
    assert settings.ALLOWED_EXTENSIONS == ("pdf", "png", "jpg", "jpeg", "tif", "tiff")
    assert settings.LLM_PROVIDER == "rule"
    assert settings.LOG_LEVEL == "INFO"


def test_settings_parses_comma_separated_extensions() -> None:
    """Verify ALLOWED_EXTENSIONS parses comma-separated strings cleanly."""
    settings = Settings(_env_file=None, ALLOWED_EXTENSIONS="pdf, .PNG , tif")
    assert settings.ALLOWED_EXTENSIONS == ("pdf", "png", "tif")


def test_sqlite_foreign_keys_pragma_enabled(tmp_path: Path) -> None:
    """Verify PRAGMA foreign_keys is enabled on SQLite connections."""
    db_path = tmp_path / "test_fk.db"
    test_engine = create_app_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with test_engine.connect() as conn:
            fk_enabled = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
        assert fk_enabled == 1
    finally:
        test_engine.dispose()


def test_health_endpoint_tesseract_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify /health reports db ok and tesseract missing when Tesseract is absent."""

    def _raise_missing() -> str:
        raise FileNotFoundError("tesseract not found")

    monkeypatch.setattr("app.main.pytesseract.get_tesseract_version", _raise_missing)
    client = TestClient(app)
    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["db"] == "ok"
    assert payload["tesseract"] == "missing"
    assert payload["tesseract_version"] is None
    assert payload["llm_provider"] == "rule"


def test_health_endpoint_tesseract_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify /health reports tesseract available with its version when installed."""
    monkeypatch.setattr("app.main.pytesseract.get_tesseract_version", lambda: "5.4.0")
    client = TestClient(app)
    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["db"] == "ok"
    assert payload["tesseract"] == "available (5.4.0)"
    assert payload["tesseract_version"] == "5.4.0"
    assert payload["llm_provider"] == "rule"
