"""Dataclasses shared by the document version modules."""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from app.db.models import DocumentProfile


@dataclass(frozen=True)
class DocumentVersionSignal:
    group_id: UUID
    group_name: str
    relation_kind: str
    version_rank: int
    version_count: int
    is_latest: bool
    is_superseded: bool
    latest_document_id: UUID
    latest_filename: str
    latest_period_label: str | None
    version_note: str | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    superseded_at: datetime | None = None
    temporal_status: str | None = None


@dataclass(frozen=True)
class VersionMemberInfo:
    document_id: UUID
    filename: str
    title: str | None
    period_label: str | None
    effective_date: str | None
    version_label: str | None
    version_rank: int
    is_latest: bool
    version_note: str | None
    linked_at: datetime
    created_at: datetime
    valid_from: date | None = None
    valid_to: date | None = None
    superseded_at: datetime | None = None
    temporal_status: str | None = None


@dataclass(frozen=True)
class VersionGroupDetail:
    group_id: UUID
    name: str
    relation_kind: str
    members: list[VersionMemberInfo]


@dataclass(frozen=True)
class VersionSuggestionDocSummary:
    document_id: UUID
    filename: str
    title: str | None
    doc_category: str | None
    doc_subtype: str | None
    period_label: str | None
    effective_date: str | None
    version_label: str | None
    primary_entities: list[str]
    created_at: datetime


@dataclass(frozen=True)
class VersionSuggestionDetail:
    id: UUID
    workspace_id: UUID
    document_a: VersionSuggestionDocSummary
    document_b: VersionSuggestionDocSummary
    suggested_newer_document_id: UUID
    suggested_relation: str
    confidence: float
    reasons: list[str]
    status: str
    created_at: datetime
    resolved_at: datetime | None


@dataclass(frozen=True)
class _CandidateDoc:
    document_id: UUID
    filename: str
    created_at: datetime
    profile: DocumentProfile | None


@dataclass(frozen=True)
class _PairRelationSignal:
    relation_type: str  # "SUPERSEDES" | "AMENDS" | "RENEWS"
    source_document_id: UUID
    target_document_id: UUID
    confidence: float
