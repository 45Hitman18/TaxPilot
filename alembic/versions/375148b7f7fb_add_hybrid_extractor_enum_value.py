"""add hybrid extractor enum value

Revision ID: 375148b7f7fb
Revises: 356d835ad961
Create Date: 2026-12-11 11:41:27.410990
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "375148b7f7fb"
down_revision: str | Sequence[str] | None = "356d835ad961"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_ENUM = sa.Enum(
    "rule",
    "gemini",
    "openai",
    "ollama",
    name="extractorprovider",
    native_enum=False,
    length=16,
)
_NEW_ENUM = sa.Enum(
    "rule",
    "gemini",
    "openai",
    "ollama",
    "hybrid",
    name="extractorprovider",
    native_enum=False,
    length=16,
)


def upgrade() -> None:
    """Recreate invoices table check constraint to allow 'hybrid' extractor."""
    with op.batch_alter_table("invoices", recreate="always") as batch_op:
        batch_op.alter_column(
            "extractor",
            existing_type=_OLD_ENUM,
            type_=_NEW_ENUM,
            existing_nullable=False,
        )


def downgrade() -> None:
    """Revert invoices table check constraint to exclude 'hybrid' extractor."""
    with op.batch_alter_table("invoices", recreate="always") as batch_op:
        batch_op.alter_column(
            "extractor",
            existing_type=_NEW_ENUM,
            type_=_OLD_ENUM,
            existing_nullable=False,
        )
