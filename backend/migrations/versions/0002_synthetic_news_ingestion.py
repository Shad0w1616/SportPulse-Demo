"""synthetic news ingestion

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news_sources",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("license_note", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_sources")),
        sa.UniqueConstraint("slug", name=op.f("uq_news_sources_slug")),
    )
    op.create_table(
        "news_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.Column("title_key", sa.String(length=500), nullable=False),
        sa.Column("event_day", sa.Date(), nullable=False),
        sa.Column("category", sa.String(length=50), nullable=False),
        sa.ForeignKeyConstraint(
            ["sport_id"], ["sports.id"], name=op.f("fk_news_items_sport_id_sports")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_items")),
        sa.UniqueConstraint(
            "sport_id",
            "title_key",
            "event_day",
            name=op.f("uq_news_items_sport_id_title_key_event_day"),
        ),
    )
    op.create_table(
        "news_articles",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("fixture_id", sa.String(length=100), nullable=False),
        sa.Column("headline", sa.String(length=500), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False),
        sa.Column("canonical_url", sa.String(length=2000), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["news_items.id"],
            name=op.f("fk_news_articles_item_id_news_items"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["news_sources.id"],
            name=op.f("fk_news_articles_source_id_news_sources"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_articles")),
        sa.UniqueConstraint(
            "canonical_url", name=op.f("uq_news_articles_canonical_url")
        ),
    )
    op.create_index("ix_news_articles_item", "news_articles", ["item_id"], unique=False)
    op.create_index(
        "ix_news_articles_source", "news_articles", ["source_id"], unique=False
    )
    op.create_table(
        "news_entities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("league_id", sa.Integer(), nullable=True),
        sa.Column("team_id", sa.Integer(), nullable=True),
        sa.Column("person_id", sa.Integer(), nullable=True),
        sa.Column("confidence", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "confidence BETWEEN 1 AND 100", name="ck_news_entities_confidence"
        ),
        sa.CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_news_entities_one_target",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["news_items.id"],
            name=op.f("fk_news_entities_item_id_news_items"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["league_id"],
            ["leagues.id"],
            name=op.f("fk_news_entities_league_id_leagues"),
        ),
        sa.ForeignKeyConstraint(
            ["person_id"],
            ["persons.id"],
            name=op.f("fk_news_entities_person_id_persons"),
        ),
        sa.ForeignKeyConstraint(
            ["team_id"], ["teams.id"], name=op.f("fk_news_entities_team_id_teams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_news_entities")),
        sa.UniqueConstraint(
            "item_id", "league_id", name=op.f("uq_news_entities_item_id_league_id")
        ),
        sa.UniqueConstraint(
            "item_id", "person_id", name=op.f("uq_news_entities_item_id_person_id")
        ),
        sa.UniqueConstraint(
            "item_id", "team_id", name=op.f("uq_news_entities_item_id_team_id")
        ),
    )
    op.create_index(
        "ix_news_entities_league", "news_entities", ["league_id"], unique=False
    )
    op.create_index(
        "ix_news_entities_person", "news_entities", ["person_id"], unique=False
    )
    op.create_index("ix_news_entities_team", "news_entities", ["team_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_news_entities_team", table_name="news_entities")
    op.drop_index("ix_news_entities_person", table_name="news_entities")
    op.drop_index("ix_news_entities_league", table_name="news_entities")
    op.drop_table("news_entities")
    op.drop_index("ix_news_articles_source", table_name="news_articles")
    op.drop_index("ix_news_articles_item", table_name="news_articles")
    op.drop_table("news_articles")
    op.drop_table("news_items")
    op.drop_table("news_sources")
