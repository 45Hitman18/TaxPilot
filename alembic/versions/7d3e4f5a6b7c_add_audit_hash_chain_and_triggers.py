"""Add tamper-evident hash chain columns and append-only triggers to audit_log.

Revision ID: 7d3e4f5a6b7c
Revises: 6c2d3e4f5a6b
Create Date: 2026-12-12 11:25:00.000000
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

from app.models.audit import GENESIS_HASH, compute_audit_row_hash

revision: str = "7d3e4f5a6b7c"
down_revision: str | Sequence[str] | None = "6c2d3e4f5a6b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _parse_dt(val: object) -> datetime:
    """Parse a DB-returned datetime or ISO string into a datetime."""
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return datetime.fromisoformat(val)
    return datetime.now(UTC)


def upgrade() -> None:
    """Add prev_hash/row_hash, backfill existing rows, and install append-only triggers."""
    with op.batch_alter_table("audit_log", schema=None) as batch_op:
        batch_op.add_column(sa.Column("prev_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("row_hash", sa.String(length=64), nullable=True))

    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, user_id, client_id, entity_type, entity_id, action, "
            "field, old_value, new_value, created_at FROM audit_log ORDER BY id ASC"
        )
    ).fetchall()

    prev = GENESIS_HASH
    for row in rows:
        row_hash = compute_audit_row_hash(
            prev_hash=prev,
            user_id=row.user_id,
            client_id=row.client_id,
            entity_type=row.entity_type,
            entity_id=str(row.entity_id),
            action=str(row.action),
            field=row.field,
            old_value=row.old_value,
            new_value=row.new_value,
            created_at=_parse_dt(row.created_at),
        )
        conn.execute(
            sa.text(
                "UPDATE audit_log SET prev_hash = :prev_hash, row_hash = :row_hash WHERE id = :id"
            ),
            {"prev_hash": prev, "row_hash": row_hash, "id": row.id},
        )
        prev = row_hash

    dialect = conn.dialect.name
    if dialect == "sqlite":
        op.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
            BEFORE UPDATE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is forbidden');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
            BEFORE DELETE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is forbidden');
            END;
            """
        )
    elif dialect == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_audit_log_mutation()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'audit_log is append-only: % is forbidden', TG_OP;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_log_no_update
            BEFORE UPDATE ON audit_log
            FOR EACH ROW EXECUTE FUNCTION prevent_audit_log_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_log_no_delete
            BEFORE DELETE ON audit_log
            FOR EACH ROW EXECUTE FUNCTION prevent_audit_log_mutation();
            """
        )


def downgrade() -> None:
    """Drop append-only triggers and remove hash-chain columns from audit_log."""
    conn = op.get_bind()
    dialect = conn.dialect.name
    if dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_update;")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_delete;")
    elif dialect == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_update ON audit_log;")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_log_no_delete ON audit_log;")
        op.execute("DROP FUNCTION IF EXISTS prevent_audit_log_mutation();")

    with op.batch_alter_table("audit_log", schema=None) as batch_op:
        batch_op.drop_column("row_hash")
        batch_op.drop_column("prev_hash")
