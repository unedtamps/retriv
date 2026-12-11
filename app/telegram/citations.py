"""Interactive citation buttons and highlighted PDF page previews for Telegram.

Callback data must survive a round trip through the Bot API, which caps it at
64 UTF-8 bytes, so a button carries only a kind, the originating agent message
id and the source index. The poller resolves the rest from stored turn data.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Final, Literal, TypeGuard
from uuid import UUID

import pymupdf

from app.telegram.text import escape_html, format_page_numbers

MAX_CALLBACK_DATA_BYTES: Final = 64
DEFAULT_MAX_CITATION_BUTTONS: Final = 24
DEFAULT_MAX_DOWNLOAD_BUTTONS: Final = 5
DEFAULT_MAX_PREVIEW_PAGES: Final = 3
COMPACT_CITATION_THRESHOLD: Final = 6

_DETAILED_BUTTONS_PER_ROW: Final = 2
_COMPACT_BUTTONS_PER_ROW: Final = 4
_COMPACT_LABEL_CHARS: Final = 34
_COMPACT_GRID_LABEL_CHARS: Final = 16
_DOWNLOAD_FILENAME_CHARS: Final = 30
_CALLBACK_KINDS: Final = frozenset({"cit", "doc"})
_DOCUMENT_ID_HEX_CHARS: Final = 32
_MAX_INDEX_DIGITS: Final = 18
_HIGHLIGHT_COLOR: Final = (0.85, 0.55, 0.05)
_HIGHLIGHT_FILL: Final = (1.0, 0.86, 0.22)
_RENDER_SCALES: Final = (2.0, 1.5, 1.0)
_MAX_RENDER_SIDE_PX: Final = 4096
_MAX_RENDER_AREA_PX: Final = 16_000_000


@dataclass(frozen=True)
class CitationCallback:
    """A parsed inline-button payload."""

    kind: Literal["cit", "doc"]
    message_id: UUID
    source_index: int


@dataclass(frozen=True)
class HighlightedPage:
    """One rendered PDF page with its 1-based page number."""

    page_number: int
    png: bytes


def encode_citation_callback(
    kind: Literal["cit", "doc"], message_id: UUID, source_index: int
) -> str:
    """Build callback data, rejecting anything the Bot API would truncate."""
    if kind not in _CALLBACK_KINDS:
        raise ValueError(f"unsupported callback kind: {kind!r}")
    if source_index < 1:
        raise ValueError("source_index must be positive")
    value = f"{kind}:{message_id.hex}:{source_index}"
    if len(value.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:
        raise ValueError("callback data exceeds the Telegram limit")
    return value


def decode_citation_callback(data: str) -> CitationCallback | None:
    """Parse callback data, returning ``None`` for anything malformed."""
    parts = data.split(":")
    if len(parts) != 3:
        return None
    kind, hex_part, index_part = parts
    if kind not in _CALLBACK_KINDS:
        return None
    if len(hex_part) != _DOCUMENT_ID_HEX_CHARS:
        return None
    try:
        message_id = UUID(hex=hex_part)
    except ValueError:
        return None
    if not (index_part.isascii() and index_part.isdigit()) or len(index_part) > _MAX_INDEX_DIGITS:
        return None
    source_index = int(index_part)
    if source_index < 1 or str(source_index) != index_part:
        return None
    return CitationCallback(
        kind="cit" if kind == "cit" else "doc",
        message_id=message_id,
        source_index=source_index,
    )


def build_citation_keyboard(
    message_id: UUID,
    sources: Sequence[dict[str, Any]],
    *,
    downloadable_workspace_ids: AbstractSet[UUID] = frozenset(),
    max_citation_buttons: int = DEFAULT_MAX_CITATION_BUTTONS,
    max_download_buttons: int = DEFAULT_MAX_DOWNLOAD_BUTTONS,
) -> dict[str, Any] | None:
    """Build the inline keyboard for one agent message, or ``None`` if empty."""
    rows: list[list[dict[str, str]]] = []
    seen_indices: set[int] = set()
    citation_entries: list[tuple[int, dict[str, Any], str]] = []
    citation_limit = max(0, max_citation_buttons)
    for source in sources:
        if len(citation_entries) >= citation_limit:
            break
        if not isinstance(source, dict):
            continue
        index = source.get("index")
        if not _is_positive_int(index) or index in seen_indices:
            continue
        try:
            callback = encode_citation_callback("cit", message_id, index)
        except ValueError:
            continue
        seen_indices.add(index)
        citation_entries.append((index, source, callback))

    compact_grid = len(citation_entries) > COMPACT_CITATION_THRESHOLD
    per_row = _COMPACT_BUTTONS_PER_ROW if compact_grid else _DETAILED_BUTTONS_PER_ROW
    citation_row: list[dict[str, str]] = []
    for index, source, callback in citation_entries:
        label = (
            _compact_citation_label(index, source.get("page_numbers"))
            if compact_grid
            else _citation_label(index, source.get("filename"), source.get("page_numbers"))
        )
        citation_row.append({"text": label, "callback_data": callback})
        if len(citation_row) == per_row:
            rows.append(citation_row)
            citation_row = []
    if citation_row:
        rows.append(citation_row)

    seen_documents: set[UUID] = set()
    download_limit = max(0, max_download_buttons)
    for source in sources:
        if len(seen_documents) >= download_limit:
            break
        if not isinstance(source, dict):
            continue
        document_id = _as_uuid(source.get("document_id"))
        workspace_id = _as_uuid(source.get("workspace_id"))
        index = source.get("index")
        if (
            document_id is None
            or workspace_id is None
            or workspace_id not in downloadable_workspace_ids
            or document_id in seen_documents
            or not _is_positive_int(index)
        ):
            continue
        try:
            callback = encode_citation_callback("doc", message_id, index)
        except ValueError:
            continue
        seen_documents.add(document_id)
        filename = _filename(source.get("filename"))
        short = _truncate_middle(filename, _DOWNLOAD_FILENAME_CHARS)
        rows.append([{"text": f"📎 Full file: {short}", "callback_data": callback}])

    if not rows:
        return None
    return {"inline_keyboard": rows}


def extract_pdf_regions(
    provenance: dict[str, Any] | None,
) -> dict[int, list[tuple[float, float, float, float]]]:
    """Group valid page bounding boxes from chunk provenance by page number.

    Mirrors the region filtering in ``app/routes/documents.py``: anchored
    regions (DOCX blocks) are not PDF geometry and are skipped.
    """
    regions: dict[int, list[tuple[float, float, float, float]]] = {}
    if not isinstance(provenance, dict):
        return regions
    entries = provenance.get("regions")
    if not isinstance(entries, list):
        return regions
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        anchor = entry.get("anchor")
        if isinstance(anchor, str) and anchor.strip() != "":
            continue
        page_no = entry.get("page_no")
        bbox = entry.get("bbox")
        if (
            not _is_positive_int(page_no)
            or not isinstance(bbox, (list, tuple))
            or len(bbox) != 4
            or not all(
                isinstance(value, (int, float)) and not isinstance(value, bool) for value in bbox
            )
        ):
            continue
        x0, y0, x1, y1 = (float(value) for value in bbox)
        if not all(math.isfinite(value) for value in (x0, y0, x1, y1)):
            continue
        if x1 <= x0 or y1 <= y0:
            continue
        regions.setdefault(page_no, []).append((x0, y0, x1, y1))
    return regions


def render_highlighted_pdf_pages(
    pdf_bytes: bytes,
    *,
    page_numbers: Sequence[int],
    regions_by_page: Mapping[int, Sequence[tuple[float, float, float, float]]] | None = None,
    max_pages: int = DEFAULT_MAX_PREVIEW_PAGES,
    max_png_bytes: int = 10 * 1024 * 1024,
) -> list[HighlightedPage]:
    """Render cited PDF pages as PNGs with translucent highlighter overlays."""
    if not pdf_bytes:
        return []
    try:
        document = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except (pymupdf.FileDataError, ValueError, RuntimeError):
        return []
    try:
        page_count = document.page_count
        if page_count <= 0:
            return []
        targets = _target_pages(page_numbers, regions_by_page)
        targets = [page for page in targets if 1 <= page <= page_count]
        targets = targets[: max(0, max_pages)]
        rendered: list[HighlightedPage] = []
        for page_number in targets:
            page = document.load_page(page_number - 1)
            _draw_regions(page, (regions_by_page or {}).get(page_number, ()))
            png = _render_page_png(page, max_png_bytes)
            if png is not None:
                rendered.append(HighlightedPage(page_number=page_number, png=png))
        return rendered
    finally:
        document.close()


def format_citation_excerpt(
    *,
    index: int,
    filename: str,
    text: str,
    page_numbers: Sequence[int] = (),
    section_path: Sequence[str] = (),
    max_chars: int = 1800,
) -> str:
    """A Markdown citation preview that Telegram renders as a blockquote."""
    header = f"**[{index}] {filename}**"
    pages = format_page_numbers(list(page_numbers))
    if pages:
        header += f" · {pages}"
    section = " > ".join(str(part) for part in section_path if str(part).strip())
    if section:
        header += f" · {section}"
    body = text.strip()
    if max_chars <= 0:
        body = ""
    elif len(body) > max_chars:
        body = body[: max_chars - 1].rstrip() + "…"
    if not body:
        return header
    quoted = "\n".join(f"> {line}" if line else ">" for line in body.splitlines())
    return f"{header}\n\n{quoted}"


def format_citation_excerpt_html(
    *,
    index: int,
    filename: str,
    text: str,
    page_numbers: Sequence[int] = (),
    section_path: Sequence[str] = (),
    max_chars: int = 1800,
) -> str:
    """Render a literal Telegram HTML citation preview without Markdown link/tag injection."""
    header = f"<b>[{index}] {escape_html(filename)}</b>"
    pages = format_page_numbers(list(page_numbers))
    if pages:
        header += f" · {escape_html(pages)}"
    section = " > ".join(str(part) for part in section_path if str(part).strip())
    if section:
        header += f" · {escape_html(section)}"
    body = text.strip()
    if max_chars <= 0:
        body = ""
    elif len(body) > max_chars:
        body = body[: max_chars - 1].rstrip() + "…"
    if not body:
        return header
    return f"{header}\n\n<blockquote>{escape_html(body)}</blockquote>"


def _is_positive_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _target_pages(
    page_numbers: Sequence[int],
    regions_by_page: Mapping[int, Sequence[tuple[float, float, float, float]]] | None,
) -> list[int]:
    if regions_by_page:
        candidates = {page for page in regions_by_page if _is_positive_int(page)}
    else:
        candidates = {page for page in page_numbers if _is_positive_int(page)}
    return sorted(candidates)


def _draw_regions(page: pymupdf.Page, boxes: Sequence[tuple[float, float, float, float]]) -> None:
    """Draw translucent highlight overlays for normalized (0..1) chunk regions."""
    width = float(page.rect.width)
    height = float(page.rect.height)
    if width <= 0 or height <= 0:
        return
    for x0, y0, x1, y1 in boxes:
        rect = pymupdf.Rect(x0 * width, y0 * height, x1 * width, y1 * height) & page.rect
        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
            continue
        shape = page.new_shape()
        shape.draw_rect(rect)
        shape.finish(
            color=_HIGHLIGHT_COLOR,
            fill=_HIGHLIGHT_FILL,
            fill_opacity=0.38,
            stroke_opacity=0.75,
            width=1.2,
        )
        shape.commit(overlay=True)


def _render_page_png(page: pymupdf.Page, max_png_bytes: int) -> bytes | None:
    width = float(page.rect.width)
    height = float(page.rect.height)
    if width <= 0 or height <= 0:
        return None
    # Cap scale before rasterizing so huge PDF pages cannot OOM the API process.
    max_side_scale = _MAX_RENDER_SIDE_PX / max(width, height)
    max_area_scale = math.sqrt(_MAX_RENDER_AREA_PX / (width * height))
    cap_scale = min(max_side_scale, max_area_scale)
    if cap_scale <= 0:
        return None
    tried: list[float] = []
    for base_scale in _RENDER_SCALES:
        scale = min(base_scale, cap_scale)
        if any(math.isclose(scale, prev, rel_tol=1e-3) for prev in tried):
            continue
        tried.append(scale)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        png = pixmap.tobytes("png")
        if len(png) <= max_png_bytes:
            return png
    return None


def _compact_citation_label(index: int, page_numbers: Any) -> str:
    prefix = f"📄 [{index}]"
    raw_pages = list(page_numbers) if isinstance(page_numbers, (list, tuple)) else []
    pages = format_page_numbers(raw_pages)
    if not pages:
        return prefix
    compact_pages = pages.replace("p. ", "p.", 1).replace(", ", ",")
    candidate = f"{prefix} {compact_pages}"
    if len(candidate) <= _COMPACT_GRID_LABEL_CHARS:
        return candidate
    valid_pages = sorted({p for p in raw_pages if _is_positive_int(p)})
    if valid_pages:
        short = f"{prefix} p.{valid_pages[0]}+"
        if len(short) <= _COMPACT_GRID_LABEL_CHARS:
            return short
    return prefix


def _citation_label(index: int, filename: Any, page_numbers: Any) -> str:
    prefix = f"📄 [{index}] "
    pages = format_page_numbers(
        list(page_numbers) if isinstance(page_numbers, (list, tuple)) else []
    )
    suffix = f" · {pages}" if pages else ""
    available = _COMPACT_LABEL_CHARS - len(prefix) - len(suffix)
    if available < 4 and suffix:
        suffix = ""
        available = _COMPACT_LABEL_CHARS - len(prefix)
    label = prefix + _truncate_middle(_filename(filename), max(available, 1)) + suffix
    if len(label) > _COMPACT_LABEL_CHARS:
        label = label[: _COMPACT_LABEL_CHARS - 1] + "…"
    return label


def _filename(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "document"


def _truncate_middle(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return "…"
    tail = min(8, limit - 2)
    head = limit - tail - 1
    if head < 1 or tail <= 0:
        return value[: limit - 1] + "…"
    return value[:head] + "…" + value[-tail:]


def _as_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None
