"""create market_candles

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_candles",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("open_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("close_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", sa.Numeric(30, 10), nullable=False),
        sa.Column("high", sa.Numeric(30, 10), nullable=False),
        sa.Column("low", sa.Numeric(30, 10), nullable=False),
        sa.Column("close", sa.Numeric(30, 10), nullable=False),
        sa.Column("volume", sa.Numeric(30, 10), nullable=False),
        sa.Column("quote_volume", sa.Numeric(30, 10), nullable=True),
        sa.Column("trade_count", sa.Integer(), nullable=True),
        sa.Column("is_final", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("high >= low", name=op.f("ck_market_candles_high_gte_low")),
        sa.CheckConstraint("volume >= 0", name=op.f("ck_market_candles_volume_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_candles")),
        sa.UniqueConstraint(
            "exchange",
            "symbol",
            "timeframe",
            "open_time",
            name="uq_market_candles_series_open_time",
        ),
    )


def downgrade() -> None:
    op.drop_table("market_candles")
