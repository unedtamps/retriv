"""Automatic schema & sample introspection for PostgreSQL and SQLite databases.

Extracts tables, views, columns (types, nullability, PKs, FKs, DB comments),
row count estimates, bounded distinct sample values for low-cardinality columns,
and up to 3 redacted sample rows per table. Re-introspection merges physical
changes while preserving human-curated semantic annotations.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import asyncpg

from app.databases.executor import _json_safe
from app.db.models import DATABASE_ENGINE_POSTGRESQL, DATABASE_ENGINE_SQLITE

_PII_COLUMN_RE = re.compile(
    r"(?:^|_)(?:password|passwd|secret|secret_key|client_secret|token|api_key|"
    r"access_key|refresh_token|ssn|social_security|credit_card|card_number|"
    r"cvv|salt|hash|private_key|auth_token)(?:$|_)",
    re.IGNORECASE,
)


@dataclass
class IntrospectedColumn:
    name: str
    data_type: str
    nullable: bool = True
    is_pk: bool = False
    fk_target: str | None = None
    db_comment: str = ""
    sample_values: list[str] = field(default_factory=list)
    is_pii: bool = False


@dataclass
class IntrospectedTable:
    schema_name: str
    table_name: str
    table_type: str = "table"
    row_estimate: int | None = None
    db_comment: str = ""
    columns: list[IntrospectedColumn] = field(default_factory=list)
    sample_rows: list[dict[str, Any]] = field(default_factory=list)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _denied_set(denied_columns: Sequence[str], table_name: str) -> set[str]:
    tbl = table_name.lower()
    blocked: set[str] = set()
    for entry in denied_columns:
        cleaned = str(entry or "").strip().lower()
        if not cleaned:
            continue
        if "." in cleaned:
            t_part, c_part = cleaned.rsplit(".", 1)
            if t_part.split(".")[-1].strip('"') == tbl:
                blocked.add(c_part.strip('"'))
        else:
            blocked.add(cleaned.strip('"'))
    return blocked


def _introspect_sqlite_sync(
    sqlite_path: str,
    *,
    allowed_tables: Sequence[str],
    denied_columns: Sequence[str],
    include_samples: bool,
) -> list[IntrospectedTable]:
    uri = f"file:{quote(sqlite_path, safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only = ON")
        allowed_set = {t.strip().lower() for t in allowed_tables if str(t).strip()}
        cur = conn.execute(
            "SELECT name, type FROM sqlite_master "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
        raw_tables = cur.fetchall()
        results: list[IntrospectedTable] = []
        for table_name, table_type in raw_tables:
            if allowed_set and table_name.lower() not in allowed_set:
                continue
            blocked_cols = _denied_set(denied_columns, table_name)
            q_tbl = _quote_ident(table_name)

            # Foreign keys
            fk_map: dict[str, str] = {}
            for fk in conn.execute(f"PRAGMA foreign_key_list({q_tbl})").fetchall():
                # (id, seq, table, from, to, on_update, on_delete, match)
                fk_map[str(fk[3])] = f"{fk[2]}.{fk[4]}"

            # Columns
            cols: list[IntrospectedColumn] = []
            visible_col_names: list[str] = []
            for info in conn.execute(f"PRAGMA table_info({q_tbl})").fetchall():
                # (cid, name, type, notnull, dflt_value, pk)
                col_name = str(info[1])
                if col_name.lower() in blocked_cols:
                    continue
                is_pii = bool(_PII_COLUMN_RE.search(col_name))
                col = IntrospectedColumn(
                    name=col_name,
                    data_type=str(info[2] or "TEXT"),
                    nullable=not bool(info[3]),
                    is_pk=bool(info[5]),
                    fk_target=fk_map.get(col_name),
                    is_pii=is_pii,
                )
                cols.append(col)
                if not is_pii:
                    visible_col_names.append(col_name)

            # Row estimate
            try:
                row_est = int(conn.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0])  # noqa: S608
            except sqlite3.Error:
                row_est = None

            # Samples (distinct low-cardinality values + 3 sample rows)
            sample_rows: list[dict[str, Any]] = []
            if include_samples and visible_col_names:
                col_select = ", ".join(_quote_ident(c) for c in visible_col_names)
                try:
                    s_cur = conn.execute(f"SELECT {col_select} FROM {q_tbl} LIMIT 3")  # noqa: S608
                    for s_row in s_cur.fetchall():
                        sample_rows.append(
                            {
                                visible_col_names[i]: _json_safe(s_row[i], max_cell_chars=120)
                                for i in range(len(visible_col_names))
                            }
                        )
                except sqlite3.Error:
                    pass
                for col in cols:
                    if col.is_pii or col.is_pk:
                        continue
                    q_col = _quote_ident(col.name)
                    try:
                        vals = conn.execute(
                            f"SELECT DISTINCT {q_col} FROM {q_tbl} "  # noqa: S608
                            f"WHERE {q_col} IS NOT NULL LIMIT 6"
                        ).fetchall()
                        if 0 < len(vals) <= 5:
                            col.sample_values = [
                                str(_json_safe(v[0], max_cell_chars=60)) for v in vals
                            ]
                    except sqlite3.Error:
                        continue

            results.append(
                IntrospectedTable(
                    schema_name="main",
                    table_name=table_name,
                    table_type="view" if table_type == "view" else "table",
                    row_estimate=row_est,
                    columns=cols,
                    sample_rows=sample_rows,
                )
            )
        return results
    finally:
        conn.close()


async def _introspect_postgres(
    dsn: str,
    *,
    ssl_mode: str,
    allowed_schemas: Sequence[str],
    allowed_tables: Sequence[str],
    denied_columns: Sequence[str],
    include_samples: bool,
    timeout_ms: int,
) -> list[IntrospectedTable]:
    schemas = [s.strip() for s in allowed_schemas if str(s).strip()] or ["public"]
    allowed_set = {t.strip().lower() for t in allowed_tables if str(t).strip()}
    ssl_arg: Any = False if ssl_mode == "disable" else (ssl_mode if ssl_mode != "prefer" else None)
    conn = await asyncpg.connect(
        dsn=dsn,
        timeout=min(15.0, max(2.0, timeout_ms / 1000.0)),
        ssl=ssl_arg,
    )
    try:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute(
                "SELECT set_config('statement_timeout', $1, true)",
                str(max(timeout_ms, 5_000)),
            )
            table_rows = await conn.fetch(
                """
                SELECT
                    n.nspname AS schema_name,
                    c.relname AS table_name,
                    CASE WHEN c.relkind IN ('v', 'm') THEN 'view' ELSE 'table' END AS table_type,
                    GREATEST(c.reltuples::bigint, 0) AS row_estimate,
                    COALESCE(obj_description(c.oid, 'pg_class'), '') AS db_comment
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY($1::text[])
                  AND c.relkind IN ('r', 'p', 'v', 'm')
                ORDER BY n.nspname, c.relname
                """,
                schemas,
            )

            col_rows = await conn.fetch(
                """
                SELECT
                    c.table_schema,
                    c.table_name,
                    c.column_name,
                    c.data_type,
                    c.is_nullable,
                    COALESCE(pgd.description, '') AS db_comment
                FROM information_schema.columns c
                LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = c.table_schema
                LEFT JOIN pg_catalog.pg_class cls
                    ON cls.relnamespace = n.oid AND cls.relname = c.table_name
                LEFT JOIN pg_catalog.pg_attribute attr
                    ON attr.attrelid = cls.oid AND attr.attname = c.column_name
                LEFT JOIN pg_catalog.pg_description pgd
                    ON pgd.objoid = cls.oid AND pgd.objsubid = attr.attnum
                WHERE c.table_schema = ANY($1::text[])
                ORDER BY c.table_schema, c.table_name, c.ordinal_position
                """,
                schemas,
            )

            pk_rows = await conn.fetch(
                """
                SELECT kcu.table_schema, kcu.table_name, kcu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                   AND tc.table_schema = kcu.table_schema
                WHERE tc.constraint_type = 'PRIMARY KEY'
                  AND tc.table_schema = ANY($1::text[])
                """,
                schemas,
            )
            pk_set = {(r["table_schema"], r["table_name"], r["column_name"]) for r in pk_rows}

            fk_rows = await conn.fetch(
                """
                SELECT
                    kcu.table_schema,
                    kcu.table_name,
                    kcu.column_name,
                    ccu.table_name AS foreign_table_name,
                    ccu.column_name AS foreign_column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                   AND tc.table_schema = kcu.table_schema
                JOIN information_schema.constraint_column_usage ccu
                    ON ccu.constraint_name = tc.constraint_name
                   AND ccu.table_schema = tc.table_schema
                WHERE tc.constraint_type = 'FOREIGN KEY'
                  AND tc.table_schema = ANY($1::text[])
                """,
                schemas,
            )
            fk_map = {
                (r["table_schema"], r["table_name"], r["column_name"]): (
                    f"{r['foreign_table_name']}.{r['foreign_column_name']}"
                )
                for r in fk_rows
            }

            cols_by_table: dict[tuple[str, str], list[IntrospectedColumn]] = {}
            for r in col_rows:
                key = (str(r["table_schema"]), str(r["table_name"]))
                blocked = _denied_set(denied_columns, key[1])
                cname = str(r["column_name"])
                if cname.lower() in blocked:
                    continue
                cols_by_table.setdefault(key, []).append(
                    IntrospectedColumn(
                        name=cname,
                        data_type=str(r["data_type"]),
                        nullable=(str(r["is_nullable"]).upper() == "YES"),
                        is_pk=(key[0], key[1], cname) in pk_set,
                        fk_target=fk_map.get((key[0], key[1], cname)),
                        db_comment=str(r["db_comment"] or "").strip(),
                        is_pii=bool(_PII_COLUMN_RE.search(cname)),
                    )
                )

            results: list[IntrospectedTable] = []
            for tr_row in table_rows:
                schema_name = str(tr_row["schema_name"])
                table_name = str(tr_row["table_name"])
                qualified = f"{schema_name}.{table_name}".lower()
                if (
                    allowed_set
                    and table_name.lower() not in allowed_set
                    and qualified not in allowed_set
                ):
                    continue
                cols = cols_by_table.get((schema_name, table_name), [])
                sample_rows: list[dict[str, Any]] = []
                if include_samples and cols:
                    visible_cols = [c.name for c in cols if not c.is_pii]
                    if visible_cols:
                        q_target = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
                        q_cols = ", ".join(_quote_ident(c) for c in visible_cols)
                        try:
                            s_recs = await conn.fetch(f"SELECT {q_cols} FROM {q_target} LIMIT 3")  # noqa: S608
                            for rec in s_recs:
                                sample_rows.append(
                                    {
                                        c: _json_safe(rec[c], max_cell_chars=120)
                                        for c in visible_cols
                                    }
                                )
                        except Exception:  # noqa: S110
                            pass
                results.append(
                    IntrospectedTable(
                        schema_name=schema_name,
                        table_name=table_name,
                        table_type=str(tr_row["table_type"]),
                        row_estimate=int(tr_row["row_estimate"])
                        if tr_row["row_estimate"] is not None
                        else None,
                        db_comment=str(tr_row["db_comment"] or "").strip(),
                        columns=cols,
                        sample_rows=sample_rows,
                    )
                )
            return results
        finally:
            await tr.rollback()
    finally:
        await conn.close()


async def introspect_database(
    *,
    engine: str,
    dsn: str,
    sqlite_path: str | None,
    ssl_mode: str,
    allowed_schemas: Sequence[str],
    allowed_tables: Sequence[str],
    denied_columns: Sequence[str],
    include_samples: bool = True,
    timeout_ms: int = 10_000,
) -> list[IntrospectedTable]:
    if engine == DATABASE_ENGINE_SQLITE:
        assert sqlite_path is not None
        return await asyncio.to_thread(
            _introspect_sqlite_sync,
            sqlite_path,
            allowed_tables=allowed_tables,
            denied_columns=denied_columns,
            include_samples=include_samples,
        )
    if engine == DATABASE_ENGINE_POSTGRESQL:
        return await _introspect_postgres(
            dsn,
            ssl_mode=ssl_mode,
            allowed_schemas=allowed_schemas,
            allowed_tables=allowed_tables,
            denied_columns=denied_columns,
            include_samples=include_samples,
            timeout_ms=timeout_ms,
        )
    raise ValueError(f"Unsupported engine '{engine}'")


def merge_column_annotations(
    introspected: Sequence[IntrospectedColumn],
    existing_meta: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge freshly introspected physical columns with existing curated docs."""
    by_name = {
        str(item.get("name", "")).lower(): dict(item)
        for item in existing_meta
        if isinstance(item, dict) and item.get("name")
    }
    merged: list[dict[str, Any]] = []
    for col in introspected:
        prev = by_name.get(col.name.lower(), {})
        merged.append(
            {
                "name": col.name,
                "type": col.data_type,
                "nullable": col.nullable,
                "is_pk": col.is_pk,
                "fk_target": col.fk_target,
                "db_comment": col.db_comment,
                "description": str(prev.get("description") or col.db_comment or ""),
                "semantic_role": str(prev.get("semantic_role") or ""),
                "unit": str(prev.get("unit") or ""),
                "enum_values": dict(prev.get("enum_values") or {}),
                "sample_values": list(col.sample_values or prev.get("sample_values") or []),
                "is_pii": bool(prev.get("is_pii", col.is_pii)),
            }
        )
    return merged
