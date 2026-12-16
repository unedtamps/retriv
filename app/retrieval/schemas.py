from dataclasses import dataclass
from datetime import date
from uuid import UUID

from pydantic import BaseModel


class ContextSource(BaseModel):
    workspace_id: UUID
    document_id: UUID
    processing_run_id: UUID
    chunk_id: UUID
    ordinal: int
    score: float
    content_hash: str
    filename: str | None
    section_path: list[str]
    section_key: str = ""
    is_heading_only: bool = False
    page_numbers: list[int]
    text: str
    token_count: int = 0
    version_status: str | None = None
    version_group_name: str | None = None
    version_rank: int | None = None
    version_count: int | None = None
    latest_document_id: UUID | None = None
    latest_filename: str | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    temporal_status: str | None = None


@dataclass(frozen=True)
class NavigationWindow:
    sources: list[ContextSource]
    total: int
    next_ordinal: int | None
    workspace_id: UUID | None = None
    filename: str | None = None
