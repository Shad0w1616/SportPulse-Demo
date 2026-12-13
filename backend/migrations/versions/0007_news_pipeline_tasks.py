"""Persist pipeline progress, retry state, and observations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news_pipeline_tasks",
        sa.Column("is_synthetic", sa.Boolean(), primary_key=True),
        sa.Column("task_key", sa.String(160), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(100)),
        sa.Column("last_result", JSONB(), nullable=False),
        sa.Column("totals", JSONB(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'deferred', 'retry', 'review', 'disabled')",
            name="ck_news_pipeline_tasks_status",
        ),
    )


def downgrade() -> None:
    op.drop_table("news_pipeline_tasks")
