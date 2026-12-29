"""Progressive-disclosure schema doc and query-result formatters for Agent & MCP tools.

Formatting is deliberately layered so an agent pays minimal tokens to orient
itself (Level 1: database overview + glossary + table directory + verified
examples) and fetches full column metadata, caveats, join hints, and sample
rows only for the specific tables relevant to the question (Level 2).

Query output is always wrapped in an ``<untrusted_database_result>`` fence
with XML escaping so prompt injection payloads embedded inside database rows
cannot hijack agent instructions.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.databases.executor import DatabaseQueryResult
from app.db.models import DatabaseTableDoc, WorkspaceDatabaseConnection

SMALL_DB_WILDCARD_TABLE_LIMIT = 25


def _escape_fence(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _denied_column_names(
    table_name: str,
    denied_columns: Sequence[str],
) -> set[str]:
    tbl = (table_name or "").strip().lower().split(".")[-1].strip('"')
    blocked: set[str] = set()
    for entry in denied_columns:
        cleaned = str(entry or "").strip().lower()
        if not cleaned:
            continue
        if "." in cleaned:
            t_part, c_part = cleaned.rsplit(".", 1)
            if t_part.split(".")[-1].strip().strip('"') == tbl:
                col_name = c_part.strip().strip('"')
                if col_name:
                    blocked.add(col_name)
        else:
            col_name = cleaned.strip('"')
            if col_name:
                blocked.add(col_name)
    return blocked


def _restricted_column_names(
    table_name: str,
    columns_meta: Sequence[dict[str, Any]],
    denied_columns: Sequence[str] = (),
) -> set[str]:
    """Return lowercased column names restricted via ``is_pii`` or ``denied_columns``."""
    restricted = _denied_column_names(table_name, denied_columns)
    for col in columns_meta:
        if not isinstance(col, dict):
            continue
        if col.get("is_pii"):
            name = str(col.get("name") or "").strip().lower().strip('"')
            if name:
                restricted.add(name)
    return restricted


def filter_visible_columns(
    table_name: str,
    columns_meta: Sequence[dict[str, Any]],
    denied_columns: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """Exclude PII and denied columns while preserving original column order.

    Returns ``(visible_columns, hidden_count)``.
    """
    restricted = _restricted_column_names(table_name, columns_meta, denied_columns)
    visible: list[dict[str, Any]] = []
    hidden_count = 0
    for col in columns_meta:
        if not isinstance(col, dict):
            continue
        name_key = str(col.get("name") or "").strip().lower().strip('"')
        if bool(col.get("is_pii")) or (name_key and name_key in restricted):
            hidden_count += 1
            continue
        visible.append(col)
    return visible, hidden_count


def _format_overview_column(col: dict[str, Any]) -> str:
    name = str(col.get("name") or "").strip()
    tags: list[str] = []
    if col.get("is_pk"):
        tags.append("PK")
    if col.get("fk_target"):
        tags.append("FK")
    if tags:
        return f"{name} [{'/'.join(tags)}]"
    return name


def format_database_list(
    items: Sequence[tuple[WorkspaceDatabaseConnection, str, int]],
) -> str:
    if not items:
        return "No external databases are connected in your accessible workspaces."
    lines = [f"{len(items)} connected database(s):"]
    for conn, workspace_name, table_count in items:
        status = "enabled" if conn.is_enabled else "disabled"
        desc = f" — {conn.description}" if conn.description else ""
        lines.append(
            f"- {conn.name} (id={conn.id}, slug={conn.slug}, engine={conn.engine}, "
            f"workspace={workspace_name}, tables={table_count}, status={status}){desc}"
        )
    lines.append(
        "\nCall describe_database_schema(connection_id=...) to inspect the business "
        "glossary, global rules, and table directory before writing SQL."
    )
    return "\n".join(lines)


def format_schema_overview(
    conn: WorkspaceDatabaseConnection,
    tables: Sequence[DatabaseTableDoc],
    *,
    include_semantic_docs: bool = True,
    include_verified_queries: bool = True,
) -> str:
    lines: list[str] = [
        f"# Database: {conn.name} ({conn.engine})",
        f"connection_id={conn.id} | slug={conn.slug} | max_rows={conn.max_rows}",
    ]
    if conn.description:
        lines.append(f"Description: {conn.description}")

    if include_semantic_docs and conn.default_rules:
        lines.append("\n## Global Query Rules (MUST FOLLOW)")
        lines.append(conn.default_rules.strip())

    if include_semantic_docs and conn.business_glossary:
        lines.append("\n## Business Glossary & Metric Formulas")
        for item in conn.business_glossary:
            if not isinstance(item, dict):
                continue
            term = str(item.get("term") or "").strip()
            definition = str(item.get("definition") or "").strip()
            formula = str(item.get("formula_sql") or "").strip()
            if not term:
                continue
            entry = f"- **{term}**: {definition}"
            if formula:
                entry += f" | SQL: `{formula}`"
            lines.append(entry)

    exposed = [t for t in tables if t.is_exposed]
    lines.append(f"\n## Tables ({len(exposed)} exposed)")
    if not exposed:
        lines.append("(No tables introspected yet. Run schema introspection first.)")
    for tbl in exposed:
        qual = (
            f"{tbl.schema_name}.{tbl.table_name}"
            if tbl.schema_name not in ("", "main", "public")
            else tbl.table_name
        )
        est = f" (~{tbl.row_estimate:,} rows)" if tbl.row_estimate is not None else ""
        visible_cols, hidden_count = filter_visible_columns(
            tbl.table_name, tbl.columns_meta or [], conn.denied_columns or []
        )
        col_labels = [
            _format_overview_column(c) for c in visible_cols if str(c.get("name") or "").strip()
        ]
        parts: list[str] = []
        if include_semantic_docs and tbl.business_summary:
            sem = tbl.business_summary.strip()
            if tbl.grain:
                sem += f" [grain: {tbl.grain}]"
            parts.append(sem)
        if col_labels:
            preview = ", ".join(col_labels[:12]) + ("..." if len(col_labels) > 12 else "")
            parts.append(f"cols: {preview}")
        if hidden_count > 0:
            parts.append(f"[{hidden_count} restricted col(s) hidden]")
        summary = f" — {' | '.join(parts)}" if parts else ""
        lines.append(f"- `{qual}` ({tbl.table_type}){est}{summary}")

    if include_verified_queries and conn.verified_queries:
        lines.append("\n## Verified Example Queries")
        for ex in conn.verified_queries[:8]:
            if not isinstance(ex, dict):
                continue
            q = str(ex.get("question") or "").strip()
            sql = str(ex.get("sql") or "").strip()
            notes = str(ex.get("notes") or "").strip()
            if not q or not sql:
                continue
            lines.append(f"- Q: {q}")
            lines.append(f"  SQL: `{sql}`")
            if notes:
                lines.append(f"  Note: {notes}")

    if len(exposed) <= SMALL_DB_WILDCARD_TABLE_LIMIT:
        lines.append(
            '\nCall describe_database_schema(connection_id=..., tables=["*"]) to inspect ALL '
            "tables in one call, or pass all needed table names in a single batched "
            "tables=[...] call to see exact columns, units, enum mappings, caveats, join "
            "hints, and sample rows."
        )
    else:
        lines.append(
            "\nCall describe_database_schema(connection_id=..., tables=[...]) passing ALL "
            "relevant table names in a single batched call (rather than one table per call) "
            "to see exact columns, units, enum mappings, caveats, join hints, and sample rows."
        )
    return "\n".join(lines)


def format_table_details(
    conn: WorkspaceDatabaseConnection,
    tables: Sequence[DatabaseTableDoc],
    *,
    include_semantic_docs: bool = True,
    include_samples: bool = True,
) -> str:
    if not tables:
        return (
            "None of the requested tables exist or are exposed on this connection. "
            "Call describe_database_schema(connection_id=...) without tables to list all tables."
        )
    lines: list[str] = [f"# Detailed Schema — {conn.name} ({conn.engine})"]
    if include_semantic_docs and conn.default_rules:
        lines.append(f"Global rules: {conn.default_rules.strip()}")

    for tbl in tables:
        qual = (
            f"{tbl.schema_name}.{tbl.table_name}"
            if tbl.schema_name not in ("", "main", "public")
            else tbl.table_name
        )
        est = f" (~{tbl.row_estimate:,} rows)" if tbl.row_estimate is not None else ""
        lines.append(f"\n## Table `{qual}` ({tbl.table_type}){est}")
        if include_semantic_docs:
            if tbl.business_summary:
                lines.append(f"Summary: {tbl.business_summary}")
            if tbl.grain:
                lines.append(f"Grain: {tbl.grain}")
            if tbl.caveats:
                lines.append(f"IMPORTANT CAVEATS: {tbl.caveats}")

        raw_cols = tbl.columns_meta or []
        denied_cols = conn.denied_columns or []
        visible_cols, hidden_count = filter_visible_columns(tbl.table_name, raw_cols, denied_cols)
        restricted_names = _restricted_column_names(tbl.table_name, raw_cols, denied_cols)

        lines.append("Columns:")
        for col in visible_cols:
            name = str(col.get("name") or "")
            ctype = str(col.get("type") or "")
            flags: list[str] = []
            if col.get("is_pk"):
                flags.append("PK")
            if col.get("fk_target"):
                flags.append(f"FK->{col['fk_target']}")
            if col.get("nullable") is False:
                flags.append("NOT NULL")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            extras: list[str] = []
            if include_semantic_docs:
                desc = str(col.get("description") or "").strip()
                unit = str(col.get("unit") or "").strip()
                enums = col.get("enum_values") or {}
                if desc:
                    extras.append(desc)
                if unit:
                    extras.append(f"unit={unit}")
                if isinstance(enums, dict) and enums:
                    enum_str = ", ".join(f"{k}={v}" for k, v in enums.items())
                    extras.append(f"values: {{{enum_str}}}")
            if include_samples:
                samples = col.get("sample_values") or []
                if samples:
                    extras.append(f"samples={samples[:5]}")
            extra_str = f" — {'; '.join(extras)}" if extras else ""
            lines.append(f"  - `{name}` ({ctype}){flag_str}{extra_str}")
        if hidden_count > 0:
            lines.append(
                f"  (Note: {hidden_count} restricted credential/PII column(s) omitted; "
                "select explicit columns instead of SELECT *.)"
            )

        if include_semantic_docs and tbl.join_hints:
            lines.append("Join hints:")
            for hint in tbl.join_hints:
                if not isinstance(hint, dict):
                    continue
                target = str(hint.get("target_table") or "").strip()
                jsql = str(hint.get("join_sql") or "").strip()
                card = str(hint.get("cardinality") or "").strip()
                notes = str(hint.get("notes") or "").strip()
                card_str = f" ({card})" if card else ""
                note_str = f" — {notes}" if notes else ""
                lines.append(f"  - -> `{target}`{card_str}: `{jsql}`{note_str}")

        if include_samples and tbl.sample_rows:
            filtered_rows: list[dict[str, Any]] = []
            for row in tbl.sample_rows[:3]:
                if not isinstance(row, dict):
                    continue
                safe_row = {
                    k: v
                    for k, v in row.items()
                    if str(k).strip().lower().strip('"') not in restricted_names
                }
                if safe_row:
                    filtered_rows.append(safe_row)
            if filtered_rows:
                lines.append("Sample rows (fenced untrusted data):")
                lines.append("<untrusted_database_sample>")
                for row in filtered_rows:
                    pairs = ", ".join(
                        f"{_escape_fence(str(k))}={_escape_fence(str(v))}" for k, v in row.items()
                    )
                    lines.append(f"  {{{pairs}}}")
                lines.append("</untrusted_database_sample>")

    return "\n".join(lines)


def format_query_result(
    conn: WorkspaceDatabaseConnection,
    sql: str,
    result: DatabaseQueryResult,
) -> str:
    header_meta = (
        f"connection={conn.name} ({conn.engine}) | rows={result.row_count}"
        f"{' (truncated at cap)' if result.truncated else ''} | elapsed={result.elapsed_ms:.1f}ms"
    )
    if not result.rows:
        return (
            f"{header_meta}\n"
            f"SQL: {sql}\n"
            "<untrusted_database_result>\n"
            "(0 rows returned)\n"
            "</untrusted_database_result>"
        )

    cols = result.columns
    table_lines = [
        "| " + " | ".join(_escape_fence(c) for c in cols) + " |",
        "| " + " | ".join("---" for _ in cols) + " |",
    ]
    for row in result.rows:
        cells: list[str] = []
        for c in cols:
            val = row.get(c)
            rendered = (
                "NULL"
                if val is None
                else _escape_fence(str(val)).replace("|", "\\|").replace("\n", " ")
            )
            cells.append(rendered)
        table_lines.append("| " + " | ".join(cells) + " |")

    note = ""
    if result.truncated:
        note = (
            f"\nNote: Result was truncated at {result.row_count} rows. "
            "Aggregate with GROUP BY or tighten your WHERE / ORDER BY / LIMIT clause."
        )
    return (
        f"{header_meta}\n"
        "<untrusted_database_result>\n"
        + "\n".join(table_lines)
        + "\n</untrusted_database_result>"
        + note
    )
