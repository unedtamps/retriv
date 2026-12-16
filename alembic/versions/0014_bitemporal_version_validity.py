"""Add bitemporal validity intervals to document version members.

Each ``document_version_members`` row now records when a document became the
current version of its group (``valid_from``), when a newer version replaced it
(``valid_to``), and the system time at which that replacement was recorded
(``superseded_at``). Together with the existing ``linked_at`` this makes the
version timeline queryable both by document time and by system time, which is
what ``as_of`` filtering needs.

Existing rows are backfilled from the data already available:

- ``valid_from`` prefers ``document_profiles.effective_date`` (normalized to
  ``YYYY-MM-DD`` when parseable), then ``document_workspaces.created_at``, then
  ``document_version_members.linked_at``.
- ``supersedes`` groups retire every member except the latest one, whose
  ``valid_to``/``superseded_at`` stay NULL.
- ``periodic_series`` groups never retire members, so only ``valid_from`` is
  populated.

Revision ID: 0014_bitemporal_version_validity
Revises: 0013_telegram_api_key_login
Create Date: 2026-12-15
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from alembic import op

revision: str = "0014_bitemporal_version_validity"
down_revision: str | None = "0013_telegram_api_key_login"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EFFECTIVE_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:$|[T\s])")

_VALIDITY_INDEX = "ix_document_version_members_workspace_validity"
_PROFILE_DATE_INDEX = "ix_document_profiles_effective_date"

_MEMBERS = sa.table(
    "document_version_members",
    sa.column("workspace_id", sa.Uuid()),
    sa.column("document_id", sa.Uuid()),
    sa.column("group_id", sa.Uuid()),
    sa.column("version_rank", sa.Integer()),
    sa.column("linked_at", sa.DateTime(timezone=True)),
    sa.column("valid_from", sa.Date()),
    sa.column("valid_to", sa.Date()),
    sa.column("superseded_at", sa.DateTime(timezone=True)),
)
_GROUPS = sa.table(
    "document_version_groups",
    sa.column("id", sa.Uuid()),
    sa.column("relation_kind", sa.String()),
)
_WORKSPACES = sa.table(
    "document_workspaces",
    sa.column("workspace_id", sa.Uuid()),
    sa.column("document_id", sa.Uuid()),
    sa.column("created_at", sa.DateTime(timezone=True)),
)
_PROFILES = sa.table(
    "document_profiles",
    sa.column("document_id", sa.Uuid()),
    sa.column("effective_date", sa.String()),
)


def _normalize_effective_date(raw: Any) -> str | None:
    """Mirror ``app.documents.version_temporal.normalize_effective_date``.

    Kept local so the migration does not depend on application code that may
    change after this revision ships.
    """
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed or not _EFFECTIVE_DATE_PREFIX_RE.match(trimmed):
        return None
    try:
        return date.fromisoformat(trimmed[:10]).isoformat()
    except ValueError:
        return None


def _as_date(raw: Any) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    return None


def _resolve_valid_from(
    *,
    effective_date: Any,
    created_at: Any,
    linked_at: Any,
) -> date:
    normalized = _normalize_effective_date(effective_date)
    if normalized is not None:
        return date.fromisoformat(normalized)
    for candidate in (created_at, linked_at):
        resolved = _as_date(candidate)
        if resolved is not None:
            return resolved
    return datetime.now(UTC).date()


def _normalize_profile_effective_dates(conn: sa.Connection) -> None:
    rows = conn.execute(
        sa.select(_PROFILES.c.document_id, _PROFILES.c.effective_date).where(
            _PROFILES.c.effective_date.is_not(None)
        )
    ).all()
    for document_id, raw in rows:
        normalized = _normalize_effective_date(raw)
        if normalized is None or normalized == raw:
            continue
        conn.execute(
            sa.update(_PROFILES)
            .where(_PROFILES.c.document_id == document_id)
            .values(effective_date=normalized)
        )


def _load_member_rows(conn: sa.Connection) -> list[Any]:
    statement = (
        sa.select(
            _MEMBERS.c.workspace_id,
            _MEMBERS.c.document_id,
            _MEMBERS.c.group_id,
            _MEMBERS.c.version_rank,
            _MEMBERS.c.linked_at,
            _WORKSPACES.c.created_at,
            _PROFILES.c.effective_date,
            _GROUPS.c.relation_kind,
        )
        .select_from(
            _MEMBERS.join(_GROUPS, _GROUPS.c.id == _MEMBERS.c.group_id)
            .join(
                _WORKSPACES,
                sa.and_(
                    _WORKSPACES.c.workspace_id == _MEMBERS.c.workspace_id,
                    _WORKSPACES.c.document_id == _MEMBERS.c.document_id,
                ),
            )
            .outerjoin(_PROFILES, _PROFILES.c.document_id == _MEMBERS.c.document_id)
        )
        .order_by(
            _MEMBERS.c.group_id,
            _MEMBERS.c.version_rank.asc(),
            _MEMBERS.c.linked_at.asc(),
            _MEMBERS.c.document_id.asc(),
        )
    )
    return list(conn.execute(statement).all())


def _backfill_member_validity(conn: sa.Connection) -> None:
    grouped: dict[UUID, list[Any]] = {}
    for row in _load_member_rows(conn):
        grouped.setdefault(row.group_id, []).append(row)

    for group_id, rows in grouped.items():
        relation_kind = rows[0].relation_kind
        valid_from_days = [
            _resolve_valid_from(
                effective_date=row.effective_date,
                created_at=row.created_at,
                linked_at=row.linked_at,
            )
            for row in rows
        ]
        for index, row in enumerate(rows):
            valid_to: date | None = None
            superseded_at: datetime | None = None
            if relation_kind == "supersedes" and index < len(rows) - 1:
                valid_to = valid_from_days[index + 1]
                superseded_at = rows[index + 1].linked_at
            conn.execute(
                sa.update(_MEMBERS)
                .where(
                    _MEMBERS.c.workspace_id == row.workspace_id,
                    _MEMBERS.c.document_id == row.document_id,
                    _MEMBERS.c.group_id == group_id,
                )
                .values(
                    valid_from=valid_from_days[index],
                    valid_to=valid_to,
                    superseded_at=superseded_at,
                )
            )


def upgrade() -> None:
    op.add_column(
        "document_version_members",
        sa.Column("valid_from", sa.Date(), nullable=True),
    )
    op.add_column(
        "document_version_members",
        sa.Column("valid_to", sa.Date(), nullable=True),
    )
    op.add_column(
        "document_version_members",
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        _VALIDITY_INDEX,
        "document_version_members",
        ["workspace_id", "valid_from", "valid_to"],
    )
    op.create_index(
        _PROFILE_DATE_INDEX,
        "document_profiles",
        ["effective_date"],
    )

    conn = op.get_bind()
    _normalize_profile_effective_dates(conn)
    _backfill_member_validity(conn)


def downgrade() -> None:
    op.drop_index(_PROFILE_DATE_INDEX, table_name="document_profiles")
    op.drop_index(_VALIDITY_INDEX, table_name="document_version_members")
    op.drop_column("document_version_members", "superseded_at")
    op.drop_column("document_version_members", "valid_to")
    op.drop_column("document_version_members", "valid_from")
