"""Persist news stories, publication identity evidence, and review decisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news_stories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sport_id", sa.Integer(), sa.ForeignKey("sports.id"), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("id", "sport_id"),
    )
    op.create_table(
        "news_story_publications",
        sa.Column(
            "publication_id",
            sa.Integer(),
            sa.ForeignKey("news_publications.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sport_id", sa.Integer(), primary_key=True),
        sa.Column("story_id", sa.Integer(), nullable=False),
        sa.Column(
            "duplicate_of_id",
            sa.Integer(),
            sa.ForeignKey("news_publications.id", ondelete="SET NULL"),
        ),
        sa.Column("duplicate_basis", sa.String(24)),
        sa.ForeignKeyConstraint(
            ["story_id", "sport_id"], ["news_stories.id", "news_stories.sport_id"]
        ),
        sa.CheckConstraint(
            "duplicate_of_id <> publication_id",
            name="ck_news_story_publications_duplicate",
        ),
    )
    op.create_index(
        "ix_news_story_publications_story_id", "news_story_publications", ["story_id"]
    )
    op.create_index(
        "ix_news_story_publications_duplicate_of_id",
        "news_story_publications",
        ["duplicate_of_id"],
    )
    op.create_table(
        "news_story_decisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "story_id", sa.Integer(), sa.ForeignKey("news_stories.id"), nullable=False
        ),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("rules_version", sa.String(32), nullable=False),
        sa.Column("evidence", JSONB(), nullable=False),
        sa.Column(
            "reverts_id",
            sa.Integer(),
            sa.ForeignKey("news_story_decisions.id"),
            unique=True,
        ),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action IN ('assign', 'merge', 'split', 'undo')",
            name="ck_news_story_decisions_action",
        ),
    )
    op.create_index(
        "ix_news_story_decisions_story_id", "news_story_decisions", ["story_id"]
    )


def downgrade() -> None:
    op.drop_table("news_story_decisions")
    op.drop_table("news_story_publications")
    op.drop_table("news_stories")
