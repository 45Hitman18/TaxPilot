"""FastAPI application entry point, static/template wiring, and health endpoint."""

import logging
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pytesseract
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from app.config import Settings, get_app_version, get_settings, resolve_secret_key
from app.db import SessionLocal
from app.gst.money import to_money
from app.logging_config import client_id_var, configure_logging, request_id_var, user_id_var
from app.models import UserRole
from app.services.health import collect_health_details
from app.services.watch_folder import WatchFolderService, ensure_watch_folders
from app.web.auth import (
    SESSION_DURATION_SECONDS,
    ForcePasswordChangeRedirect,
    UnauthenticatedRedirect,
    get_current_user,
    get_optional_current_user,
    get_or_create_csrf_token,
    get_session_factory,
)
from app.web.routes import (
    auth_router,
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

    try:
        with app_session_factory() as db:
            ensure_watch_folders(db, app_settings.WATCH_DIR)
    except Exception as exc:
        logger.warning("Could not initialize watched folders at startup: %s", exc)

    watcher = WatchFolderService(
        session_factory=app_session_factory,
        settings=app_settings,
        worker=worker,
    )
    application.state.watcher = watcher
    if app_settings.WATCH_ENABLED:
        watcher.start()

    logger.info(
        "TaxPilot starting up (llm_provider=%s, storage_dir=%s, worker_threads=%d, watch=%s)",
        app_settings.LLM_PROVIDER,
        app_settings.STORAGE_DIR,
        worker.thread_count,
        "enabled" if app_settings.WATCH_ENABLED else "disabled",
    )
    if app_settings.DEMO_MODE:
        logger.info(
            "=========================================================\n"
            "  TaxPilot Demo Mode Active — Open http://127.0.0.1:8000\n"
            "  Admin:       admin@demo.local       / DemoAdmin#2026\n"
            "  Staff West:  staff.west@demo.local  / DemoStaff#2026\n"
            "  Staff South: staff.south@demo.local / DemoStaff#2026\n"
            "========================================================="
        )
    else:
        logger.info("TaxPilot ready — Open http://127.0.0.1:8000")
    try:
        yield
    finally:
        watcher.stop()
        application.state.watcher = None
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
        version=get_app_version(),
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

    def _static_url(rel_path: str) -> str:
        """Build a /static URL with an mtime cache-buster so edits take effect immediately."""
        clean = rel_path.lstrip("/")
        target = STATIC_DIR / clean
        try:
            ver = str(int(target.stat().st_mtime))
        except OSError:
            ver = get_app_version()
        return f"/static/{clean}?v={ver}"

    templates_env.env.filters["inr"] = _format_inr
    templates_env.env.filters["date_table"] = _format_date_table
    templates_env.env.filters["datetime_detail"] = _format_datetime_detail
    templates_env.env.globals["app_version"] = get_app_version()
    templates_env.env.globals["static_url"] = _static_url

    application.state.templates = templates_env
    application.state.settings = settings
    application.state.session_factory = SessionLocal

    application.include_router(auth_router)
    application.include_router(clients_router)
    application.include_router(exports_router)
    application.include_router(inbox_router)
    application.include_router(invoices_router)
    application.include_router(register_router)
    application.include_router(ui_extras_router)

    @application.middleware("http")
    async def security_csrf_and_request_id_middleware(request: Request, call_next):
        """Attach request_id, enforce CSRF on mutations, and set security headers."""
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        token_ctx = request_id_var.set(req_id)
        sess_user = (
            request.scope.get("session", {}).get("user_id")
            if "session" in request.scope
            else None
        )
        user_ctx = user_id_var.set(str(sess_user) if sess_user is not None else "-")
        client_match = re.match(r"^/clients/(\d+)", request.url.path)
        client_ctx = client_id_var.set(client_match.group(1) if client_match else "-")
        request.state.request_id = req_id

        try:
            csrf_token = get_or_create_csrf_token(request)
            request.state.csrf_token = csrf_token

            enforce_csrf = (
                request.method in {"POST", "PUT", "PATCH", "DELETE"}
                and request.url.path not in {"/login", "/login/demo"}
                and get_current_user not in application.dependency_overrides
            )
            if enforce_csrf:
                submitted = request.headers.get("X-CSRF-Token")
                if not submitted:
                    ctype = request.headers.get("content-type", "")
                    if (
                        "application/x-www-form-urlencoded" in ctype
                        or "multipart/form-data" in ctype
                    ):
                        body_bytes = await request.body()

                        async def _receive() -> dict[str, object]:
                            return {"type": "http.request", "body": body_bytes, "more_body": False}

                        request._receive = _receive  # type: ignore[attr-defined]
                        form_data = await request.form()
                        raw_field = form_data.get("csrf_token")
                        submitted = str(raw_field) if raw_field is not None else None
                if not submitted or not secrets.compare_digest(submitted, csrf_token):
                    resp = templates_env.TemplateResponse(
                        request=request,
                        name="error.html",
                        context={
                            "status_code": 403,
                            "title": "Forbidden — Invalid CSRF Token",
                            "detail": (
                                "Security check failed: missing or invalid CSRF token. "
                                "Reload the page and try again."
                            ),
                            "user": None,
                            "clients": [],
                            "current_client": None,
                            "active_nav": "",
                        },
                        status_code=403,
                    )
                    resp.headers["X-Request-ID"] = req_id
                    return resp

            try:
                response: Response = await call_next(request)
            except Exception:
                logger.exception("Unhandled server error [request_id=%s]", req_id)
                response = templates_env.TemplateResponse(
                    request=request,
                    name="error.html",
                    context={
                        "status_code": 500,
                        "title": "Unexpected server error",
                        "detail": (
                            f"Something went wrong while processing your request. "
                            f"Reference ID: {req_id}"
                        ),
                        "user": None,
                        "clients": [],
                        "current_client": None,
                        "active_nav": "",
                    },
                    status_code=500,
                )

            response.headers["X-Request-ID"] = req_id
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data: blob:; "
                "style-src 'self'; "
                "script-src 'self'; "
                "frame-ancestors 'none'; "
                "form-action 'self'"
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Permissions-Policy"] = (
                "camera=(), microphone=(), geolocation=()"
            )
            return response
        finally:
            client_id_var.reset(client_ctx)
            user_id_var.reset(user_ctx)
            request_id_var.reset(token_ctx)

    secret_key = resolve_secret_key(settings)
    application.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="taxpilot_session",
        max_age=SESSION_DURATION_SECONDS,
        same_site="lax",
        https_only=settings.COOKIE_SECURE,
    )

    @application.exception_handler(UnauthenticatedRedirect)
    async def unauthenticated_handler(request: Request, exc: UnauthenticatedRedirect):
        """Redirect unauthenticated requests to /login or emit HX-Redirect for HTMX."""
        if exc.is_htmx:
            return Response(status_code=401, headers={"HX-Redirect": exc.next_url})
        return RedirectResponse(url=exc.next_url, status_code=303)

    @application.exception_handler(ForcePasswordChangeRedirect)
    async def force_pw_change_handler(request: Request, exc: ForcePasswordChangeRedirect):
        """Redirect users with must_change_password=True to /account/password."""
        return RedirectResponse(url="/account/password", status_code=303)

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

    @application.get("/sw.js")
    def service_worker() -> FileResponse:
        """Serve the PWA service worker at root scope."""
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )

    @application.get("/health")
    def health_check(request: Request) -> dict[str, Any]:
        """Return minimal public health status (ok | degraded | down)."""
        factory = get_session_factory(request)
        app_cfg: Settings = getattr(application.state, "settings", settings)
        with factory() as db:
            details = collect_health_details(
                db=db, request=request, app_settings=app_cfg, user=None
            )
        return {"status": details["status"]}

    @application.get("/health/details")
    def health_details(request: Request) -> dict[str, Any]:
        """Return full diagnostic health payload for authenticated administrators only."""
        factory = get_session_factory(request)
        app_cfg: Settings = getattr(application.state, "settings", settings)
        with factory() as db:
            if get_current_user in application.dependency_overrides:
                current = application.dependency_overrides[get_current_user]()
            else:
                current = get_optional_current_user(request, db)
            if current is None:
                raise HTTPException(status_code=401, detail="Authentication required.")
            if getattr(current, "role", None) != UserRole.ADMIN:
                raise HTTPException(
                    status_code=403,
                    detail="Admin privileges required to view /health/details.",
                )
            return collect_health_details(
                db=db, request=request, app_settings=app_cfg, user=current
            )

    return application


app = create_app()
templates = app.state.templates
