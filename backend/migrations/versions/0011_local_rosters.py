"""Local roster observations, stable people and durable refresh schedule."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "persons",
        sa.Column(
            "local_only", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.create_table(
        "roster_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("source_key", sa.String(100), nullable=False),
        sa.Column("source_url", sa.String(2000), nullable=False),
        sa.Column("observed_on", sa.Date(), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"]),
        sa.UniqueConstraint("source_key", "team_id", "observed_on", "checksum"),
    )
    op.create_index(
        "ix_roster_snapshots_team_observed",
        "roster_snapshots",
        ["team_id", "observed_on", "id"],
    )
    op.create_table(
        "roster_entries",
        sa.Column("snapshot_id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("name_key", sa.String(200), nullable=False),
        sa.Column("external_id", sa.String(100)),
        sa.PrimaryKeyConstraint("snapshot_id", "person_id"),
        sa.ForeignKeyConstraint(
            ["snapshot_id"], ["roster_snapshots.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["person_id"], ["persons.id"]),
    )
    for column in ("name_key", "external_id", "person_id"):
        suffix = (
            "external"
            if column == "external_id"
            else "person"
            if column == "person_id"
            else "name"
        )
        op.create_index(f"ix_roster_entries_{suffix}", "roster_entries", [column])
    op.create_table(
        "roster_refresh_states",
        sa.Column("source_key", sa.String(100), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.Column("next_check_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("last_error", sa.String(100)),
        sa.Column(
            "resolution_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.PrimaryKeyConstraint("source_key"),
    )


def downgrade():
    # Older public catalog code does not know about the quarantine flag.
    connection = op.get_bind()
    if connection.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM persons WHERE local_only)")
    ):
        raise RuntimeError(
            "Cannot downgrade while local people exist; preserve their isolation"
        )
    op.drop_table("roster_refresh_states")
    op.drop_table("roster_entries")
    op.drop_table("roster_snapshots")
    op.drop_column("persons", "local_only")
