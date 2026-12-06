from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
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
    """A canonical document and, once it is enqueued, its pipeline state.

    A document is identified by its content hash and is processed once, no
    matter how many workspaces link to it. ``origin_workspace_id`` says where
    the raw object and artifacts live, not who may read the document. Access
    is the set of rows in ``DocumentWorkspace``.

    A document's status is not stored here; it is derived from the active
    processing run so the two can never disagree.

    ``created_by_user_id`` is nullable because records that arrive from an
    external system have no human uploader.
    """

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
    """One workspace's view of a canonical document.

    The filename is per link on purpose: the same bytes may be uploaded as
    ``report.pdf`` in Finance and ``laporan.pdf`` in Legal. Deleting a link
    only removes this workspace's access; the canonical document and its
    vectors are removed when the last link goes away.
    """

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
    """One attempt at bringing a document to (or removing it from) READY.

    The lease and retry columns are what let the worker survive a crash:
    a run whose lease expired is reclaimed by the next worker.
    ``origin_workspace_id`` is where the document's artifacts live; it is not
    the set of workspaces that may read the document.
    """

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
    """One extracted picture, stored for the agent to look at.

    The bytes live in the artifact bucket under the run's own attempt
    prefix, and this row is the only address anyone outside the worker
    holds: ref to keys, media type, checksum, the page it sat on, and the
    words the vision stage said about it. Rows deliberately have no
    foreign key into ``document_chunks`` -- a picture's description is
    embedded inside its chunk's text, and several chunks may reference
    one picture -- so the ref is the join key, exactly as it is in the
    chunk text itself.

    Access is checked in application code by joining the document's
    workspace links, like the MCP download tool does; the SQL agent path
    does not read this table, so no row-level policy is attached here.
    """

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
    """One row of a tabular document, stored for SQL rather than for search.

    A CSV is one sheet with no name; a workbook is several named ones. The
    ``sheet`` column carries that name, empty for a CSV, so both formats
    land in this table with one query surface: the agent filters on
    ``document_id`` and, for a workbook, on ``sheet``. Rows deliberately
    have no foreign key into ``document_chunks``. A tabular document is all
    numeric or identifier columns, so embedding each row buys noise at
    16KB of vector storage per row and finds nothing a filter would not;
    the rows are the queryable form and no vectors are stored for these
    documents by design.

    The id is derived from ``(run_id, sheet, row_number)`` -- a CSV keeps
    the older ``(run_id, row_number)`` seed so existing rows keep their
    identity -- and it doubles as the ``chunk_id`` the agent's citation
    plumbing expects. Nothing needs it to resolve inside
    ``document_chunks``: the citation gate checks label membership in the
    turn's own source set, which this row is registered into.
    """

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
    """A long-lived bearer credential for one user.

    Only ``key_hash`` is stored: the plaintext is shown once at creation and
    cannot be recovered. Lookup goes through the SHA-256 hash, so there is no
    column to index that an attacker with read access could use directly --
    the hash is the credential, and it is what gets rate-checked on use.

    The key carries no workspace scope of its own. Scope is derived from the
    owning user's live memberships on every request, so removing a member
    takes effect immediately instead of waiting for a key to expire.
    """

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
    """The one-time setup gate for the first administrator."""

    __tablename__ = "system_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="system_state_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    admin_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AgentModelSetting(Base):
    """The one chat model the in-server agent harness uses, chosen by an admin.

    A singleton: the primary key is pinned to 1, so a second row cannot
    appear and every reader selects the same row. The API key is stored as
    it was typed -- the database is the only copy -- and is never served
    back; responses carry its last four characters so an admin can tell
    which key is configured without seeing it.
    """

    __tablename__ = "agent_model_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="agent_model_settings_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    provider: Mapped[str] = mapped_column(
        String(32), default="custom", server_default="custom", nullable=False
    )
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    api_key: Mapped[str] = mapped_column(String(500), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class RetrievalSetting(Base):
    """The deployment-wide retrieval knobs an admin can change at runtime.

    Reranking is optional and off by default, so the existing cosine path is
    the baseline every deployment starts from. ``rerank_provider`` selects the
    adapter: ``laya`` is a pointwise decision model on the embedding endpoint,
    while ``bge`` is a local cross-encoder served by llama.cpp on
    ``RETRIV_RERANK_BASE_URL``. ``rerank_blend`` is the reranker's weight when
    its score is combined with cosine; Laya keeps 1.0 (pure rerank) and BGE
    measured best at 0.3.
    """

    __tablename__ = "retrieval_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="retrieval_settings_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    rerank_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    rerank_model: Mapped[str] = mapped_column(
        String(200), default="laya", server_default="laya", nullable=False
    )
    rerank_provider: Mapped[str] = mapped_column(
        String(20), default="laya", server_default="laya", nullable=False
    )
    rerank_blend: Mapped[float] = mapped_column(
        Float, default=1.0, server_default="1.0", nullable=False
    )
    rerank_candidates: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )
    rerank_concurrency: Mapped[int] = mapped_column(
        Integer, default=8, server_default="8", nullable=False
    )
    rerank_min_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    rerank_timeout_ms: Mapped[int] = mapped_column(
        Integer, default=10_000, server_default="10000", nullable=False
    )
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


PROFILE_STATUS_BASIC = "basic"
PROFILE_STATUS_ENRICHED = "enriched"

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
    """Extracted document intelligence: real title, category, entities, period, and summary.

    Stored once per canonical document and refreshed on each active processing run.
    ``search_text`` holds a flattened, lowercase copy of the searchable metadata so
    both SQLite and PostgreSQL (with a pg_trgm GIN index) can match entity names,
    aliases, categories, and titles without dialect-specific JSONB queries.
    """

    __tablename__ = "document_profiles"
    __table_args__ = (
        CheckConstraint(
            "status IN ('basic', 'enriched')",
            name="document_profile_status",
        ),
        Index("ix_document_profiles_category", "doc_category"),
        Index("ix_document_profiles_document_number", "document_number"),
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


class DocumentVersionGroup(Base):
    """A workspace-scoped family of related document revisions or periodic reports."""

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
    """One workspace document's membership and rank inside a version group."""

    __tablename__ = "document_version_members"
    __table_args__ = (
        Index("ix_document_version_members_group", "group_id", "version_rank"),
        Index("ix_document_version_members_workspace_latest", "workspace_id", "is_latest"),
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
    linked_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DocumentVersionSuggestion(Base):
    """A suggested version link awaiting manual confirmation inside one workspace."""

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
AGENT_RUN_STATUSES: tuple[str, ...] = (
    AGENT_RUN_RUNNING,
    AGENT_RUN_COMPLETED,
    AGENT_RUN_FAILED,
    AGENT_RUN_CANCELLED,
)


class AgentSession(Base):
    """A server-persisted chat conversation owned by one user.

    The session's ``id`` doubles as the stable provider ``session_id`` so
    gateways that key prompt caching or routing on conversation identity see
    the same session across turns and page reloads.
    """

    __tablename__ = "agent_sessions"
    __table_args__ = (
        Index("ix_agent_sessions_user_updated", "user_id", "updated_at"),
    )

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
    """One background execution of the agent loop inside an ``AgentSession``."""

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
    """One persisted turn (user prompt, assistant reply, or error) in a session."""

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
    """Append-only event log for replaying and resuming an ``AgentRun`` stream."""

    __tablename__ = "agent_run_events"
    __table_args__ = (
        Index("ix_agent_run_events_created", "created_at"),
    )

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

