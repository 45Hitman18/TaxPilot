"""Web UI route handlers."""

from app.web.routes.clients import router as clients_router
from app.web.routes.inbox import router as inbox_router
from app.web.routes.invoices import router as invoices_router

__all__ = ["clients_router", "inbox_router", "invoices_router"]
