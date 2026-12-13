"""Persist owner-scoped subscriptions to stable catalog identities."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subscriptions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("league_id", sa.Integer()),
        sa.Column("team_id", sa.Integer()),
        sa.Column("person_id", sa.Integer()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["league_id"], ["leagues.id"]),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"]),
        sa.ForeignKeyConstraint(["person_id"], ["persons.id"]),
        sa.CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_subscriptions_one_target",
        ),
        sa.UniqueConstraint("user_id", "league_id"),
        sa.UniqueConstraint("user_id", "team_id"),
        sa.UniqueConstraint("user_id", "person_id"),
    )
    for column in ("league_id", "team_id", "person_id"):
        op.create_index(f"ix_subscriptions_{column}", "subscriptions", [column])
    op.create_index("ix_subscriptions_user_id_id", "subscriptions", ["user_id", "id"])


def downgrade() -> None:
    op.drop_table("subscriptions")
