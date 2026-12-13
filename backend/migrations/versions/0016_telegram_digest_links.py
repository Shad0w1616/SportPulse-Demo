"""Snapshot the private feed origin for Telegram link digests."""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "digest_runs", sa.Column("link_origin", sa.String(512), nullable=True)
    )
    op.create_check_constraint(
        "ck_digest_runs_link_channel",
        "digest_runs",
        "link_origin IS NULL OR channel = 'telegram'",
    )


def downgrade():
    op.drop_constraint("ck_digest_runs_link_channel", "digest_runs", type_="check")
    op.drop_column("digest_runs", "link_origin")
