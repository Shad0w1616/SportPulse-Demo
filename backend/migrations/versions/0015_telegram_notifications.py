"""Session-bound Telegram linking and immutable recipient versions."""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("digest_runs", sa.Column("bot_key", sa.String(64)))
    op.add_column("digest_runs", sa.Column("recipient_version", sa.String(36)))
    op.create_table(
        "telegram_bindings",
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("bot_key", sa.String(64), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.String(36), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("bot_key", "chat_id"),
        sa.CheckConstraint(
            "chat_id > 0 AND chat_id < 4503599627370496",
            name="ck_telegram_bindings_private_chat",
        ),
    )
    op.create_table(
        "telegram_link_challenges",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("session_hash", sa.String(64), nullable=False),
        sa.Column("bot_key", sa.String(64), nullable=False),
        sa.Column("candidate_chat_id", sa.BigInteger()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["session_hash"], ["user_sessions.token_hash"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("user_id"),
    )
    op.create_table(
        "telegram_updates",
        sa.Column("bot_key", sa.String(64), primary_key=True),
        sa.Column("update_id", sa.BigInteger(), primary_key=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("telegram_updates")
    op.drop_table("telegram_link_challenges")
    op.drop_table("telegram_bindings")
    op.drop_column("digest_runs", "recipient_version")
    op.drop_column("digest_runs", "bot_key")
