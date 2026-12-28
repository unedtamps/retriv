from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WorkspaceMembership
from app.security.authorization import ROLE_PERMISSIONS

SEARCHABLE_ROLES: tuple[str, ...] = tuple(
    role for role, permissions in ROLE_PERMISSIONS.items() if "search_context" in permissions
)


async def searchable_workspace_ids(session: AsyncSession, user_id: UUID) -> list[UUID]:
    result = await session.scalars(
        select(WorkspaceMembership.workspace_id)
        .where(
            WorkspaceMembership.user_id == user_id,
            WorkspaceMembership.role.in_(SEARCHABLE_ROLES),
        )
        .order_by(WorkspaceMembership.workspace_id)
    )
    return list(result.all())
