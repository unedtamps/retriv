import json
import re
from typing import Any

from app.retrieval.sql import Catalogue


def format_catalogue(
    catalogue: Catalogue,
    *,
    header: str = "Queryable files:",
    queryable: bool = True,
) -> str:
    if not catalogue.entries:
        return f"{header} none yet.\n\n"
    lines: list[str] = []
    if not queryable:
        lines.append(
            "These files exist and hold rows, but this deployment cannot query "
            "them: the row-query tool is not enabled. Report the data as "
            "present but not queryable, never as absent."
        )
        lines.append("")
    lines.extend(
        f"  {label}  [{entry.document_id}]  {entry.row_count} rows"
        f"  columns: {', '.join(entry.columns) if entry.columns else 'unknown'}"
        for entry in catalogue.entries
        for label in (f"{entry.filename} › sheet {entry.sheet}" if entry.sheet else entry.filename,)
    )
    if catalogue.hidden:
        lines.append(
            f"  ... and {catalogue.hidden} more file(s). Call list_queryable_files() to see them."
        )
    return f"{header}\n" + "\n".join(lines) + "\n\n"


def mentions_document_id(sql: str) -> bool:
    return bool(re.search(r"\bdocument_id\b", sql, re.IGNORECASE))


def format_values(values: list[dict[str, Any]], *, limit: int = 50) -> str:
    if not values:
        return ""
    shown = values[:limit]
    lines = ["Result (computed, not citable):"]
    columns = list(shown[0])
    lines.append("  " + " | ".join(columns))
    for value in shown:
        lines.append("  " + " | ".join(_render_value(value.get(name, "")) for name in columns))
    if len(values) > len(shown):
        lines.append(f"  ... and {len(values) - len(shown)} more row(s).")
    return "\n".join(lines) + "\n\n"


def _render_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)
