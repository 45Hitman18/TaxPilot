"""Make Invoice monetary header fields nullable so missing values remain None.

Revision ID: 4a8b9c0d1e2f
Revises: 375148b7f7fb
Create Date: 2026-12-11 13:32:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4a8b9c0d1e2f"
down_revision: str | Sequence[str] | None = "375148b7f7fb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_COLUMNS = (
    "taxable_value",
    "cgst",
    "sgst",
    "igst",
    "cess",
    "round_off",
    "total_amount",
)


def upgrade() -> None:
    """Allow NULL in Invoice header monetary columns when values are absent on document."""
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        for col in _MONEY_COLUMNS:
            batch_op.alter_column(
                col,
                existing_type=sa.Numeric(precision=14, scale=2),
                nullable=True,
            )


def downgrade() -> None:
    """Restore NOT NULL constraints on Invoice header monetary columns."""
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        for col in _MONEY_COLUMNS:
            batch_op.alter_column(
                col,
                existing_type=sa.Numeric(precision=14, scale=2),
                nullable=False,
            )
