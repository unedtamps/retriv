"""Add Telegram chat-to-agent-session mapping and processed-update ledger.

The mapping is what keeps a Telegram conversation's context across messages:
one row per chat (and forum topic) points at an ordinary ``agent_sessions``
row, so the conversation is visible in the existing session storage. The
processed-update table makes Telegram's retries idempotent.

Revision ID: 0012_telegram_agent_bot
Revises: 0011_agent_message_visuals
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012_telegram_agent_bot"
down_revision: str | None = "0011_agent_message_visuals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "telegram_chat_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "message_thread_id",
            sa.BigInteger(),
            server_default="0",
            nullable=False,
        ),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("agent_session_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["agent_session_id"], ["agent_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "chat_id",
            "message_thread_id",
            name="uq_telegram_chat_sessions_chat_thread",
        ),
        sa.UniqueConstraint(
            "agent_session_id",
            name="uq_telegram_chat_sessions_agent_session",
        ),
    )
    op.create_index(
        "ix_telegram_chat_sessions_user",
        "telegram_chat_sessions",
        ["user_id"],
        unique=False,
    )

    op.create_table(
        "telegram_processed_updates",
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("update_id"),
    )
    op.create_index(
        "ix_telegram_processed_updates_processed",
        "telegram_processed_updates",
        ["processed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_telegram_processed_updates_processed",
        table_name="telegram_processed_updates",
    )
    op.drop_table("telegram_processed_updates")
    op.drop_index(
        "ix_telegram_chat_sessions_user",
        table_name="telegram_chat_sessions",
    )
    op.drop_table("telegram_chat_sessions")
