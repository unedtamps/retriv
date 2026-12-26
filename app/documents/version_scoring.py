"""Filename, period and version normalization plus candidate pair scoring."""

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePosixPath
from uuid import UUID

from app.db.models import (
    RELATION_AMENDS,
    RELATION_RENEWS,
    RELATION_SUPERSEDES,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    DocumentProfile,
)
from app.documents.intelligence import normalize_entity_name
from app.documents.version_temporal import parse_effective_date
from app.documents.version_types import _CandidateDoc, _PairRelationSignal

VERSION_RELATION_TYPES = frozenset({RELATION_SUPERSEDES, RELATION_AMENDS, RELATION_RENEWS})

_RELATION_SIGNAL_REASONS: dict[str, str] = {
    RELATION_SUPERSEDES: "Explicit supersedes reference between documents",
    RELATION_AMENDS: "Explicit amendment reference between documents",
    RELATION_RENEWS: "Explicit renewal reference between documents",
}

_PERIODIC_CATEGORIES = frozenset({"financial_report", "meeting_memo", "invoice_receipt"})
_PERIODIC_OR_DECK_CATEGORIES = _PERIODIC_CATEGORIES | {"presentation_deck"}
_SUGGESTION_THRESHOLD = 0.55
_MAX_SUGGESTIONS_PER_DOC = 3

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "this",
        "that",
        "of",
        "in",
        "to",
        "on",
        "by",
        "as",
        "at",
        "an",
        "a",
        "or",
        "dan",
        "yang",
        "untuk",
        "dari",
        "pada",
        "di",
        "ke",
        "final",
        "draft",
        "signed",
        "copy",
        "filed",
        "amended",
        "revised",
        "rev",
        "ver",
        "version",
        "update",
        "updated",
    }
)

_FILENAME_NOISE_RE = re.compile(
    r"\b(?:fy\s*20\d{2}(?:\s*[-_]?\s*q[1-4])?|q[1-4]\s*(?:fy\s*)?20\d{2}|"
    r"(?:fy\s*)?20\d{2}\s*[-_]?\s*q[1-4]|20\d{2}\s*[-_]?\s*q[1-4]|"
    r"h[12]\s*(?:fy\s*)?20\d{2}|(?:fy\s*)?20\d{2}\s*[-_]?\s*h[12]|"
    r"20\d{2}[-_]\d{2}[-_]\d{2}|20\d{2}[-_]\d{2}|20\d{2}|"
    r"v(?:er(?:sion)?)?\.?\s?\d+(?:\.\d+)*|rev(?:ision)?\.?\s?\d+(?:\.\d+)*|"
    r"final|draft\s*\d*|signed|as\s+filed|copy|updated|revised|amended)\b",
    re.IGNORECASE,
)

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "januari": 1,
    "feb": 2,
    "february": 2,
    "februari": 2,
    "mar": 3,
    "march": 3,
    "maret": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "mei": 5,
    "jun": 6,
    "june": 6,
    "juni": 6,
    "jul": 7,
    "july": 7,
    "juli": 7,
    "aug": 8,
    "august": 8,
    "agustus": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
    "desember": 12,
}


def _ordered_pair(doc_a: UUID, doc_b: UUID) -> tuple[UUID, UUID]:
    return (doc_a, doc_b) if doc_a < doc_b else (doc_b, doc_a)


def _normalize_identifier(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[\s\-_./]+", "", value.lower()).strip()


def _stripped_filename_stem(filename: str) -> str:
    stem = PurePosixPath(filename).stem
    cleaned = re.sub(r"[_\-]+", " ", stem)
    cleaned = _FILENAME_NOISE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned, flags=re.UNICODE)
    tokens = [tok for tok in cleaned.lower().split() if tok and tok not in _STOPWORDS]
    return " ".join(tokens)


def _entity_set(profile: DocumentProfile | None) -> set[str]:
    if profile is None or not isinstance(profile.primary_entities, list):
        return set()
    names: set[str] = set()
    for entry in profile.primary_entities:
        if not isinstance(entry, dict):
            continue
        norm = entry.get("normalized")
        if isinstance(norm, str) and norm.strip():
            names.add(norm.strip())
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            n = normalize_entity_name(name)
            if n:
                names.add(n)
        for alias in entry.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                a = normalize_entity_name(alias)
                if len(a) >= 2:
                    names.add(a)
    return names


def _title_tokens(candidate: _CandidateDoc) -> set[str]:
    raw = (
        candidate.profile.title
        if candidate.profile is not None and candidate.profile.title
        else PurePosixPath(candidate.filename).stem
    )
    cleaned = re.sub(r"[_\-]+", " ", raw)
    cleaned = _FILENAME_NOISE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned, flags=re.UNICODE)
    return {
        tok
        for tok in cleaned.lower().split()
        if len(tok) >= 2 and tok not in _STOPWORDS and not tok.isdigit()
    }


def _parse_period_key(text: str | None) -> tuple[int, int] | None:
    """Normalize a period label or filename fragment into ``(year, month)``.

    Fiscal labels come first so ``Q1 FY2027`` is not collapsed into the
    year-only ``(2027, 12)`` bucket: a quarter maps to the last month of the
    quarter (``3``/``6``/``9``/``12``) and a half to ``6``/``12``. Calendar
    formats (``2027-06``, ``June 2027``, ``FY2027``) keep their old meaning.
    """
    if not text:
        return None
    s = text.replace("_", " ").strip()

    # Q1 FY2027 / Q1 FY 2027 / Q1FY2027 / Q1 2027
    m = re.search(r"\bq([1-4])\s*(?:fy\s*)?(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(2)), int(m.group(1)) * 3)
    # FY2027 Q1 / FY2027-Q1
    m = re.search(r"\bfy\s*(20\d{2})\s*[-_/]?\s*q([1-4])\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 3)
    # 2027-Q1 / 2027 Q1 / 2027Q1
    m = re.search(r"\b(20\d{2})\s*[-_/ ]?\s*q([1-4])\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 3)

    # H1 FY2027 / H1 2027
    m = re.search(r"\bh([12])\s*(?:fy\s*)?(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(2)), int(m.group(1)) * 6)
    # FY2027 H1 / FY2027-H1
    m = re.search(r"\bfy\s*(20\d{2})\s*[-_/]?\s*h([12])\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 6)
    # 2027-H1 / 2027 H1
    m = re.search(r"\b(20\d{2})\s*[-_/ ]\s*h([12])\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 6)

    m = re.search(r"\b(20\d{2})[-/](\d{1,2})\b", s)
    if m:
        return (int(m.group(1)), min(max(int(m.group(2)), 1), 12))
    m = re.search(r"\b([A-Za-z]{3,10})\s+(20\d{2})\b", s)
    if m and m.group(1).lower() in _MONTH_MAP:
        return (int(m.group(2)), _MONTH_MAP[m.group(1).lower()])
    m = re.search(r"\b(?:FY\s*)?(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), 12)
    return None


def _period_end_date(period_key: tuple[int, int] | None) -> date | None:
    """Return the last calendar day of a ``(year, month)`` period key."""
    if period_key is None:
        return None
    year, month = period_key
    year = min(max(year, 1), 9999)
    month = min(max(month, 1), 12)
    return date(year, month, calendar.monthrange(year, month)[1])


def _parse_version_key(text: str | None) -> tuple[int, tuple[int, ...]] | None:
    if not text:
        return None
    s = re.sub(r"[_\-]+", " ", text).strip().lower()
    m = re.search(
        r"\b(?:v(?:er(?:sion)?)?\.?\s*|rev(?:ision)?\.?\s*|amendment\s+|addendum\s+)(\d+(?:\.\d+)*)\b",
        s,
    )
    if m:
        parts = tuple(int(p) for p in m.group(1).split("."))
        return (2, parts)
    if "restated" in s or "reissued" in s:
        return (1, (2,))
    if "final" in s or "signed" in s or "as filed" in s:
        return (1, (1,))
    if "draft" in s:
        draft_num = re.search(r"draft\s*(\d+)", s)
        return (0, (int(draft_num.group(1)),) if draft_num else (0,))
    return None


@dataclass(frozen=True)
class _Chronology:
    """Normalized ordering facts for one document, oldest first.

    Every field is optional because a document can be enriched with a period
    label, a free-text effective date, a version label, or nothing at all.
    """

    effective_date: date | None
    period_key: tuple[int, int] | None
    period_end: date | None
    version_key: tuple[int, tuple[int, ...]] | None
    created_at: datetime
    document_id: UUID

    @property
    def anchor_day(self) -> date:
        """Best single-day stand-in for the document's chronology."""
        if self.period_end is not None:
            return self.period_end
        if self.effective_date is not None:
            return self.effective_date
        return self.created_at.date()

    @property
    def fallback_day(self) -> date:
        """Calendar-preferring day used when comparing mixed dated/undated docs."""
        if self.effective_date is not None:
            return self.effective_date
        if self.period_end is not None:
            return self.period_end
        return self.created_at.date()

    @property
    def version_sort_token(self) -> tuple[int, int, tuple[int, ...]]:
        """Comparable, shape-stable stand-in for the optional version key."""
        if self.version_key is None:
            return (0, 0, ())
        kind, parts = self.version_key
        return (1, kind, parts)


def _build_chronology(
    *,
    effective_date: str | None,
    period_label: str | None,
    version_label: str | None,
    filename: str,
    created_at: datetime,
    document_id: UUID,
) -> _Chronology:
    period_key = _parse_period_key(period_label) or _parse_period_key(filename)
    return _Chronology(
        effective_date=parse_effective_date(effective_date),
        period_key=period_key,
        period_end=_period_end_date(period_key),
        version_key=_parse_version_key(version_label) or _parse_version_key(filename),
        created_at=created_at,
        document_id=document_id,
    )


def _chronology_sort_key(
    chronology: _Chronology,
) -> tuple[date, tuple[int, int, tuple[int, ...]], datetime, str]:
    """Total order (oldest first) used for group sorting and insertion.

    A parseable period label wins over a free-text effective date on purpose.
    Fiscal labels do not line up with calendar years (``Q2 FY2027`` ends in
    mid-2026), so mixing the two would order filings by the wrong calendar.
    The effective date only anchors documents that carry no period label.
    """
    return (
        chronology.anchor_day,
        chronology.version_sort_token,
        chronology.created_at,
        str(chronology.document_id),
    )


def document_chronology_key(
    *,
    effective_date: str | None,
    period_label: str | None,
    version_label: str | None,
    filename: str,
    created_at: datetime,
    document_id: UUID,
) -> tuple[date, tuple[int, int, tuple[int, ...]], datetime, str]:
    """Pure, total sort key placing a document from oldest to newest.

    The anchor day is the period end when a period label (or filename) parses,
    else the document's own effective date, else when it entered the workspace.
    Ties break on the version label, then ``created_at``, then the document id.
    """
    return _chronology_sort_key(
        _build_chronology(
            effective_date=effective_date,
            period_label=period_label,
            version_label=version_label,
            filename=filename,
            created_at=created_at,
            document_id=document_id,
        )
    )


def _calibrated_sort_key(
    chronology: _Chronology,
) -> tuple[date, tuple[int, int, tuple[int, ...]], datetime, str]:
    """Strict total-order key for calibrated group members (oldest first).

    Prefers ``effective_date`` (which group calibration fills for fiscal-period
    siblings) over raw ``period_end`` so mixed fiscal-period, dated, and
    undated documents sort transitively and identically across all input
    permutations.
    """
    return (
        chronology.fallback_day,
        chronology.version_sort_token,
        chronology.created_at,
        str(chronology.document_id),
    )


def _compare_chronology(a: _Chronology, b: _Chronology) -> int:
    """Pairwise "oldest first" comparison returning ``-1``, ``0`` or ``1``.

    Rules, in order:

    1. When both documents have a parseable ``effective_date`` and they differ,
       compare them.
    2. Otherwise, when both have a parseable ``period_key`` and they differ,
       compare period keys -- this is what keeps ``Q1 FY2027`` (no effective
       date) older than ``Q2 FY2027`` instead of falling back to upload order.
    3. When both have a parseable ``version_key`` and they differ, compare
       versions (even when both share an ``effective_date`` or ``period_key``).
    4. Otherwise compare ``fallback_day`` (``effective_date`` -> ``period_end``
       -> ``created_at.date()``), then ``created_at``, then id.
    """
    if (
        a.effective_date is not None
        and b.effective_date is not None
        and a.effective_date != b.effective_date
    ):
        return -1 if a.effective_date < b.effective_date else 1
    if a.period_key is not None and b.period_key is not None and a.period_key != b.period_key:
        return -1 if a.period_key < b.period_key else 1
    if a.version_key is not None and b.version_key is not None and a.version_key != b.version_key:
        return -1 if a.version_key < b.version_key else 1

    if a.fallback_day != b.fallback_day:
        return -1 if a.fallback_day < b.fallback_day else 1
    if a.created_at != b.created_at:
        return -1 if a.created_at < b.created_at else 1
    if a.document_id != b.document_id:
        return -1 if str(a.document_id) < str(b.document_id) else 1
    return 0


def _candidate_chronology(candidate: _CandidateDoc) -> _Chronology:
    profile = candidate.profile
    return _build_chronology(
        effective_date=profile.effective_date if profile else None,
        period_label=profile.period_label if profile else None,
        version_label=profile.version_label if profile else None,
        filename=candidate.filename,
        created_at=candidate.created_at,
        document_id=candidate.document_id,
    )


def _is_version_relation_signal(relation_signal: _PairRelationSignal | None) -> bool:
    return relation_signal is not None and relation_signal.relation_type in VERSION_RELATION_TYPES


def _pick_newer_document(
    a: _CandidateDoc,
    b: _CandidateDoc,
    *,
    relation_signal: _PairRelationSignal | None = None,
) -> UUID:
    """Return the newer of two candidates using explicit relation or chronology.

    When an explicit ``SUPERSEDES`` / ``AMENDS`` / ``RENEWS`` relation connects
    the pair, its source document is always newer than its target. Otherwise
    upload time is only a last-resort tie-breaker: a late-uploaded
    ``Q1 FY2027`` filing must still lose to an already-grouped ``Q2 FY2027``.
    """
    if (
        _is_version_relation_signal(relation_signal)
        and relation_signal is not None
        and relation_signal.source_document_id in (a.document_id, b.document_id)
    ):
        return relation_signal.source_document_id
    comparison = _compare_chronology(_candidate_chronology(a), _candidate_chronology(b))
    return a.document_id if comparison >= 0 else b.document_id


def _about_different_subjects(
    a: _CandidateDoc,
    b: _CandidateDoc,
    *,
    same_doc_number: bool,
    has_relation_signal: bool = False,
) -> bool:
    if same_doc_number or has_relation_signal:
        return False
    entities_a = _entity_set(a.profile)
    entities_b = _entity_set(b.profile)
    if not entities_a or not entities_b:
        return False
    return not (entities_a & entities_b)


def _classify_relation_kind(
    a: _CandidateDoc,
    b: _CandidateDoc,
    *,
    has_relation_signal: bool,
    cat_a: str,
    cat_b: str,
) -> str:
    if has_relation_signal:
        return VERSION_RELATION_SUPERSEDES

    period_a = _parse_period_key(a.profile.period_label if a.profile else None)
    if period_a is None:
        period_a = _parse_period_key(a.filename)
    period_b = _parse_period_key(b.profile.period_label if b.profile else None)
    if period_b is None:
        period_b = _parse_period_key(b.filename)
    ver_a = _parse_version_key(a.profile.version_label if a.profile else None)
    if ver_a is None:
        ver_a = _parse_version_key(a.filename)
    ver_b = _parse_version_key(b.profile.version_label if b.profile else None)
    if ver_b is None:
        ver_b = _parse_version_key(b.filename)

    if period_a is not None and period_a == period_b and ver_a != ver_b:
        return VERSION_RELATION_SUPERSEDES

    if (
        period_a is not None
        and period_b is not None
        and period_a != period_b
        and (cat_a in _PERIODIC_OR_DECK_CATEGORIES or cat_b in _PERIODIC_OR_DECK_CATEGORIES)
    ):
        return VERSION_RELATION_PERIODIC_SERIES

    return (
        VERSION_RELATION_PERIODIC_SERIES
        if cat_a in _PERIODIC_CATEGORIES or cat_b in _PERIODIC_CATEGORIES
        else VERSION_RELATION_SUPERSEDES
    )


_GENERIC_ENTITY_TOKENS = frozenset(
    {
        "inc",
        "corp",
        "corporation",
        "ltd",
        "limited",
        "llc",
        "llp",
        "plc",
        "gmbh",
        "company",
        "group",
        "holdings",
        "holding",
        "international",
        "global",
        "tbk",
        "persero",
        "department",
        "division",
        "team",
    }
)


def _entity_distinctive_tokens(entities: set[str]) -> set[str]:
    tokens: set[str] = set()
    for entity in entities:
        for tok in re.findall(r"[a-z0-9]+", entity.lower()):
            if len(tok) >= 3 and tok not in _GENERIC_ENTITY_TOKENS and not tok.isdigit():
                tokens.add(tok)
    return tokens


def _has_partial_entity_overlap(entities_a: set[str], entities_b: set[str]) -> bool:
    tokens_a = _entity_distinctive_tokens(entities_a)
    tokens_b = _entity_distinctive_tokens(entities_b)
    return bool(tokens_a & tokens_b)


def _score_candidate_pair(
    a: _CandidateDoc,
    b: _CandidateDoc,
    *,
    relation_signal: _PairRelationSignal | None = None,
    content_similarity: float | None = None,
) -> tuple[float, list[str], str]:
    reasons: list[str] = []
    score = 0.0

    has_relation_signal = _is_version_relation_signal(relation_signal)

    num_a = _normalize_identifier(a.profile.document_number if a.profile else None)
    num_b = _normalize_identifier(b.profile.document_number if b.profile else None)
    same_doc_number = bool(num_a and len(num_a) >= 3 and num_a == num_b)

    entities_a = _entity_set(a.profile)
    entities_b = _entity_set(b.profile)
    shared_entities = entities_a & entities_b

    stem_a = _stripped_filename_stem(a.filename)
    stem_b = _stripped_filename_stem(b.filename)
    stem_len = len(stem_a.replace(" ", ""))
    matching_stem = bool(stem_a and stem_a == stem_b)

    if _about_different_subjects(
        a,
        b,
        same_doc_number=same_doc_number,
        has_relation_signal=has_relation_signal,
    ):
        near_identical_content = content_similarity is not None and content_similarity >= 0.96
        stem_with_partial_entity = bool(
            matching_stem
            and stem_len >= 6
            and (content_similarity is None or content_similarity >= 0.96)
            and _has_partial_entity_overlap(entities_a, entities_b)
        )
        if not (near_identical_content or stem_with_partial_entity):
            return 0.0, [], VERSION_RELATION_SUPERSEDES
        score -= 0.25

    if has_relation_signal and relation_signal is not None:
        score += 0.60
        reasons.append(_RELATION_SIGNAL_REASONS[relation_signal.relation_type])

    if same_doc_number:
        score += 0.55
        reasons.append(
            f"Matching document number ({a.profile.document_number if a.profile else num_a})"
        )

    if shared_entities:
        score += 0.30
        display_entity = next(iter(sorted(shared_entities)))
        if a.profile and isinstance(a.profile.primary_entities, list):
            for entry in a.profile.primary_entities:
                if isinstance(entry, dict) and entry.get("normalized") in shared_entities:
                    name = entry.get("name")
                    if isinstance(name, str) and name.strip():
                        display_entity = name.strip()
                        break
        reasons.append(f"Same primary entity ({display_entity})")

    if (
        matching_stem
        and stem_len >= 4
        and (stem_len >= 6 or shared_entities or same_doc_number)
    ):
        score += 0.35
        reasons.append("Matching base filename")

    cat_a = a.profile.doc_category if a.profile else "other"
    cat_b = b.profile.doc_category if b.profile else "other"
    sub_a = (a.profile.doc_subtype or "").strip().lower() if a.profile else ""
    sub_b = (b.profile.doc_subtype or "").strip().lower() if b.profile else ""
    if cat_a == cat_b and cat_a != "other":
        if sub_a and sub_a == sub_b:
            score += 0.20
            reasons.append(f"Same document type ({a.profile.doc_subtype if a.profile else cat_a})")
        else:
            score += 0.12
            reasons.append(f"Same category ({cat_a.replace('_', ' ')})")

    tokens_a = _title_tokens(a)
    tokens_b = _title_tokens(b)
    if tokens_a and tokens_b:
        union = tokens_a | tokens_b
        overlap = len(tokens_a & tokens_b) / len(union)
        if overlap >= 0.45:
            score += round(min(0.25, overlap * 0.25), 3)
            reasons.append("Similar document title")

    marker_a = (
        (a.profile.period_label if a.profile else None)
        or (a.profile.effective_date if a.profile else None)
        or (a.profile.version_label if a.profile else None)
        or str(_parse_period_key(a.filename) or _parse_version_key(a.filename) or "")
    )
    marker_b = (
        (b.profile.period_label if b.profile else None)
        or (b.profile.effective_date if b.profile else None)
        or (b.profile.version_label if b.profile else None)
        or str(_parse_period_key(b.filename) or _parse_version_key(b.filename) or "")
    )
    if marker_a and marker_b and marker_a.strip().lower() != marker_b.strip().lower():
        score += 0.15
        reasons.append("Different period or version marker")

    if content_similarity is not None:
        if content_similarity >= 0.96:
            score += 0.35
            reasons.append("Near-identical document content")
        elif content_similarity >= 0.90:
            score += 0.22
            reasons.append("Very high content similarity")
        elif content_similarity >= 0.82:
            score += 0.10
            reasons.append("Similar document content")
        elif content_similarity < 0.72 and not same_doc_number and not has_relation_signal:
            score -= 0.25

    suggested_relation = _classify_relation_kind(
        a,
        b,
        has_relation_signal=has_relation_signal,
        cat_a=cat_a,
        cat_b=cat_b,
    )
    return max(0.0, min(round(score, 3), 0.99)), reasons, suggested_relation
