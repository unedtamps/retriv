"""Bitemporal helpers for document version membership.

A version member has two independent timelines:

- ``valid_from`` / ``valid_to`` -- the period over which the document is the
  "current" member of its version group (document time).
- ``linked_at`` / ``superseded_at`` -- when the link was recorded in the system
  (system time).

Everything here is pure and database-free so it can be reused by the write
paths, the read paths, and the Alembic backfill. Nothing changes for callers
that do not pass ``as_of``; the helpers only run when a caller opts in.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from app.db.models import VERSION_RELATION_SUPERSEDES

_EFFECTIVE_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:$|[T\s])")
_AS_OF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

AS_OF_FORMAT_ERROR = "as_of must be an ISO date in YYYY-MM-DD format"

TEMPORAL_STATUS_FUTURE = "FUTURE"
TEMPORAL_STATUS_RETIRED = "RETIRED"


def parse_effective_date(raw: str | None) -> date | None:
    """Parse a stored ``effective_date`` value into a calendar date.

    ``document_profiles.effective_date`` is free-form text. It is accepted when
    it starts with an ISO date (``YYYY-MM-DD``), optionally followed by a
    timestamp separator. Anything else (``"Q1 2026"``), a blank string, or a
    well-shaped but invalid calendar date (``"2026-02-30"``) yields ``None``.
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or not _EFFECTIVE_DATE_PREFIX_RE.match(candidate):
        return None
    try:
        return date.fromisoformat(candidate[:10])
    except ValueError:
        return None


def normalize_effective_date(raw: str | None) -> str | None:
    """Return ``effective_date`` as plain ``YYYY-MM-DD`` when it is parseable.

    Non-ISO text is preserved verbatim (trimmed) so downstream display and
    search text keep whatever the model extracted.
    """
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    parsed = parse_effective_date(trimmed)
    return parsed.isoformat() if parsed is not None else trimmed


def parse_as_of_date(raw: date | str | None) -> date | None:
    """Validate and coerce a caller-supplied ``as_of`` value.

    ``None`` stays ``None``. ``datetime`` values are rejected on purpose so a
    timestamp is never silently truncated to a day.
    """
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        candidate = raw.strip()
        if _AS_OF_RE.match(candidate):
            try:
                return date.fromisoformat(candidate)
            except ValueError:
                pass
    raise ValueError(AS_OF_FORMAT_ERROR)


def resolve_member_valid_from(
    *,
    effective_date: str | None,
    created_at: datetime | None,
    linked_at: datetime | None,
    period_label: str | None = None,
    filename: str | None = None,
) -> date:
    """Pick the day a version member became the current version.

    Preference order: the document's own effective date, then the last day of
    the period named by ``period_label`` (``Q2 FY2027`` -> 2027-06-30), then
    when the document entered the workspace, then when the version link was
    recorded. The last fallback is "now" so a member is never left without a
    start day.

    ``filename`` is accepted for call-site symmetry but deliberately ignored:
    a year in a bare filename (``policy-2025.pdf``) says nothing reliable about
    when the document took effect, so it must not outrank ``created_at``.
    """
    del filename
    parsed = parse_effective_date(effective_date)
    if parsed is not None:
        return parsed
    period_end = _period_label_end(period_label)
    if period_end is not None:
        return period_end
    if created_at is not None:
        return created_at.date()
    if linked_at is not None:
        return linked_at.date()
    return datetime.now(UTC).date()


def _period_label_end(period_label: str | None) -> date | None:
    """Last calendar day of a period label, or ``None`` when it has no period.

    Imported lazily because :mod:`app.documents.version_scoring` imports this
    module for effective-date parsing.
    """
    if not period_label:
        return None
    from app.documents.version_scoring import _parse_period_key, _period_end_date

    return _period_end_date(_parse_period_key(period_label))


def temporal_status_at(
    as_of: date,
    *,
    valid_from: date | None,
    valid_to: date | None,
    relation_kind: str = VERSION_RELATION_SUPERSEDES,
) -> str:
    """Describe a member's state at ``as_of``.

    - ``FUTURE`` -- the member had not become current yet.
    - ``RETIRED`` -- a superseding member replaced it on or before ``as_of``.
    - ``ACTIVE @ <date>`` -- it was the current member at ``as_of``.

    Periodic series never retire members, so they are either ``FUTURE`` or
    active regardless of the timestamp.
    """
    if valid_from is not None and valid_from > as_of:
        return TEMPORAL_STATUS_FUTURE
    if relation_kind == VERSION_RELATION_SUPERSEDES and valid_to is not None and valid_to <= as_of:
        return TEMPORAL_STATUS_RETIRED
    return f"ACTIVE @ {as_of.isoformat()}"
