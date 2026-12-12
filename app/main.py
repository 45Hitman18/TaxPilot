"""FastAPI application entry point, static/template wiring, and health endpoint."""

import logging
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pytesseract
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.gst.money import to_money
from app.logging_config import configure_logging
from app.web.routes import (
    clients_router,
    exports_router,
    inbox_router,
    invoices_router,
    register_router,
    ui_extras_router,
)
from app.worker import DocumentWorker

APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "web" / "templates"
STATIC_DIR = APP_DIR / "web" / "static"

settings = get_settings()
configure_logging(settings.LOG_LEVEL)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Initialize directories, start background document worker, and stop it cleanly."""
    app_settings: Settings = getattr(application.state, "settings", settings)
    app_session_factory = getattr(application.state, "session_factory", SessionLocal)
    app_settings.STORAGE_DIR.mkdir(parents=True, exist_ok=True)

    worker = DocumentWorker(
        session_factory=app_session_factory,
        settings=app_settings,
    )
    application.state.worker = worker
    worker.start()

    logger.info(
        "TaxPilot starting up (llm_provider=%s, storage_dir=%s, worker_threads=%d)",
        app_settings.LLM_PROVIDER,
        app_settings.STORAGE_DIR,
        worker.thread_count,
    )
    try:
        yield
    finally:
        worker.stop()
        application.state.worker = None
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
    templates_env = Jinja2Templates(directory=str(TEMPLATES_DIR))

    def _format_inr(value: object) -> str:
        """Format a numeric value with Indian comma grouping and ₹ prefix."""
        if value is None or value == "":
            return "—"
        try:
            dec = to_money(Decimal(str(value)))
        except (InvalidOperation, ValueError):
            return str(value)
        neg = dec < Decimal("0.00")
        abs_str = f"{abs(dec):.2f}"
        int_part, frac_part = abs_str.split(".")
        if len(int_part) > 3:
            last3 = int_part[-3:]
            rest = int_part[:-3]
            groups = []
            while len(rest) > 2:
                groups.insert(0, rest[-2:])
                rest = rest[:-2]
            if rest:
                groups.insert(0, rest)
            grouped = ",".join(groups) + "," + last3
        else:
            grouped = int_part
        sign = "-" if neg else ""
        return f"{sign}₹{grouped}.{frac_part}"

    def _format_date_table(value: object) -> str:
        """Format date as DD-MM-YYYY for table columns."""
        if value is None:
            return "—"
        if hasattr(value, "strftime"):
            return value.strftime("%d-%m-%Y")
        return str(value)

    def _format_datetime_detail(value: object) -> str:
        """Format datetime as '12 Dec 2026, 4:30 pm' for detail views."""
        if value is None:
            return "—"
        if hasattr(value, "strftime"):
            time_part = value.strftime("%I:%M %p").lstrip("0").lower()
            return f"{value.day} {value.strftime('%b %Y')}, {time_part}"
        return str(value)

    templates_env.env.filters["inr"] = _format_inr
    templates_env.env.filters["date_table"] = _format_date_table
    templates_env.env.filters["datetime_detail"] = _format_datetime_detail

    application.state.templates = templates_env
    application.state.settings = settings
    application.state.session_factory = SessionLocal

    application.include_router(clients_router)
    application.include_router(exports_router)
    application.include_router(inbox_router)
    application.include_router(invoices_router)
    application.include_router(register_router)
    application.include_router(ui_extras_router)

    @application.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        """Render styled 403/404 error page for HTML browsers; keep JSON for API callers."""
        accept = request.headers.get("accept", "")
        if "text/html" in accept and exc.status_code in {403, 404}:
            return templates_env.TemplateResponse(
                request=request,
                name="error.html",
                context={
                    "status_code": exc.status_code,
                    "title": "Access denied" if exc.status_code == 403 else "Page not found",
                    "detail": exc.detail,
                    "user": None,
                    "clients": [],
                    "current_client": None,
                    "active_nav": "",
                },
                status_code=exc.status_code,
            )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @application.exception_handler(500)
    async def server_error_handler(request: Request, exc: Exception):
        """Render styled 500 error page for HTML browsers."""
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            return templates_env.TemplateResponse(
                request=request,
                name="error.html",
                context={
                    "status_code": 500,
                    "title": "Unexpected server error",
                    "detail": "Something went wrong while processing your request.",
                    "user": None,
                    "clients": [],
                    "current_client": None,
                    "active_nav": "",
                },
                status_code=500,
            )
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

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
