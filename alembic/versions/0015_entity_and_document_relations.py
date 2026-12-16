"""Add workspace-scoped entity and cross-document relation tables with Postgres RLS.

Adds:
- ``workspace_entities``: workspace-scoped canonical entities with normalized
  names and alias lists so colliding names never duplicate or leak across
  workspaces.
- ``document_entities``: join table linking documents to canonical workspace
  entities with an explicit role (``primary``, ``counterparty``, ``mentioned``).
- ``document_relations``: directed, workspace-scoped typed edges between
  documents (``AMENDS``, ``REFERENCES``, ``SUPERSEDES``, ``EXHIBITS_OF``,
  ``RENEWS``).
- ``document_profiles.mentioned_entities`` and
  ``document_profiles.referenced_documents`` JSON columns so re-linking across
  workspaces and reverse-order upload resolution never require an extra LLM call.

Revision ID: 0015_entity_and_document_relations
Revises: 0014_bitemporal_version_validity
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0015_entity_and_document_relations"
down_revision: str | None = "0014_bitemporal_version_validity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

_RLS_TABLES: tuple[str, ...] = (
    "workspace_entities",
    "document_entities",
    "document_relations",
)


def _json_empty_array_default() -> sa.TextClause:
    if op.get_bind().dialect.name == "postgresql":
        return sa.text("'[]'::jsonb")
    return sa.text("'[]'")


def upgrade() -> None:
    empty_array = _json_empty_array_default()

    op.add_column(
        "document_profiles",
        sa.Column(
            "mentioned_entities",
            JSON_TYPE,
            server_default=empty_array,
            nullable=False,
        ),
    )
    op.add_column(
        "document_profiles",
        sa.Column(
            "referenced_documents",
            JSON_TYPE,
            server_default=empty_array,
            nullable=False,
        ),
    )

    op.create_table(
        "workspace_entities",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("entity_type", sa.String(length=32), server_default="org", nullable=False),
        sa.Column("canonical_name", sa.String(length=160), nullable=False),
        sa.Column("normalized_name", sa.String(length=160), nullable=False),
        sa.Column("aliases", JSON_TYPE, server_default=empty_array, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id",
            "normalized_name",
            name="uq_workspace_entities_workspace_normalized",
        ),
        sa.CheckConstraint(
            "entity_type IN ('company', 'org', 'person', 'product', 'regulator')",
            name="workspace_entity_type",
        ),
    )
    op.create_index(
        "ix_workspace_entities_workspace_type",
        "workspace_entities",
        ["workspace_id", "entity_type"],
    )

    op.create_table(
        "document_entities",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["entity_id"], ["workspace_entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id", "document_id", "entity_id", "role"),
        sa.CheckConstraint(
            "role IN ('primary', 'counterparty', 'mentioned')",
            name="document_entity_role",
        ),
    )
    op.create_index(
        "ix_document_entities_workspace_entity",
        "document_entities",
        ["workspace_id", "entity_id"],
    )
    op.create_index(
        "ix_document_entities_workspace_document",
        "document_entities",
        ["workspace_id", "document_id"],
    )

    op.create_table(
        "document_relations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("source_document_id", sa.Uuid(), nullable=False),
        sa.Column("target_document_id", sa.Uuid(), nullable=False),
        sa.Column("relation_type", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.Float(), server_default="1.0", nullable=False),
        sa.Column("evidence_note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "source_document_id <> target_document_id",
            name="document_relation_no_self_loop",
        ),
        sa.CheckConstraint(
            "relation_type IN ('AMENDS', 'REFERENCES', 'SUPERSEDES', 'EXHIBITS_OF', 'RENEWS')",
            name="document_relation_type",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "source_document_id",
            "target_document_id",
            "relation_type",
            name="uq_document_relations_edge",
        ),
    )
    op.create_index(
        "ix_document_relations_workspace_source",
        "document_relations",
        ["workspace_id", "source_document_id", "relation_type"],
    )
    op.create_index(
        "ix_document_relations_workspace_target",
        "document_relations",
        ["workspace_id", "target_document_id", "relation_type"],
    )

    if op.get_bind().dialect.name == "postgresql":
        for table_name in _RLS_TABLES:
            op.execute(f"ALTER TABLE public.{table_name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE public.{table_name} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY {table_name}_in_scope ON public.{table_name} "
                "USING ((workspace_id = ANY ((current_setting('retriv.workspace_scope'::text, true))::uuid[])))"
            )
        op.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'retriv_reader') THEN
                    GRANT SELECT ON public.workspace_entities,
                                    public.document_entities,
                                    public.document_relations TO retriv_reader;
                END IF;
            END $$;
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for table_name in reversed(_RLS_TABLES):
            op.execute(f"DROP POLICY IF EXISTS {table_name}_in_scope ON public.{table_name}")

    op.drop_index("ix_document_relations_workspace_target", table_name="document_relations")
    op.drop_index("ix_document_relations_workspace_source", table_name="document_relations")
    op.drop_table("document_relations")

    op.drop_index("ix_document_entities_workspace_document", table_name="document_entities")
    op.drop_index("ix_document_entities_workspace_entity", table_name="document_entities")
    op.drop_table("document_entities")

    op.drop_index("ix_workspace_entities_workspace_type", table_name="workspace_entities")
    op.drop_table("workspace_entities")

    op.drop_column("document_profiles", "referenced_documents")
    op.drop_column("document_profiles", "mentioned_entities")
