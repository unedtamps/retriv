"""Add per-Telegram-user API-key identity to chat session mappings.

A mapping now belongs to one Telegram user as well as one chat/thread, so a
group cannot share an agent session between members. ``api_key_id`` records
the credential that authorized a non-owner user; the plaintext key is never
stored. Owner-bootstrap mappings leave it NULL.

Rows written by 0012 have no trustworthy ``telegram_user_id`` to backfill, so
they are removed. The ``agent_sessions`` they pointed at are untouched and
stay visible in the web UI.

Revision ID: 0013_telegram_api_key_login
Revises: 0012_telegram_agent_bot
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013_telegram_api_key_login"
down_revision: str | None = "0012_telegram_agent_bot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "telegram_chat_sessions",
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "telegram_chat_sessions",
        sa.Column("api_key_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_telegram_chat_sessions_api_key",
        "telegram_chat_sessions",
        "api_keys",
        ["api_key_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Pre-key mappings cannot be assigned to a Telegram user safely.
    op.execute("DELETE FROM telegram_chat_sessions")

    op.alter_column(
        "telegram_chat_sessions",
        "telegram_user_id",
        existing_type=sa.BigInteger(),
        nullable=False,
    )
    op.drop_constraint(
        "uq_telegram_chat_sessions_chat_thread",
        "telegram_chat_sessions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_telegram_chat_sessions_chat_thread_user",
        "telegram_chat_sessions",
        ["chat_id", "message_thread_id", "telegram_user_id"],
    )
    op.create_index(
        "ix_telegram_chat_sessions_api_key",
        "telegram_chat_sessions",
        ["api_key_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_telegram_chat_sessions_api_key",
        table_name="telegram_chat_sessions",
    )
    op.drop_constraint(
        "uq_telegram_chat_sessions_chat_thread_user",
        "telegram_chat_sessions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_telegram_chat_sessions_chat_thread",
        "telegram_chat_sessions",
        ["chat_id", "message_thread_id"],
    )
    op.drop_constraint(
        "fk_telegram_chat_sessions_api_key",
        "telegram_chat_sessions",
        type_="foreignkey",
    )
    op.drop_column("telegram_chat_sessions", "api_key_id")
    op.drop_column("telegram_chat_sessions", "telegram_user_id")
