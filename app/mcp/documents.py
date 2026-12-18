from datetime import date

from app.db.models import VERSION_RELATION_PERIODIC_SERIES
from app.documents.search import DocumentSummary, find_documents
from app.documents.version_types import DocumentVersionSignal

__all__ = ["DocumentSummary", "find_documents", "format_documents"]


def _validity_window(signal: DocumentVersionSignal) -> str:
    """The ``valid_from``/``valid_to`` span of a version member, when known."""
    if signal.valid_from is not None and signal.valid_to is not None:
        return f", {signal.valid_from.isoformat()} to {signal.valid_to.isoformat()}"
    if signal.valid_from is not None:
        return f", from {signal.valid_from.isoformat()}"
    if signal.valid_to is not None:
        return f", until {signal.valid_to.isoformat()}"
    return ""


def _temporal_version_label(signal: DocumentVersionSignal) -> str | None:
    """A point-in-time version line, e.g. ``ACTIVE @ 2026-07-05 (v2 of 3)``."""
    if signal.temporal_status is None:
        return None
    return (
        f"{signal.temporal_status} "
        f"(v{signal.version_rank} of {signal.version_count}{_validity_window(signal)})"
    )


def _filter_note(
    *,
    doc_category: str | None,
    entity: str | None,
    document_number: str | None,
    effective_from: date | None,
    effective_to: date | None,
) -> str | None:
    """One line naming the structured filters a listing was narrowed by."""
    parts: list[str] = []
    if doc_category:
        parts.append(f"doc_category={doc_category}")
    if entity:
        parts.append(f"entity={entity!r}")
    if document_number:
        parts.append(f"document_number={document_number!r}")
    if effective_from is not None:
        parts.append(f"effective_from={effective_from.isoformat()}")
    if effective_to is not None:
        parts.append(f"effective_to={effective_to.isoformat()}")
    return ", ".join(parts) if parts else None


def format_documents(
    summaries: list[DocumentSummary],
    *,
    total: int,
    pattern: str | None,
    queryable: bool = True,
    as_of: date | None = None,
    doc_category: str | None = None,
    entity: str | None = None,
    document_number: str | None = None,
    effective_from: date | None = None,
    effective_to: date | None = None,
) -> str:
    as_of_note = f" as of {as_of.isoformat()}" if as_of is not None else ""
    filters = _filter_note(
        doc_category=doc_category,
        entity=entity,
        document_number=document_number,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    if not summaries:
        if filters is None:
            # Byte-for-byte the pre-filter message: callers that pass no
            # structured filters see exactly what they saw before.
            if pattern:
                return (
                    f"No document matching {pattern!r} (by filename or metadata) "
                    f"is in scope for this API key{as_of_note}.\n\n"
                )
            return f"No documents are in scope for this API key{as_of_note}.\n\n"
        subject = (
            f"No document matching {pattern!r} (by filename or metadata)"
            if pattern
            else "No document"
        )
        return (
            f"{subject} matches the active filters ({filters}){as_of_note}.\n"
            "[evidence_status=no_qualifying_evidence] Certified 0-match result: no "
            "qualifying document exists for this request. Say that none was found "
            "instead of guessing about documents outside it.\n\n"
        )

    suffix = f" (as of {as_of.isoformat()})" if as_of is not None else ""
    header = f"Documents matching {pattern!r}{suffix}" if pattern else f"Documents{suffix}"
    if filters is not None:
        header += f" (filters: {filters})"
    header += ":"
    lines = [header]
    for summary in summaries:
        details = [
            f"[{summary.document_id}]",
            summary.filename,
            f"workspace_id={summary.workspace_id}",
            f"status={summary.status}",
            f"{summary.size_bytes} bytes",
        ]
        if summary.primary_entities:
            entities = ", ".join(summary.primary_entities[:2])
            details.append(f'entity="{entities}"')
        doc_kind = summary.doc_subtype or (
            summary.doc_category.replace("_", " ")
            if summary.doc_category and summary.doc_category != "other"
            else None
        )
        if doc_kind:
            details.append(f'type="{doc_kind}"')
        if summary.period_label:
            details.append(f'period="{summary.period_label}"')
        document_number = getattr(summary, "document_number", None)
        if document_number:
            details.append(f'doc_number="{document_number}"')
        if summary.effective_date:
            details.append(f'effective="{summary.effective_date}"')
        if summary.version_signal is not None:
            sig = summary.version_signal
            temporal = _temporal_version_label(sig) if as_of is not None else None
            if temporal is not None:
                details.append(f'version="{temporal}"')
            elif sig.is_superseded:
                details.append(
                    f'version="superseded (latest: {sig.latest_filename} '
                    f'[{sig.latest_document_id}])"'
                )
            elif sig.relation_kind == VERSION_RELATION_PERIODIC_SERIES:
                suffix_rank = ", latest" if sig.is_latest else ""
                details.append(
                    f'version="series ({sig.version_rank} of {sig.version_count}{suffix_rank})"'
                )
            elif sig.is_latest:
                details.append(f'version="latest (v{sig.version_rank} of {sig.version_count})"')
        if summary.is_row_stored:
            details.append(f"{summary.row_count} rows")
            details.append(
                "queryable with query_rows" if queryable else "row queries are not enabled"
            )
        lines.append("  " + "  ".join(details))

    if total > len(summaries):
        lines.append(f"  ... and {total - len(summaries)} more. Raise limit to see them.")
    elif total == 0:
        lines.append("  none yet")

    body = "\n".join(lines)
    if pattern is None:
        body += (
            "\nUse this when you need a document_id: pass it to "
            "get_document_link, or to query_rows for a CSV, workbook or JSON data file.\n"
        )
    return body + "\n\n"
