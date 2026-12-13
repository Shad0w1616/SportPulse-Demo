"""Stage source publications and persist collector cursor state."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news_collector_states",
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("config_key", sa.String(64), nullable=False),
        sa.Column("etag", sa.String(512)),
        sa.Column("last_modified", sa.String(100)),
        sa.Column("cursor", sa.String(1000)),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("next_poll_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("source_id", name=op.f("pk_news_collector_states")),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["news_sources.id"],
            name=op.f("fk_news_collector_states_source_id_news_sources"),
        ),
    )
    op.create_table(
        "news_publications",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.String(512)),
        sa.Column("canonical_url", sa.String(2000), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False),
        sa.Column("headline", sa.String(500), nullable=False),
        sa.Column("summary", sa.String(1000)),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timestamp_kind", sa.String(16), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("origin", sa.String(2000), nullable=False),
        sa.Column("permission_ref", sa.String(200), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_publications")),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["news_sources.id"],
            name=op.f("fk_news_publications_source_id_news_sources"),
        ),
        sa.UniqueConstraint(
            "source_id",
            "provider_id",
            name=op.f("uq_news_publications_source_id_provider_id"),
        ),
        sa.UniqueConstraint(
            "source_id", "canonical_url", name="uq_news_publications_source_url"
        ),
    )


def downgrade() -> None:
    op.drop_table("news_publications")
    op.drop_table("news_collector_states")
