"""Add explicit source grants and quarantine legacy publications."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

# These are the known local-only sources from the Phase 2 registry. Do not
# grant access to other legacy sources or infer public rights from old notes.
_LOCAL_SLUGS = (
    "telegram-khl-official-telegram",
    "telegram-hockeyonkp",
    "telegram-hockey-match",
    "telegram-hockeybz",
    "telegram-transfers-khl",
    "telegram-tebevukhokriknut",
    "telegram-roganov-hockey",
    "telegram-hockey-vbros",
    "telegram-hc-spartak",
    "telegram-omskiyavangard",
    "telegram-cska-hockey",
    "telegram-hclokomotiv-official",
    "telegram-hc-akbars",
    "telegram-hcdinamoby",
    "telegram-hctraktor",
)


def upgrade() -> None:
    op.add_column(
        "news_sources",
        sa.Column("approval", sa.String(16), nullable=False, server_default="HOLD"),
    )
    for grant in ("allow_fetch", "allow_store", "allow_display", "allow_delivery"):
        op.add_column(
            "news_sources",
            sa.Column(grant, sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    op.create_check_constraint(
        "ck_news_sources_approval",
        "news_sources",
        "approval IN ('APPROVED', 'LOCAL_ONLY', 'HOLD', 'REJECTED')",
    )
    op.add_column(
        "news_publications",
        sa.Column("local_only", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    source = sa.table(
        "news_sources",
        sa.column("slug"),
        sa.column("license_note"),
        sa.column("approval"),
        sa.column("allow_fetch"),
        sa.column("allow_store"),
    )
    op.execute(
        source.update()
        .where(
            source.c.slug.in_(_LOCAL_SLUGS),
            source.c.license_note == "local-telegram-metadata",
        )
        .values(approval="LOCAL_ONLY", allow_fetch=True, allow_store=True)
    )
    op.execute(
        source.update()
        .where(
            source.c.slug == "synthetic-feed-collector",
            source.c.license_note == "sportspulse-fixture",
        )
        .values(approval="LOCAL_ONLY", allow_store=True)
    )


def downgrade() -> None:
    op.drop_column("news_publications", "local_only")
    op.drop_constraint("ck_news_sources_approval", "news_sources", type_="check")
    for column in (
        "allow_delivery",
        "allow_display",
        "allow_store",
        "allow_fetch",
        "approval",
    ):
        op.drop_column("news_sources", column)
