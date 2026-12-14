"""Audit log ORM model, tamper-evident hash chain, and append-only triggers."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import DDL, DateTime, ForeignKey, Index, String, Text, event, func, select
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db import Base
from app.models.enums import AuditAction

if TYPE_CHECKING:
    from app.models.user import Client, User

GENESIS_HASH = "0" * 64


def _utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def normalize_audit_timestamp(dt: datetime) -> str:
    """Format a datetime as canonical UTC ISO-8601 with microseconds for hashing."""
    ts = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_audit_row_hash(
    *,
    prev_hash: str,
    user_id: int | None,
    client_id: int | None,
    entity_type: str,
    entity_id: str,
    action: str,
    field: str | None,
    old_value: str | None,
    new_value: str | None,
    created_at: datetime,
) -> str:
    """Compute SHA-256 over prev_hash and canonicalized audit row fields."""
    payload = json.dumps(
        {
            "prev_hash": prev_hash,
            "user_id": user_id,
            "client_id": client_id,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "action": action,
            "field": field,
            "old_value": old_value,
            "new_value": new_value,
            "created_at": normalize_audit_timestamp(created_at),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AuditLog(Base):
    """Immutable, hash-chained audit trail entry for field edits and workflow actions."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_client_created", "client_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="SET NULL"),
        nullable=True,
    )
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[AuditAction] = mapped_column(
        SAEnum(
            AuditAction,
            values_callable=lambda obj: [item.value for item in obj],
            native_enum=False,
            length=16,
            validate_strings=True,
        ),
        nullable=False,
    )
    field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    row_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    user: Mapped[User | None] = relationship(back_populates="audit_logs")
    client: Mapped[Client | None] = relationship(back_populates="audit_logs")


@event.listens_for(Session, "before_flush")
def _populate_audit_hash_chain(
    session: Session, _flush_context: object, _instances: object
) -> None:
    """Populate prev_hash and row_hash on newly inserted AuditLog rows before flush."""
    pending = [
        obj for obj in session.new if isinstance(obj, AuditLog) and obj.row_hash is None
    ]
    if not pending:
        return

    with session.no_autoflush:
        last_hash = session.scalar(
            select(AuditLog.row_hash).order_by(AuditLog.id.desc()).limit(1)
        )
    prev = last_hash or GENESIS_HASH

    for entry in pending:
        if entry.created_at is None:
            entry.created_at = _utcnow()
        action_val = (
            entry.action.value
            if isinstance(entry.action, AuditAction)
            else str(entry.action)
        )
        entry.prev_hash = prev
        entry.row_hash = compute_audit_row_hash(
            prev_hash=prev,
            user_id=entry.user_id,
            client_id=entry.client_id,
            entity_type=entry.entity_type,
            entity_id=str(entry.entity_id),
            action=action_val,
            field=entry.field,
            old_value=entry.old_value,
            new_value=entry.new_value,
            created_at=entry.created_at,
        )
        prev = entry.row_hash


_SQLITE_TRIGGER_NO_UPDATE = DDL(
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
    BEFORE UPDATE ON audit_log
    BEGIN
        SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is forbidden');
    END;
    """
).execute_if(dialect="sqlite")

_SQLITE_TRIGGER_NO_DELETE = DDL(
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
    BEFORE DELETE ON audit_log
    BEGIN
        SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is forbidden');
    END;
    """
).execute_if(dialect="sqlite")

event.listen(AuditLog.__table__, "after_create", _SQLITE_TRIGGER_NO_UPDATE)
event.listen(AuditLog.__table__, "after_create", _SQLITE_TRIGGER_NO_DELETE)
