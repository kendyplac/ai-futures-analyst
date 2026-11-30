"""create macro calendar tables (Stage 9)

Only creates new tables; no existing table is touched.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-30
"""
import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def _id(name: str = "id") -> sa.Column:
    return sa.Column(name, sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False)


def _ts(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "macro_events",
        _id(),
        sa.Column("event_key", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("country", sa.String(length=8), nullable=False),
        sa.Column("source", sa.String(length=48), nullable=False),
        sa.Column("original_timezone", sa.String(length=64), nullable=False),
        sa.Column("local_date", sa.String(length=10), nullable=False),
        _ts("first_seen_at"),
        _ts("last_seen_at"),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("source_meta", sa.JSON(), nullable=False),
        sa.CheckConstraint("current_revision >= 1", name=op.f("ck_macro_events_revision_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_macro_events")),
        sa.UniqueConstraint("event_key", name="uq_macro_events_key"),
    )
    op.create_index("ix_macro_events_first_seen", "macro_events", ["first_seen_at", "id"])

    op.create_table(
        "macro_event_revisions",
        _id(),
        _id("event_id"),
        sa.Column("revision", sa.Integer(), nullable=False),
        _ts("seen_at"),
        sa.Column("changed_by", sa.String(length=48), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=False),
        _ts("scheduled_at"),
        sa.Column("scheduled_local", sa.String(length=32), nullable=False),
        sa.Column("time_known", sa.Boolean(), nullable=False),
        sa.Column("listed", sa.Boolean(), nullable=False),
        sa.Column("source_status", sa.String(length=16), nullable=True),
        sa.Column("forecast", sa.String(length=64), nullable=True),
        sa.Column("previous", sa.String(length=64), nullable=True),
        sa.Column("actual", sa.String(length=64), nullable=True),
        sa.Column("unit", sa.String(length=64), nullable=True),
        sa.Column("change_bp", sa.Integer(), nullable=True),
        sa.Column("values_source", sa.String(length=48), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["event_id"], ["macro_events.id"], name=op.f("fk_macro_event_revisions_event_id_macro_events")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_macro_event_revisions")),
        sa.UniqueConstraint("event_id", "revision", name="uq_macro_event_revisions_key"),
    )
    op.create_index("ix_macro_event_revisions_seen", "macro_event_revisions", ["event_id", "seen_at"])
    op.create_index("ix_macro_event_revisions_scheduled", "macro_event_revisions", ["scheduled_at"])

    op.create_table(
        "macro_event_analyses",
        _id(),
        _id("event_id"),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        _ts("analyzed_at"),
        sa.Column("canonical_name", sa.String(length=255), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("importance", sa.String(length=16), nullable=False),
        sa.Column("btc_relevance", sa.SmallInteger(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.CheckConstraint("importance IN ('low', 'medium', 'high', 'critical')",
                           name=op.f("ck_macro_event_analyses_importance_valid")),
        sa.ForeignKeyConstraint(["event_id"], ["macro_events.id"], name=op.f("fk_macro_event_analyses_event_id_macro_events")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_macro_event_analyses")),
        sa.UniqueConstraint("event_id", "rules_version", name="uq_macro_event_analyses_key"),
    )
    op.create_index("ix_macro_event_analyses_category", "macro_event_analyses", ["category"])

    op.create_table(
        "macro_source_state",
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
        sa.PrimaryKeyConstraint("source", name=op.f("pk_macro_source_state")),
    )


def downgrade() -> None:
    op.drop_table("macro_source_state")
    op.drop_index("ix_macro_event_analyses_category", table_name="macro_event_analyses")
    op.drop_table("macro_event_analyses")
    op.drop_index("ix_macro_event_revisions_scheduled", table_name="macro_event_revisions")
    op.drop_index("ix_macro_event_revisions_seen", table_name="macro_event_revisions")
    op.drop_table("macro_event_revisions")
    op.drop_index("ix_macro_events_first_seen", table_name="macro_events")
    op.drop_table("macro_events")
