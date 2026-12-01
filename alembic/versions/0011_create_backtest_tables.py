"""create backtest tables (Stage 13)

Only creates new tables; no existing table is touched.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-01
"""
import sqlalchemy as sa

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "backtest_runs",
        sa.Column("id", _ID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("engine_version", sa.String(length=32), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("symbols", sa.JSON(), nullable=False),
        sa.Column("timeframes", sa.JSON(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("rules_versions", sa.JSON(), nullable=False),
        sa.Column("parameters", sa.JSON(), nullable=False),
        sa.Column("data_fingerprint", sa.JSON(), nullable=False),
        sa.Column("decisions_count", sa.Integer(), nullable=True),
        sa.Column("trades_count", sa.Integer(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("run_hash", sa.String(length=64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('running', 'completed', 'failed', 'interrupted')",
                           name=op.f("ck_backtest_runs_status_valid")),
        sa.CheckConstraint("start_at < end_at", name=op.f("ck_backtest_runs_period_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_runs")),
    )
    op.create_index("ix_backtest_runs_created", "backtest_runs", ["created_at", "id"])
    op.create_table(
        "backtest_decisions",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("decision_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("segment", sa.String(length=16), nullable=False),
        sa.Column("signal_decision", sa.String(length=16), nullable=False),
        sa.Column("risk_decision", sa.String(length=16), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["backtest_runs.id"], name=op.f("fk_backtest_decisions_run_id_backtest_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_decisions")),
    )
    op.create_index("ix_backtest_decisions_run_seq", "backtest_decisions", ["run_id", "seq"])
    op.create_index("ix_backtest_decisions_run_instrument", "backtest_decisions",
                    ["run_id", "symbol", "timeframe", "decision_time"])
    op.create_table(
        "backtest_trades",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("scenario", sa.String(length=24), nullable=False),
        sa.Column("segment", sa.String(length=16), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("entry_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exit_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exit_reason", sa.String(length=16), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["backtest_runs.id"], name=op.f("fk_backtest_trades_run_id_backtest_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_trades")),
    )
    op.create_index("ix_backtest_trades_run_scenario", "backtest_trades", ["run_id", "scenario", "segment", "seq"])


def downgrade() -> None:
    op.drop_index("ix_backtest_trades_run_scenario", table_name="backtest_trades")
    op.drop_table("backtest_trades")
    op.drop_index("ix_backtest_decisions_run_instrument", table_name="backtest_decisions")
    op.drop_index("ix_backtest_decisions_run_seq", table_name="backtest_decisions")
    op.drop_table("backtest_decisions")
    op.drop_index("ix_backtest_runs_created", table_name="backtest_runs")
    op.drop_table("backtest_runs")
