from dataclasses import dataclass, field
from datetime import date, datetime
from uuid import UUID


@dataclass(frozen=True)
class WorkspaceSummary:
    workspace_id: UUID
    slug: str
    name: str
    role: str
    description: str | None
    documents: int


def format_workspaces(entries: list[WorkspaceSummary]) -> str:
    if not entries:
        return "No workspaces are in scope for this API key."
    lines = [f"Workspaces ({len(entries)}):"]
    for entry in entries:
        line = (
            f"  [{entry.workspace_id}] {entry.slug} — {entry.name} "
            f"({entry.role})  {entry.documents} document(s)"
        )
        if entry.description:
            line += f"  {entry.description}"
        lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True)
class DocumentReport:
    filename: str
    document_id: UUID
    workspace_name: str
    workspace_id: UUID
    media_type: str
    size_bytes: int
    uploaded_at: datetime | None
    status: str
    pipeline: str | None
    chunks: int
    embedded_chunks: int
    pages: int
    sections: int
    images: int
    described_images: int
    rows: int
    columns: list[str]
    last_error: str | None
    queryable: bool
    row_stored: bool
    tables: list[tuple[str, list[str], int]] = field(default_factory=list)
    title: str | None = None
    doc_category: str | None = None
    doc_subtype: str | None = None
    primary_entities: list[str] = field(default_factory=list)
    counterparties: list[str] = field(default_factory=list)
    period_label: str | None = None
    effective_date: str | None = None
    document_number: str | None = None
    version_label: str | None = None
    summary: str | None = None
    version_group_name: str | None = None
    version_relation: str | None = None
    version_is_latest: bool | None = None
    version_siblings: list[str] = field(default_factory=list)
    as_of: date | None = None
    version_temporal_status: str | None = None


def format_document_report(report: DocumentReport) -> str:
    lines = [
        f"filename: {report.filename}",
        f"document_id: {report.document_id}",
        f"workspace: {report.workspace_name} [{report.workspace_id}]",
        f"media_type: {report.media_type}",
        f"size_bytes: {report.size_bytes}",
    ]
    if report.uploaded_at is not None:
        lines.append(f"uploaded: {report.uploaded_at.date().isoformat()}")
    lines.append(f"status: {report.status}")
    if report.pipeline:
        lines.append(f"pipeline: {report.pipeline}")
    if report.as_of is not None:
        lines.append(f"as_of: {report.as_of.isoformat()}")

    if report.title:
        lines.append(f"title: {report.title}")
    if report.doc_category:
        doc_type = (
            f"{report.doc_category} ({report.doc_subtype})"
            if report.doc_subtype
            else report.doc_category
        )
        lines.append(f"document_type: {doc_type}")
    if report.primary_entities:
        lines.append(f"primary_entities: {', '.join(report.primary_entities)}")
    if report.counterparties:
        lines.append(f"counterparties: {', '.join(report.counterparties)}")
    if report.period_label:
        lines.append(f"period: {report.period_label}")
    if report.effective_date:
        lines.append(f"effective_date: {report.effective_date}")
    if report.document_number:
        lines.append(f"document_number: {report.document_number}")
    if report.version_label:
        lines.append(f"version_label: {report.version_label}")
    if report.summary:
        lines.append(f"summary: {report.summary}")

    if report.version_group_name:
        state = (
            "latest"
            if report.version_is_latest
            else ("superseded" if report.version_relation == "supersedes" else "historical")
        )
        if report.as_of is not None and report.version_temporal_status:
            state = report.version_temporal_status
        lines.append(
            f"version_group: {report.version_group_name} "
            f"(relation={report.version_relation}, status={state})"
        )
        if report.version_siblings:
            lines.append("versions:")
            for sibling in report.version_siblings:
                lines.append(f"  {sibling}")

    if report.row_stored:
        lines.append(f"rows: {report.rows}")
        if report.tables:
            for name, table_columns, table_rows in report.tables:
                label = name or "(root)"
                columns = ", ".join(table_columns) if table_columns else "unknown"
                lines.append(f"table {label}: {table_rows} rows; columns: {columns}")
        else:
            columns = ", ".join(report.columns) if report.columns else "unknown"
            lines.append(f"columns: {columns}")
        lines.append(
            "queryable with query_rows"
            if report.queryable
            else "row queries are not enabled on this deployment"
        )
    else:
        lines.append(f"chunks: {report.chunks} ({report.embedded_chunks} embedded)")
        lines.append(f"pages: {report.pages or 'unknown'}")
        lines.append(f"sections: {report.sections}")
        lines.append(f"images: {report.images} ({report.described_images} described)")

    if report.last_error:
        lines.append(f"last_error: {report.last_error}")
    if report.chunks == 0 and not report.row_stored and report.status == "ready":
        lines.append(
            "warning: no text chunks were extracted, so searching this document "
            "cannot find anything. A scanned PDF without a text layer produces "
            "this; re-ingesting it with OCR is the fix."
        )
    return "\n".join(lines)
