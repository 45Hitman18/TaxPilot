"""Scaffold tests for configuration, database pragmas, and /health endpoint."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import Settings
from app.db import create_app_engine
from app.main import app
from app.web.auth import get_current_user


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


def test_health_endpoint_unauthenticated_and_authenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /health returns minimal status and /health/details requires admin."""
    from types import SimpleNamespace

    from app.models import UserRole

    monkeypatch.setattr("app.services.health.pytesseract.get_tesseract_version", lambda: "5.4.0")
    client = TestClient(app)

    anon_resp = client.get("/health")
    assert anon_resp.status_code == 200
    assert anon_resp.json()["status"] in {"ok", "degraded"}
    assert set(anon_resp.json().keys()) == {"status"}

    assert client.get("/health/details").status_code == 401

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role=UserRole.ADMIN
    )
    try:
        auth_resp = client.get("/health/details")
        assert auth_resp.status_code == 200
        payload = auth_resp.json()
        assert payload["db"]["ok"] is True
        assert payload["tesseract"]["version"] == "5.4.0"
        assert payload["llm"]["provider"] == "rule"
        assert "app_version" in payload

        def _raise_missing() -> str:
            raise FileNotFoundError("tesseract not found")

        monkeypatch.setattr(
            "app.services.health.pytesseract.get_tesseract_version", _raise_missing
        )
        missing_resp = client.get("/health/details")
        assert missing_resp.status_code == 200
        missing_payload = missing_resp.json()
        assert missing_payload["status"] == "degraded"
        assert missing_payload["tesseract"]["ok"] is False
    finally:
        app.dependency_overrides.pop(get_current_user, None)
