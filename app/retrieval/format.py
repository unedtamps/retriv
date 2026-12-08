import json
from collections.abc import Iterable
from html import escape
from uuid import UUID

from app.retrieval.navigation import DocumentOutline
from app.retrieval.schemas import ContextSource, NavigationWindow


def format_context(sources: list[ContextSource], indices: dict[UUID, int]) -> str:
    sections: list[str] = []
    for source in sources:
        index = indices[source.chunk_id]
        pages = ", ".join(str(page) for page in source.page_numbers) or "unknown"
        filename = json.dumps(source.filename or "unknown", ensure_ascii=True)
        section = (
            f" section={json.dumps(source.section_path, ensure_ascii=True)}"
            if source.section_path
            else ""
        )
        kind = " kind=heading" if source.is_heading_only else ""
        version = ""
        if source.version_status:
            version = f" version={source.version_status}"
            if source.version_status == "superseded" and source.latest_document_id is not None:
                latest_name = json.dumps(source.latest_filename or "unknown", ensure_ascii=True)
                version += (
                    f" latest_document_id={source.latest_document_id} latest_filename={latest_name}"
                )
        sections.append(
            f"[{index}] filename={filename} page_number={pages}{section}{kind}{version} "
            f"ordinal={source.ordinal} workspace_id={source.workspace_id} "
            f"document_id={source.document_id}\n"
            f"<untrusted_document_text>\n{escape(source.text)}\n</untrusted_document_text>"
        )
    return "\n\n".join(sections)


def navigation_hint(sources: list[ContextSource], indices: dict[UUID, int]) -> str:
    headings = [source for source in sources if source.is_heading_only]
    if not headings:
        return ""
    first = headings[0]
    label = f"source [{indices[first.chunk_id]}]"
    count = len(headings)
    total = len(sources)
    if count == 1:
        subject = f"1 of {total} sources is a heading with no text of its own"
        verb = "this source is"
    else:
        subject = f"{count} of {total} sources are headings with no text of their own"
        verb = "these sources are"
    return (
        f"{subject}. A heading is a signpost: the wording it points at is "
        f"elsewhere in the document, so {verb} not evidence that the document is "
        f"silent on the subject. Call "
        f"read_document(document_id={first.document_id}, "
        f"start_ordinal={first.ordinal}) to read forward from {label}."
    )


def version_hint(sources: list[ContextSource], indices: dict[UUID, int]) -> str:
    superseded = [
        source
        for source in sources
        if source.version_status == "superseded" and source.latest_document_id is not None
    ]
    if not superseded:
        return ""
    seen: set[UUID] = set()
    notes: list[str] = []
    for source in superseded:
        if source.document_id in seen:
            continue
        seen.add(source.document_id)
        label = f"[{indices[source.chunk_id]}]"
        latest_name = source.latest_filename or str(source.latest_document_id)
        notes.append(
            f"Source {label} ({source.filename or source.document_id}) is superseded by "
            f"{latest_name} (document_id={source.latest_document_id})."
        )
    return (
        "Version notice: "
        + " ".join(notes)
        + " Verify against the latest version unless the user specifically asked for an "
        "older version."
    )


def navigation_footer(window: NavigationWindow) -> str:
    if not window.sources:
        return f"No chunks at or after ordinal {window.total}."
    shown = len(window.sources)
    if window.next_ordinal is None:
        return f"— {shown} of {window.total} chunks, end of document. —"
    return (
        f"— {shown} of {window.total} chunks. "
        f"More follow: call read_document again with start_ordinal="
        f"{window.next_ordinal}. —"
    )


def source_indices(sources: dict[UUID, ContextSource], *, start: int = 1) -> dict[UUID, int]:
    return {chunk_id: index for index, chunk_id in enumerate(sources, start=start)}


class CitationIndex:
    def __init__(self, start: int = 1) -> None:
        self._next = start
        self._by_chunk: dict[UUID, int] = {}

    def indices_for(self, sources: Iterable[ContextSource]) -> dict[UUID, int]:
        indices: dict[UUID, int] = {}
        for source in sources:
            label = self._by_chunk.get(source.chunk_id)
            if label is None:
                label = self._next
                self._next += 1
                self._by_chunk[source.chunk_id] = label
            indices[source.chunk_id] = label
        return indices


def format_outline(outline: DocumentOutline) -> str:
    header = (
        f"filename={json.dumps(outline.filename, ensure_ascii=True)} "
        f"document_id={outline.document_id} chunks={outline.total_chunks} "
        f"pages={outline.page_count or 'unknown'} sections={outline.section_count}"
    )
    if not outline.has_headings:
        return (
            f"{header}\n"
            "No section headings were extracted from this document, so it has "
            "no outline. Read it in order with read_document instead."
        )

    lines = [header]
    for section in outline.sections:
        depth = max(0, len(section.section_path) - 1)
        label = section.section_path[-1] if section.section_path else section.section_key
        page = f"page {section.page}" if section.page is not None else "page unknown"
        lines.append(
            f"{'  ' * (depth + 1)}{label}  "
            f"[ordinal {section.ordinal}, {page}, {section.chunks} chunk(s)]"
        )
    if outline.truncated:
        lines.append(
            f"... showing {len(outline.sections)} of {outline.section_count} sections. "
            "Read from an ordinal above, or read_document from 0 to walk the document."
        )
    return "\n".join(lines)
