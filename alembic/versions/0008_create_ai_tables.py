"""create AI analyst tables (Stage 10)

Only creates new tables; no existing table is touched.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-30
"""
import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def _id(name: str = "id") -> sa.Column:
    return sa.Column(name, sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False)


def _ts(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False)


def upgrade() -> None:
    op.create_table(
        "ai_runs",
        _id(),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=120), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_requested", sa.String(length=64), nullable=False),
        sa.Column("model_served", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("input_chars", sa.Integer(), nullable=False),
        _ts("started_at"),
        _ts("finished_at"),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("error_category", sa.String(length=48), nullable=True),
        sa.Column("error_message", sa.String(length=200), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column("stop_reason", sa.String(length=32), nullable=True),
        sa.Column("refusal_category", sa.String(length=48), nullable=True),
        sa.Column("fallback_used", sa.Boolean(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_creation_input_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_input_tokens", sa.Integer(), nullable=True),
        sa.Column("estimated_cost_micro_usd", sa.BigInteger(), nullable=True),
        sa.Column("cost_basis", sa.String(length=160), nullable=True),
        sa.CheckConstraint("kind IN ('news_classification', 'commentary')", name=op.f("ck_ai_runs_kind_valid")),
        sa.CheckConstraint("status IN ('ok', 'invalid_output', 'rejected', 'refused', 'truncated', 'api_error')",
                           name=op.f("ck_ai_runs_status_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_runs")),
    )
    op.create_index("ix_ai_runs_started", "ai_runs", ["started_at"])
    op.create_index("ix_ai_runs_kind_started", "ai_runs", ["kind", "started_at"])

    op.create_table(
        "ai_news_classifications",
        _id(),
        _id("run_id"),
        _id("item_id"),
        _id("revision_id"),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        _ts("created_at"),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("importance", sa.String(length=16), nullable=False),
        sa.Column("market_wide", sa.Boolean(), nullable=False),
        sa.Column("confidence", sa.String(length=8), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("assets", sa.JSON(), nullable=False),
        sa.Column("violations", sa.JSON(), nullable=False),
        sa.CheckConstraint("status IN ('valid', 'partial')", name=op.f("ck_ai_news_classifications_status_valid")),
        sa.ForeignKeyConstraint(["run_id"], ["ai_runs.id"], name=op.f("fk_ai_news_classifications_run_id_ai_runs")),
        sa.ForeignKeyConstraint(["item_id"], ["news_items.id"],
                                name=op.f("fk_ai_news_classifications_item_id_news_items")),
        sa.ForeignKeyConstraint(["revision_id"], ["news_item_revisions.id"],
                                name=op.f("fk_ai_news_classifications_revision_id_news_item_revisions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_news_classifications")),
        sa.UniqueConstraint("revision_id", "prompt_version", "model", name="uq_ai_news_classifications_key"),
    )
    op.create_index("ix_ai_news_classifications_created", "ai_news_classifications", ["created_at", "id"])

    op.create_table(
        "ai_commentaries",
        _id(),
        _id("run_id"),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        _ts("input_as_of"),
        _ts("created_at"),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("input_snapshot", sa.JSON(), nullable=False),
        sa.Column("output", sa.JSON(), nullable=False),
        sa.Column("violations", sa.JSON(), nullable=False),
        sa.Column("system_data_gaps", sa.JSON(), nullable=False),
        sa.CheckConstraint("status IN ('valid', 'partial')", name=op.f("ck_ai_commentaries_status_valid")),
        sa.ForeignKeyConstraint(["run_id"], ["ai_runs.id"], name=op.f("fk_ai_commentaries_run_id_ai_runs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_commentaries")),
    )
    op.create_index("ix_ai_commentaries_symbol_created", "ai_commentaries", ["exchange", "symbol", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_ai_commentaries_symbol_created", table_name="ai_commentaries")
    op.drop_table("ai_commentaries")
    op.drop_index("ix_ai_news_classifications_created", table_name="ai_news_classifications")
    op.drop_table("ai_news_classifications")
    op.drop_index("ix_ai_runs_kind_started", table_name="ai_runs")
    op.drop_index("ix_ai_runs_started", table_name="ai_runs")
    op.drop_table("ai_runs")
