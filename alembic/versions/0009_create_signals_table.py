"""create signals table (Stage 11)

Only creates a new table; no existing table is touched.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-01
"""
import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signals",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=True),
        sa.Column("quality", sa.SmallInteger(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.CheckConstraint("decision IN ('LONG', 'SHORT', 'NO_TRADE')", name=op.f("ck_signals_decision_valid")),
        sa.CheckConstraint("score IS NULL OR (score >= -100 AND score <= 100)", name=op.f("ck_signals_score_range")),
        sa.CheckConstraint("quality >= 0 AND quality <= 100", name=op.f("ck_signals_quality_range")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_signals")),
    )
    op.create_index("ix_signals_instrument_as_of", "signals", ["exchange", "symbol", "timeframe", "as_of", "id"])
    op.create_index("ix_signals_created", "signals", ["created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_signals_created", table_name="signals")
    op.drop_index("ix_signals_instrument_as_of", table_name="signals")
    op.drop_table("signals")
