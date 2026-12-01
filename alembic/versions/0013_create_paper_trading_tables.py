"""create strategy, forward-run and paper-trading tables (Stage 14)

Only creates new tables; no existing table is touched (collection_runs is referenced, never altered). Paper trading
is SIMULATED: none of these tables describes a real order, account or fill.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-01
"""
import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_T = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "strategy_versions",
        sa.Column("id", _ID, nullable=False),
        sa.Column("version", sa.String(length=48), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("designation", sa.String(length=80), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("engine_version", sa.String(length=32), nullable=False),
        sa.Column("created_at", _T, nullable=False),
        sa.CheckConstraint("status IN ('baseline', 'experimental', 'frozen_forward', 'validated', 'retired')",
                           name=op.f("ck_strategy_versions_status_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_versions")),
        sa.UniqueConstraint("version", name="uq_strategy_versions_version"),
    )
    op.create_table(
        "forward_runs",
        sa.Column("id", _ID, nullable=False),
        sa.Column("strategy_version_id", _ID, nullable=False),
        sa.Column("version", sa.String(length=48), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", _T, nullable=False),
        sa.Column("started_at", _T, nullable=False),
        sa.Column("stopped_at", _T, nullable=True),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column("last_tick_at", _T, nullable=True),
        sa.CheckConstraint("status IN ('active', 'stopped', 'invalidated')", name=op.f("ck_forward_runs_status_valid")),
        sa.ForeignKeyConstraint(["strategy_version_id"], ["strategy_versions.id"],
                                name=op.f("fk_forward_runs_strategy_version_id_strategy_versions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_forward_runs")),
    )
    op.create_index("ix_forward_runs_status", "forward_runs", ["status", "id"])
    op.create_table(
        "forward_decisions",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("decision_time", _T, nullable=False),
        sa.Column("created_at", _T, nullable=False),
        sa.Column("strategy_version", sa.String(length=48), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("signal_decision", sa.String(length=16), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("mode", sa.String(length=12), nullable=False),
        sa.Column("evaluation_delay_seconds", sa.Integer(), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.Column("snapshot_hash", sa.String(length=64), nullable=True),
        sa.CheckConstraint("mode IN ('live', 'catch_up')", name=op.f("ck_forward_decisions_mode_valid")),
        sa.CheckConstraint("outcome IN ('LONG', 'SHORT', 'NO_TRADE')", name=op.f("ck_forward_decisions_outcome_valid")),
        sa.ForeignKeyConstraint(["run_id"], ["forward_runs.id"], name=op.f("fk_forward_decisions_run_id_forward_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_forward_decisions")),
        sa.UniqueConstraint("run_id", "symbol", "timeframe", "decision_time", name="uq_forward_decisions_key"),
    )
    op.create_index("ix_forward_decisions_run_time", "forward_decisions", ["run_id", "decision_time"])
    op.create_table(
        "paper_positions",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("decision_id", _ID, nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("side", sa.String(length=5), nullable=False),
        sa.Column("decision_time", _T, nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("state", sa.JSON(), nullable=False),
        sa.Column("created_at", _T, nullable=False),
        sa.Column("updated_at", _T, nullable=False),
        sa.Column("closed_at", _T, nullable=True),
        sa.CheckConstraint("side IN ('LONG', 'SHORT')", name=op.f("ck_paper_positions_side_valid")),
        sa.CheckConstraint("status IN ('pending_entry', 'open', 'closed', 'cancelled', 'conflict')",
                           name=op.f("ck_paper_positions_status_valid")),
        sa.ForeignKeyConstraint(["decision_id"], ["forward_decisions.id"],
                                name=op.f("fk_paper_positions_decision_id_forward_decisions")),
        sa.ForeignKeyConstraint(["run_id"], ["forward_runs.id"], name=op.f("fk_paper_positions_run_id_forward_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_positions")),
        sa.UniqueConstraint("decision_id", name="uq_paper_positions_decision_id"),
    )
    op.create_index("ix_paper_positions_run_status", "paper_positions", ["run_id", "status"])
    op.create_table(
        "paper_position_events",
        sa.Column("id", _ID, nullable=False),
        sa.Column("position_id", _ID, nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("event_time", _T, nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("recorded_at", _T, nullable=False),
        sa.ForeignKeyConstraint(["position_id"], ["paper_positions.id"],
                                name=op.f("fk_paper_position_events_position_id_paper_positions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_position_events")),
        sa.UniqueConstraint("position_id", "seq", name="uq_paper_position_events_key"),
    )
    op.create_table(
        "paper_equity",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("time", _T, nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["forward_runs.id"], name=op.f("fk_paper_equity_run_id_forward_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_equity")),
        sa.UniqueConstraint("run_id", "time", name="uq_paper_equity_key"),
    )
    op.create_table(
        "paper_ticks",
        sa.Column("id", _ID, nullable=False),
        sa.Column("started_at", _T, nullable=False),
        sa.Column("heartbeat_at", _T, nullable=False),
        sa.Column("finished_at", _T, nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("collection_run_id", _ID, nullable=True),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('running', 'completed', 'partial', 'failed', 'interrupted', 'abandoned')",
                           name=op.f("ck_paper_ticks_status_valid")),
        sa.ForeignKeyConstraint(["collection_run_id"], ["collection_runs.id"],
                                name=op.f("fk_paper_ticks_collection_run_id_collection_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_ticks")),
    )
    op.create_index("ix_paper_ticks_started", "paper_ticks", ["started_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_paper_ticks_started", table_name="paper_ticks")
    op.drop_table("paper_ticks")
    op.drop_table("paper_equity")
    op.drop_table("paper_position_events")
    op.drop_index("ix_paper_positions_run_status", table_name="paper_positions")
    op.drop_table("paper_positions")
    op.drop_index("ix_forward_decisions_run_time", table_name="forward_decisions")
    op.drop_table("forward_decisions")
    op.drop_index("ix_forward_runs_status", table_name="forward_runs")
    op.drop_table("forward_runs")
    op.drop_table("strategy_versions")
