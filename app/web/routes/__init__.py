"""Web UI route handlers."""

from app.web.routes.auth import router as auth_router
from app.web.routes.clients import router as clients_router
from app.web.routes.exports import router as exports_router
from app.web.routes.inbox import router as inbox_router
from app.web.routes.invoices import router as invoices_router
from app.web.routes.register import router as register_router
from app.web.routes.ui_extras import router as ui_extras_router

__all__ = [
    "auth_router",
    "clients_router",
    "exports_router",
    "inbox_router",
    "invoices_router",
    "register_router",
    "ui_extras_router",
]
