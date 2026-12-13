"""Owner notification preferences; no scheduler or delivery side effects."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "email_enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "telegram_enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "local_time",
            sa.Time(timezone=False),
            nullable=False,
            server_default="09:00",
        ),
        sa.Column("timezone", sa.String(100), nullable=False, server_default="UTC"),
        sa.Column("period_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
        sa.CheckConstraint(
            "period_hours BETWEEN 1 AND 168", name="ck_notification_preferences_period"
        ),
        sa.CheckConstraint(
            "EXTRACT(SECOND FROM local_time) = 0",
            name="ck_notification_preferences_minute",
        ),
    )


def downgrade():
    op.drop_table("notification_preferences")
