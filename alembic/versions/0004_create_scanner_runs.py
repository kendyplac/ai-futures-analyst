"""create scanner_runs

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scanner_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("results", sa.JSON(), nullable=True),
        sa.Column("error", sa.String(length=200), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scanner_runs")),
    )
    op.create_index(op.f("ix_scanner_runs_exchange"), "scanner_runs", ["exchange"])
    op.create_index(op.f("ix_scanner_runs_started_at"), "scanner_runs", ["started_at"])


def downgrade() -> None:
    op.drop_index(op.f("ix_scanner_runs_started_at"), table_name="scanner_runs")
    op.drop_index(op.f("ix_scanner_runs_exchange"), table_name="scanner_runs")
    op.drop_table("scanner_runs")
