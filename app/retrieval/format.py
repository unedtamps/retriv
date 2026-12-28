import json
from collections.abc import Iterable
from html import escape
from uuid import UUID

from app.retrieval.navigation import DocumentOutline
from app.retrieval.schemas import ContextSource, NavigationWindow


def _page_label(source: ContextSource) -> str:
    return ", ".join(str(page) for page in source.page_numbers) or "unknown"


def _filename_label(source: ContextSource) -> str:
    return json.dumps(source.filename or "unknown", ensure_ascii=True)


def _section_label(source: ContextSource) -> str:
    if not source.section_path:
        return ""
    return f" section={json.dumps(list(source.section_path), ensure_ascii=True)}"


def _is_requested_point_in_time(source: ContextSource) -> bool:
    return (source.temporal_status or "").startswith("ACTIVE @ ")


def _version_label(source: ContextSource) -> str:
    if not source.version_status and source.temporal_status is None:
        return ""
    version = ""
    if source.version_status:
        version = f" version={source.version_status}"
        if (
            source.version_status == "superseded"
            and source.latest_document_id is not None
            and not _is_requested_point_in_time(source)
        ):
            latest_name = json.dumps(source.latest_filename or "unknown", ensure_ascii=True)
            version += (
                f" latest_document_id={source.latest_document_id} latest_filename={latest_name}"
            )
    if source.temporal_status is not None:
        temporal = json.dumps(source.temporal_status, ensure_ascii=True)
        version += f" temporal_status={temporal}"
        if source.valid_from is not None:
            version += f" valid_from={source.valid_from.isoformat()}"
        if source.valid_to is not None:
            version += f" valid_to={source.valid_to.isoformat()}"
    return version


def format_context(
    sources: list[ContextSource],
    indices: dict[UUID, int],
    *,
    already_seen: set[UUID] | None = None,
    already_seen_docs: set[tuple[UUID, UUID]] | None = None,
) -> str:
    """Render retrieved chunks for the model, compacting repeated metadata.

    Chunks from one document that arrive together share a single
    ``<untrusted_document_text>`` envelope, and the document-level metadata
    (filename, workspace_id, document_id, version) is written once. A chunk
    the caller already showed in an earlier call (``already_seen``) collapses
    to a one-line back-reference, and a document whose ids were already shown
    in an earlier call (``already_seen_docs``) omits the repeated UUIDs.
    """
    seen_before = already_seen or set()
    pieces: list[str] = []
    open_doc: tuple[UUID, UUID] | None = None
    seen_docs: set[tuple[UUID, UUID]] = set(already_seen_docs or ())
    last_section_by_doc: dict[tuple[UUID, UUID], tuple[str, ...]] = {}

    def add(text: str) -> None:
        if pieces:
            pieces.append("\n\n")
        pieces.append(text)

    def close_envelope() -> None:
        nonlocal open_doc
        if open_doc is not None:
            pieces.append("\n</untrusted_document_text>")
            open_doc = None

    for source in sources:
        index = indices[source.chunk_id]
        pages = _page_label(source)
        kind = " kind=heading" if source.is_heading_only else ""

        if source.chunk_id in seen_before:
            close_envelope()
            add(
                f"[{index}] filename={_filename_label(source)} page_number={pages} "
                f"ordinal={source.ordinal} (already shown above)"
            )
            continue

        doc_key = (source.workspace_id, source.document_id)
        section = _section_label(source)
        section_path = tuple(source.section_path)

        if doc_key not in seen_docs:
            close_envelope()
            add(
                f"[{index}] filename={_filename_label(source)} page_number={pages}{section}{kind}"
                f"{_version_label(source)} ordinal={source.ordinal} "
                f"workspace_id={source.workspace_id} document_id={source.document_id}\n"
                f"<untrusted_document_text>\n{escape(source.text)}"
            )
            seen_docs.add(doc_key)
            last_section_by_doc[doc_key] = section_path
            open_doc = doc_key
            continue

        repeated_section = "" if last_section_by_doc.get(doc_key) == section_path else section
        if open_doc == doc_key:
            # Contiguous with the chunk above: keep the same text envelope and
            # write only the per-chunk label.
            add(
                f"[{index}] page_number={pages}{repeated_section}{kind} "
                f"ordinal={source.ordinal}\n{escape(source.text)}"
            )
        else:
            # The document reappears later in the batch: open a fresh envelope,
            # but repeat only the filename, not the ids or version.
            close_envelope()
            add(
                f"[{index}] filename={_filename_label(source)} page_number={pages}"
                f"{repeated_section}{kind} ordinal={source.ordinal}\n"
                f"<untrusted_document_text>\n{escape(source.text)}"
            )
        last_section_by_doc[doc_key] = section_path
        open_doc = doc_key

    close_envelope()
    return "".join(pieces)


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
        if source.version_status == "superseded"
        and source.latest_document_id is not None
        and not _is_requested_point_in_time(source)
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
        self._seen_docs: set[tuple[UUID, UUID]] = set()

    @property
    def seen_docs(self) -> set[tuple[UUID, UUID]]:
        return set(self._seen_docs)

    def register_chunk(self, chunk_id: UUID, workspace_id: UUID, document_id: UUID) -> int:
        """Assign or reuse the canonical citation label for one chunk."""
        label = self._by_chunk.get(chunk_id)
        if label is None:
            label = self._next
            self._next += 1
            self._by_chunk[chunk_id] = label
        self._seen_docs.add((workspace_id, document_id))
        return label

    def indices_for(self, sources: Iterable[ContextSource]) -> dict[UUID, int]:
        indices: dict[UUID, int] = {}
        for source in sources:
            indices[source.chunk_id] = self.register_chunk(
                source.chunk_id, source.workspace_id, source.document_id
            )
        return indices

    def assign(self, sources: Iterable[ContextSource]) -> tuple[dict[UUID, int], set[UUID]]:
        """Register ``sources`` and report which were already shown before.

        The mapping is identical to :meth:`indices_for`; the second element is
        the set of chunk ids that were already registered *before* this call,
        so the caller can render those as compact back-references.
        """
        source_list = list(sources)
        seen_in_prior = set(self._by_chunk)
        indices = self.indices_for(source_list)
        already_seen = {
            source.chunk_id for source in source_list if source.chunk_id in seen_in_prior
        }
        return indices, already_seen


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
