"""create risk_assessments table (Stage 12.5)

Only creates a new table; no existing table is touched (the signals table is referenced, never altered).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-01
"""
import sqlalchemy as sa

from alembic import op
from app.database.types import ExactDecimal

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "risk_assessments",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("signal_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("signal_decision", sa.String(length=16), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("entry_reference", ExactDecimal(38, 18), nullable=True),
        sa.Column("stop_loss", ExactDecimal(38, 18), nullable=True),
        sa.Column("stop_distance", ExactDecimal(38, 18), nullable=True),
        sa.Column("take_profits", sa.JSON(), nullable=False),
        sa.Column("sizing_inputs", sa.JSON(), nullable=True),
        sa.Column("sizing", sa.JSON(), nullable=False),
        sa.Column("quantity", ExactDecimal(38, 18), nullable=True),
        sa.Column("notional", ExactDecimal(38, 18), nullable=True),
        sa.Column("leverage", ExactDecimal(38, 18), nullable=True),
        sa.Column("margin_estimate", ExactDecimal(38, 18), nullable=True),
        sa.Column("block_reasons", sa.JSON(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.CheckConstraint("decision IN ('APPROVED', 'REDUCED', 'REJECTED', 'NO_TRADE')",
                           name=op.f("ck_risk_assessments_decision_valid")),
        sa.CheckConstraint("signal_decision IN ('LONG', 'SHORT', 'NO_TRADE')",
                           name=op.f("ck_risk_assessments_signal_decision_valid")),
        sa.CheckConstraint("direction IS NULL OR direction IN ('LONG', 'SHORT')",
                           name=op.f("ck_risk_assessments_direction_valid")),
        sa.CheckConstraint("as_of >= signal_as_of", name=op.f("ck_risk_assessments_assessed_after_signal")),
        sa.ForeignKeyConstraint(["signal_id"], ["signals.id"], name=op.f("fk_risk_assessments_signal_id_signals")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_risk_assessments")),
    )
    op.create_index("ix_risk_assessments_signal", "risk_assessments", ["signal_id", "id"])
    op.create_index("ix_risk_assessments_instrument_as_of", "risk_assessments",
                    ["exchange", "symbol", "timeframe", "as_of", "id"])
    op.create_index("ix_risk_assessments_created", "risk_assessments", ["created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_risk_assessments_created", table_name="risk_assessments")
    op.drop_index("ix_risk_assessments_instrument_as_of", table_name="risk_assessments")
    op.drop_index("ix_risk_assessments_signal", table_name="risk_assessments")
    op.drop_table("risk_assessments")
