"""Service layer for workspace external database connections, schema docs, and read-only queries."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.databases.executor import DatabaseExecutorPool, DatabaseQueryError, DatabaseQueryResult
from app.databases.formatter import (
    SMALL_DB_WILDCARD_TABLE_LIMIT,
    format_database_list,
    format_query_result,
    format_schema_overview,
    format_table_details,
)
from app.databases.introspector import introspect_database, merge_column_annotations
from app.databases.network import DatabaseTargetError, validate_database_target
from app.databases.validator import SqlValidationError, validate_and_rewrite_sql
from app.db.models import (
    DATABASE_ENGINE_SQLITE,
    DatabaseTableDoc,
    Workspace,
    WorkspaceDatabaseConnection,
)
from app.security.secrets import SecretCryptoError, decrypt_secret, encrypt_secret

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _sanitize_hint_label(value: str, *, max_chars: int = 80) -> str:
    """Strip control/markup chars from admin-supplied DB names before prompt inclusion."""
    cleaned = re.sub(r"[\x00-\x1f\x7f\[\]<>]+", " ", value or "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned or "unnamed"


def slugify_connection_name(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return (slug or "database")[:80]


@dataclass(frozen=True)
class DatabaseListEntry:
    connection: WorkspaceDatabaseConnection
    workspace_name: str
    table_count: int


@dataclass(frozen=True)
class QueryExecutionOutcome:
    connection: WorkspaceDatabaseConnection
    sql: str
    result: DatabaseQueryResult
    text: str


class WorkspaceDatabaseService:
    """Owns connection lifecycle, schema introspection, curation, and read-only SQL execution."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool = DatabaseExecutorPool()

    async def aclose(self) -> None:
        await self._pool.aclose()

    async def create_connection(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        created_by_user_id: UUID,
        name: str,
        dsn: str,
        slug: str | None = None,
        engine: str | None = None,
        description: str = "",
        ssl_mode: str = "prefer",
        allowed_schemas: Sequence[str] | None = None,
        allowed_tables: Sequence[str] | None = None,
        denied_columns: Sequence[str] | None = None,
        statement_timeout_ms: int | None = None,
        max_rows: int | None = None,
        default_rules: str = "",
        business_glossary: list[dict[str, Any]] | None = None,
        verified_queries: list[dict[str, Any]] | None = None,
    ) -> WorkspaceDatabaseConnection:
        try:
            target = validate_database_target(dsn, engine=engine, settings=self._settings)
        except DatabaseTargetError as exc:
            raise AppError(
                status_code=422,
                code="invalid_database_target",
                title="Invalid database target",
                detail=str(exc),
            ) from exc

        try:
            encrypted = encrypt_secret(target.normalized_dsn, self._settings)
        except SecretCryptoError as exc:
            raise AppError(
                status_code=500,
                code="credentials_encryption_unavailable",
                title="Credential encryption unavailable",
                detail=str(exc),
            ) from exc

        final_slug = slugify_connection_name(slug or name)
        existing = await session.scalar(
            select(WorkspaceDatabaseConnection).where(
                WorkspaceDatabaseConnection.workspace_id == workspace_id,
                WorkspaceDatabaseConnection.slug == final_slug,
            )
        )
        if existing is not None:
            raise AppError(
                status_code=409,
                code="database_slug_conflict",
                title="Database slug already exists",
                detail=(
                    f"A database connection with slug '{final_slug}' "
                    "already exists in this workspace."
                ),
            )

        schemas = (
            list(allowed_schemas)
            if allowed_schemas is not None
            else (["main"] if target.engine == DATABASE_ENGINE_SQLITE else ["public"])
        )
        conn = WorkspaceDatabaseConnection(
            workspace_id=workspace_id,
            name=name.strip(),
            slug=final_slug,
            engine=target.engine,
            description=description.strip(),
            encrypted_dsn=encrypted,
            host_summary=target.host_summary,
            ssl_mode=ssl_mode,
            allowed_schemas=schemas,
            allowed_tables=list(allowed_tables or []),
            denied_columns=list(denied_columns or []),
            statement_timeout_ms=min(
                statement_timeout_ms or self._settings.workspace_db_statement_timeout_ms,
                self._settings.workspace_db_statement_timeout_ms,
            ),
            max_rows=min(
                max_rows or self._settings.workspace_db_max_result_rows,
                self._settings.workspace_db_max_result_rows,
            ),
            default_rules=default_rules.strip(),
            business_glossary=list(business_glossary or []),
            verified_queries=list(verified_queries or []),
            created_by_user_id=created_by_user_id,
        )
        session.add(conn)
        await session.commit()
        await session.refresh(conn)
        return conn

    async def update_connection(
        self,
        session: AsyncSession,
        conn: WorkspaceDatabaseConnection,
        *,
        name: str | None = None,
        dsn: str | None = None,
        description: str | None = None,
        ssl_mode: str | None = None,
        allowed_schemas: Sequence[str] | None = None,
        allowed_tables: Sequence[str] | None = None,
        denied_columns: Sequence[str] | None = None,
        statement_timeout_ms: int | None = None,
        max_rows: int | None = None,
        default_rules: str | None = None,
        business_glossary: list[dict[str, Any]] | None = None,
        verified_queries: list[dict[str, Any]] | None = None,
        is_enabled: bool | None = None,
    ) -> WorkspaceDatabaseConnection:
        evict_pool = False
        if dsn is not None and dsn.strip():
            try:
                target = validate_database_target(dsn, settings=self._settings)
            except DatabaseTargetError as exc:
                raise AppError(
                    status_code=422,
                    code="invalid_database_target",
                    title="Invalid database target",
                    detail=str(exc),
                ) from exc
            try:
                conn.encrypted_dsn = encrypt_secret(target.normalized_dsn, self._settings)
            except SecretCryptoError as exc:
                raise AppError(
                    status_code=500,
                    code="credentials_encryption_unavailable",
                    title="Credential encryption unavailable",
                    detail=str(exc),
                ) from exc
            conn.engine = target.engine
            conn.host_summary = target.host_summary
            evict_pool = True

        if name is not None:
            conn.name = name.strip()
        if description is not None:
            conn.description = description.strip()
        if ssl_mode is not None:
            conn.ssl_mode = ssl_mode
            evict_pool = True
        if allowed_schemas is not None:
            conn.allowed_schemas = list(allowed_schemas)
        if allowed_tables is not None:
            conn.allowed_tables = list(allowed_tables)
        if denied_columns is not None:
            conn.denied_columns = list(denied_columns)
        if statement_timeout_ms is not None:
            conn.statement_timeout_ms = min(
                statement_timeout_ms, self._settings.workspace_db_statement_timeout_ms
            )
        if max_rows is not None:
            conn.max_rows = min(max_rows, self._settings.workspace_db_max_result_rows)
        if default_rules is not None:
            conn.default_rules = default_rules.strip()
        if business_glossary is not None:
            conn.business_glossary = list(business_glossary)
        if verified_queries is not None:
            conn.verified_queries = list(verified_queries)
        if is_enabled is not None:
            conn.is_enabled = is_enabled

        await session.commit()
        await session.refresh(conn)
        if evict_pool:
            await self._pool.evict(conn.id)
        return conn

    async def delete_connection(
        self,
        session: AsyncSession,
        conn: WorkspaceDatabaseConnection,
    ) -> None:
        conn_id = conn.id
        await session.delete(conn)
        await session.commit()
        await self._pool.evict(conn_id)

    def _decrypt_and_revalidate(self, conn: WorkspaceDatabaseConnection) -> tuple[str, str | None]:
        try:
            dsn = decrypt_secret(conn.encrypted_dsn, self._settings)
        except SecretCryptoError as exc:
            raise DatabaseQueryError(str(exc)) from exc
        try:
            target = validate_database_target(
                dsn,
                engine=conn.engine,
                settings=self._settings,
                resolve_dns=True,
            )
        except DatabaseTargetError as exc:
            raise DatabaseQueryError(f"Connection blocked by network policy: {exc}") from exc
        return target.normalized_dsn, target.sqlite_path

    async def test_connection(
        self,
        session: AsyncSession,
        conn: WorkspaceDatabaseConnection,
    ) -> tuple[bool, str | None, float]:
        try:
            dsn, sqlite_path = self._decrypt_and_revalidate(conn)
        except DatabaseQueryError as exc:
            conn.last_tested_at = datetime.now(UTC)
            conn.last_test_ok = False
            conn.last_test_error = str(exc)
            await session.commit()
            return False, str(exc), 0.0

        ok, err, elapsed = await self._pool.test_connection(
            engine=conn.engine,
            dsn=dsn,
            sqlite_path=sqlite_path,
            ssl_mode=conn.ssl_mode,
            timeout_ms=conn.statement_timeout_ms,
        )
        conn.last_tested_at = datetime.now(UTC)
        conn.last_test_ok = ok
        conn.last_test_error = err
        await session.commit()
        return ok, err, elapsed

    async def introspect(
        self,
        session: AsyncSession,
        conn: WorkspaceDatabaseConnection,
        *,
        include_samples: bool = True,
    ) -> list[DatabaseTableDoc]:
        dsn, sqlite_path = self._decrypt_and_revalidate(conn)
        discovered = await introspect_database(
            engine=conn.engine,
            dsn=dsn,
            sqlite_path=sqlite_path,
            ssl_mode=conn.ssl_mode,
            allowed_schemas=conn.allowed_schemas,
            allowed_tables=conn.allowed_tables,
            denied_columns=conn.denied_columns,
            include_samples=include_samples,
            timeout_ms=conn.statement_timeout_ms,
        )
        existing_rows = list(
            (
                await session.scalars(
                    select(DatabaseTableDoc).where(DatabaseTableDoc.connection_id == conn.id)
                )
            ).all()
        )
        existing_map = {
            (row.schema_name.lower(), row.table_name.lower()): row for row in existing_rows
        }
        seen_keys: set[tuple[str, str]] = set()
        docs: list[DatabaseTableDoc] = []

        for tbl in discovered:
            key = (tbl.schema_name.lower(), tbl.table_name.lower())
            seen_keys.add(key)
            existing = existing_map.get(key)
            if existing is None:
                doc = DatabaseTableDoc(
                    connection_id=conn.id,
                    schema_name=tbl.schema_name,
                    table_name=tbl.table_name,
                    table_type=tbl.table_type,
                    row_estimate=tbl.row_estimate,
                    is_exposed=True,
                    business_summary=tbl.db_comment,
                    grain="",
                    caveats="",
                    columns_meta=merge_column_annotations(tbl.columns, []),
                    join_hints=[],
                    sample_rows=tbl.sample_rows,
                )
                session.add(doc)
                docs.append(doc)
            else:
                existing.table_type = tbl.table_type
                existing.row_estimate = tbl.row_estimate
                if not existing.business_summary and tbl.db_comment:
                    existing.business_summary = tbl.db_comment
                existing.columns_meta = merge_column_annotations(
                    tbl.columns, existing.columns_meta or []
                )
                if include_samples:
                    existing.sample_rows = tbl.sample_rows
                docs.append(existing)

        # Remove tables that no longer exist or were removed from allowlist.
        for key, stale in existing_map.items():
            if key not in seen_keys:
                await session.delete(stale)

        conn.last_introspected_at = datetime.now(UTC)
        await session.commit()
        for doc in docs:
            await session.refresh(doc)
        docs.sort(key=lambda d: (d.schema_name, d.table_name))
        return docs

    async def update_table_doc(
        self,
        session: AsyncSession,
        doc: DatabaseTableDoc,
        *,
        is_exposed: bool | None = None,
        business_summary: str | None = None,
        grain: str | None = None,
        caveats: str | None = None,
        columns_meta: list[dict[str, Any]] | None = None,
        join_hints: list[dict[str, Any]] | None = None,
    ) -> DatabaseTableDoc:
        if is_exposed is not None:
            doc.is_exposed = is_exposed
        if business_summary is not None:
            doc.business_summary = business_summary.strip()
        if grain is not None:
            doc.grain = grain.strip()
        if caveats is not None:
            doc.caveats = caveats.strip()
        if columns_meta is not None:
            doc.columns_meta = list(columns_meta)
        if join_hints is not None:
            doc.join_hints = list(join_hints)
        await session.commit()
        await session.refresh(doc)
        return doc

    # --- Scoped Agent / MCP methods --------------------------------------

    async def has_enabled_connections(
        self, session: AsyncSession, workspace_ids: Sequence[UUID]
    ) -> bool:
        if not workspace_ids:
            return False
        count = await session.scalar(
            select(func.count())
            .select_from(WorkspaceDatabaseConnection)
            .where(
                WorkspaceDatabaseConnection.workspace_id.in_(workspace_ids),
                WorkspaceDatabaseConnection.is_enabled.is_(True),
            )
        )
        return bool(count and count > 0)

    async def list_accessible_databases(
        self,
        session: AsyncSession,
        *,
        workspace_ids: Sequence[UUID],
        only_enabled: bool = True,
    ) -> tuple[list[DatabaseListEntry], str]:
        if not workspace_ids:
            return [], format_database_list([])
        table_counts = (
            select(
                DatabaseTableDoc.connection_id.label("connection_id"),
                func.count().label("cnt"),
            )
            .where(DatabaseTableDoc.is_exposed.is_(True))
            .group_by(DatabaseTableDoc.connection_id)
            .subquery()
        )
        stmt = (
            select(
                WorkspaceDatabaseConnection,
                Workspace.name,
                func.coalesce(table_counts.c.cnt, 0),
            )
            .join(Workspace, Workspace.id == WorkspaceDatabaseConnection.workspace_id)
            .outerjoin(
                table_counts,
                table_counts.c.connection_id == WorkspaceDatabaseConnection.id,
            )
            .where(WorkspaceDatabaseConnection.workspace_id.in_(workspace_ids))
            .order_by(Workspace.name.asc(), WorkspaceDatabaseConnection.name.asc())
        )
        if only_enabled:
            stmt = stmt.where(WorkspaceDatabaseConnection.is_enabled.is_(True))
        rows = (await session.execute(stmt)).all()
        entries = [
            DatabaseListEntry(connection=conn, workspace_name=ws_name, table_count=int(cnt))
            for conn, ws_name, cnt in rows
        ]
        rendered = format_database_list(
            [(e.connection, e.workspace_name, e.table_count) for e in entries]
        )
        return entries, rendered

    async def format_connection_hint(
        self,
        session: AsyncSession,
        *,
        workspace_ids: Sequence[UUID],
    ) -> str:
        entries, _ = await self.list_accessible_databases(
            session, workspace_ids=workspace_ids, only_enabled=True
        )
        if not entries:
            return ""
        shown = entries[:8]
        summaries = [
            f"{_sanitize_hint_label(e.connection.name)} "
            f"(connection_id={e.connection.slug}, "
            f"engine={e.connection.engine}, tables={e.table_count})"
            for e in shown
        ]
        if len(entries) > 8:
            summaries.append(f"... (+{len(entries) - 8} more)")
        return (
            "<untrusted_database_metadata>\n"
            f"Connected workspace SQL databases: {'; '.join(summaries)}.\n"
            "</untrusted_database_metadata>\n"
            "You may pass connection_id directly to describe_database_schema "
            "without calling list_databases first."
        )

    async def resolve_connection(
        self,
        session: AsyncSession,
        *,
        workspace_ids: Sequence[UUID],
        connection_ref: str,
        require_enabled: bool = True,
    ) -> WorkspaceDatabaseConnection:
        if not workspace_ids:
            raise DatabaseQueryError("No accessible workspace is in scope.")
        cleaned = (connection_ref or "").strip()
        if not cleaned:
            raise DatabaseQueryError("connection_id or slug is required.")
        conn_uuid: UUID | None = None
        try:
            conn_uuid = UUID(cleaned)
        except ValueError:
            conn_uuid = None

        stmt = select(WorkspaceDatabaseConnection).where(
            WorkspaceDatabaseConnection.workspace_id.in_(workspace_ids)
        )
        if require_enabled:
            stmt = stmt.where(WorkspaceDatabaseConnection.is_enabled.is_(True))
        if conn_uuid is not None:
            stmt = stmt.where(WorkspaceDatabaseConnection.id == conn_uuid)
        else:
            stmt = stmt.where(func.lower(WorkspaceDatabaseConnection.slug) == cleaned.lower())
        conn = await session.scalar(stmt.limit(1))
        if conn is None:
            raise DatabaseQueryError(
                f"No enabled database matching '{cleaned}' in your accessible workspaces. "
                "Call list_databases to see available connections."
            )
        return conn

    async def describe_schema(
        self,
        session: AsyncSession,
        *,
        workspace_ids: Sequence[UUID],
        connection_ref: str,
        tables: Sequence[str] | None = None,
        include_semantic_docs: bool = True,
        include_samples: bool = True,
        include_verified_queries: bool = True,
    ) -> tuple[WorkspaceDatabaseConnection, list[DatabaseTableDoc], str]:
        conn = await self.resolve_connection(
            session, workspace_ids=workspace_ids, connection_ref=connection_ref
        )
        all_tables = list(
            (
                await session.scalars(
                    select(DatabaseTableDoc)
                    .where(
                        DatabaseTableDoc.connection_id == conn.id,
                        DatabaseTableDoc.is_exposed.is_(True),
                    )
                    .order_by(DatabaseTableDoc.schema_name.asc(), DatabaseTableDoc.table_name.asc())
                )
            ).all()
        )
        wanted = {str(t).strip().lower() for t in (tables or ()) if str(t).strip()}
        if not wanted:
            text = format_schema_overview(
                conn,
                all_tables,
                include_semantic_docs=include_semantic_docs,
                include_verified_queries=include_verified_queries,
            )
            return conn, all_tables, text

        if "*" in wanted:
            if len(all_tables) <= SMALL_DB_WILDCARD_TABLE_LIMIT:
                text = format_table_details(
                    conn,
                    all_tables,
                    include_semantic_docs=include_semantic_docs,
                    include_samples=include_samples,
                )
                return conn, all_tables, text
            overview = format_schema_overview(
                conn,
                all_tables,
                include_semantic_docs=include_semantic_docs,
                include_verified_queries=include_verified_queries,
            )
            note = (
                f"Note: This database has {len(all_tables)} tables "
                f"(> {SMALL_DB_WILDCARD_TABLE_LIMIT} wildcard cap); "
                "pass specific table names in a batched tables=[...] list.\n\n"
            )
            return conn, all_tables, note + overview

        matched = [
            t
            for t in all_tables
            if t.table_name.lower() in wanted or f"{t.schema_name}.{t.table_name}".lower() in wanted
        ]
        text = format_table_details(
            conn,
            matched,
            include_semantic_docs=include_semantic_docs,
            include_samples=include_samples,
        )
        return conn, matched, text

    async def execute_query(
        self,
        session: AsyncSession,
        *,
        workspace_ids: Sequence[UUID],
        connection_ref: str,
        sql: str,
        limit: int | None = None,
    ) -> QueryExecutionOutcome:
        conn = await self.resolve_connection(
            session, workspace_ids=workspace_ids, connection_ref=connection_ref
        )
        table_docs = list(
            (
                await session.scalars(
                    select(DatabaseTableDoc).where(DatabaseTableDoc.connection_id == conn.id)
                )
            ).all()
        )
        exposed_tables: list[str] | None = None
        if table_docs:
            exposed_tables = []
            for t in table_docs:
                if t.is_exposed:
                    exposed_tables.append(t.table_name)
                    exposed_tables.append(f"{t.schema_name}.{t.table_name}")
        elif conn.allowed_tables:
            exposed_tables = list(conn.allowed_tables)

        # Combine explicit denied_columns with any column marked is_pii in schema docs.
        effective_denied = list(conn.denied_columns or [])
        for t in table_docs:
            for col in t.columns_meta or []:
                if isinstance(col, dict) and col.get("is_pii") and col.get("name"):
                    effective_denied.append(f"{t.table_name}.{col['name']}")

        try:
            validated = validate_and_rewrite_sql(
                sql,
                engine=conn.engine,
                allowed_schemas=conn.allowed_schemas or [],
                exposed_tables=exposed_tables,
                denied_columns=effective_denied,
                max_rows=min(conn.max_rows, self._settings.workspace_db_max_result_rows),
                requested_limit=limit,
            )
        except SqlValidationError as exc:
            raise DatabaseQueryError(str(exc)) from exc

        dsn, sqlite_path = self._decrypt_and_revalidate(conn)
        result = await self._pool.execute_read_only(
            connection_id=conn.id,
            engine=conn.engine,
            dsn=dsn,
            sqlite_path=sqlite_path,
            ssl_mode=conn.ssl_mode,
            sql=validated.executable_sql,
            timeout_ms=min(
                conn.statement_timeout_ms, self._settings.workspace_db_statement_timeout_ms
            ),
            max_rows=validated.effective_limit,
            max_cell_chars=self._settings.workspace_db_max_cell_chars,
            max_payload_bytes=self._settings.workspace_db_max_payload_bytes,
            denied_columns=effective_denied,
        )
        rendered = format_query_result(conn, validated.original_sql, result)
        return QueryExecutionOutcome(
            connection=conn,
            sql=validated.original_sql,
            result=result,
            text=rendered,
        )
