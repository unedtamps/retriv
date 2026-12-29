"""AST-level read-only SQL validator and limit enforcer powered by ``sqlglot``.

Every model-generated query passes through this validator before touching any
database driver. Defense-in-depth layers:
1. Exactly one SQL statement (no stacked queries).
2. Root must be a read-only ``SELECT`` / set-operation (``UNION``/``INTERSECT``/``EXCEPT``).
3. Full AST walk forbids all writes, DDL, transactions, PRAGMAs, COPY, SELECT INTO,
   row locks (``FOR UPDATE``), and data-modifying CTEs.
4. Blocks dangerous system functions (file I/O, sleep, dblink, role/config mutation)
   and internal catalog tables (``pg_catalog``, ``pg_authid``, ``sqlite_master``, etc.).
5. Enforces allowed schemas, exposed table allowlists, and denied-column restrictions
   (including refusing ``SELECT *`` on tables with denied columns).
6. Wraps the query with a hard outer ``LIMIT (max_rows + 1)`` cap to detect truncation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from app.db.models import DATABASE_ENGINE_POSTGRESQL, DATABASE_ENGINE_SQLITE

_FORBIDDEN_EXPRESSIONS: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Command,
    exp.Copy,
    exp.Set,
    exp.Pragma,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Merge,
    exp.LoadData,
    exp.Into,
    exp.Lock,
    exp.Grant,
    exp.Revoke,
)
# Also include TruncateTable if present in this sqlglot version.
if hasattr(exp, "TruncateTable"):
    _FORBIDDEN_EXPRESSIONS = (*_FORBIDDEN_EXPRESSIONS, exp.TruncateTable)
if hasattr(exp, "Attach"):
    _FORBIDDEN_EXPRESSIONS = (*_FORBIDDEN_EXPRESSIONS, exp.Attach)

_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_sleep",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "set_config",
        "lo_import",
        "lo_export",
        "lo_unlink",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "query_to_xml",
        "load_extension",
        "fts3_tokenizer",
    }
)

_FORBIDDEN_SCHEMAS = frozenset(
    {
        "pg_catalog",
        "information_schema",
        "pg_toast",
        "pg_temp",
    }
)

_FORBIDDEN_TABLES = frozenset(
    {
        "pg_authid",
        "pg_shadow",
        "pg_roles",
        "pg_user",
        "pg_stat_activity",
        "pg_settings",
        "pg_hba_file_rules",
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
        "sqlite_temp_schema",
    }
)


class SqlValidationError(ValueError):
    """Raised when a SQL statement violates read-only or schema-access policy."""


@dataclass(frozen=True)
class ValidatedSql:
    original_sql: str
    executable_sql: str
    referenced_tables: tuple[str, ...]
    effective_limit: int


def _dialect_for_engine(engine: str) -> str:
    if engine == DATABASE_ENGINE_POSTGRESQL:
        return "postgres"
    if engine == DATABASE_ENGINE_SQLITE:
        return "sqlite"
    raise SqlValidationError(f"Unsupported SQL engine: {engine}")


_WHOLE_ROW_FUNCTIONS = frozenset(
    {
        "row_to_json",
        "to_json",
        "to_jsonb",
        "record_out",
        "hstore",
    }
)


def _parse_denied_columns(
    denied_columns: Sequence[str],
) -> tuple[set[str], dict[str, set[str]]]:
    global_denied: set[str] = set()
    table_denied: dict[str, set[str]] = {}
    for entry in denied_columns:
        cleaned = str(entry or "").strip().lower()
        if not cleaned:
            continue
        if "." in cleaned:
            tbl, col = cleaned.rsplit(".", 1)
            tbl = tbl.split(".")[-1].strip().strip('"').strip()
            col = col.strip().strip('"').strip()
            if tbl and col:
                table_denied.setdefault(tbl, set()).add(col)
        else:
            bare = cleaned.strip('"').strip()
            if bare:
                global_denied.add(bare)
    return global_denied, table_denied


def validate_and_rewrite_sql(
    sql: str,
    *,
    engine: str,
    allowed_schemas: Sequence[str] = (),
    exposed_tables: Sequence[str] | None = None,
    denied_columns: Sequence[str] = (),
    max_rows: int = 200,
    requested_limit: int | None = None,
) -> ValidatedSql:
    raw = (sql or "").strip()
    if not raw:
        raise SqlValidationError("SQL query must not be empty.")
    if len(raw) > 16_000:
        raise SqlValidationError("SQL query exceeds the 16,000-character safety limit.")

    dialect = _dialect_for_engine(engine)
    try:
        statements = sqlglot.parse(raw, read=dialect)
    except ParseError as exc:
        raise SqlValidationError(
            f"SQL syntax error: {exc}. Check quoting, commas, and dialect syntax ({dialect})."
        ) from exc

    non_empty = [stmt for stmt in statements if stmt is not None]
    if len(non_empty) != 1:
        raise SqlValidationError("Exactly one read-only SELECT statement is allowed per query.")

    root = non_empty[0]
    if not isinstance(root, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)):
        raise SqlValidationError(
            "Only read-only SELECT (or WITH ... SELECT) queries are permitted."
        )

    # Walk the entire AST to block any nested write/DDL/lock/command/dangerous function.
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_EXPRESSIONS):
            raise SqlValidationError(
                f"Disallowed SQL operation '{type(node).__name__}': "
                "only read-only queries are permitted."
            )
        if isinstance(node, exp.Anonymous):
            fn_name = (node.name or "").strip().lower()
            if fn_name in _FORBIDDEN_FUNCTIONS:
                raise SqlValidationError(
                    f"Function '{fn_name}' is blocked for read-only database queries."
                )
        if isinstance(node, exp.Func):
            fn_name = (node.sql_name() or "").strip().lower()
            if fn_name in _FORBIDDEN_FUNCTIONS:
                raise SqlValidationError(
                    f"Function '{fn_name}' is blocked for read-only database queries."
                )

    # Collect CTE names so they are not mistaken for physical tables.
    cte_names: set[str] = set()
    for cte in root.find_all(exp.CTE):
        alias = (cte.alias or "").strip().lower()
        if alias:
            cte_names.add(alias)

    allowed_schema_set = {s.strip().lower() for s in allowed_schemas if str(s).strip()}
    exposed_table_set = (
        {t.strip().lower() for t in exposed_tables if str(t).strip()}
        if exposed_tables is not None
        else None
    )

    # Map table aliases -> physical table names for denied-column checks.
    alias_to_table: dict[str, str] = {}
    referenced_tables: list[str] = []
    seen_tables: set[str] = set()

    for tbl in root.find_all(exp.Table):
        tbl_name = (tbl.name or "").strip().lower()
        schema_name = (tbl.db or "").strip().lower()
        if not tbl_name:
            continue
        if schema_name in _FORBIDDEN_SCHEMAS or tbl_name in _FORBIDDEN_TABLES:
            prefix = f"{schema_name}." if schema_name else ""
            raise SqlValidationError(f"Access to system catalog '{prefix}{tbl_name}' is blocked.")
        if not schema_name and tbl_name in cte_names:
            continue

        if schema_name and allowed_schema_set and schema_name not in allowed_schema_set:
            raise SqlValidationError(
                f"Schema '{schema_name}' is not in this connection's allowed schemas "
                f"({', '.join(sorted(allowed_schema_set))})."
            )
        if exposed_table_set is not None:
            qualified = f"{schema_name}.{tbl_name}" if schema_name else tbl_name
            if tbl_name not in exposed_table_set and qualified not in exposed_table_set:
                raise SqlValidationError(
                    f"Table '{qualified}' is not exposed on this database connection. "
                    "Call describe_database_schema to see the available tables."
                )

        if tbl_name not in seen_tables:
            seen_tables.add(tbl_name)
            referenced_tables.append(tbl_name)
        alias_to_table[tbl_name] = tbl_name
        alias = (tbl.alias or "").strip().lower()
        if alias:
            alias_to_table[alias] = tbl_name

    # Enforce denied columns (both explicit references and SELECT * when any
    # referenced table has a denied column).
    global_denied, table_denied = _parse_denied_columns(denied_columns)
    if global_denied or table_denied:
        referenced_has_denied = bool(global_denied) or any(t in table_denied for t in seen_tables)
        if referenced_has_denied:
            for node in root.walk():
                fn_name = ""
                if isinstance(node, exp.Anonymous):
                    fn_name = (node.name or "").strip().lower()
                elif isinstance(node, exp.Func):
                    fn_name = (node.sql_name() or "").strip().lower()
                if fn_name in _WHOLE_ROW_FUNCTIONS:
                    raise SqlValidationError(
                        f"Function '{fn_name}' is blocked when querying table(s) with "
                        "restricted columns. Select only the allowed columns explicitly."
                    )

            for star in root.find_all(exp.Star):
                parent_col = star.parent
                if isinstance(parent_col, exp.Count):
                    # COUNT(*) does not leak column values.
                    continue
                if isinstance(parent_col, exp.Column) and parent_col.table:
                    target_tbl = alias_to_table.get(
                        parent_col.table.strip().lower(), parent_col.table.strip().lower()
                    )
                    if global_denied or target_tbl in table_denied:
                        raise SqlValidationError(
                            f"SELECT {parent_col.table}.* is blocked because table '{target_tbl}' "
                            "contains restricted columns. Select allowed columns explicitly."
                        )
                else:
                    raise SqlValidationError(
                        "SELECT * is blocked because this query touches table(s) with restricted "
                        "columns. Select only the allowed columns explicitly."
                    )

        for col in root.find_all(exp.Column):
            col_name = (col.name or "").strip().lower()
            if not col_name:
                continue
            if col_name in global_denied:
                raise SqlValidationError(
                    f"Column '{col_name}' is restricted and cannot be queried."
                )
            qualifier = (col.table or "").strip().lower()
            if qualifier:
                phys = alias_to_table.get(qualifier, qualifier)
                if col_name in table_denied.get(phys, ()):
                    raise SqlValidationError(
                        f"Column '{phys}.{col_name}' is restricted and cannot be queried."
                    )
            else:
                for t in seen_tables:
                    if col_name in table_denied.get(t, ()):
                        raise SqlValidationError(
                            f"Column '{t}.{col_name}' is restricted and cannot be queried."
                        )

    effective_limit = max(1, min(requested_limit or max_rows, max_rows))
    cleaned_sql = raw.rstrip().rstrip(";")
    # Wrap with an outer LIMIT (effective_limit + 1) to guarantee bounded execution
    # and accurate truncation detection without altering inner ORDER BY / CTEs.
    executable_sql = f"SELECT * FROM ({cleaned_sql}) AS _retriv_q LIMIT {effective_limit + 1}"  # noqa: S608

    return ValidatedSql(
        original_sql=cleaned_sql,
        executable_sql=executable_sql,
        referenced_tables=tuple(referenced_tables),
        effective_limit=effective_limit,
    )
