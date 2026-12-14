"""Audit trail decorator, hash-chain verification, filtering, and CSV export."""

from __future__ import annotations

import csv
import functools
import inspect
import io
from collections.abc import Callable
from datetime import date
from typing import TypeVar

from sqlalchemy.orm import Session

from app.models import AuditAction, User
from app.web.auth import (
    AuditPageResult,
    AuditVerifyResult,
    query_audit_logs_for_export,
    query_audit_logs_page,
    verify_audit_chain_rows,
)

F = TypeVar("F", bound=Callable[..., object])


def audited(*, action: AuditAction | str) -> Callable[[F], F]:
    """Mark a state-changing service function with its primary audit action."""
    action_value = action.value if isinstance(action, AuditAction) else str(action)

    def decorator(func: F) -> F:
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: object, **kwargs: object) -> object:
                return await func(*args, **kwargs)

            async_wrapper._audited_action = action_value  # type: ignore[attr-defined]
            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def wrapper(*args: object, **kwargs: object) -> object:
            return func(*args, **kwargs)

        wrapper._audited_action = action_value  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    return decorator


def verify_audit_chain(db: Session) -> AuditVerifyResult:
    """Verify prev_hash and row_hash across every audit_log row in chronological order."""
    return verify_audit_chain_rows(db)


def list_audit_logs_filtered(
    db: Session,
    *,
    client_id: int | None = None,
    user_id: int | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    page_size: int = 50,
) -> AuditPageResult:
    """Query paginated, filtered audit_log entries with resolved invoice links."""
    return query_audit_logs_page(
        db,
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )


def _csv_safe_text(value: object) -> str:
    """Escape leading formula characters for CSV text cells."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@"):
        return "'" + text
    return text


@audited(action=AuditAction.EXPORT)
def generate_audit_csv(
    db: Session,
    *,
    user: User,
    client_id: int | None = None,
    user_id: int | None = None,
    action: str | None = None,
    entity_type: str | None = None,
    field: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> bytes:
    """Export filtered audit rows as UTF-8 BOM CSV and audit the download itself."""
    rows = query_audit_logs_for_export(
        db,
        actor=user,
        client_id=client_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        field=field,
        date_from=date_from,
        date_to=date_to,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ID",
            "Timestamp (UTC)",
            "User",
            "Client",
            "Entity Type",
            "Entity ID",
            "Action",
            "Field",
            "Old Value",
            "New Value",
            "Row Hash",
        ]
    )
    for row in rows:
        writer.writerow(
            [
                row.id,
                row.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                _csv_safe_text(row.user.email if row.user else "system"),
                _csv_safe_text(row.client.name if row.client else ""),
                _csv_safe_text(row.entity_type),
                _csv_safe_text(row.entity_id),
                _csv_safe_text(
                    row.action.value if isinstance(row.action, AuditAction) else row.action
                ),
                _csv_safe_text(row.field or ""),
                _csv_safe_text(row.old_value if row.old_value is not None else ""),
                _csv_safe_text(row.new_value if row.new_value is not None else ""),
                _csv_safe_text(row.row_hash or ""),
            ]
        )

    return ("\ufeff" + buf.getvalue()).encode("utf-8")
