"""Statement validation for the row-query tool.

These run without a database on purpose. What they pin is the shape check that
happens before anything is sent: the table allowlist and the single-statement
rule. The isolation itself is row-level security, and that can only be shown
against a real Postgres -- see ``test_postgres_integration.py``.

The allowlist is the weakest layer of the four and is not what isolates
anything. It is here because RLS governs ``document_rows`` alone: without a
check, a query naming ``workspaces`` would be refused by grants rather than by
this code, and a role granted more than intended would be read without
comment.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.retrieval.sql import RowQuery, RowQueryError, _explain


def runner(**overrides: int) -> RowQuery:
    settings = {
        "statement_timeout_ms": 5_000,
        "max_result_rows": 200,
    } | overrides
    return RowQuery(
        create_async_engine("postgresql+asyncpg://user:pw@localhost/none"),
        **settings,
    )


@pytest.mark.parametrize(
    "sql",
    [
        "select * from document_rows",
        "select count(*) from document_rows",
        "select data->>'status' as status, count(*) from document_rows group by 1",
        "select * from document_rows join documents on documents.id = document_rows.document_id",
        "select * from document_rows where data->>'amount' > '5000' order by row_number",
        "SELECT * FROM DOCUMENT_ROWS",
        "select * from document_rows;",
        "  select * from document_rows  ",
    ],
)
def test_readable_queries_are_accepted(sql: str) -> None:
    runner()._validate(sql)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("", "empty"),
        ("   ", "blank"),
        ("select * from workspaces", "table not allowlisted"),
        ("select * from pg_authid", "catalog not allowlisted"),
        ("select * from document_rows; drop table document_rows", "two statements"),
        ("select * from document_rows; select 1", "two statements"),
        ("delete from document_rows", "not a select"),
        ("update document_rows set row_number = 1", "not a select"),
        ("insert into document_rows values (1)", "not a select"),
        ("drop table document_rows", "not a select"),
        ("copy document_rows to '/tmp/out'", "not a select"),
        ("select * from workspaces join document_rows on true", "join target"),
    ],
)
def test_rejected_queries_are_refused(sql: str, reason: str) -> None:
    with pytest.raises(RowQueryError):
        runner()._validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "with a as (select * from document_rows), b as (select * from a) select count(*) from b",
        "with w as (select 1 as n) select * from w",
    ],
)
def test_ctes_are_allowed_but_their_bodies_are_still_scanned(sql: str) -> None:
    runner()._validate(sql)


def test_a_cte_cannot_smuggle_a_disallowed_table() -> None:
    with pytest.raises(RowQueryError):
        runner()._validate("with sneaky as (select * from workspaces) select * from sneaky")


def test_a_subquery_cannot_escape_the_allowlist() -> None:
    with pytest.raises(RowQueryError):
        runner()._validate("select * from (select * from workspaces) as w")


def test_a_schema_qualified_allowlisted_name_is_accepted() -> None:
    runner()._validate("select * from public.document_rows")


def test_the_error_names_only_allowlisted_tables() -> None:
    with pytest.raises(RowQueryError) as caught:
        runner()._validate("select * from pg_authid")
    message = str(caught.value)
    assert "document_rows" in message
    assert "pg_authid" not in message


@pytest.mark.asyncio
async def test_an_empty_scope_is_refused_rather_than_returning_nothing() -> None:
    with pytest.raises(RowQueryError):
        await runner().run("select * from document_rows", workspace_ids=())


def _failing(error: Exception) -> DBAPIError:
    return DBAPIError("select 1", {}, error)


def test_a_missing_column_is_explained_in_terms_the_model_can_use() -> None:
    error = _failing(
        RuntimeError(
            "<class 'asyncpg.exceptions.UndefinedColumnError'>: "
            'column "revenue_usd" does not exist'
        )
    )
    message = _explain(error)
    assert "revenue_usd" in message
    assert "data->>" in message
    assert "lower" in message.lower()


def test_a_missing_relation_names_the_readable_tables() -> None:
    error = _failing(
        RuntimeError(
            "<class 'asyncpg.exceptions.UndefinedTableError'>: "
            'relation "pg_authid" does not exist'
        )
    )
    message = _explain(error)
    assert "pg_authid" in message
    assert "document_rows" in message
    assert "documents" in message


def test_an_unknown_failure_stays_generic() -> None:
    assert (
        _explain(_failing(RuntimeError("connection reset by peer")))
        == "The query could not be executed."
    )


_ROW_KEYS = (
    "id",
    "origin_workspace_id",
    "document_id",
    "processing_run_id",
    "row_number",
    "sheet",
    "data",
)


def _result_row(document_id: UUID) -> tuple[object, ...]:
    return (
        uuid4(),
        uuid4(),
        document_id,
        uuid4(),
        1,
        "",
        {"id": "1", "amount": "1500.00"},
    )


def test_a_result_spanning_two_files_is_refused() -> None:
    with pytest.raises(RowQueryError, match="rows came from 2 files or sheets"):
        runner()._to_results([_result_row(uuid4()), _result_row(uuid4())], _ROW_KEYS)


def test_a_result_spanning_two_sheets_is_refused() -> None:
    document_id = uuid4()
    first, second = _result_row(document_id), _result_row(document_id)
    with pytest.raises(RowQueryError, match="files or sheets"):
        rows = [
            tuple(value if index != 5 else sheet for index, value in enumerate(row))
            for row, sheet in ((first, "Q1"), (second, "Q2"))
        ]
        runner()._to_results(rows, _ROW_KEYS)


def test_a_result_from_one_file_is_kept() -> None:
    document_id = uuid4()
    outcome = runner()._to_results([_result_row(document_id), _result_row(document_id)], _ROW_KEYS)
    assert [row.document_id for row in outcome.sources] == [document_id, document_id]


def test_a_value_only_result_has_nothing_to_span() -> None:
    outcome = runner()._to_results([(12,)], ("count",))
    assert outcome.sources == []
    assert outcome.values == [{"count": 12}]


async def test_row_query_run_sets_truncated_when_rows_exceed_limit() -> None:
    class _FakeResult:
        def __init__(self, rows: list[tuple[object, ...]], keys: tuple[str, ...]) -> None:
            self._rows = rows
            self._keys = keys

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

        def keys(self) -> tuple[str, ...]:
            return self._keys

    class _FakeConnection:
        def __init__(self, rows: list[tuple[object, ...]]) -> None:
            self._rows = rows
            self.executed_sql: list[str] = []

        async def execute(self, stmt: Any, params: Any = None) -> Any:
            del params
            sql = str(stmt)
            self.executed_sql.append(sql)
            if "as retriv_rows limit" in sql:
                return _FakeResult(self._rows, ("value",))
            return _FakeResult([], ())

        async def rollback(self) -> None:
            return None

    class _FakeConnectCtx:
        def __init__(self, conn: _FakeConnection) -> None:
            self._conn = conn

        async def __aenter__(self) -> _FakeConnection:
            return self._conn

        async def __aexit__(self, *args: object) -> None:
            return None

    class _FakeEngine:
        def __init__(self, conn: _FakeConnection) -> None:
            self._conn = conn

        def connect(self) -> _FakeConnectCtx:
            return _FakeConnectCtx(self._conn)

    # 3 rows returned for max_result_rows=2 -> truncated=True and sliced to 2
    conn_over = _FakeConnection([(1,), (2,), (3,)])
    rq_over = RowQuery(
        cast(Any, _FakeEngine(conn_over)), statement_timeout_ms=1000, max_result_rows=2
    )
    over = await rq_over.run("SELECT value FROM document_rows", workspace_ids=(uuid4(),))
    assert over.truncated is True
    assert over.values == [{"value": 1}, {"value": 2}]
    assert any("limit 3" in sql for sql in conn_over.executed_sql)

    # 2 rows returned for max_result_rows=2 -> truncated=False
    conn_exact = _FakeConnection([(1,), (2,)])
    rq_exact = RowQuery(
        cast(Any, _FakeEngine(conn_exact)), statement_timeout_ms=1000, max_result_rows=2
    )
    exact = await rq_exact.run("SELECT value FROM document_rows", workspace_ids=(uuid4(),))
    assert exact.truncated is False
    assert exact.values == [{"value": 1}, {"value": 2}]


def test_row_query_blocks_quoted_table_allowlist_bypass_and_duplicate_columns() -> None:
    rq = runner()
    for bad_sql in (
        'select * from "processing_runs"',
        'select * from public."pg_settings"',
        'select * from "public"."workspaces"',
        'select * from /* comment */ "pg_authid"',
        'select * from only "workspaces"',
        'select * from document_rows join "users" on true',
    ):
        with pytest.raises(RowQueryError):
            rq._validate(bad_sql)

    rq._validate('select * from "public"."document_rows"')

    doc_id = uuid4()
    row_id = uuid4()
    ws_id = uuid4()
    run_id = uuid4()
    dup_keys = (
        "id",
        "origin_workspace_id",
        "document_id",
        "processing_run_id",
        "row_number",
        "sheet",
        "data",
        "id",
    )
    with pytest.raises(RowQueryError, match="Duplicate column names"):
        rq._to_results(
            [(row_id, ws_id, doc_id, run_id, 1, "", {"a": "1"}, doc_id)],
            dup_keys,
        )
