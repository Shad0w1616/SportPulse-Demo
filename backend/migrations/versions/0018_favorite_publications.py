"""Store favorites per account and publication."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "favorite_publications",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("publication_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["publication_id"], ["news_publications.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("user_id", "publication_id"),
    )
    op.create_index(
        "ix_favorite_publications_user_id_id",
        "favorite_publications",
        ["user_id", "id"],
    )


def downgrade():
    op.drop_table("favorite_publications")
