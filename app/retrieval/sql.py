"""Read-only SQL over row-stored files, scoped by the database rather than by the query.

The agent writes SQL, so the isolation cannot live in the statement. It lives
in four places, and this module is where three of them are applied:

1. Row Level Security on ``document_rows`` reads the scope from a session
   setting this module sets. The model's SQL never carries a workspace
   predicate and never has to, so there is no version of it that omits one.
2. The connection is refused outright if its role can bypass RLS. Without
   that check a misconfigured DSN pointing at the application role would
   silently disable the whole arrangement, because that role is a superuser.
3. The transaction is read-only with a statement timeout.
4. The statement is checked to touch only allowlisted tables, which is a
   defence against reading things RLS does not cover.

Layer 4 is the weakest and the only one that inspects model output. It exists
because RLS governs ``document_rows`` and nothing else: without it a query
naming ``workspaces`` or ``pg_authid`` would be refused by grants rather than
by this code, and a role granted more than intended would be read silently.

``set_config`` is used rather than ``SET LOCAL`` because a bind parameter is
not accepted in a SET statement, and the scope value has to be an array
literal for the policy's ``uuid[]`` cast.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db.models import RUN_READY, Document, DocumentWorkspace, ProcessingRun
from app.sections import LIKE_ESCAPE

if TYPE_CHECKING:
    from app.retrieval.schemas import ContextSource

_REQUIRED_COLUMNS = (
    "id",
    "origin_workspace_id",
    "document_id",
    "processing_run_id",
    "row_number",
    "sheet",
    "data",
)
_ALLOWED_TABLES = frozenset({"document_rows", "documents"})

ROW_STORED_MEDIA_TYPES = (
    "text/csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/json",
)
"""Media types whose content is stored as rows, not chunks."""


CATALOGUE_PAGE = 100


def _render_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)


def escape_like(value: str) -> str:
    for character in ("\\", "%", "_"):
        value = value.replace(character, "\\" + character)
    return value


_SQL_COMMENT_OR_STRING = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'",
    re.DOTALL,
)
_IDENT = r'(?:"(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_$]*)'
_IDENT_PART = re.compile(_IDENT)
_QUALIFIED_IDENT = rf"{_IDENT}(?:\s*\.\s*{_IDENT})*"
_TABLE_REFERENCE = re.compile(
    rf"\b(?:from|join)\s+(?:only\s+)?({_QUALIFIED_IDENT})",
    re.IGNORECASE,
)
_CTE_NAME = re.compile(
    rf"(?:\bwith(?:\s+recursive)?\b|,)\s*({_IDENT})\s*(?:\([^)]*\))?\s+as\s*(?:(?:not\s+)?materialized\s+)?\(",
    re.IGNORECASE,
)
_STATEMENT_END = re.compile(r";\s*\S")


def _strip_comments_and_strings(sql: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        text = match.group(0)
        return "''" if text.startswith("'") else " "

    return _SQL_COMMENT_OR_STRING.sub(_replace, sql).strip()


def _unquote_ident(ident: str) -> str:
    cleaned = ident.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1].replace('""', '"')
    return cleaned.lower()


class RowQueryError(Exception):
    """The generated query could not be run safely."""


@dataclass(frozen=True)
class RowResult:
    chunk_id: UUID
    workspace_id: UUID
    document_id: UUID
    processing_run_id: UUID
    row_number: int
    data: dict[str, object]
    columns: list[str]
    sheet: str = ""

    def as_source(self, filename: str | None) -> "ContextSource":
        from app.retrieval.schemas import ContextSource

        rendered = " | ".join(
            f"{column}={_render_cell(self.data.get(column))}" for column in self.columns
        )
        return ContextSource(
            workspace_id=self.workspace_id,
            document_id=self.document_id,
            processing_run_id=self.processing_run_id,
            chunk_id=self.chunk_id,
            ordinal=self.row_number,
            score=1.0,
            content_hash="",
            filename=filename,
            section_path=[],
            page_numbers=[],
            text=rendered,
        )


@dataclass(frozen=True)
class CatalogueEntry:
    document_id: UUID
    workspace_id: UUID
    processing_run_id: UUID
    filename: str
    row_count: int
    columns: list[str]
    sheet: str = ""
    media_type: str = ""


@dataclass(frozen=True)
class Catalogue:
    entries: list[CatalogueEntry]
    hidden: int

    @property
    def filenames(self) -> dict[UUID, str]:
        return {entry.document_id: entry.filename for entry in self.entries}


@dataclass(frozen=True)
class RowQueryResult:
    sources: list[RowResult]
    values: list[dict[str, Any]]
    columns: list[str]
    truncated: bool = False
    filenames: dict[UUID, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.sources or self.values)


def _require_one_document(result: RowQueryResult) -> None:
    sources = {(source.document_id, source.sheet) for source in result.sources}
    if len(sources) <= 1:
        return
    listed = ", ".join(
        f"{document_id}/{sheet or 'csv'}" for document_id, sheet in sorted(sources, key=str)
    )
    raise RowQueryError(
        f"rows came from {len(sources)} files or sheets ({listed}); query one "
        "file and one sheet at a time by filtering on document_id and, for a "
        "workbook, sheet"
    )


def catalogue_entries(csv_columns: object, total_rows: int) -> list[tuple[str, list[str], int]]:
    if not isinstance(csv_columns, list) or not csv_columns:
        return [("", [], total_rows)]
    entries: list[tuple[str, list[str], int]] = []
    for item in csv_columns:
        if not isinstance(item, dict):
            return [("", [str(column) for column in csv_columns], total_rows)]
        entries.append(
            (
                str(item.get("sheet", "") or ""),
                [str(column) for column in item.get("columns", []) or []],
                int(item.get("rows", 0) or 0),
            )
        )
    return entries


class CatalogueReader:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def queryable_files(
        self,
        *,
        workspace_ids: tuple[UUID, ...],
        offset: int = 0,
        limit: int = CATALOGUE_PAGE,
        pattern: str | None = None,
    ) -> Catalogue:
        if not workspace_ids:
            return Catalogue(entries=[], hidden=0)

        statement = (
            select(
                Document.id,
                DocumentWorkspace.workspace_id,
                ProcessingRun.id,
                DocumentWorkspace.filename,
                ProcessingRun.row_count,
                ProcessingRun.csv_columns,
                Document.detected_media_type,
            )
            .join(
                DocumentWorkspace,
                DocumentWorkspace.document_id == Document.id,
            )
            .join(ProcessingRun, ProcessingRun.id == Document.active_processing_run_id)
            .where(
                DocumentWorkspace.workspace_id.in_(workspace_ids),
                DocumentWorkspace.deleted_at.is_(None),
                Document.deleted_at.is_(None),
                Document.detected_media_type.in_(ROW_STORED_MEDIA_TYPES),
                ProcessingRun.status == RUN_READY,
            )
            .order_by(DocumentWorkspace.filename, Document.id)
        )
        if pattern:
            statement = statement.where(
                DocumentWorkspace.filename.ilike(f"%{escape_like(pattern)}%", escape=LIKE_ESCAPE)
            )

        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        entries = [
            CatalogueEntry(
                document_id=row[0],
                workspace_id=row[1],
                processing_run_id=row[2],
                filename=row[3],
                row_count=sheet_rows,
                columns=columns,
                sheet=sheet_name,
                media_type=str(row[6] or ""),
            )
            for row in (tuple(row) for row in rows)
            for sheet_name, columns, sheet_rows in catalogue_entries(row[5], int(row[4] or 0))
        ]
        started = max(0, offset)
        page = entries[started : started + max(1, min(limit, CATALOGUE_PAGE))]
        return Catalogue(entries=page, hidden=max(0, len(entries) - len(page)))

    async def filenames(
        self, *, workspace_ids: tuple[UUID, ...], document_ids: set[UUID]
    ) -> dict[UUID, str]:
        from sqlalchemy import select as sa_select

        from app.db.models import Document, DocumentWorkspace

        if not workspace_ids or not document_ids:
            return {}
        async with self._session_factory() as session:
            rows = await session.execute(
                sa_select(Document.id, DocumentWorkspace.filename)
                .join(
                    DocumentWorkspace,
                    DocumentWorkspace.document_id == Document.id,
                )
                .where(
                    Document.id.in_(document_ids),
                    DocumentWorkspace.workspace_id.in_(workspace_ids),
                    DocumentWorkspace.deleted_at.is_(None),
                    Document.deleted_at.is_(None),
                )
                .order_by(Document.id, DocumentWorkspace.workspace_id)
            )
            result: dict[UUID, str] = {}
            for document_id, filename in rows:
                result.setdefault(document_id, filename)
            return result


class RowQuery:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        statement_timeout_ms: int,
        max_result_rows: int,
    ) -> None:
        self._engine = engine
        self._statement_timeout_ms = statement_timeout_ms
        self._max_result_rows = max_result_rows

    @classmethod
    def from_url(cls, url: str, *, statement_timeout_ms: int, max_result_rows: int) -> "RowQuery":
        return cls(
            create_async_engine(url, pool_pre_ping=True),
            statement_timeout_ms=statement_timeout_ms,
            max_result_rows=max_result_rows,
        )

    async def verify_reader(self) -> None:
        """Refuse a connection whose role ignores row-level security.

        A superuser or a role with BYPASSRLS sees every row regardless of the
        scope setting, so running on one would make the policy decorative
        while appearing to be enforced. Failing at startup is better than
        discovering it from a cross-tenant count.
        """
        async with self._engine.connect() as connection:
            result = await connection.execute(
                text("select rolsuper, rolbypassrls from pg_roles where rolname = current_user")
            )
            row = result.first()
        if row is None:
            raise RowQueryError("The configured SQL role does not exist")
        if bool(row[0]) or bool(row[1]):
            raise RowQueryError(
                "The SQL role can bypass row-level security, so workspace "
                "scoping would not apply. Point sql_database_url at a "
                "dedicated read-only role."
            )

    async def run(self, sql: str, *, workspace_ids: tuple[UUID, ...]) -> RowQueryResult:
        self._validate(sql)
        if not workspace_ids:
            raise RowQueryError("No workspace scope was provided")

        scope = "{" + ",".join(str(workspace_id) for workspace_id in workspace_ids) + "}"
        limited = (
            f"select * from ({sql.rstrip().rstrip(';')}) "  # noqa: S608
            f"as retriv_rows limit {self._max_result_rows + 1}"
        )

        async with self._engine.connect() as connection:
            await connection.execute(text("begin read only"))
            try:
                await connection.execute(
                    text(
                        "select set_config('statement_timeout', :timeout, true), "
                        "set_config('retriv.workspace_scope', :scope, true)"
                    ),
                    {"timeout": str(self._statement_timeout_ms), "scope": scope},
                )
                result = await connection.execute(text(limited))
                rows = result.fetchall()
                truncated = len(rows) > self._max_result_rows
                rows = rows[: self._max_result_rows]
                keys = tuple(result.keys())
                link_scope, link_filenames = await self._link_scope_map(
                    connection, rows, keys, workspace_ids
                )
            except DBAPIError as exc:
                raise RowQueryError(_explain(exc)) from exc
            finally:
                await connection.rollback()

        return self._to_results(
            rows, keys, link_scope, truncated=truncated, filenames=link_filenames
        )

    async def _link_scope_map(
        self,
        connection: Any,
        rows: Sequence[Any],
        keys: tuple[str, ...],
        workspace_ids: tuple[UUID, ...],
    ) -> tuple[dict[UUID, UUID], dict[UUID, str]]:
        if "document_id" not in keys:
            return {}, {}
        document_ids = {
            row[keys.index("document_id")]
            for row in rows
            if isinstance(row[keys.index("document_id")], UUID)
        }
        if not document_ids:
            return {}, {}
        result = await connection.execute(
            text(
                "select document_id, workspace_id, filename from document_workspaces "
                "where document_id in :document_ids "
                "and workspace_id in :workspace_ids "
                "and deleted_at is null "
                "order by document_id, workspace_id"
            ).bindparams(
                bindparam("document_ids", expanding=True),
                bindparam("workspace_ids", expanding=True),
            ),
            {
                "document_ids": list(document_ids),
                "workspace_ids": list(workspace_ids),
            },
        )
        chosen: dict[UUID, UUID] = {}
        filenames: dict[UUID, str] = {}
        for row_item in result:
            document_id, workspace_id = row_item[0], row_item[1]
            if document_id not in chosen:
                chosen[document_id] = workspace_id
                if len(row_item) >= 3 and row_item[2] is not None:
                    filenames[document_id] = str(row_item[2])
        return chosen, filenames

    def _validate(self, sql: str) -> None:
        statement = _strip_comments_and_strings(sql)
        if not statement:
            raise RowQueryError("The query is empty")
        if _STATEMENT_END.search(statement):
            raise RowQueryError("Only a single statement may be run")
        if not statement.lower().startswith(("select", "with")):
            raise RowQueryError("Only SELECT queries may be run")
        permitted = _ALLOWED_TABLES | {
            _unquote_ident(name) for name in _CTE_NAME.findall(statement)
        }
        for table in _TABLE_REFERENCE.findall(statement):
            parts = _IDENT_PART.findall(table)
            if not parts:
                raise RowQueryError(f"Queries may only read {_sorted_names()}")
            name = _unquote_ident(parts[-1])
            if name not in permitted:
                raise RowQueryError(f"Queries may only read {_sorted_names()}")

    def _to_results(
        self,
        rows: Sequence[Any],
        keys: tuple[str, ...],
        link_scope: dict[UUID, UUID] | None = None,
        truncated: bool = False,
        filenames: dict[UUID, str] | None = None,
    ) -> RowQueryResult:
        if all(column in keys for column in _REQUIRED_COLUMNS):
            duplicates = sorted(column for column in _REQUIRED_COLUMNS if keys.count(column) > 1)
            if duplicates:
                raise RowQueryError(
                    "Duplicate column names ("
                    + ", ".join(duplicates)
                    + ") make row identity ambiguous. Select explicit columns such as "
                    "document_rows.* instead of SELECT * across a join."
                )
        sources: list[RowResult] = []
        values: list[dict[str, Any]] = []
        for row in rows:
            mapping = dict(zip(keys, row, strict=True))
            if not all(column in mapping for column in _REQUIRED_COLUMNS):
                values.append(dict(mapping))
                continue
            data = mapping["data"]
            if not isinstance(data, dict):
                continue
            sources.append(
                RowResult(
                    chunk_id=mapping["id"],
                    workspace_id=(link_scope or {}).get(
                        mapping["document_id"], mapping["origin_workspace_id"]
                    ),
                    document_id=mapping["document_id"],
                    processing_run_id=mapping["processing_run_id"],
                    row_number=int(mapping["row_number"] or 0),
                    data=dict(data),
                    columns=[str(key) for key in data],
                    sheet=str(mapping.get("sheet", "") or ""),
                )
            )
        outcome = RowQueryResult(
            sources=sources,
            values=values,
            columns=[str(key) for key in keys],
            truncated=truncated,
            filenames=dict(filenames or {}),
        )
        _require_one_document(outcome)
        return outcome

    async def aclose(self) -> None:
        await self._engine.dispose()


_UNDEFINED_COLUMN = re.compile(r'column "([^"]+)" does not exist', re.IGNORECASE)
_UNDEFINED_RELATION = re.compile(r'relation "([^"]+)" does not exist', re.IGNORECASE)


def _explain(exc: DBAPIError) -> str:
    """Turn a Postgres failure into something the model can act on.

    A bare "could not be executed" is a dead end, and a model that cannot
    learn from a failure retries until the tool budget runs out and then
    reports the data as missing. Observed on the first live run: eight
    queries written as if the CSV headers were columns, every one rejected,
    and no hint that the cells live inside `data`. Correcting the syntax
    turned the same question into one successful query.

    SQLAlchemy wraps asyncpg's error, so the specific type is only present as
    text inside the message. That also means Postgres has already lowercased
    the identifier it complains about, which matters: a CSV header may be
    `Revenue_USD` and JSONB keys are case-sensitive, so echoing the name
    straight back would hand out a key that matches nothing.
    """
    message = str(getattr(exc, "orig", exc))

    relation = _UNDEFINED_RELATION.search(message)
    if relation:
        return (
            f"There is no table named '{relation.group(1)}' that may be read. "
            "The readable tables are document_rows and documents."
        )

    column = _UNDEFINED_COLUMN.search(message)
    if column:
        raw = column.group(1)
        return (
            f"There is no column named '{raw}'. A CSV has no columns of its own: "
            "every cell lives inside the JSONB column 'data', keyed by the CSV "
            "header exactly as the catalogue spells it, including capitals. "
            f"Read a number as (data->>'Revenue_USD')::numeric and text as "
            "data->>'Header', matching a whole value with data @> "
            '\'{"Key": "value"}\'. Copy the key from the catalogue rather '
            "than from this message: this one has been lowercased by Postgres."
        )

    if (
        "operator does not exist" in message
        or "SyntaxError" in message
        or ("syntax error" in message)
    ):
        return (
            "That syntax is not valid. CSV cells are values inside a JSONB "
            "column, not columns to compare: use data->>'Name' = 'value' rather "
            "than Name = 'value', and cast before comparing numbers, e.g. "
            "(data->>'Amount')::numeric > 5000."
        )

    if "argument of" in message and "must be type" in message:
        return (
            "That cast did not match the column's type. Values are stored as "
            "text, so cast explicitly: (data->>'Amount')::numeric for numbers."
        )

    return "The query could not be executed."


def _sorted_names() -> str:
    return ", ".join(sorted(_ALLOWED_TABLES))
