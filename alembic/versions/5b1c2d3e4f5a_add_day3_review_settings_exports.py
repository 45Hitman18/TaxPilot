"""Add Day 3 invoice review columns/status, client_settings table, and exports table.

Revision ID: 5b1c2d3e4f5a
Revises: 4a8b9c0d1e2f
Create Date: 2026-12-12 09:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b1c2d3e4f5a"
down_revision: str | Sequence[str] | None = "4a8b9c0d1e2f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add invoice workflow/concurrency columns, client_settings, and exports tables."""
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "status",
                sa.Enum(
                    "extracted",
                    "needs_review",
                    "approved",
                    "rejected",
                    name="invoicestatus",
                    native_enum=False,
                    length=16,
                ),
                server_default="extracted",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column("version", sa.Integer(), server_default="1", nullable=False)
        )
        batch_op.add_column(sa.Column("review_note", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("override_reason", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("rejected_reason", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("exported_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "edited_fields",
                sa.JSON(),
                server_default=sa.text("'[]'"),
                nullable=False,
            )
        )
        batch_op.create_index("ix_invoices_status", ["status"], unique=False)

    op.create_table(
        "client_settings",
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("tally_company_name", sa.String(length=255), nullable=True),
        sa.Column(
            "purchase_ledger",
            sa.String(length=255),
            server_default="Purchase Account",
            nullable=False,
        ),
        sa.Column(
            "input_cgst_ledger",
            sa.String(length=255),
            server_default="Input CGST",
            nullable=False,
        ),
        sa.Column(
            "input_sgst_ledger",
            sa.String(length=255),
            server_default="Input SGST",
            nullable=False,
        ),
        sa.Column(
            "input_igst_ledger",
            sa.String(length=255),
            server_default="Input IGST",
            nullable=False,
        ),
        sa.Column(
            "input_cess_ledger",
            sa.String(length=255),
            server_default="Input Cess",
            nullable=False,
        ),
        sa.Column(
            "round_off_ledger",
            sa.String(length=255),
            server_default="Round Off",
            nullable=False,
        ),
        sa.Column(
            "voucher_type",
            sa.String(length=64),
            server_default="Purchase",
            nullable=False,
        ),
        sa.Column(
            "create_party_ledgers",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column(
            "party_group",
            sa.String(length=255),
            server_default="Sundry Creditors",
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("client_id"),
    )

    op.create_table(
        "exports",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "csv",
                "tally_xml",
                "register_csv",
                "register_html",
                name="exportkind",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("period_label", sa.String(length=64), nullable=True),
        sa.Column("filters", sa.JSON(), nullable=True),
        sa.Column("invoice_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "total_amount",
            sa.Numeric(precision=14, scale=2),
            server_default="0.00",
            nullable=False,
        ),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_exports_client_id", "exports", ["client_id"], unique=False)
    op.create_index(
        "ix_exports_client_created",
        "exports",
        ["client_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert Day 3 invoice columns, client_settings, and exports tables."""
    op.drop_index("ix_exports_client_created", table_name="exports")
    op.drop_index("ix_exports_client_id", table_name="exports")
    op.drop_table("exports")
    op.drop_table("client_settings")

    with op.batch_alter_table("invoices", schema=None) as batch_op:
        batch_op.drop_index("ix_invoices_status")
        batch_op.drop_column("edited_fields")
        batch_op.drop_column("exported_at")
        batch_op.drop_column("rejected_reason")
        batch_op.drop_column("override_reason")
        batch_op.drop_column("review_note")
        batch_op.drop_column("version")
        batch_op.drop_column("status")
