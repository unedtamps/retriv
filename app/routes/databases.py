"""Workspace external database connection & schema-doc curation REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.databases.executor import DatabaseQueryError
from app.databases.service import WorkspaceDatabaseService
from app.db.models import DatabaseTableDoc, User, WorkspaceDatabaseConnection
from app.db.session import get_session
from app.security.auth import get_current_user
from app.security.authorization import load_workspace_access

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/databases", tags=["databases"])


def _get_db_service(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> WorkspaceDatabaseService:
    svc = getattr(request.app.state, "database_service", None)
    if svc is None:
        svc = WorkspaceDatabaseService(settings)
        request.app.state.database_service = svc
    return svc


class GlossaryItemPayload(BaseModel):
    term: str = Field(min_length=1, max_length=120)
    definition: str = Field(min_length=1, max_length=2000)
    formula_sql: str = Field(default="", max_length=2000)


class VerifiedQueryPayload(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    sql: str = Field(min_length=1, max_length=8000)
    notes: str = Field(default="", max_length=1000)


class CreateDatabaseConnectionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=80)
    dsn: str = Field(min_length=1, max_length=2000)
    engine: Literal["postgresql", "sqlite"] | None = None
    description: str = Field(default="", max_length=2000)
    ssl_mode: Literal["disable", "prefer", "require", "verify-ca", "verify-full"] = "prefer"
    allowed_schemas: list[str] | None = None
    allowed_tables: list[str] = Field(default_factory=list)
    denied_columns: list[str] = Field(default_factory=list)
    statement_timeout_ms: int | None = Field(default=None, ge=500, le=60_000)
    max_rows: int | None = Field(default=None, ge=1, le=2_000)
    default_rules: str = Field(default="", max_length=8000)
    business_glossary: list[GlossaryItemPayload] = Field(default_factory=list)
    verified_queries: list[VerifiedQueryPayload] = Field(default_factory=list)


class UpdateDatabaseConnectionRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    dsn: str | None = Field(default=None, max_length=2000)
    description: str | None = Field(default=None, max_length=2000)
    ssl_mode: Literal["disable", "prefer", "require", "verify-ca", "verify-full"] | None = None
    allowed_schemas: list[str] | None = None
    allowed_tables: list[str] | None = None
    denied_columns: list[str] | None = None
    statement_timeout_ms: int | None = Field(default=None, ge=500, le=60_000)
    max_rows: int | None = Field(default=None, ge=1, le=2_000)
    default_rules: str | None = Field(default=None, max_length=8000)
    business_glossary: list[GlossaryItemPayload] | None = None
    verified_queries: list[VerifiedQueryPayload] | None = None
    is_enabled: bool | None = None


class UpdateTableDocRequest(BaseModel):
    is_exposed: bool | None = None
    business_summary: str | None = Field(default=None, max_length=4000)
    grain: str | None = Field(default=None, max_length=1000)
    caveats: str | None = Field(default=None, max_length=4000)
    columns_meta: list[dict[str, Any]] | None = None
    join_hints: list[dict[str, Any]] | None = None


class PreviewQueryRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=16_000)
    limit: int | None = Field(default=50, ge=1, le=500)


class DatabaseTableDocResponse(BaseModel):
    id: UUID
    connection_id: UUID
    schema_name: str
    table_name: str
    table_type: str
    row_estimate: int | None
    is_exposed: bool
    business_summary: str
    grain: str
    caveats: str
    columns_meta: list[dict[str, Any]]
    join_hints: list[dict[str, Any]]
    sample_rows: list[dict[str, Any]]
    updated_at: datetime


class DatabaseConnectionResponse(BaseModel):
    id: UUID
    workspace_id: UUID
    name: str
    slug: str
    engine: str
    description: str
    host_summary: str
    ssl_mode: str
    allowed_schemas: list[str]
    allowed_tables: list[str]
    denied_columns: list[str]
    statement_timeout_ms: int
    max_rows: int
    default_rules: str
    business_glossary: list[dict[str, Any]]
    verified_queries: list[dict[str, Any]]
    is_enabled: bool
    table_count: int = 0
    last_tested_at: datetime | None
    last_test_ok: bool | None
    last_test_error: str | None
    last_introspected_at: datetime | None
    created_at: datetime
    updated_at: datetime


class DatabaseTestResponse(BaseModel):
    ok: bool
    error: str | None = None
    elapsed_ms: float


class DatabasePreviewResponse(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float


def _serialize_connection(
    conn: WorkspaceDatabaseConnection, *, table_count: int = 0
) -> DatabaseConnectionResponse:
    return DatabaseConnectionResponse(
        id=conn.id,
        workspace_id=conn.workspace_id,
        name=conn.name,
        slug=conn.slug,
        engine=conn.engine,
        description=conn.description,
        host_summary=conn.host_summary,
        ssl_mode=conn.ssl_mode,
        allowed_schemas=list(conn.allowed_schemas or []),
        allowed_tables=list(conn.allowed_tables or []),
        denied_columns=list(conn.denied_columns or []),
        statement_timeout_ms=conn.statement_timeout_ms,
        max_rows=conn.max_rows,
        default_rules=conn.default_rules,
        business_glossary=list(conn.business_glossary or []),
        verified_queries=list(conn.verified_queries or []),
        is_enabled=conn.is_enabled,
        table_count=table_count,
        last_tested_at=conn.last_tested_at,
        last_test_ok=conn.last_test_ok,
        last_test_error=conn.last_test_error,
        last_introspected_at=conn.last_introspected_at,
        created_at=conn.created_at,
        updated_at=conn.updated_at,
    )


def _serialize_table_doc(doc: DatabaseTableDoc) -> DatabaseTableDocResponse:
    return DatabaseTableDocResponse(
        id=doc.id,
        connection_id=doc.connection_id,
        schema_name=doc.schema_name,
        table_name=doc.table_name,
        table_type=doc.table_type,
        row_estimate=doc.row_estimate,
        is_exposed=doc.is_exposed,
        business_summary=doc.business_summary,
        grain=doc.grain,
        caveats=doc.caveats,
        columns_meta=list(doc.columns_meta or []),
        join_hints=list(doc.join_hints or []),
        sample_rows=list(doc.sample_rows or []),
        updated_at=doc.updated_at,
    )


async def _load_connection_or_404(
    session: AsyncSession, *, workspace_id: UUID, connection_id: UUID
) -> WorkspaceDatabaseConnection:
    conn = await session.scalar(
        select(WorkspaceDatabaseConnection).where(
            WorkspaceDatabaseConnection.id == connection_id,
            WorkspaceDatabaseConnection.workspace_id == workspace_id,
        )
    )
    if conn is None:
        raise AppError(
            status_code=404,
            code="database_connection_not_found",
            title="Database connection not found",
            detail="The requested database connection does not exist in this workspace.",
        )
    return conn


@router.get("", response_model=list[DatabaseConnectionResponse])
async def list_connections(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[DatabaseConnectionResponse]:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="read"
    )
    table_counts = (
        select(
            DatabaseTableDoc.connection_id.label("connection_id"),
            func.count().label("cnt"),
        )
        .group_by(DatabaseTableDoc.connection_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(WorkspaceDatabaseConnection, func.coalesce(table_counts.c.cnt, 0))
            .outerjoin(
                table_counts,
                table_counts.c.connection_id == WorkspaceDatabaseConnection.id,
            )
            .where(WorkspaceDatabaseConnection.workspace_id == workspace_id)
            .order_by(WorkspaceDatabaseConnection.name.asc())
        )
    ).all()
    return [_serialize_connection(conn, table_count=int(cnt)) for conn, cnt in rows]


@router.post("", response_model=DatabaseConnectionResponse, status_code=status.HTTP_201_CREATED)
async def create_connection(
    workspace_id: UUID,
    payload: CreateDatabaseConnectionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> DatabaseConnectionResponse:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="manage_databases"
    )
    conn = await service.create_connection(
        session,
        workspace_id=workspace_id,
        created_by_user_id=current_user.id,
        name=payload.name,
        slug=payload.slug,
        dsn=payload.dsn,
        engine=payload.engine,
        description=payload.description,
        ssl_mode=payload.ssl_mode,
        allowed_schemas=payload.allowed_schemas,
        allowed_tables=payload.allowed_tables,
        denied_columns=payload.denied_columns,
        statement_timeout_ms=payload.statement_timeout_ms,
        max_rows=payload.max_rows,
        default_rules=payload.default_rules,
        business_glossary=[item.model_dump() for item in payload.business_glossary],
        verified_queries=[item.model_dump() for item in payload.verified_queries],
    )
    return _serialize_connection(conn, table_count=0)


@router.patch("/{connection_id}", response_model=DatabaseConnectionResponse)
async def update_connection(
    workspace_id: UUID,
    connection_id: UUID,
    payload: UpdateDatabaseConnectionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> DatabaseConnectionResponse:
    # Credentials/security fields require owner (manage_databases); pure schema-doc fields
    # (description, default_rules, glossary, verified_queries) allow editor (curate_database_docs).
    needs_owner = any(
        val is not None
        for val in (
            payload.name,
            payload.dsn,
            payload.ssl_mode,
            payload.allowed_schemas,
            payload.allowed_tables,
            payload.denied_columns,
            payload.statement_timeout_ms,
            payload.max_rows,
            payload.is_enabled,
        )
    )
    await load_workspace_access(
        session,
        workspace_id=workspace_id,
        user=current_user,
        permission="manage_databases" if needs_owner else "curate_database_docs",
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    updated = await service.update_connection(
        session,
        conn,
        name=payload.name,
        dsn=payload.dsn,
        description=payload.description,
        ssl_mode=payload.ssl_mode,
        allowed_schemas=payload.allowed_schemas,
        allowed_tables=payload.allowed_tables,
        denied_columns=payload.denied_columns,
        statement_timeout_ms=payload.statement_timeout_ms,
        max_rows=payload.max_rows,
        default_rules=payload.default_rules,
        business_glossary=(
            [item.model_dump() for item in payload.business_glossary]
            if payload.business_glossary is not None
            else None
        ),
        verified_queries=(
            [item.model_dump() for item in payload.verified_queries]
            if payload.verified_queries is not None
            else None
        ),
        is_enabled=payload.is_enabled,
    )
    cnt = int(
        await session.scalar(
            select(func.count())
            .select_from(DatabaseTableDoc)
            .where(DatabaseTableDoc.connection_id == updated.id)
        )
        or 0
    )
    return _serialize_connection(updated, table_count=cnt)


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection(
    workspace_id: UUID,
    connection_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> Response:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="manage_databases"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    await service.delete_connection(session, conn)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connection_id}/test", response_model=DatabaseTestResponse)
async def test_connection(
    workspace_id: UUID,
    connection_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> DatabaseTestResponse:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="manage_databases"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    ok, err, elapsed = await service.test_connection(session, conn)
    return DatabaseTestResponse(ok=ok, error=err, elapsed_ms=elapsed)


@router.post("/{connection_id}/introspect", response_model=list[DatabaseTableDocResponse])
async def introspect_connection(
    workspace_id: UUID,
    connection_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
    include_samples: bool = True,
) -> list[DatabaseTableDocResponse]:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="curate_database_docs"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    try:
        docs = await service.introspect(session, conn, include_samples=include_samples)
    except DatabaseQueryError as exc:
        raise AppError(
            status_code=422,
            code="database_introspection_failed",
            title="Database introspection failed",
            detail=str(exc),
        ) from exc
    return [_serialize_table_doc(doc) for doc in docs]


@router.get("/{connection_id}/tables", response_model=list[DatabaseTableDocResponse])
async def list_table_docs(
    workspace_id: UUID,
    connection_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[DatabaseTableDocResponse]:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="read"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    docs = list(
        (
            await session.scalars(
                select(DatabaseTableDoc)
                .where(DatabaseTableDoc.connection_id == conn.id)
                .order_by(DatabaseTableDoc.schema_name.asc(), DatabaseTableDoc.table_name.asc())
            )
        ).all()
    )
    return [_serialize_table_doc(doc) for doc in docs]


@router.patch("/{connection_id}/tables/{table_doc_id}", response_model=DatabaseTableDocResponse)
async def update_table_doc(
    workspace_id: UUID,
    connection_id: UUID,
    table_doc_id: UUID,
    payload: UpdateTableDocRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> DatabaseTableDocResponse:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="curate_database_docs"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    doc = await session.scalar(
        select(DatabaseTableDoc).where(
            DatabaseTableDoc.id == table_doc_id,
            DatabaseTableDoc.connection_id == conn.id,
        )
    )
    if doc is None:
        raise AppError(
            status_code=404,
            code="database_table_doc_not_found",
            title="Table documentation not found",
            detail="The requested table documentation record does not exist.",
        )
    updated = await service.update_table_doc(
        session,
        doc,
        is_exposed=payload.is_exposed,
        business_summary=payload.business_summary,
        grain=payload.grain,
        caveats=payload.caveats,
        columns_meta=payload.columns_meta,
        join_hints=payload.join_hints,
    )
    return _serialize_table_doc(updated)


@router.post("/{connection_id}/query", response_model=DatabasePreviewResponse)
async def preview_query(
    workspace_id: UUID,
    connection_id: UUID,
    payload: PreviewQueryRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkspaceDatabaseService, Depends(_get_db_service)],
) -> DatabasePreviewResponse:
    await load_workspace_access(
        session, workspace_id=workspace_id, user=current_user, permission="read"
    )
    conn = await _load_connection_or_404(
        session, workspace_id=workspace_id, connection_id=connection_id
    )
    try:
        outcome = await service.execute_query(
            session,
            workspace_ids=[workspace_id],
            connection_ref=str(conn.id),
            sql=payload.sql,
            limit=payload.limit,
        )
    except DatabaseQueryError as exc:
        raise AppError(
            status_code=422,
            code="database_query_rejected",
            title="Database query rejected",
            detail=str(exc),
        ) from exc
    return DatabasePreviewResponse(
        columns=outcome.result.columns,
        rows=outcome.result.rows,
        row_count=outcome.result.row_count,
        truncated=outcome.result.truncated,
        elapsed_ms=outcome.result.elapsed_ms,
    )
