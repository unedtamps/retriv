from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base

JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")

JOB_EXTRACT = "extract"
JOB_DELETE = "delete"

RUN_QUEUED = "queued"
RUN_FETCHING = "fetching"
RUN_AWAITING_PARSER = "awaiting_parser"
RUN_EXTRACTING = "extracting"
RUN_DESCRIBING = "describing"
RUN_STORING_ARTIFACT = "storing_artifact"
RUN_CHUNKING = "chunking"
RUN_EMBEDDING = "embedding"
RUN_DELETING = "deleting"
RUN_READY = "ready"
RUN_RETRY_WAIT = "retry_wait"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"
RUN_UNSUPPORTED = "unsupported_format"

ACTIVE_RUN_STATUSES: tuple[str, ...] = (
    RUN_FETCHING,
    RUN_AWAITING_PARSER,
    RUN_EXTRACTING,
    RUN_DESCRIBING,
    RUN_STORING_ARTIFACT,
    RUN_CHUNKING,
    RUN_EMBEDDING,
    RUN_DELETING,
)
NON_TERMINAL_RUN_STATUSES: tuple[str, ...] = (
    RUN_QUEUED,
    *ACTIVE_RUN_STATUSES,
    RUN_RETRY_WAIT,
)

EMBEDDING_PENDING = "pending"
EMBEDDING_PROCESSING = "processing"
EMBEDDING_INDEXED = "indexed"
EMBEDDING_RETRY_WAIT = "retry_wait"
EMBEDDING_FAILED = "failed"


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    username: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(64), default="user")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    auth_version: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WorkspaceMembership(Base):
    __tablename__ = "workspace_memberships"
    __table_args__ = (
        CheckConstraint(
            "role IN ('owner', 'editor', 'viewer')",
            name="workspace_membership_role",
        ),
        Index("ix_workspace_memberships_workspace_user", "workspace_id", "user_id"),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    granted_by_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("sha256", name="uq_documents_sha256"),
        Index("ix_documents_active_run", "active_processing_run_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    origin_workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT")
    )
    original_filename: Mapped[str] = mapped_column(String(255))
    detected_media_type: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    bucket: Mapped[str] = mapped_column(String(255))
    object_key: Mapped[str] = mapped_column(String(1024), unique=True)
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_processing_run_id: Mapped[UUID | None] = mapped_column(nullable=True)


class DocumentWorkspace(Base):
    __tablename__ = "document_workspaces"
    __table_args__ = (
        Index(
            "ix_document_workspaces_workspace_created",
            "workspace_id",
            "created_at",
        ),
        Index("ix_document_workspaces_document", "document_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    filename: Mapped[str] = mapped_column(String(255))
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProcessingRun(Base):
    __tablename__ = "processing_runs"
    __table_args__ = (
        CheckConstraint(
            "job_kind IN ('extract', 'delete')",
            name="processing_run_kind",
        ),
        UniqueConstraint(
            "id",
            "origin_workspace_id",
            "document_id",
            name="uq_processing_runs_identity",
        ),
        Index("ix_processing_runs_dispatch", "status", "available_at"),
        Index("ix_processing_runs_lease", "status", "lease_until"),
        Index("ix_processing_runs_document", "document_id"),
        Index(
            "ix_processing_runs_origin_workspace_created",
            "origin_workspace_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    origin_workspace_id: Mapped[UUID] = mapped_column(nullable=False)
    job_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    pipeline_version: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=RUN_QUEUED, server_default=RUN_QUEUED, nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[UUID | None] = mapped_column(nullable=True)

    artifact_bucket: Mapped[str | None] = mapped_column(String(255), nullable=True)
    artifact_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    manifest_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    embedded_chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    row_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    csv_columns: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON_TYPE, nullable=True)
    embedding_profile: Mapped[str | None] = mapped_column(String(255), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    embedding_dimensions: Mapped[int | None] = mapped_column(Integer, nullable=True)

    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("processing_run_id", "ordinal", name="uq_document_chunks_run_ordinal"),
        Index("ix_document_chunks_document", "origin_workspace_id", "document_id"),
        Index(
            "ix_document_chunks_active_lookup",
            "origin_workspace_id",
            "processing_run_id",
        ),
        Index(
            "ix_document_chunks_section_key",
            "processing_run_id",
            "section_key",
            postgresql_ops={"section_key": "text_pattern_ops"},
        ),
        Index(
            "ix_document_chunks_run_section_ordinal",
            "processing_run_id",
            "section_key",
            "ordinal",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    origin_workspace_id: Mapped[UUID] = mapped_column(nullable=False)
    document_id: Mapped[UUID] = mapped_column(nullable=False)
    processing_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("processing_runs.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    section_path: Mapped[list[str]] = mapped_column(JSON_TYPE, default=list)
    section_key: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_heading_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    page_numbers: Mapped[list[int]] = mapped_column(JSON_TYPE, default=list)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentImage(Base):
    __tablename__ = "document_images"
    __table_args__ = (
        UniqueConstraint("document_id", "ref", name="uq_document_images_document_ref"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    ref: Mapped[str] = mapped_column(String(100), nullable=False)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    media_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    describe_hint: Mapped[str] = mapped_column(String(20), nullable=False, default="picture")
    caption: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    described: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentRow(Base):
    __tablename__ = "document_rows"
    __table_args__ = (
        UniqueConstraint(
            "processing_run_id",
            "sheet",
            "row_number",
            name="uq_document_rows_run_sheet_row",
        ),
        Index("ix_document_rows_document_sheet", "document_id", "sheet"),
        Index("ix_document_rows_data", "data", postgresql_using="gin"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    origin_workspace_id: Mapped[UUID] = mapped_column(nullable=False)
    document_id: Mapped[UUID] = mapped_column(nullable=False)
    processing_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("processing_runs.id", ondelete="CASCADE"), nullable=False
    )
    sheet: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ChunkEmbedding(Base):
    """The embedding ledger, and the vector store itself.

    The ``embedding`` column is deliberately not mapped here: it is a
    pgvector ``vector(2000)`` that only exists in Postgres, and this
    metadata drives the SQLite test schema too. Every vector read and
    write goes through raw SQL that CASTs a text literal -- the worker's
    batch update in processing, and the search in retrieval.context.
    """

    __tablename__ = "chunk_embeddings"
    __table_args__ = (
        Index(
            "ix_chunk_embeddings_dispatch",
            "processing_run_id",
            "embedding_profile",
            "status",
        ),
    )

    chunk_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    embedding_profile: Mapped[str] = mapped_column(String(255), primary_key=True)
    origin_workspace_id: Mapped[UUID] = mapped_column(nullable=False)
    document_id: Mapped[UUID] = mapped_column(nullable=False)
    processing_run_id: Mapped[UUID] = mapped_column(nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=EMBEDDING_PENDING, server_default=EMBEDDING_PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RefreshToken(Base):
    """One link in a rotating chain of refresh tokens for one user.

    Like ``ApiKey``, only the SHA-256 hash is stored: the plaintext exists
    once, in the response that minted it, and cannot be recovered from the
    database.

    Rotation replaces a token with a new one on every use. ``family_id`` is
    the id of the token the chain started from, so a token being presented a
    second time is one indexed lookup away from revoking the whole chain --
    that reuse is the signature of a stolen token, and the OAuth security BCP
    says the response is to end the session, not to guess which holder is the
    attacker.

    ``auth_version`` snapshots the user's value at mint time, so a password
    reset closes every chain, not just the access token that happened to be
    in flight.
    """

    __tablename__ = "refresh_tokens"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    family_id: Mapped[UUID] = mapped_column(nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    auth_version: Mapped[int] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SystemState(Base):
    __tablename__ = "system_state"
    __table_args__ = (CheckConstraint("id = 1", name="system_state_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    admin_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AgentModelSetting(Base):
    __tablename__ = "agent_model_settings"
    __table_args__ = (CheckConstraint("id = 1", name="agent_model_settings_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    provider: Mapped[str] = mapped_column(
        String(32), default="custom", server_default="custom", nullable=False
    )
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    api_key: Mapped[str] = mapped_column(String(500), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


PROFILE_STATUS_BASIC = "basic"
PROFILE_STATUS_ENRICHED = "enriched"

ENTITY_TYPE_COMPANY = "company"
ENTITY_TYPE_ORG = "org"
ENTITY_TYPE_PERSON = "person"
ENTITY_TYPE_PRODUCT = "product"
ENTITY_TYPE_REGULATOR = "regulator"
ENTITY_TYPES: tuple[str, ...] = (
    ENTITY_TYPE_COMPANY,
    ENTITY_TYPE_ORG,
    ENTITY_TYPE_PERSON,
    ENTITY_TYPE_PRODUCT,
    ENTITY_TYPE_REGULATOR,
)

ENTITY_ROLE_PRIMARY = "primary"
ENTITY_ROLE_COUNTERPARTY = "counterparty"
ENTITY_ROLE_MENTIONED = "mentioned"
ENTITY_ROLES: tuple[str, ...] = (
    ENTITY_ROLE_PRIMARY,
    ENTITY_ROLE_COUNTERPARTY,
    ENTITY_ROLE_MENTIONED,
)

RELATION_AMENDS = "AMENDS"
RELATION_REFERENCES = "REFERENCES"
RELATION_SUPERSEDES = "SUPERSEDES"
RELATION_EXHIBITS_OF = "EXHIBITS_OF"
RELATION_RENEWS = "RENEWS"
DOCUMENT_RELATION_TYPES: tuple[str, ...] = (
    RELATION_AMENDS,
    RELATION_REFERENCES,
    RELATION_SUPERSEDES,
    RELATION_EXHIBITS_OF,
    RELATION_RENEWS,
)

VERSION_RELATION_SUPERSEDES = "supersedes"
VERSION_RELATION_PERIODIC_SERIES = "periodic_series"
VERSION_RELATION_KINDS: tuple[str, ...] = (
    VERSION_RELATION_SUPERSEDES,
    VERSION_RELATION_PERIODIC_SERIES,
)

VERSION_SUGGESTION_PENDING = "pending"
VERSION_SUGGESTION_CONFIRMED = "confirmed"
VERSION_SUGGESTION_DISMISSED = "dismissed"


class DocumentProfile(Base):
    __tablename__ = "document_profiles"
    __table_args__ = (
        CheckConstraint(
            "status IN ('basic', 'enriched')",
            name="document_profile_status",
        ),
        Index("ix_document_profiles_category", "doc_category"),
        Index("ix_document_profiles_document_number", "document_number"),
        Index("ix_document_profiles_effective_date", "effective_date"),
    )

    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    processing_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("processing_runs.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default=PROFILE_STATUS_BASIC,
        server_default=PROFILE_STATUS_BASIC,
        nullable=False,
    )
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    doc_category: Mapped[str] = mapped_column(
        String(64), default="other", server_default="other", nullable=False
    )
    doc_subtype: Mapped[str | None] = mapped_column(String(120), nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    primary_entities: Mapped[list[dict[str, Any]]] = mapped_column(JSON_TYPE, default=list)
    counterparties: Mapped[list[dict[str, Any]]] = mapped_column(JSON_TYPE, default=list)
    mentioned_entities: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    referenced_documents: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    period_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    document_number: Mapped[str | None] = mapped_column(String(120), nullable=True)
    version_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    topics: Mapped[list[str]] = mapped_column(JSON_TYPE, default=list)
    search_text: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class WorkspaceEntity(Base):
    """Workspace-scoped canonical entity for disambiguation and multi-hop lookup."""

    __tablename__ = "workspace_entities"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "normalized_name",
            name="uq_workspace_entities_workspace_normalized",
        ),
        CheckConstraint(
            "entity_type IN ('company', 'org', 'person', 'product', 'regulator')",
            name="workspace_entity_type",
        ),
        Index("ix_workspace_entities_workspace_type", "workspace_id", "entity_type"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(
        String(32), default=ENTITY_TYPE_ORG, server_default=ENTITY_TYPE_ORG, nullable=False
    )
    canonical_name: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(160), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class DocumentEntity(Base):
    """Links a document to a canonical workspace entity with an explicit role."""

    __tablename__ = "document_entities"
    __table_args__ = (
        CheckConstraint(
            "role IN ('primary', 'counterparty', 'mentioned')",
            name="document_entity_role",
        ),
        Index("ix_document_entities_workspace_entity", "workspace_id", "entity_id"),
        Index("ix_document_entities_workspace_document", "workspace_id", "document_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    entity_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspace_entities.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentRelation(Base):
    """Directed, workspace-scoped typed edge between two documents."""

    __tablename__ = "document_relations"
    __table_args__ = (
        CheckConstraint(
            "source_document_id <> target_document_id",
            name="document_relation_no_self_loop",
        ),
        CheckConstraint(
            "relation_type IN ('AMENDS', 'REFERENCES', 'SUPERSEDES', 'EXHIBITS_OF', 'RENEWS')",
            name="document_relation_type",
        ),
        UniqueConstraint(
            "workspace_id",
            "source_document_id",
            "target_document_id",
            "relation_type",
            name="uq_document_relations_edge",
        ),
        Index(
            "ix_document_relations_workspace_source",
            "workspace_id",
            "source_document_id",
            "relation_type",
        ),
        Index(
            "ix_document_relations_workspace_target",
            "workspace_id",
            "target_document_id",
            "relation_type",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    source_document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    target_document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    relation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(
        Float, default=1.0, server_default="1.0", nullable=False
    )
    evidence_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentVersionGroup(Base):
    __tablename__ = "document_version_groups"
    __table_args__ = (
        CheckConstraint(
            "relation_kind IN ('supersedes', 'periodic_series')",
            name="document_version_group_relation",
        ),
        Index("ix_document_version_groups_workspace", "workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    relation_kind: Mapped[str] = mapped_column(
        String(32),
        default=VERSION_RELATION_SUPERSEDES,
        server_default=VERSION_RELATION_SUPERSEDES,
        nullable=False,
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class DocumentVersionMember(Base):
    __tablename__ = "document_version_members"
    __table_args__ = (
        Index("ix_document_version_members_group", "group_id", "version_rank"),
        Index("ix_document_version_members_workspace_latest", "workspace_id", "is_latest"),
        Index(
            "ix_document_version_members_workspace_validity",
            "workspace_id",
            "valid_from",
            "valid_to",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_version_groups.id", ondelete="CASCADE"), nullable=False
    )
    version_rank: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    is_latest: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    version_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    linked_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentVersionSuggestion(Base):
    __tablename__ = "document_version_suggestions"
    __table_args__ = (
        CheckConstraint(
            "suggested_relation IN ('supersedes', 'periodic_series')",
            name="document_version_suggestion_relation",
        ),
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'dismissed')",
            name="document_version_suggestion_status",
        ),
        UniqueConstraint(
            "workspace_id",
            "document_a_id",
            "document_b_id",
            name="uq_document_version_suggestions_pair",
        ),
        Index(
            "ix_document_version_suggestions_workspace_status",
            "workspace_id",
            "status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    document_a_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    document_b_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    suggested_newer_document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    suggested_relation: Mapped[str] = mapped_column(
        String(32),
        default=VERSION_RELATION_SUPERSEDES,
        server_default=VERSION_RELATION_SUPERSEDES,
        nullable=False,
    )
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    reasons: Mapped[list[str]] = mapped_column(JSON_TYPE, default=list)
    status: Mapped[str] = mapped_column(
        String(32),
        default=VERSION_SUGGESTION_PENDING,
        server_default=VERSION_SUGGESTION_PENDING,
        nullable=False,
    )
    resolved_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


AGENT_MESSAGE_USER = "user"
AGENT_MESSAGE_ASSISTANT = "assistant"
AGENT_MESSAGE_ERROR = "error"
AGENT_MESSAGE_ROLES: tuple[str, ...] = (
    AGENT_MESSAGE_USER,
    AGENT_MESSAGE_ASSISTANT,
    AGENT_MESSAGE_ERROR,
)

AGENT_RUN_RUNNING = "running"
AGENT_RUN_COMPLETED = "completed"
AGENT_RUN_FAILED = "failed"
AGENT_RUN_CANCELLED = "cancelled"


class AgentSession(Base):
    __tablename__ = "agent_sessions"
    __table_args__ = (Index("ix_agent_sessions_user_updated", "user_id", "updated_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(
        String(255),
        default="New conversation",
        server_default="New conversation",
        nullable=False,
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_through_seq: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    referenced_docs: Mapped[list[dict[str, Any]]] = mapped_column(JSON_TYPE, default=list)
    active_run_id: Mapped[UUID | None] = mapped_column(nullable=True)
    last_message_seq: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'cancelled')",
            name="agent_run_status",
        ),
        Index("ix_agent_runs_session_started", "session_id", "started_at"),
        Index("ix_agent_runs_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default=AGENT_RUN_RUNNING,
        server_default=AGENT_RUN_RUNNING,
        nullable=False,
    )
    user_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    assistant_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    last_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentMessage(Base):
    __tablename__ = "agent_messages"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant', 'error')",
            name="agent_message_role",
        ),
        UniqueConstraint("session_id", "seq", name="uq_agent_messages_session_seq"),
        Index("ix_agent_messages_session_seq", "session_id", "seq"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSON_TYPE, default=list)
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(JSON_TYPE, default=list)
    visuals: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AgentRunEvent(Base):
    __tablename__ = "agent_run_events"
    __table_args__ = (Index("ix_agent_run_events_created", "created_at"),)

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TelegramChatSession(Base):
    """The identity binding and agent session for one Telegram chat member.

    A row is unique per ``(chat_id, message_thread_id, telegram_user_id)`` so
    two people in one group can never share a session. ``api_key_id`` is the
    credential that authorized the mapping for a non-owner user; only the key
    id is stored, never the plaintext key. Owner bootstrap rows leave it NULL.
    ``message_thread_id`` is stored as ``0`` rather than ``NULL`` when the
    chat has no topic, because PostgreSQL treats every ``NULL`` as distinct
    in a unique constraint and the mapping would then multiply.
    """

    __tablename__ = "telegram_chat_sessions"
    __table_args__ = (
        UniqueConstraint(
            "chat_id",
            "message_thread_id",
            "telegram_user_id",
            name="uq_telegram_chat_sessions_chat_thread_user",
        ),
        UniqueConstraint(
            "agent_session_id",
            name="uq_telegram_chat_sessions_agent_session",
        ),
        Index("ix_telegram_chat_sessions_user", "user_id"),
        Index("ix_telegram_chat_sessions_api_key", "api_key_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_thread_id: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    api_key_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    agent_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TelegramProcessedUpdate(Base):
    """An update id the bot has claimed, so Telegram retries stay idempotent."""

    __tablename__ = "telegram_processed_updates"
    __table_args__ = (Index("ix_telegram_processed_updates_processed", "processed_at"),)

    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


DATABASE_ENGINE_POSTGRESQL = "postgresql"
DATABASE_ENGINE_SQLITE = "sqlite"
DATABASE_ENGINES: tuple[str, ...] = (DATABASE_ENGINE_POSTGRESQL, DATABASE_ENGINE_SQLITE)


class WorkspaceDatabaseConnection(Base):
    """An external read-only SQL database connected to a workspace."""

    __tablename__ = "workspace_database_connections"
    __table_args__ = (
        CheckConstraint(
            "engine IN ('postgresql', 'sqlite')",
            name="workspace_db_connection_engine",
        ),
        UniqueConstraint("workspace_id", "slug", name="uq_workspace_db_connections_ws_slug"),
        Index("ix_workspace_db_connections_workspace", "workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    engine: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    encrypted_dsn: Mapped[str] = mapped_column(Text, nullable=False)
    host_summary: Mapped[str] = mapped_column(
        String(255), default="", server_default="", nullable=False
    )
    ssl_mode: Mapped[str] = mapped_column(
        String(32), default="prefer", server_default="prefer", nullable=False
    )
    allowed_schemas: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=lambda: ["public"], server_default="[]", nullable=False
    )
    allowed_tables: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    denied_columns: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    statement_timeout_ms: Mapped[int] = mapped_column(
        Integer, default=10_000, server_default="10000", nullable=False
    )
    max_rows: Mapped[int] = mapped_column(
        Integer, default=200, server_default="200", nullable=False
    )
    business_glossary: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    verified_queries: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    default_rules: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_introspected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class DatabaseTableDoc(Base):
    """Introspected physical metadata + human-curated semantic docs for one table/view."""

    __tablename__ = "database_table_docs"
    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "schema_name",
            "table_name",
            name="uq_database_table_docs_conn_schema_table",
        ),
        Index("ix_database_table_docs_connection", "connection_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    connection_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspace_database_connections.id", ondelete="CASCADE"), nullable=False
    )
    schema_name: Mapped[str] = mapped_column(
        String(128), default="public", server_default="public", nullable=False
    )
    table_name: Mapped[str] = mapped_column(String(128), nullable=False)
    table_type: Mapped[str] = mapped_column(
        String(32), default="table", server_default="table", nullable=False
    )
    row_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_exposed: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    business_summary: Mapped[str] = mapped_column(
        Text, default="", server_default="", nullable=False
    )
    grain: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    caveats: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    columns_meta: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    join_hints: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    sample_rows: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
