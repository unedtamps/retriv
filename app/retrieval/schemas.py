from dataclasses import dataclass
from datetime import date
from typing import Literal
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


EvidenceStatus = Literal["grounded", "low_confidence_only", "no_qualifying_evidence"]


@dataclass(frozen=True)
class RetrievalOutcome:
    """What a retrieval call found, and how much it trusts what it found.

    ``sources`` is the same list the plain ``retrieve``/``search_text`` calls
    return, so an existing caller can switch to the outcome form without
    changing how it renders passages. The remaining fields certify the
    result: ``grounded`` means the strongest match cleared the calibrated
    floor, ``low_confidence_only`` means passages were found but a human
    should verify them, and ``no_qualifying_evidence`` means nothing was
    served and ``abstention_reason`` says why.
    """

    sources: list[ContextSource]
    evidence_status: EvidenceStatus
    abstention_reason: str | None = None
    top_score: float | None = None
    below_floor_count: int = 0
    min_score_applied: float | None = None
    grounded_score_threshold: float | None = None


@dataclass(frozen=True)
class NavigationWindow:
    sources: list[ContextSource]
    total: int
    next_ordinal: int | None
    workspace_id: UUID | None = None
    filename: str | None = None
