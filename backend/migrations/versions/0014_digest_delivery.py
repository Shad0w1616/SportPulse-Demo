"""Daily digest queue, durable attempts and publication receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "digest_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("timezone", sa.String(100), nullable=False),
        sa.Column("local_time", sa.Time(timezone=False), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("idempotency_key", sa.String(36), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_token", sa.String(36)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(40)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("user_id", "channel", "local_date"),
        sa.UniqueConstraint("id", "user_id", "channel"),
        sa.UniqueConstraint("idempotency_key"),
        sa.CheckConstraint(
            "channel IN ('email', 'telegram')", name="ck_digest_runs_channel"
        ),
        sa.CheckConstraint(
            "status IN ('pending','leased','retry','sent','empty','cancelled','expired','review','failed')",
            name="ck_digest_runs_status",
        ),
        sa.CheckConstraint(
            "window_start < window_end AND window_end = scheduled_at",
            name="ck_digest_runs_window",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_digest_runs_attempts"),
        sa.CheckConstraint(
            "(lease_token IS NULL) = (lease_until IS NULL) AND (status = 'leased') = (lease_token IS NOT NULL)",
            name="ck_digest_runs_lease",
        ),
    )
    op.create_index(
        "ix_digest_runs_queue", "digest_runs", ["status", "next_attempt_at", "id"]
    )
    op.create_index(
        "ix_digest_runs_user_channel_end",
        "digest_runs",
        ["user_id", "channel", "window_end"],
    )
    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.String(36), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(40)),
        sa.Column("payload_hash", sa.String(64)),
        sa.ForeignKeyConstraint(["run_id"], ["digest_runs.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("run_id", "number"),
        sa.CheckConstraint("number > 0", name="ck_delivery_attempts_number"),
        sa.CheckConstraint(
            "status IN ('prepared','sending','sent','retry','failed','unknown','cancelled')",
            name="ck_delivery_attempts_status",
        ),
    )
    op.create_table(
        "digest_entries",
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("channel", sa.String(16), primary_key=True),
        sa.Column("publication_id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["publication_id"], ["news_publications.id"]),
        sa.ForeignKeyConstraint(
            ["run_id", "user_id", "channel"],
            ["digest_runs.id", "digest_runs.user_id", "digest_runs.channel"],
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_digest_entries_run_id", "digest_entries", ["run_id"])


def downgrade():
    op.drop_table("digest_entries")
    op.drop_table("delivery_attempts")
    op.drop_table("digest_runs")
