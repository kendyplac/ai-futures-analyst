"""create instrument_checks (Stage 14.1)

Only creates a new table; no existing table is touched. It stores live readiness checks of USDT perpetuals (public
contract specifications, spread and order-book depth): market data, never orders.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-02
"""
import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_T = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "instrument_checks",
        sa.Column("id", _ID, nullable=False),
        sa.Column("checked_at", _T, nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("check_version", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.CheckConstraint("status IN ('ok', 'warning', 'failed', 'not_listed')",
                           name=op.f("ck_instrument_checks_status_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instrument_checks")),
    )
    op.create_index("ix_instrument_checks_symbol", "instrument_checks", ["exchange", "symbol", "checked_at"])


def downgrade() -> None:
    op.drop_index("ix_instrument_checks_symbol", table_name="instrument_checks")
    op.drop_table("instrument_checks")
