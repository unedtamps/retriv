"""Read-only async SQL executors for PostgreSQL (asyncpg) and SQLite (aiosqlite).

Enforces DB-level read-only isolation (``BEGIN TRANSACTION READ ONLY`` +
``statement_timeout`` on PostgreSQL; ``?mode=ro`` + ``PRAGMA query_only = ON`` +
SQLite authorizer on SQLite), bounded connection pooling, row/cell/payload caps,
and actionable dialect error hints.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from typing import Any
from urllib.parse import quote
from uuid import UUID

import asyncpg

from app.db.models import DATABASE_ENGINE_POSTGRESQL, DATABASE_ENGINE_SQLITE


class DatabaseQueryError(RuntimeError):
    """Raised when a read-only database query fails or times out."""


@dataclass(frozen=True)
class DatabaseQueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float


def _json_safe(value: Any, *, max_cell_chars: int) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Decimal):
        # Preserve integer-like decimals cleanly, float otherwise.
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary {len(value)} bytes>"
    if isinstance(value, (dict, list)):
        text_val = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text_val = str(value)
    if len(text_val) > max_cell_chars:
        return text_val[:max_cell_chars] + "...[truncated]"
    return text_val


_PG_UNDEF_TABLE = re.compile(r'relation "([^"]+)" does not exist', re.IGNORECASE)
_PG_UNDEF_COL = re.compile(r'column "?([^"]+)"? does not exist', re.IGNORECASE)
_SQLITE_NO_TABLE = re.compile(r"no such table:\s*(\S+)", re.IGNORECASE)
_SQLITE_NO_COL = re.compile(r"no such column:\s*(\S+)", re.IGNORECASE)


def _explain_db_error(exc: Exception, *, engine: str) -> str:
    msg = str(exc).strip()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "statement timeout" in msg.lower():
        return (
            "Query timed out. Narrow the date range, add WHERE filters, avoid cross joins, "
            "or aggregate before joining."
        )
    if m := _PG_UNDEF_TABLE.search(msg) or _SQLITE_NO_TABLE.search(msg):
        return (
            f"Table '{m.group(1)}' does not exist. Call describe_database_schema to verify "
            "exact table names and schemas."
        )
    if m := _PG_UNDEF_COL.search(msg) or _SQLITE_NO_COL.search(msg):
        return (
            f"Column '{m.group(1)}' does not exist. Call describe_database_schema with the "
            "table name to inspect exact column names."
        )
    if "read-only" in msg.lower() or "not authorized" in msg.lower():
        return "Query rejected by database read-only protection."
    if "division by zero" in msg.lower():
        return "Division by zero error. Wrap the denominator in NULLIF(denom, 0)."
    if "group by" in msg.lower():
        return f"Aggregation error ({engine}): {msg[:300]}"
    return f"Database query failed ({engine}): {msg[:350]}"


_SQLITE_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
)


def _sqlite_read_only_authorizer(
    action: int,
    _arg1: str | None,
    _arg2: str | None,
    _dbname: str | None,
    _source: str | None,
) -> int:
    if action in _SQLITE_ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _run_sqlite_sync(
    sqlite_path: str,
    sql: str,
    *,
    max_rows: int,
    max_cell_chars: int,
    max_payload_bytes: int,
    denied_column_names: set[str],
) -> DatabaseQueryResult:
    t0 = time.perf_counter()
    uri = f"file:{quote(sqlite_path, safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(_sqlite_read_only_authorizer)
        cursor = conn.execute(sql)
        raw_columns = [desc[0] for desc in (cursor.description or ())]
        raw_rows = cursor.fetchmany(max_rows + 1)
    finally:
        conn.close()
    return _shape_rows(
        raw_columns,
        raw_rows,
        max_rows=max_rows,
        max_cell_chars=max_cell_chars,
        max_payload_bytes=max_payload_bytes,
        denied_column_names=denied_column_names,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _shape_rows(
    raw_columns: Sequence[str],
    raw_rows: Sequence[Any],
    *,
    max_rows: int,
    max_cell_chars: int,
    max_payload_bytes: int,
    denied_column_names: set[str],
    elapsed_ms: float,
) -> DatabaseQueryResult:
    # Deduplicate duplicate column names cleanly so dict keys never silently collide.
    columns: list[str] = []
    seen_cols: dict[str, int] = {}
    for col in raw_columns:
        base = str(col)
        if base in seen_cols:
            seen_cols[base] += 1
            columns.append(f"{base}_{seen_cols[base]}")
        else:
            seen_cols[base] = 1
            columns.append(base)

    truncated = len(raw_rows) > max_rows
    trimmed = raw_rows[:max_rows]

    keep_indices = [
        idx for idx, col in enumerate(columns) if col.lower() not in denied_column_names
    ]
    visible_columns = [columns[idx] for idx in keep_indices]

    rows: list[dict[str, Any]] = []
    approx_bytes = 0
    for raw_row in trimmed:
        row_dict = {
            columns[idx]: _json_safe(raw_row[idx], max_cell_chars=max_cell_chars)
            for idx in keep_indices
        }
        row_bytes = len(json.dumps(row_dict, ensure_ascii=False, default=str))
        if rows and approx_bytes + row_bytes > max_payload_bytes:
            truncated = True
            break
        approx_bytes += row_bytes
        rows.append(row_dict)

    return DatabaseQueryResult(
        columns=visible_columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        elapsed_ms=round(elapsed_ms, 2),
    )


class DatabaseExecutorPool:
    """Manages bounded asyncpg pools per workspace connection + read-only SQLite execution."""

    def __init__(self) -> None:
        self._pg_pools: dict[tuple[UUID, str], asyncpg.Pool] = {}
        self._lock = asyncio.Lock()

    async def _get_pg_pool(
        self,
        connection_id: UUID,
        dsn: str,
        *,
        ssl_mode: str,
    ) -> asyncpg.Pool:
        dsn_hash = hashlib.sha256(f"{dsn}|{ssl_mode}".encode()).hexdigest()[:16]
        key = (connection_id, dsn_hash)
        pool = self._pg_pools.get(key)
        if pool is not None:
            return pool
        async with self._lock:
            pool = self._pg_pools.get(key)
            if pool is not None:
                return pool
            # Evict any older pool for this connection_id if credentials rotated.
            for existing_key in [k for k in self._pg_pools if k[0] == connection_id]:
                old = self._pg_pools.pop(existing_key, None)
                if old is not None:
                    await old.close()
            ssl_arg: Any = None
            if ssl_mode == "disable":
                ssl_arg = False
            elif ssl_mode in ("require", "verify-ca", "verify-full"):
                ssl_arg = "require" if ssl_mode == "require" else ssl_mode
            pool = await asyncpg.create_pool(
                dsn=dsn,
                min_size=0,
                max_size=4,
                timeout=10.0,
                command_timeout=30.0,
                ssl=ssl_arg,
            )
            self._pg_pools[key] = pool
            return pool

    async def evict(self, connection_id: UUID) -> None:
        async with self._lock:
            for key in [k for k in self._pg_pools if k[0] == connection_id]:
                pool = self._pg_pools.pop(key, None)
                if pool is not None:
                    await pool.close()

    async def aclose(self) -> None:
        async with self._lock:
            pools = list(self._pg_pools.values())
            self._pg_pools.clear()
        for pool in pools:
            await pool.close()

    async def test_connection(
        self,
        *,
        engine: str,
        dsn: str,
        sqlite_path: str | None,
        ssl_mode: str,
        timeout_ms: int,
    ) -> tuple[bool, str | None, float]:
        t0 = time.perf_counter()
        try:
            if engine == DATABASE_ENGINE_SQLITE:
                assert sqlite_path is not None
                await asyncio.wait_for(
                    asyncio.to_thread(
                        _run_sqlite_sync,
                        sqlite_path,
                        "SELECT 1 AS ok",
                        max_rows=1,
                        max_cell_chars=64,
                        max_payload_bytes=4096,
                        denied_column_names=set(),
                    ),
                    timeout=max(1.0, timeout_ms / 1000.0),
                )
            elif engine == DATABASE_ENGINE_POSTGRESQL:
                ssl_arg: Any = (
                    False if ssl_mode == "disable" else (ssl_mode if ssl_mode != "prefer" else None)
                )
                conn = await asyncpg.connect(
                    dsn=dsn,
                    timeout=min(10.0, max(1.0, timeout_ms / 1000.0)),
                    ssl=ssl_arg,
                )
                try:
                    await conn.fetchval("SELECT 1")
                finally:
                    await conn.close()
            else:
                return False, f"Unsupported engine '{engine}'", 0.0
            return True, None, round((time.perf_counter() - t0) * 1000.0, 2)
        except Exception as exc:
            return (
                False,
                _explain_db_error(exc, engine=engine),
                round((time.perf_counter() - t0) * 1000.0, 2),
            )

    async def execute_read_only(
        self,
        *,
        connection_id: UUID,
        engine: str,
        dsn: str,
        sqlite_path: str | None,
        ssl_mode: str,
        sql: str,
        timeout_ms: int,
        max_rows: int,
        max_cell_chars: int,
        max_payload_bytes: int,
        denied_columns: Sequence[str] = (),
    ) -> DatabaseQueryResult:
        denied_names = {
            entry.rsplit(".", 1)[-1].strip().strip('"').lower()
            for entry in denied_columns
            if str(entry).strip()
        }
        timeout_s = max(0.5, timeout_ms / 1000.0)
        try:
            if engine == DATABASE_ENGINE_SQLITE:
                assert sqlite_path is not None
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        _run_sqlite_sync,
                        sqlite_path,
                        sql,
                        max_rows=max_rows,
                        max_cell_chars=max_cell_chars,
                        max_payload_bytes=max_payload_bytes,
                        denied_column_names=denied_names,
                    ),
                    timeout=timeout_s,
                )

            if engine == DATABASE_ENGINE_POSTGRESQL:
                t0 = time.perf_counter()
                pool = await self._get_pg_pool(connection_id, dsn, ssl_mode=ssl_mode)
                async with pool.acquire(timeout=min(10.0, timeout_s)) as conn:
                    tr = conn.transaction(readonly=True)
                    await tr.start()
                    try:
                        await conn.execute(
                            "SELECT set_config('statement_timeout', $1, true)",
                            str(timeout_ms),
                        )
                        stmt = await conn.prepare(sql)
                        raw_columns = [attr.name for attr in stmt.get_attributes()]
                        records = await asyncio.wait_for(
                            stmt.fetch(),
                            timeout=timeout_s + 1.0,
                        )
                    finally:
                        await tr.rollback()
                return _shape_rows(
                    raw_columns,
                    records,
                    max_rows=max_rows,
                    max_cell_chars=max_cell_chars,
                    max_payload_bytes=max_payload_bytes,
                    denied_column_names=denied_names,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )

            raise DatabaseQueryError(f"Unsupported database engine '{engine}'.")
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(_explain_db_error(exc, engine=engine)) from exc
