"""create collection_runs and research_experiments tables (Stage 13.5)

Only creates new tables; no existing table is touched (backtest_runs is referenced, never altered).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01
"""
import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "collection_runs",
        sa.Column("id", _ID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("source", sa.JSON(), nullable=False),
        sa.CheckConstraint("status IN ('running', 'completed', 'partial', 'failed', 'interrupted')",
                           name=op.f("ck_collection_runs_status_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_collection_runs")),
    )
    op.create_index("ix_collection_runs_created", "collection_runs", ["created_at", "id"])
    op.create_table(
        "research_experiments",
        sa.Column("id", _ID, nullable=False),
        sa.Column("run_id", _ID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("key", sa.String(length=48), nullable=False),
        sa.Column("hypothesis", sa.Text(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("results", sa.JSON(), nullable=False),
        sa.Column("result_hash", sa.String(length=64), nullable=False),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('baseline', 'rejected_training', 'rejected_validation', 'insufficient_data', "
                           "'not_applicable', 'candidate_frozen')", name=op.f("ck_research_experiments_status_valid")),
        sa.ForeignKeyConstraint(["run_id"], ["backtest_runs.id"],
                                name=op.f("fk_research_experiments_run_id_backtest_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_research_experiments")),
    )
    op.create_index("ix_research_experiments_run", "research_experiments", ["run_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_research_experiments_run", table_name="research_experiments")
    op.drop_table("research_experiments")
    op.drop_index("ix_collection_runs_created", table_name="collection_runs")
    op.drop_table("collection_runs")
