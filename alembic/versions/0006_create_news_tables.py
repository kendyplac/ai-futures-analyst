"""create news tables (Stage 8)

Only creates new tables; no existing table is touched.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29
"""
import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _id(name: str = "id", *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=nullable)


def _ts(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "news_stories",
        _id(),
        sa.Column("title_fingerprint", sa.String(length=64), nullable=False),
        _ts("first_effective_at"),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_stories")),
    )
    op.create_index("ix_news_stories_fingerprint", "news_stories", ["title_fingerprint", "first_effective_at"])

    op.create_table(
        "news_items",
        _id(),
        sa.Column("source", sa.String(length=48), nullable=False),
        sa.Column("publisher", sa.String(length=32), nullable=False),
        sa.Column("source_item_id", sa.String(length=255), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("url_hash", sa.String(length=64), nullable=False),
        sa.Column("title_fingerprint", sa.String(length=64), nullable=False),
        _id("story_id"),
        _ts("published_at", nullable=True),
        _ts("effective_at"),
        sa.Column("timestamp_quality", sa.String(length=16), nullable=False),
        _ts("first_seen_at"),
        _ts("last_seen_at"),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("source_tags", sa.JSON(), nullable=False),
        sa.CheckConstraint("timestamp_quality IN ('source', 'missing', 'future')",
                           name=op.f("ck_news_items_timestamp_quality_valid")),
        sa.CheckConstraint("current_revision >= 1", name=op.f("ck_news_items_revision_positive")),
        sa.ForeignKeyConstraint(["story_id"], ["news_stories.id"], name=op.f("fk_news_items_story_id_news_stories")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_items")),
        sa.UniqueConstraint("source", "source_item_id", name="uq_news_items_key"),
    )
    op.create_index("ix_news_items_first_seen", "news_items", ["first_seen_at", "id"])
    op.create_index("ix_news_items_effective", "news_items", ["effective_at", "id"])
    op.create_index("ix_news_items_url_hash", "news_items", ["url_hash"])
    op.create_index(op.f("ix_news_items_story_id"), "news_items", ["story_id"])

    op.create_table(
        "news_item_revisions",
        _id(),
        _id("item_id"),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        _ts("seen_at"),
        _ts("source_updated_at", nullable=True),
        sa.Column("analysis_status", sa.String(length=16), nullable=False),
        sa.Column("analysis_error", sa.String(length=200), nullable=True),
        sa.CheckConstraint("analysis_status IN ('pending', 'done', 'failed')",
                           name=op.f("ck_news_item_revisions_analysis_status_valid")),
        sa.ForeignKeyConstraint(["item_id"], ["news_items.id"], name=op.f("fk_news_item_revisions_item_id_news_items")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_item_revisions")),
        sa.UniqueConstraint("item_id", "revision", name="uq_news_item_revisions_key"),
    )
    op.create_index("ix_news_item_revisions_seen", "news_item_revisions", ["item_id", "seen_at"])

    op.create_table(
        "news_analyses",
        _id(),
        _id("revision_id"),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        _ts("analyzed_at"),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("category_basis", sa.String(length=32), nullable=False),
        sa.Column("rule_strength", sa.SmallInteger(), nullable=False),
        sa.Column("credibility", sa.SmallInteger(), nullable=False),
        sa.Column("base_impact", sa.SmallInteger(), nullable=False),
        sa.Column("confidence", sa.SmallInteger(), nullable=False),
        sa.Column("relevance", sa.SmallInteger(), nullable=False),
        sa.Column("market_wide", sa.Boolean(), nullable=False),
        sa.Column("market_relevance", sa.SmallInteger(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["revision_id"], ["news_item_revisions.id"],
                                name=op.f("fk_news_analyses_revision_id_news_item_revisions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_analyses")),
        sa.UniqueConstraint("revision_id", "rules_version", name="uq_news_analyses_key"),
    )
    op.create_index("ix_news_analyses_category", "news_analyses", ["category"])

    op.create_table(
        "news_item_symbols",
        _id(),
        _id("analysis_id"),
        sa.Column("currency", sa.String(length=20), nullable=False),
        sa.Column("match_type", sa.String(length=24), nullable=False),
        sa.Column("location", sa.String(length=8), nullable=False),
        sa.Column("matched_text", sa.String(length=64), nullable=False),
        sa.Column("relevance", sa.SmallInteger(), nullable=False),
        sa.Column("confidence", sa.SmallInteger(), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("direction_basis", sa.String(length=300), nullable=True),
        sa.Column("direction_confidence", sa.SmallInteger(), nullable=True),
        sa.CheckConstraint("direction IN ('bullish', 'bearish', 'neutral', 'mixed', 'unknown')",
                           name=op.f("ck_news_item_symbols_direction_valid")),
        sa.ForeignKeyConstraint(["analysis_id"], ["news_analyses.id"],
                                name=op.f("fk_news_item_symbols_analysis_id_news_analyses")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_item_symbols")),
        sa.UniqueConstraint("analysis_id", "currency", name="uq_news_item_symbols_key"),
    )
    op.create_index("ix_news_item_symbols_currency", "news_item_symbols", ["currency"])

    op.create_table(
        "news_source_state",
        sa.Column("source", sa.String(length=48), nullable=False),
        _ts("last_attempt_at", nullable=True),
        _ts("last_success_at", nullable=True),
        sa.Column("last_status", sa.String(length=32), nullable=True),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(length=200), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        _ts("backoff_until", nullable=True),
        sa.Column("etag", sa.String(length=255), nullable=True),
        sa.Column("last_modified", sa.String(length=64), nullable=True),
        sa.Column("last_items_seen", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("source", name=op.f("pk_news_source_state")),
    )


def downgrade() -> None:
    op.drop_table("news_source_state")
    op.drop_index("ix_news_item_symbols_currency", table_name="news_item_symbols")
    op.drop_table("news_item_symbols")
    op.drop_index("ix_news_analyses_category", table_name="news_analyses")
    op.drop_table("news_analyses")
    op.drop_index("ix_news_item_revisions_seen", table_name="news_item_revisions")
    op.drop_table("news_item_revisions")
    for name in ("ix_news_items_story_id", "ix_news_items_url_hash", "ix_news_items_effective", "ix_news_items_first_seen"):
        op.drop_index(name, table_name="news_items")
    op.drop_table("news_items")
    op.drop_index("ix_news_stories_fingerprint", table_name="news_stories")
    op.drop_table("news_stories")
