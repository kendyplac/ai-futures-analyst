"""create derivatives foundation tables (Stage 7.0)

Only creates new tables; no existing table is touched.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

from app.database.types import ExactDecimal

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_PERIOD_CHECK = ("(period_seconds = 0 AND period_start IS NULL AND period_end IS NULL) OR "
                 "(period_seconds > 0 AND period_start IS NOT NULL AND period_end IS NOT NULL)")


def _id():
    return sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False)


def _common() -> list[sa.Column]:
    return [
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=48), nullable=False),
        sa.Column("slot_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("period_seconds", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_final", sa.Boolean(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "derivative_funding_rates",
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("funding_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rate", ExactDecimal(38, 18), nullable=False),
        sa.Column("realized_rate", ExactDecimal(38, 18), nullable=True),
        sa.Column("interval_seconds", sa.Integer(), nullable=True),
        sa.Column("method", sa.String(length=32), nullable=True),
        _id(), *_common(),
        sa.CheckConstraint("kind IN ('settled', 'estimate')", name=op.f("ck_derivative_funding_rates_kind_valid")),
        sa.CheckConstraint(_PERIOD_CHECK, name=op.f("ck_derivative_funding_rates_period_consistent")),
        sa.CheckConstraint("interval_seconds IS NULL OR interval_seconds > 0",
                           name=op.f("ck_derivative_funding_rates_interval_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_derivative_funding_rates")),
        sa.UniqueConstraint("exchange", "symbol", "kind", "funding_time", "slot_time",
                            name="uq_derivative_funding_rates_key"),
    )
    op.create_index("ix_derivative_funding_rates_lookup", "derivative_funding_rates",
                    ["exchange", "symbol", "available_at"])

    op.create_table(
        "derivative_open_interest",
        sa.Column("oi_contracts", ExactDecimal(38, 18), nullable=True),
        sa.Column("oi_coin", ExactDecimal(38, 18), nullable=True),
        sa.Column("oi_coin_ccy", sa.String(length=16), nullable=True),
        sa.Column("oi_usd", ExactDecimal(38, 18), nullable=True),
        sa.Column("oi_usd_ccy", sa.String(length=8), nullable=True),
        _id(), *_common(),
        sa.CheckConstraint(_PERIOD_CHECK, name=op.f("ck_derivative_open_interest_period_consistent")),
        sa.CheckConstraint("oi_contracts IS NOT NULL OR oi_coin IS NOT NULL OR oi_usd IS NOT NULL",
                           name=op.f("ck_derivative_open_interest_has_value")),
        sa.CheckConstraint("(oi_coin IS NULL) = (oi_coin_ccy IS NULL)", name=op.f("ck_derivative_open_interest_coin_has_ccy")),
        sa.CheckConstraint("(oi_usd IS NULL) = (oi_usd_ccy IS NULL)", name=op.f("ck_derivative_open_interest_usd_has_ccy")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_derivative_open_interest")),
        sa.UniqueConstraint("exchange", "symbol", "source", "period_seconds", "slot_time",
                            name="uq_derivative_open_interest_key"),
    )
    op.create_index("ix_derivative_open_interest_lookup", "derivative_open_interest",
                    ["exchange", "symbol", "available_at"])

    op.create_table(
        "derivative_long_short_ratios",
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("metric", sa.String(length=32), nullable=False),
        sa.Column("ratio", ExactDecimal(38, 18), nullable=False),
        _id(), *_common(),
        sa.CheckConstraint("scope IN ('instrument', 'currency')", name=op.f("ck_derivative_long_short_ratios_scope_valid")),
        sa.CheckConstraint("metric IN ('accounts', 'top_trader_accounts', 'top_trader_positions')",
                           name=op.f("ck_derivative_long_short_ratios_metric_valid")),
        sa.CheckConstraint("ratio >= 0", name=op.f("ck_derivative_long_short_ratios_ratio_non_negative")),
        sa.CheckConstraint(_PERIOD_CHECK, name=op.f("ck_derivative_long_short_ratios_period_consistent")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_derivative_long_short_ratios")),
        sa.UniqueConstraint("exchange", "scope", "symbol", "metric", "source", "period_seconds", "slot_time",
                            name="uq_derivative_long_short_ratios_key"),
    )
    op.create_index("ix_derivative_long_short_ratios_lookup", "derivative_long_short_ratios",
                    ["exchange", "symbol", "metric", "available_at"])

    op.create_table(
        "derivative_liquidations",
        sa.Column("liquidated_side", sa.String(length=8), nullable=False),
        sa.Column("pos_side", sa.String(length=8), nullable=True),
        sa.Column("order_side", sa.String(length=8), nullable=True),
        sa.Column("size_contracts", ExactDecimal(38, 18), nullable=False),
        sa.Column("contract_value", ExactDecimal(38, 18), nullable=True),
        sa.Column("contract_value_ccy", sa.String(length=16), nullable=True),
        sa.Column("size_coin", ExactDecimal(38, 18), nullable=True),
        sa.Column("size_coin_ccy", sa.String(length=16), nullable=True),
        sa.Column("bankruptcy_price", ExactDecimal(38, 18), nullable=False),
        sa.Column("price_ccy", sa.String(length=16), nullable=False),
        sa.Column("bankruptcy_loss", ExactDecimal(38, 18), nullable=True),
        _id(), *_common(),
        sa.CheckConstraint("liquidated_side IN ('long', 'short')", name=op.f("ck_derivative_liquidations_side_valid")),
        sa.CheckConstraint("period_seconds = 0 AND period_start IS NULL AND period_end IS NULL",
                           name=op.f("ck_derivative_liquidations_point_event")),
        sa.CheckConstraint("size_contracts > 0", name=op.f("ck_derivative_liquidations_size_positive")),
        sa.CheckConstraint("bankruptcy_price > 0", name=op.f("ck_derivative_liquidations_price_positive")),
        sa.CheckConstraint("(size_coin IS NULL) = (size_coin_ccy IS NULL)", name=op.f("ck_derivative_liquidations_coin_has_ccy")),
        sa.CheckConstraint("(contract_value IS NULL) = (contract_value_ccy IS NULL)",
                           name=op.f("ck_derivative_liquidations_ctval_has_ccy")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_derivative_liquidations")),
        sa.UniqueConstraint("exchange", "symbol", "slot_time", "liquidated_side", "size_contracts", "bankruptcy_price",
                            name="uq_derivative_liquidations_key"),
    )
    op.create_index("ix_derivative_liquidations_lookup", "derivative_liquidations",
                    ["exchange", "symbol", "available_at"])

    op.create_table(
        "derivative_coverage_intervals",
        _id(),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("dataset", sa.String(length=32), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=48), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_derivative_coverage_intervals")),
        sa.UniqueConstraint("exchange", "dataset", "scope", "source", "started_at",
                            name="uq_derivative_coverage_intervals_key"),
    )
    op.create_index("ix_derivative_coverage_intervals_lookup", "derivative_coverage_intervals",
                    ["exchange", "dataset", "scope", "started_at"])


def downgrade() -> None:
    for table in ("derivative_coverage_intervals", "derivative_liquidations", "derivative_long_short_ratios",
                  "derivative_open_interest", "derivative_funding_rates"):
        op.drop_index(f"ix_{table}_lookup", table_name=table)
        op.drop_table(table)
