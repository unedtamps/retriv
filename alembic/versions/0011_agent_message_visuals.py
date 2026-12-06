"""Add visuals JSON column to agent_messages for persistent charts and tables.

Revision ID: 0011_agent_message_visuals
Revises: 0010_agent_sessions_and_runs
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011_agent_message_visuals"
down_revision: str | None = "0010_agent_sessions_and_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "agent_messages",
        sa.Column(
            "visuals",
            JSON_TYPE,
            server_default="[]",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_messages", "visuals")
