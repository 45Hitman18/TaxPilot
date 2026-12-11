"""FastAPI application entry point, static/template wiring, and health endpoint."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytesseract
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.logging_config import configure_logging
from app.web.routes import clients_router, inbox_router, invoices_router

APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "web" / "templates"
STATIC_DIR = APP_DIR / "web" / "static"

settings = get_settings()
configure_logging(settings.LOG_LEVEL)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize required runtime directories and log startup state."""
    settings.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    logger.info(
        "TaxPilot starting up (llm_provider=%s, storage_dir=%s)",
        settings.LLM_PROVIDER,
        settings.STORAGE_DIR,
    )
    yield
    logger.info("TaxPilot shutting down")


def _check_database() -> str:
    """Verify database connectivity by executing a lightweight SELECT 1 query."""
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return "ok"
    except Exception as exc:
        logger.warning("Health check database probe failed: %s", exc)
        return "error"
    finally:
        db.close()


def _check_tesseract(app_settings: Settings) -> tuple[str, str | None]:
    """Check whether Tesseract OCR is available and return status with version."""
    if app_settings.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = app_settings.TESSERACT_CMD

    try:
        version = str(pytesseract.get_tesseract_version())
        return f"available ({version})", version
    except Exception as exc:
        logger.debug("Tesseract not available during health check: %s", exc)
        return "missing", None


def create_app() -> FastAPI:
    """Build and configure the FastAPI application instance."""
    application = FastAPI(
        title="TaxPilot",
        description="Multi-client GST purchase-invoice inbox for CA firms.",
        version="0.1.0",
        lifespan=lifespan,
    )

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

    application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    application.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    application.state.settings = settings
    application.state.session_factory = SessionLocal

    application.include_router(clients_router)
    application.include_router(inbox_router)
    application.include_router(invoices_router)

    @application.get("/health")
    def health_check() -> dict[str, Any]:
        """Return application health, database status, Tesseract status, and LLM provider."""
        db_status = _check_database()
        tesseract_status, tesseract_version = _check_tesseract(settings)
        overall_status = "ok" if db_status == "ok" else "degraded"

        return {
            "status": overall_status,
            "db": db_status,
            "tesseract": tesseract_status,
            "tesseract_version": tesseract_version,
            "llm_provider": settings.LLM_PROVIDER,
        }

    return application


app = create_app()
templates = app.state.templates
