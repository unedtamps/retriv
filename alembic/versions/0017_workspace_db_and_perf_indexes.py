"""Add workspace external database connections, schema docs, and chunk outline index.

Revision ID: 0017_workspace_db_and_perf_indexes
Revises: 0016_remove_reranker
Create Date: 2026-12-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0017_workspace_db_and_perf_indexes"
down_revision: str | None = "0016_remove_reranker"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_index(
        "ix_document_chunks_run_section_ordinal",
        "document_chunks",
        ["processing_run_id", "section_key", "ordinal"],
    )

    op.create_table(
        "workspace_database_connections",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("engine", sa.String(length=32), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("encrypted_dsn", sa.Text(), nullable=False),
        sa.Column("host_summary", sa.String(length=255), server_default="", nullable=False),
        sa.Column("ssl_mode", sa.String(length=32), server_default="prefer", nullable=False),
        sa.Column("allowed_schemas", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("allowed_tables", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("denied_columns", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("statement_timeout_ms", sa.Integer(), server_default="10000", nullable=False),
        sa.Column("max_rows", sa.Integer(), server_default="200", nullable=False),
        sa.Column("business_glossary", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("verified_queries", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("default_rules", sa.Text(), server_default="", nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_ok", sa.Boolean(), nullable=True),
        sa.Column("last_test_error", sa.Text(), nullable=True),
        sa.Column("last_introspected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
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
        sa.CheckConstraint(
            "engine IN ('postgresql', 'sqlite')",
            name="workspace_db_connection_engine",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "slug", name="uq_workspace_db_connections_ws_slug"),
    )
    op.create_index(
        "ix_workspace_db_connections_workspace",
        "workspace_database_connections",
        ["workspace_id"],
    )

    op.create_table(
        "database_table_docs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("schema_name", sa.String(length=128), server_default="public", nullable=False),
        sa.Column("table_name", sa.String(length=128), nullable=False),
        sa.Column("table_type", sa.String(length=32), server_default="table", nullable=False),
        sa.Column("row_estimate", sa.Integer(), nullable=True),
        sa.Column("is_exposed", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("business_summary", sa.Text(), server_default="", nullable=False),
        sa.Column("grain", sa.Text(), server_default="", nullable=False),
        sa.Column("caveats", sa.Text(), server_default="", nullable=False),
        sa.Column("columns_meta", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("join_hints", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column("sample_rows", JSON_TYPE, server_default="[]", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["workspace_database_connections.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "connection_id",
            "schema_name",
            "table_name",
            name="uq_database_table_docs_conn_schema_table",
        ),
    )
    op.create_index(
        "ix_database_table_docs_connection",
        "database_table_docs",
        ["connection_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_database_table_docs_connection", table_name="database_table_docs")
    op.drop_table("database_table_docs")
    op.drop_index(
        "ix_workspace_db_connections_workspace",
        table_name="workspace_database_connections",
    )
    op.drop_table("workspace_database_connections")
    op.drop_index("ix_document_chunks_run_section_ordinal", table_name="document_chunks")
