"""Filename, period and version normalization plus candidate pair scoring."""

import re
from pathlib import PurePosixPath
from uuid import UUID

from app.db.models import (
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    DocumentProfile,
)
from app.documents.intelligence import normalize_entity_name
from app.documents.version_types import _CandidateDoc

_PERIODIC_CATEGORIES = frozenset({"financial_report", "meeting_memo", "invoice_receipt"})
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
    r"\b(?:fy\s?20\d{2}|q[1-4]\s?20\d{2}|20\d{2}\s?q[1-4]|h[12]\s?20\d{2}|"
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
    if not text:
        return None
    s = text.replace("_", " ").strip()
    m = re.search(r"\b(20\d{2})[-/](\d{1,2})\b", s)
    if m:
        return (int(m.group(1)), min(max(int(m.group(2)), 1), 12))
    m = re.search(r"\bQ([1-4])\s*(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(2)), int(m.group(1)) * 3)
    m = re.search(r"\b(20\d{2})\s*Q([1-4])\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 3)
    m = re.search(r"\bH([12])\s*(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(2)), int(m.group(1)) * 6)
    m = re.search(r"\b([A-Za-z]{3,10})\s+(20\d{2})\b", s)
    if m and m.group(1).lower() in _MONTH_MAP:
        return (int(m.group(2)), _MONTH_MAP[m.group(1).lower()])
    m = re.search(r"\b(?:FY\s*)?(20\d{2})\b", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), 12)
    return None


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
    if "final" in s or "signed" in s or "as filed" in s:
        return (1, (1,))
    if "draft" in s:
        draft_num = re.search(r"draft\s*(\d+)", s)
        return (0, (int(draft_num.group(1)),) if draft_num else (0,))
    return None


def _pick_newer_document(a: _CandidateDoc, b: _CandidateDoc) -> UUID:
    a_date = a.profile.effective_date if a.profile else None
    b_date = b.profile.effective_date if b.profile else None
    if a_date and b_date and a_date != b_date:
        return a.document_id if a_date > b_date else b.document_id

    a_period = _parse_period_key(
        a.profile.period_label if a.profile else None
    ) or _parse_period_key(a.filename)
    b_period = _parse_period_key(
        b.profile.period_label if b.profile else None
    ) or _parse_period_key(b.filename)
    if a_period and b_period and a_period != b_period:
        return a.document_id if a_period > b_period else b.document_id

    a_ver = _parse_version_key(
        a.profile.version_label if a.profile else None
    ) or _parse_version_key(a.filename)
    b_ver = _parse_version_key(
        b.profile.version_label if b.profile else None
    ) or _parse_version_key(b.filename)
    if a_ver and b_ver and a_ver != b_ver:
        return a.document_id if a_ver > b_ver else b.document_id

    if a.created_at != b.created_at:
        return a.document_id if a.created_at > b.created_at else b.document_id
    return max(a.document_id, b.document_id)


def _about_different_subjects(a: _CandidateDoc, b: _CandidateDoc, *, same_doc_number: bool) -> bool:
    entities_a = _entity_set(a.profile)
    entities_b = _entity_set(b.profile)
    if not entities_a or not entities_b:
        return False
    return not (entities_a & entities_b) and not same_doc_number


def _score_candidate_pair(
    a: _CandidateDoc,
    b: _CandidateDoc,
) -> tuple[float, list[str], str]:
    reasons: list[str] = []
    score = 0.0

    num_a = _normalize_identifier(a.profile.document_number if a.profile else None)
    num_b = _normalize_identifier(b.profile.document_number if b.profile else None)
    same_doc_number = bool(num_a and len(num_a) >= 3 and num_a == num_b)

    entities_a = _entity_set(a.profile)
    entities_b = _entity_set(b.profile)
    shared_entities = entities_a & entities_b

    if _about_different_subjects(a, b, same_doc_number=same_doc_number):
        return 0.0, [], VERSION_RELATION_SUPERSEDES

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

    stem_a = _stripped_filename_stem(a.filename)
    stem_b = _stripped_filename_stem(b.filename)
    stem_len = len(stem_a.replace(" ", ""))
    if (
        stem_a
        and stem_a == stem_b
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

    suggested_relation = (
        VERSION_RELATION_PERIODIC_SERIES
        if cat_a in _PERIODIC_CATEGORIES or cat_b in _PERIODIC_CATEGORIES
        else VERSION_RELATION_SUPERSEDES
    )
    return min(round(score, 3), 0.99), reasons, suggested_relation
