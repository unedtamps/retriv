import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pymupdf

from app.extraction.images import picture_marker
from app.extraction.layout import (
    LAYOUT_DPI,
    FigureFinder,
    LayoutRegion,
    downscale_bgr,
    pixmap_to_bgr,
)

OCR_DPI = 200

_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.*)$")
_MARKUP_PATTERN = re.compile(r"<mark>|</mark>|\*\*|__|`")
_IMAGE_LINE_PATTERN = re.compile(r"^!\[[^\]]*\]\([^)]*\)\s*$")
_HRULE_PATTERN = re.compile(r"^-{3,}\s*$")

LANDMARK_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^PART\s+[IVXLC]+\b", re.IGNORECASE), 1),
    (re.compile(r"^(BAB|BAGIAN)\s+(?:[IVXLC]+|\d+)\b", re.IGNORECASE), 1),
    (re.compile(r"^Chapter\s+(?:[A-Z]|\d+)\b", re.IGNORECASE), 1),
    (re.compile(r"^Item\s+\d+[A-Z]?\b[.:)]?", re.IGNORECASE), 2),
    (re.compile(r"^(Pasal|Article|Section)\s+\d+\b", re.IGNORECASE), 2),
    (re.compile(r"^(Regulation|Rule|Ayat)\s+\d+(?:\.\d+)?\b", re.IGNORECASE), 3),
)
"""Lines that start like a structural landmark are headings even when the
file set them in body type. The level is the one the landmark's own grammar
implies, which overrides whatever the font-size heuristic guessed."""

LANDMARK_MAX_LINE_CHARS = 160

_ONNX_THREAD_CAP = 4
_ONNX_THREADS_PINNED = False


def _pin_onnx_threads() -> None:
    """Cap the thread pools of every ONNX session built from here on.

    Importing pymupdf.layout eagerly constructs all of its inference sessions,
    and a session left unconfigured sizes its pool to every core the host
    reports. The models are too small for that fan-out to buy speed: it only
    burns CPU-seconds the sandbox counts against its CPU limit and stacks it
    cannot afford under its address-space cap. Sessions that set their own
    thread count, like the OCR engine's, pass through untouched.
    """
    global _ONNX_THREADS_PINNED
    if _ONNX_THREADS_PINNED:
        return
    try:
        import onnxruntime
    except ImportError:
        return
    built = onnxruntime.InferenceSession.__init__

    def init(
        self: Any,
        path_or_bytes: Any,
        sess_options: Any = None,
        providers: Any = None,
        provider_options: Any = None,
        **kwargs: Any,
    ) -> None:
        if sess_options is None:
            sess_options = onnxruntime.SessionOptions()
            sess_options.enable_cpu_mem_arena = False
        if sess_options.intra_op_num_threads == 0:
            sess_options.intra_op_num_threads = _ONNX_THREAD_CAP
        built(
            self,
            path_or_bytes,
            sess_options=sess_options,
            providers=providers,
            provider_options=provider_options,
            **kwargs,
        )

    onnxruntime.InferenceSession.__init__ = init
    _ONNX_THREADS_PINNED = True


@dataclass(frozen=True)
class SourceRegion:
    """A normalized page region or a format-specific anchor.

    PDF/OCR regions use page_no and bbox. DOCX and other structured formats
    use ``anchor`` instead, because they have no reliable page coordinates.
    """

    page_no: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    kind: str = "text"
    ref: str = ""
    anchor: str = ""
    text: str = ""


@dataclass(frozen=True)
class PageLine:
    text: str
    page_no: int
    bbox: tuple[float, float, float, float] | None = None
    kind: str = "text"
    ref: str = ""


@dataclass(frozen=True)
class PageIR:
    page_no: int
    markdown: str
    is_scan: bool
    text_layer_chars: int
    figures: tuple[LayoutRegion, ...] = ()
    """The regions a layout model called a figure, in reading order.

    Empty for a text page: its pictures are lifted by bbox from the file
    itself, which needs no model. For a scan these are what the vision stage
    is shown -- without them the whole page would go to the model, and most
    of those calls would be answered with "nothing here".
    """
    lines: tuple[PageLine, ...] = ()
    blocks: tuple["DocumentBlock", ...] = ()


@dataclass(frozen=True)
class DocumentBlock:
    kind: str
    text: str
    page_no: int
    level: int = 0
    ref: str = ""
    regions: tuple[SourceRegion, ...] = ()


ScanFigureCallback = Callable[
    [int, pymupdf.Page, Any, tuple[LayoutRegion, ...]],
    None,
]


@dataclass(slots=True)
class _RawSpan:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float
    bold: bool


@dataclass(slots=True)
class _RawPageData:
    page_no: int
    width: float
    height: float
    spans: list[_RawSpan]
    lines: tuple[PageLine, ...]


def _extract_raw_page(page: pymupdf.Page, page_no: int) -> tuple[int, _RawPageData]:
    """Extract text layer, spans, font metrics, and line bboxes in one C-level pass."""
    width = float(page.rect.width or 1.0)
    height = float(page.rect.height or 1.0)
    raw_lines: list[str] = []
    lines: list[PageLine] = []
    spans: list[_RawSpan] = []
    text_dict = page.get_text("dict")
    for block in text_dict.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            line_parts: list[str] = []
            for span in line.get("spans", ()):
                stext = str(span.get("text", ""))
                if not stext:
                    continue
                line_parts.append(stext)
                stripped_span = stext.strip()
                if not stripped_span:
                    continue
                sbbox = span.get("bbox")
                if not isinstance(sbbox, (list, tuple)) or len(sbbox) != 4:
                    continue
                sx0, sy0, sx1, sy1 = (float(v) for v in sbbox)
                if sx1 <= sx0 or sy1 <= sy0:
                    continue
                flags = int(span.get("flags", 0) or 0)
                font = str(span.get("font", "") or "")
                is_bold = bool(flags & 16) or ("bold" in font.lower())
                size = float(span.get("size", 11.0) or 11.0)
                spans.append(_RawSpan(sx0, sy0, sx1, sy1, stripped_span, size, is_bold))
            stripped = "".join(line_parts).strip()
            if stripped:
                raw_lines.append(stripped)
            bbox = line.get("bbox")
            if not stripped or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            x0, y0, x1, y1 = (float(value) for value in bbox)
            if x1 <= x0 or y1 <= y0:
                continue
            lines.append(
                PageLine(
                    text=stripped,
                    page_no=page_no,
                    bbox=(x0 / width, y0 / height, x1 / width, y1 / height),
                )
            )
    char_count = len("\n".join(raw_lines).strip())
    return char_count, _RawPageData(
        page_no=page_no,
        width=width,
        height=height,
        spans=spans,
        lines=tuple(lines),
    )


def _compute_heading_tiers(raw_pages: dict[int, _RawPageData]) -> tuple[float, list[float]]:
    size_chars: dict[float, int] = {}
    for page_data in raw_pages.values():
        for sp in page_data.spans:
            bucket = round(sp.size * 2.0) / 2.0
            size_chars[bucket] = size_chars.get(bucket, 0) + len(sp.text)
    if not size_chars:
        return 11.0, []
    body_size = max(size_chars.items(), key=lambda kv: kv[1])[0]
    min_heading_size = body_size * 1.15
    tiers = sorted(
        (sz for sz, cnt in size_chars.items() if sz >= min_heading_size and cnt >= 2),
        reverse=True,
    )[:4]
    return body_size, tiers


def _has_ruled_table_grid(page: pymupdf.Page) -> bool:
    """Fast C-level drawing scan: True only when the page has a genuine ruled grid."""
    page_area = float(page.rect.width * page.rect.height) or 1.0
    max_bg_area = 0.75 * page_area
    h_ys: set[int] = set()
    v_xs: set[int] = set()
    for item in page.get_cdrawings():
        # Skip filled-only shading without stroke (table row shading, page backgrounds).
        if item.get("color") is None:
            continue
        rect = item.get("rect")
        if rect is None:
            continue
        x0, y0, x1, y1 = float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])
        w = x1 - x0
        h = y1 - y0
        if w * h >= max_bg_area:
            continue
        if h <= 2.5 and w >= 24.0:
            h_ys.add(round(y0 / 2.0))
        elif w <= 2.5 and h >= 18.0:
            v_xs.add(round(x0 / 2.0))
        elif w >= 24.0 and h >= 10.0:
            for op in item.get("items", ()):
                code = op[0]
                if code == "re":
                    rx0, ry0, rx1, ry1 = (
                        float(op[1][0]),
                        float(op[1][1]),
                        float(op[1][2]),
                        float(op[1][3]),
                    )
                    if (rx1 - rx0) * (ry1 - ry0) >= max_bg_area:
                        continue
                    h_ys.add(round(ry0 / 2.0))
                    h_ys.add(round(ry1 / 2.0))
                    v_xs.add(round(rx0 / 2.0))
                    v_xs.add(round(rx1 / 2.0))
                elif code == "l":
                    p1, p2 = op[1], op[2]
                    dx = abs(float(p2[0]) - float(p1[0]))
                    dy = abs(float(p2[1]) - float(p1[1]))
                    if dy <= 2.5 and dx >= 24.0:
                        h_ys.add(round(float(p1[1]) / 2.0))
                    elif dx <= 2.5 and dy >= 18.0:
                        v_xs.add(round(float(p1[0]) / 2.0))
        if len(h_ys) >= 3 and len(v_xs) >= 3:
            return True
    return False


def _page_has_visual_content(page: pymupdf.Page) -> bool:
    """Return False for genuinely blank pages so we don't spin up OCR on empty sheets."""
    if page.get_images(full=False):
        return True
    page_area = float(page.rect.width * page.rect.height) or 1.0
    max_bg_area = 0.85 * page_area
    non_bg_drawings = 0
    for item in page.get_cdrawings():
        rect = item.get("rect")
        if rect is None:
            continue
        w = float(rect[2]) - float(rect[0])
        h = float(rect[3]) - float(rect[1])
        if w * h >= max_bg_area:
            continue
        if w > 1.0 or h > 1.0:
            non_bg_drawings += 1
            if non_bg_drawings >= 2:
                return True
    return False


def _format_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    if width < 2:
        return ""

    def _cell(val: str) -> str:
        cleaned = " ".join(val.split())
        return cleaned.replace("|", "\\|")

    padded = [[_cell(r[i]) if i < len(r) else "" for i in range(width)] for r in rows]
    # Drop completely empty rows
    padded = [r for r in padded if any(c for c in r)]
    if len(padded) < 2:
        return ""
    header = "| " + " | ".join(padded[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, sep, *body])


def _extract_ruled_tables(
    page: pymupdf.Page,
    page_no: int,
    width: float,
    height: float,
) -> list[tuple[tuple[float, float, float, float], DocumentBlock]]:
    if not _has_ruled_table_grid(page):
        return []
    try:
        finder = page.find_tables(strategy="lines_strict")
        tables = list(getattr(finder, "tables", ()) or ())
    except Exception:
        return []
    results: list[tuple[tuple[float, float, float, float], DocumentBlock]] = []
    for tbl in tables:
        try:
            raw_rows = tbl.extract()
        except Exception:  # noqa: S112
            continue
        if not raw_rows or len(raw_rows) < 2:
            continue
        cleaned_rows = [
            [" ".join(str(cell or "").split()) for cell in row]
            for row in raw_rows
            if isinstance(row, (list, tuple))
        ]
        md = _format_markdown_table(cleaned_rows)
        if not md:
            continue
        tx0, ty0, tx1, ty1 = (float(v) for v in tbl.bbox)
        norm = (
            max(0.0, min(1.0, tx0 / width)),
            max(0.0, min(1.0, ty0 / height)),
            max(0.0, min(1.0, tx1 / width)),
            max(0.0, min(1.0, ty1 / height)),
        )
        block = DocumentBlock(
            kind="table",
            text=md,
            page_no=page_no,
            regions=(SourceRegion(page_no=page_no, bbox=norm),),
        )
        results.append(((tx0, ty0, tx1, ty1), block))
    return results


@dataclass(slots=True)
class _VisualCell:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float
    bold_chars: int
    total_chars: int


@dataclass(slots=True)
class _VisualRow:
    y0: float
    y1: float
    cells: list[_VisualCell]


def _group_spans_into_visual_rows(spans: list[_RawSpan]) -> list[_VisualRow]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: ((s.y0 + s.y1) * 0.5, s.x0))
    grouped_spans: list[list[_RawSpan]] = []
    row_cy = 0.0
    row_h = 0.0
    for sp in ordered:
        cy = (sp.y0 + sp.y1) * 0.5
        h = max(sp.y1 - sp.y0, sp.size, 6.0)
        if grouped_spans and abs(cy - row_cy) > max(4.0, min(row_h, h) * 0.55):
            grouped_spans.append([sp])
            row_cy = cy
            row_h = h
        else:
            if not grouped_spans:
                grouped_spans.append([sp])
                row_cy = cy
                row_h = h
            else:
                cur = grouped_spans[-1]
                cur.append(sp)
                n = len(cur)
                row_cy = row_cy + (cy - row_cy) / n
                row_h = max(row_h, h)

    visual_rows: list[_VisualRow] = []
    for row_spans in grouped_spans:
        row_spans.sort(key=lambda s: s.x0)
        cells: list[_VisualCell] = []
        for sp in row_spans:
            if cells:
                prev = cells[-1]
                gap = sp.x0 - prev.x1
                gap_threshold = max(min(prev.size, sp.size) * 1.35, 11.0)
                if gap <= gap_threshold:
                    joiner = " " if gap > min(prev.size, sp.size) * 0.12 else ""
                    prev.text = f"{prev.text}{joiner}{sp.text}".strip()
                    prev.x1 = max(prev.x1, sp.x1)
                    prev.y0 = min(prev.y0, sp.y0)
                    prev.y1 = max(prev.y1, sp.y1)
                    prev.size = max(prev.size, sp.size)
                    prev.bold_chars += len(sp.text) if sp.bold else 0
                    prev.total_chars += len(sp.text)
                    continue
            cells.append(
                _VisualCell(
                    x0=sp.x0,
                    y0=sp.y0,
                    x1=sp.x1,
                    y1=sp.y1,
                    text=sp.text,
                    size=sp.size,
                    bold_chars=len(sp.text) if sp.bold else 0,
                    total_chars=len(sp.text),
                )
            )
        visual_rows.append(
            _VisualRow(
                y0=min(c.y0 for c in cells),
                y1=max(c.y1 for c in cells),
                cells=cells,
            )
        )
    return visual_rows


def _build_borderless_table_from_run(
    run_rows: list[_VisualRow],
    *,
    page_no: int,
    page_width: float,
    page_height: float,
) -> DocumentBlock | None:
    multi_rows = sum(1 for r in run_rows if len(r.cells) >= 2)
    if len(run_rows) < 2 or multi_rows < 2:
        return None
    if len(run_rows) == 2 and max(len(r.cells) for r in run_rows) < 3:
        return None
    if multi_rows / len(run_rows) < 0.6:
        return None

    # Project cell X-intervals onto the horizontal axis and merge overlaps
    # (works for left-, right-, and center-aligned columns simultaneously).
    intervals = sorted((c.x0, c.x1) for r in run_rows for c in r.cells)
    col_bands: list[list[float]] = []
    for x0, x1 in intervals:
        if not col_bands or x0 > col_bands[-1][1] + 2.0:
            col_bands.append([x0, x1])
        else:
            col_bands[-1][1] = max(col_bands[-1][1], x1)

    num_cols = len(col_bands)
    if num_cols < 2 or num_cols > 16:
        return None

    # Guard against mistaking two-column prose for a 2-column borderless table.
    if num_cols == 2:
        col0_frags: list[_OCR_FRAGMENT] = []
        col1_frags: list[_OCR_FRAGMENT] = []
        mid = (col_bands[0][1] + col_bands[1][0]) * 0.5
        for r in run_rows:
            for c in r.cells:
                frag = (c.x0, c.y0, max(c.x1 - c.x0, 1.0), max(c.y1 - c.y0, 1.0), c.text)
                if (c.x0 + c.x1) * 0.5 <= mid:
                    col0_frags.append(frag)
                else:
                    col1_frags.append(frag)
        if _is_prose_column(col0_frags) and _is_prose_column(col1_frags):
            return None

    # Map every cell in every row into its column band without losing any value.
    grid: list[list[str]] = []
    for r in run_rows:
        row_cells = [""] * num_cols
        for c in r.cells:
            cx = (c.x0 + c.x1) * 0.5
            best_idx = 0
            best_dist = float("inf")
            for idx, (bx0, bx1) in enumerate(col_bands):
                if bx0 - 2.0 <= cx <= bx1 + 2.0:
                    best_idx = idx
                    best_dist = 0.0
                    break
                dist = min(abs(cx - bx0), abs(cx - bx1))
                if dist < best_dist:
                    best_dist = dist
                    best_idx = idx
            if row_cells[best_idx]:
                row_cells[best_idx] = f"{row_cells[best_idx]} {c.text}".strip()
            else:
                row_cells[best_idx] = c.text
        grid.append(row_cells)

    md = _format_markdown_table(grid)
    if not md:
        return None
    tx0 = min(c.x0 for r in run_rows for c in r.cells)
    ty0 = min(r.y0 for r in run_rows)
    tx1 = max(c.x1 for r in run_rows for c in r.cells)
    ty1 = max(r.y1 for r in run_rows)
    norm = (
        max(0.0, min(1.0, tx0 / page_width)),
        max(0.0, min(1.0, ty0 / page_height)),
        max(0.0, min(1.0, tx1 / page_width)),
        max(0.0, min(1.0, ty1 / page_height)),
    )
    return DocumentBlock(
        kind="table",
        text=md,
        page_no=page_no,
        regions=(SourceRegion(page_no=page_no, bbox=norm),),
    )


_LIST_ITEM_RE = re.compile(r"^(?:[-*•◦▪‣]|\d+[.)]|\([a-zA-Z0-9]{1,3}\))\s+")


def _classify_line_heading(
    text: str,
    size: float,
    bold_ratio: float,
    *,
    body_size: float,
    heading_tiers: list[float],
) -> int | None:
    stripped = text.strip()
    if not stripped:
        return None
    landmark = _landmark_level(stripped)
    if landmark is not None:
        return landmark
    if len(stripped) > 180 or _NUMERIC_TOKEN_RE.match(stripped):
        return None
    if size >= body_size * 1.15 and not (stripped.endswith(".") and len(stripped) > 70):
        for idx, tier in enumerate(heading_tiers):
            if size >= tier - 0.25:
                return idx + 1
        return min(len(heading_tiers) + 1, 4)
    if (
        bold_ratio >= 0.85
        and 3 <= len(stripped) <= 100
        and size >= body_size * 0.95
        and not stripped.endswith((".", ",", ";"))
        and not _LIST_ITEM_RE.match(stripped)
    ):
        return 3 if size > body_size * 1.05 else 4
    return None


def _prose_rows_to_blocks(
    rows: list[_VisualRow],
    *,
    page_no: int,
    page_width: float,
    page_height: float,
    body_size: float,
    heading_tiers: list[float],
) -> list[DocumentBlock]:
    """Convert non-table visual rows into heading/paragraph DocumentBlocks with bboxes.

    Handles two-column prose via vertical-gutter XY-cut column splitting so left
    columns finish completely before right columns begin.
    """
    if not rows:
        return []
    # Build cell-level fragments tagged with font metadata for column splitting.
    # Single-cell rows or multi-cell prose rows both enter the region partitioner.
    cell_items: list[tuple[_OCR_FRAGMENT, _VisualCell]] = []
    for r in rows:
        for c in r.cells:
            frag: _OCR_FRAGMENT = (
                c.x0,
                c.y0,
                max(c.x1 - c.x0, 1.0),
                max(c.y1 - c.y0, 1.0),
                c.text,
            )
            cell_items.append((frag, c))
    if not cell_items:
        return []

    heights = sorted(item[0][3] for item in cell_items)
    median_height = heights[len(heights) // 2] or max(body_size, 10.0)
    frag_to_cell: dict[int, _VisualCell] = {id(frag): cell for frag, cell in cell_items}
    regions = _partition_into_reading_regions(
        [frag for frag, _ in cell_items],
        page_width,
        median_height,
    )

    blocks: list[DocumentBlock] = []
    for region in regions:
        if not region:
            continue
        # Regroup fragments inside each reading column into ordered lines.
        ordered = sorted(region, key=lambda f: (f[1] + f[3] * 0.5, f[0]))
        col_lines: list[list[tuple[_OCR_FRAGMENT, _VisualCell]]] = []
        line_cy = 0.0
        for frag in ordered:
            cy = frag[1] + frag[3] * 0.5
            cell = frag_to_cell[id(frag)]
            if col_lines and abs(cy - line_cy) > max(4.0, median_height * 0.6):
                col_lines.append([(frag, cell)])
                line_cy = cy
            else:
                if not col_lines:
                    col_lines.append([(frag, cell)])
                    line_cy = cy
                else:
                    col_lines[-1].append((frag, cell))

        para_texts: list[str] = []
        para_regions: list[SourceRegion] = []
        prev_y1: float | None = None
        prev_h = median_height

        def flush_para(
            texts: list[str] = para_texts,
            regs: list[SourceRegion] = para_regions,
        ) -> None:
            nonlocal prev_y1
            if texts:
                joined = " ".join(texts)
                if joined:
                    blocks.append(
                        DocumentBlock(
                            kind="text",
                            text=joined,
                            page_no=page_no,
                            regions=tuple(regs),
                        )
                    )
                texts.clear()
                regs.clear()
            prev_y1 = None

        for group in col_lines:
            group.sort(key=lambda item: item[0][0])
            text = " ".join(cell.text for _, cell in group).strip()
            if not text:
                continue
            lx0 = min(cell.x0 for _, cell in group)
            ly0 = min(cell.y0 for _, cell in group)
            lx1 = max(cell.x1 for _, cell in group)
            ly1 = max(cell.y1 for _, cell in group)
            total_chars = sum(cell.total_chars for _, cell in group)
            bold_chars = sum(cell.bold_chars for _, cell in group)
            max_size = max(cell.size for _, cell in group)
            bold_ratio = (bold_chars / total_chars) if total_chars > 0 else 0.0
            norm_bbox = (
                max(0.0, min(1.0, lx0 / page_width)),
                max(0.0, min(1.0, ly0 / page_height)),
                max(0.0, min(1.0, lx1 / page_width)),
                max(0.0, min(1.0, ly1 / page_height)),
            )
            region_obj = SourceRegion(page_no=page_no, bbox=norm_bbox)

            heading_level = _classify_line_heading(
                text,
                max_size,
                bold_ratio,
                body_size=body_size,
                heading_tiers=heading_tiers,
            )
            if heading_level is not None:
                flush_para()
                blocks.append(
                    DocumentBlock(
                        kind="heading",
                        text=text,
                        page_no=page_no,
                        level=heading_level,
                        regions=(region_obj,),
                    )
                )
                continue

            if prev_y1 is not None:
                gap = ly0 - prev_y1
                if gap > max(prev_h * 1.4, body_size * 1.4) or _LIST_ITEM_RE.match(text):
                    flush_para()

            para_texts.append(text)
            para_regions.append(region_obj)
            prev_y1 = ly1
            prev_h = max(ly1 - ly0, body_size * 0.8)

        flush_para()
    return blocks


def _blocks_to_markdown(blocks: list[DocumentBlock]) -> str:
    parts: list[str] = []
    for block in blocks:
        if block.kind == "heading":
            level = max(1, min(6, block.level or 1))
            parts.append(f"{'#' * level} {block.text}")
        else:
            parts.append(block.text)
    return "\n\n".join(parts)


def _build_digital_page(
    page: pymupdf.Page,
    raw_page: _RawPageData,
    *,
    body_size: float,
    heading_tiers: list[float],
) -> tuple[str, tuple[DocumentBlock, ...]]:
    """Build Markdown + bbox-attached DocumentBlocks for one digital PDF page in pure C/Python."""
    width = raw_page.width
    height = raw_page.height
    page_no = raw_page.page_no

    ruled = _extract_ruled_tables(page, page_no, width, height)
    ruled_boxes = [bbox for bbox, _ in ruled]

    remaining_spans: list[_RawSpan] = []
    if ruled_boxes:
        for sp in raw_page.spans:
            cx = (sp.x0 + sp.x1) * 0.5
            cy = (sp.y0 + sp.y1) * 0.5
            inside = False
            for tx0, ty0, tx1, ty1 in ruled_boxes:
                if tx0 - 2.0 <= cx <= tx1 + 2.0 and ty0 - 2.0 <= cy <= ty1 + 2.0:
                    inside = True
                    break
            if not inside:
                remaining_spans.append(sp)
    else:
        remaining_spans = raw_page.spans

    visual_rows = _group_spans_into_visual_rows(remaining_spans)
    # Partition visual_rows into borderless table runs vs prose row bands.
    positioned_items: list[tuple[float, list[DocumentBlock]]] = [
        (bbox[1], [tbl_block]) for bbox, tbl_block in ruled
    ]

    # Compute typical vertical row pitch for run continuity.
    row_gaps = [
        visual_rows[i + 1].y0 - visual_rows[i].y1
        for i in range(len(visual_rows) - 1)
        if visual_rows[i + 1].y0 >= visual_rows[i].y1
    ]
    row_gaps.sort()
    median_gap = row_gaps[len(row_gaps) // 2] if row_gaps else body_size * 0.6
    max_table_gap = max(median_gap * 2.8, body_size * 2.5, 22.0)

    prose_buffer: list[_VisualRow] = []

    def flush_prose_buffer() -> None:
        if not prose_buffer:
            return
        y_top = prose_buffer[0].y0
        prose_blocks = _prose_rows_to_blocks(
            prose_buffer,
            page_no=page_no,
            page_width=width,
            page_height=height,
            body_size=body_size,
            heading_tiers=heading_tiers,
        )
        if prose_blocks:
            positioned_items.append((y_top, prose_blocks))
        prose_buffer.clear()

    idx = 0
    total_rows = len(visual_rows)
    while idx < total_rows:
        row = visual_rows[idx]
        if len(row.cells) >= 2:
            # Greedily extend a candidate borderless table run.
            end = idx + 1
            while end < total_rows:
                prev_r = visual_rows[end - 1]
                next_r = visual_rows[end]
                if (next_r.y0 - prev_r.y1) > max_table_gap:
                    break
                # Stop if a ruled table sits vertically between prev_r and next_r.
                if any(
                    prev_r.y1 <= ty0 and ty1 <= next_r.y0 for _, ty0, _, ty1 in ruled_boxes
                ):
                    break
                if len(next_r.cells) >= 2:
                    end += 1
                    continue
                # Allow a narrow single-cell row inside a table (e.g. subheader or empty cells),
                # but stop on a wide full-line prose paragraph or landmark heading.
                only_cell = next_r.cells[0]
                cell_w = only_cell.x1 - only_cell.x0
                if cell_w < width * 0.55 and _landmark_level(only_cell.text) is None:
                    end += 1
                    continue
                break
            # Trim trailing single-cell rows from the candidate run.
            while end > idx and len(visual_rows[end - 1].cells) < 2:
                end -= 1
            run = visual_rows[idx:end]
            table_block = _build_borderless_table_from_run(
                run,
                page_no=page_no,
                page_width=width,
                page_height=height,
            )
            if table_block is not None:
                flush_prose_buffer()
                positioned_items.append((run[0].y0, [table_block]))
                idx = end
                continue
        prose_buffer.append(row)
        idx += 1
    flush_prose_buffer()

    positioned_items.sort(key=lambda item: item[0])
    blocks: list[DocumentBlock] = []
    for _, item_blocks in positioned_items:
        blocks.extend(item_blocks)
    markdown = _blocks_to_markdown(blocks)
    return markdown, tuple(blocks)


def build_pdf_pages(
    path: Path,
    *,
    scan_text_threshold: int,
    figures: FigureFinder | None = None,
    pdf: pymupdf.Document | None = None,
    on_scan_figures: ScanFigureCallback | None = None,
) -> tuple[list[PageIR], int]:
    """Read every page as markdown, OCR-ing the pages that have no text layer.

    A page whose own text is thinner than ``scan_text_threshold`` characters
    is a scan: its words come from the raster, via OCR, because no amount of
    parsing gets text out of pixels. Digital text pages are parsed in a single
    C-level PyMuPDF pass (with document-wide body-font heading ranking,
    ruled + borderless table detection, and two-column prose reading order)
    so we never spin up heavy ONNX layout models on digital text pages.

    ``figures`` is the layout model, asked once per scanned page where its
    figures are. It is left out when nothing downstream would use the answer,
    because loading the model is the expensive part of asking.
    """
    context: Any = nullcontext(pdf) if pdf is not None else pymupdf.open(path)
    with context as doc:
        page_char_counts: list[int] = []
        raw_text_pages: dict[int, _RawPageData] = {}
        for index in range(doc.page_count):
            char_count, raw_page = _extract_raw_page(doc[index], index + 1)
            page_char_counts.append(char_count)
            if char_count >= scan_text_threshold:
                raw_text_pages[index] = raw_page
            if (index + 1) % 40 == 0:
                pymupdf.TOOLS.store_shrink(100)

        body_size, heading_tiers = _compute_heading_tiers(raw_text_pages)

        pages: list[PageIR] = []
        for index, char_count in enumerate(page_char_counts):
            page_no = index + 1
            is_scan = char_count < scan_text_threshold
            if is_scan:
                page_obj = doc[index]
                if not _page_has_visual_content(page_obj):
                    pages.append(
                        PageIR(
                            page_no=page_no,
                            markdown="",
                            is_scan=False,
                            text_layer_chars=char_count,
                        )
                    )
                    continue
                pixmap = page_obj.get_pixmap(dpi=OCR_DPI)
                bgr = pixmap_to_bgr(pixmap)
                lines = ocr_page_lines(doc, index, pixmap=pixmap, bgr=bgr)
                page_figures = _page_figures(doc, index, figures, bgr=bgr)
                if page_figures and on_scan_figures is not None:
                    on_scan_figures(page_no, page_obj, bgr, page_figures)
                del bgr, pixmap
                pages.append(
                    PageIR(
                        page_no=page_no,
                        markdown="\n".join(promote_landmarks([line.text for line in lines])),
                        is_scan=True,
                        text_layer_chars=char_count,
                        figures=page_figures,
                        lines=tuple(lines),
                    )
                )
            else:
                raw_page = raw_text_pages.pop(index)
                markdown, page_blocks = _build_digital_page(
                    doc[index],
                    raw_page,
                    body_size=body_size,
                    heading_tiers=heading_tiers,
                )
                pages.append(
                    PageIR(
                        page_no=page_no,
                        markdown=markdown,
                        is_scan=False,
                        text_layer_chars=char_count,
                        lines=raw_page.lines,
                        blocks=page_blocks,
                    )
                )
            if (index + 1) % 40 == 0:
                pymupdf.TOOLS.store_shrink(100)
        pymupdf.TOOLS.store_shrink(100)
        return pages, doc.page_count


def _page_figures(
    pdf: pymupdf.Document,
    index: int,
    figures: FigureFinder | None,
    *,
    bgr: Any = None,
) -> tuple[LayoutRegion, ...]:
    if figures is None:
        return ()
    find_bgr = getattr(figures, "find_bgr", None)
    if find_bgr is not None and bgr is not None:
        layout_image = downscale_bgr(bgr, source_dpi=OCR_DPI, target_dpi=LAYOUT_DPI)
        return tuple(find_bgr(layout_image, dpi=LAYOUT_DPI))
    pixmap = pdf[index].get_pixmap(dpi=LAYOUT_DPI)
    return tuple(figures.find(pixmap, dpi=LAYOUT_DPI))


def _markdown_for_text_pages(
    pdf: pymupdf.Document, path: Path, text_pages: list[int]
) -> dict[int, str]:
    import pymupdf4llm

    if not text_pages:
        return {}
    converted = pymupdf4llm.to_markdown(
        pdf,
        pages=text_pages,
        page_chunks=True,
        table_strategy="lines_strict",
        use_ocr=False,
    )
    if isinstance(converted, str):
        return {text_pages[0]: converted}
    by_page: dict[int, str] = {}
    for entry in converted:
        if not isinstance(entry, dict):
            continue
        page_number = (entry.get("metadata") or {}).get("page_number")
        if not isinstance(page_number, int) or not 1 <= page_number <= pdf.page_count:
            continue
        by_page[page_number - 1] = entry.get("text", "")
    if not by_page:
        for entry, page_index in zip(converted, text_pages, strict=False):
            text = entry.get("text", "") if isinstance(entry, dict) else str(entry)
            by_page[page_index] = text
    return by_page


def _extract_page_text_layer(page: pymupdf.Page, page_no: int) -> tuple[int, list[PageLine]]:
    width = page.rect.width or 1.0
    height = page.rect.height or 1.0
    raw_lines: list[str] = []
    lines: list[PageLine] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            raw_text = "".join(str(span.get("text", "")) for span in line.get("spans", []))
            stripped = raw_text.strip()
            if stripped:
                raw_lines.append(stripped)
            bbox = line.get("bbox")
            if not stripped or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            x0, y0, x1, y1 = (float(value) for value in bbox)
            if x1 <= x0 or y1 <= y0:
                continue
            lines.append(
                PageLine(
                    text=stripped,
                    page_no=page_no,
                    bbox=(x0 / width, y0 / height, x1 / width, y1 / height),
                )
            )
    char_count = len("\n".join(raw_lines).strip())
    return char_count, lines


_OCR_FRAGMENT = tuple[float, float, float, float, str]
_NUMERIC_TOKEN_RE = re.compile(r"^[\s$€£¥Rp.,%()+\-\d/]+$")


def _is_prose_column(fragments: list[_OCR_FRAGMENT]) -> bool:
    """Distinguish multi-column prose from a key-value / financial statement column.

    A financial statement's right column is mostly numbers, currency amounts,
    or short codes; splitting it into a separate column would sever each label
    from its figure. True multi-column prose has multiple multi-word lines on
    both sides of the gutter.
    """
    if len(fragments) < 3:
        return False
    numeric_only = 0
    prose_like = 0
    for _, _, _, _, text in fragments:
        stripped = text.strip()
        if not stripped:
            continue
        if _NUMERIC_TOKEN_RE.match(stripped):
            numeric_only += 1
            continue
        alpha_words = [w for w in re.split(r"\s+", stripped) if any(ch.isalpha() for ch in w)]
        if len(alpha_words) >= 3 or len(stripped) >= 18:
            prose_like += 1
    if numeric_only / len(fragments) > 0.5:
        return False
    return prose_like >= 2


def _find_vertical_gutter(
    fragments: list[_OCR_FRAGMENT],
    page_width: float,
    median_height: float,
) -> float | None:
    if len(fragments) < 6 or page_width <= 0:
        return None
    intervals = sorted((f[0], f[0] + f[2]) for f in fragments)
    merged: list[tuple[float, float]] = []
    for start, end in intervals:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))

    min_gutter = max(median_height * 1.2, page_width * 0.025)
    min_x = page_width * 0.22
    max_x = page_width * 0.78
    best_split: float | None = None
    best_width = 0.0
    for idx in range(len(merged) - 1):
        gap_start = merged[idx][1]
        gap_end = merged[idx + 1][0]
        gap_width = gap_end - gap_start
        center = (gap_start + gap_end) / 2
        if gap_width >= min_gutter and min_x <= center <= max_x and gap_width > best_width:
            best_width = gap_width
            best_split = center
    return best_split


def _split_columns_recursive(
    fragments: list[_OCR_FRAGMENT],
    page_width: float,
    median_height: float,
    *,
    depth: int = 0,
) -> list[list[_OCR_FRAGMENT]]:
    if depth >= 2 or len(fragments) < 6:
        return [fragments]
    split_x = _find_vertical_gutter(fragments, page_width, median_height)
    if split_x is None:
        return [fragments]
    left = [f for f in fragments if f[0] + f[2] <= split_x]
    right = [f for f in fragments if f[0] >= split_x]
    if not left or not right or (len(left) + len(right)) != len(fragments):
        return [fragments]
    if not (_is_prose_column(left) and _is_prose_column(right)):
        return [fragments]
    return _split_columns_recursive(
        left, page_width, median_height, depth=depth + 1
    ) + _split_columns_recursive(right, page_width, median_height, depth=depth + 1)


def _partition_into_reading_regions(
    fragments: list[_OCR_FRAGMENT],
    page_width: float,
    median_height: float,
) -> list[list[_OCR_FRAGMENT]]:
    if len(fragments) < 6 or page_width <= 0:
        return [fragments]

    span_threshold = page_width * 0.55
    ordered = sorted(fragments, key=lambda f: (f[1] + f[3] / 2, f[0]))

    bands: list[tuple[bool, list[_OCR_FRAGMENT]]] = []
    current_body: list[_OCR_FRAGMENT] = []
    for frag in ordered:
        if frag[2] >= span_threshold:
            if current_body:
                bands.append((False, current_body))
                current_body = []
            bands.append((True, [frag]))
        else:
            current_body.append(frag)
    if current_body:
        bands.append((False, current_body))

    regions: list[list[_OCR_FRAGMENT]] = []
    for is_span, band in bands:
        if is_span:
            regions.append(band)
        else:
            regions.extend(_split_columns_recursive(band, page_width, median_height))
    return regions


def _group_ocr_region_into_lines(
    fragments: list[_OCR_FRAGMENT],
    *,
    page_no: int,
    page_width: float,
    page_height: float,
    median_height: float,
) -> list[PageLine]:
    ordered = sorted(fragments, key=lambda fragment: fragment[1] + fragment[3])
    lines: list[PageLine] = []
    current: list[_OCR_FRAGMENT] = []
    line_center = 0.0
    for fragment in ordered:
        _left, top, _width, fragment_height, _text = fragment
        center = top + fragment_height / 2
        if current and center - line_center > median_height * 0.6:
            lines.append(_ocr_line(current, page_no, page_width, page_height))
            current = []
        if not current:
            line_center = center
        current.append(fragment)
    if current:
        lines.append(_ocr_line(current, page_no, page_width, page_height))
    return lines


def ocr_page_lines(
    pdf: pymupdf.Document,
    page_index: int,
    *,
    pixmap: pymupdf.Pixmap | None = None,
    bgr: Any = None,
) -> list[PageLine]:
    """One scanned page as lines, with their normalized OCR boxes.

    Detects multi-column prose layouts via vertical whitespace gutters so left
    and right prose columns are read in column order instead of interleaving,
    while preserving key-value / financial statement rows left-to-right.
    """
    if pixmap is None:
        pixmap = pdf[page_index].get_pixmap(dpi=OCR_DPI)
    engine = _ocr_engine()
    if bgr is not None and hasattr(engine, "read_bgr"):
        fragments = engine.read_bgr(bgr)
    else:
        fragments = engine.read(pixmap)
    if not fragments:
        return []
    width = pixmap.width or 1.0
    height = pixmap.height or 1.0
    heights = sorted(fragment[3] for fragment in fragments)
    median_height = heights[len(heights) // 2] or 12.0
    regions = _partition_into_reading_regions(fragments, width, median_height)
    lines: list[PageLine] = []
    for region in regions:
        lines.extend(
            _group_ocr_region_into_lines(
                region,
                page_no=page_index + 1,
                page_width=width,
                page_height=height,
                median_height=median_height,
            )
        )
    return lines


def _ocr_line(
    fragments: list[tuple[float, float, float, float, str]],
    page_no: int,
    page_width: float,
    page_height: float,
) -> PageLine:
    ordered = sorted(fragments, key=lambda fragment: fragment[0])
    left = min(fragment[0] for fragment in fragments)
    top = min(fragment[1] for fragment in fragments)
    right = max(fragment[0] + fragment[2] for fragment in fragments)
    bottom = max(fragment[1] + fragment[3] for fragment in fragments)
    return PageLine(
        text=" ".join(fragment[4] for fragment in ordered).strip(),
        page_no=page_no,
        bbox=(
            left / page_width,
            top / page_height,
            right / page_width,
            bottom / page_height,
        ),
        kind="ocr",
    )


class _RapidOcr:
    """The OCR reader, loaded once per process and shared by every page.

    The engine's thread pools are pinned low on purpose. Left automatic they
    size themselves to every core the host reports -- dozens of threads, each
    an 8 MB stack of virtual memory -- which inside a sandbox with an address
    space cap is how a reader of ten pages ends up frozen at the ceiling.

    The orientation classifier is switched off. It is meant to flip a text
    line that was scanned upside down, and on the all-caps monospace of a
    typed archival record it flipped upright lines instead: it reported 180
    degrees with 0.997 confidence on body lines whose words it then destroyed,
    while the same crop read perfectly with the classifier skipped. Three to
    four lines per page came out as noise, and raising the resolution made it
    worse rather than better. Pages are upright by the time they reach here.
    """

    _PARAMS = {
        "EngineConfig.onnxruntime.intra_op_num_threads": _ONNX_THREAD_CAP,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Global.use_cls": False,
    }

    def __init__(self) -> None:
        _pin_onnx_threads()
        from rapidocr import RapidOCR

        self._engine = RapidOCR(params=self._PARAMS)

    def read(self, pixmap: pymupdf.Pixmap) -> list[tuple[float, float, float, float, str]]:
        """One page as ``(left, top, width, height, text)`` fragments."""
        return self.read_bgr(pixmap_to_bgr(pixmap))

    def read_bgr(self, image: Any) -> list[tuple[float, float, float, float, str]]:
        """One already-converted BGR page image (or PNG bytes) as OCR fragments."""
        result = self._engine(image)
        boxes = getattr(result, "boxes", None)
        texts = getattr(result, "txts", None)
        if boxes is None or texts is None:
            return []
        fragments: list[tuple[float, float, float, float, str]] = []
        for box, text in zip(boxes, texts, strict=False):
            if not str(text).strip():
                continue
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            fragments.append((min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), str(text)))
        return fragments


_OCR: "_RapidOcr | None" = None


def _ocr_engine() -> "_RapidOcr":
    global _OCR
    if _OCR is None:
        _OCR = _RapidOcr()
    return _OCR


def promote_landmarks(lines: list[str]) -> list[str]:
    """Turn lines that start like a structural landmark into headings.

    The heading text keeps its own wording. A line already carrying markdown
    heading marks is left alone here; the block parser re-levels those whose
    text matches a landmark, so a ``PART II`` set in body size does not end
    up a level-six child of whatever preceded it.
    """
    promoted: list[str] = []
    for line in lines:
        if len(line) > LANDMARK_MAX_LINE_CHARS or line.lstrip().startswith(("#", "|", "!")):
            promoted.append(line)
            continue
        level = _landmark_level(line)
        if level is None:
            promoted.append(line)
        else:
            promoted.append(f"{'#' * level} {line.strip()}")
    return promoted


def _landmark_level(line: str) -> int | None:
    text = line.strip()
    if not text or len(text) > LANDMARK_MAX_LINE_CHARS:
        return None
    for pattern, level in LANDMARK_PATTERNS:
        if pattern.match(text):
            return level
    return None


def parse_markdown_blocks(
    markdown: str,
    page_no: int,
    lines: tuple[PageLine, ...] = (),
) -> list[DocumentBlock]:
    """One page's markdown as the block stream, in the order written.

    ``lines`` are the page's text lines with boxes. They are matched back to
    the blocks by normalized text after parsing; a markdown table or a
    synthesized heading does not match a single line, so a block with no
    match simply keeps an empty region list and the viewer falls back to the
    page.
    """
    blocks: list[DocumentBlock] = []
    paragraph: list[str] = []
    table: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            text = " ".join(part.strip() for part in paragraph if part.strip())
            if text:
                blocks.append(DocumentBlock(kind="text", text=text, page_no=page_no))
            paragraph.clear()

    def flush_table() -> None:
        if table:
            blocks.append(DocumentBlock(kind="table", text="\n".join(table), page_no=page_no))
            table.clear()

    for raw_line in markdown.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            flush_table()
            continue
        if _IMAGE_LINE_PATTERN.match(stripped) or _HRULE_PATTERN.match(stripped):
            flush_paragraph()
            flush_table()
            continue
        heading = _HEADING_PATTERN.match(stripped)
        if heading is not None:
            flush_paragraph()
            flush_table()
            blocks.append(_heading_block(heading.group(1), heading.group(2), page_no))
            continue
        if stripped.startswith("|"):
            flush_paragraph()
            table.append(stripped)
            continue
        flush_table()
        paragraph.append(_MARKUP_PATTERN.sub("", stripped))
    flush_paragraph()
    flush_table()
    return _attach_regions(blocks, lines)


def _normalized_text(value: str) -> str:
    return " ".join(value.lower().split())


def _attach_regions(
    blocks: list[DocumentBlock],
    lines: tuple[PageLine, ...],
) -> list[DocumentBlock]:
    """Match page lines to blocks and attach their boxes.

    The match is deliberately conservative: a line shorter than four
    characters is ignored, and only a substring match counts. A block with
    no match keeps no regions instead of claiming the whole page.
    """
    available: list[tuple[str, int, PageLine]] = []
    for line in lines:
        if line.bbox is None:
            continue
        normalized = _normalized_text(line.text)
        line_len = len(normalized)
        if line_len >= 4:
            available.append((normalized, line_len, line))
    if not available:
        return blocks
    result: list[DocumentBlock] = []
    for block in blocks:
        block_text = _normalized_text(block.text)
        block_len = len(block_text)
        if not block_len:
            result.append(block)
            continue
        matches: list[SourceRegion] = []
        seen: set[tuple[int, tuple[float, float, float, float]]] = set()
        for line_text, line_len, line in available:
            if line_len <= block_len:
                if line_text not in block_text:
                    continue
            elif block_text not in line_text:
                continue
            if line.bbox is None:
                continue
            key = (line.page_no, line.bbox)
            if key in seen:
                continue
            seen.add(key)
            matches.append(
                SourceRegion(
                    page_no=line.page_no,
                    bbox=line.bbox,
                    kind=line.kind,
                    ref=line.ref,
                    text=line.text if line.kind == "ocr" else "",
                )
            )
        result.append(replace(block, regions=tuple(matches)) if matches else block)
    return result


def _heading_block(marks: str, text: str, page_no: int) -> DocumentBlock:
    level = len(marks)
    cleaned = " ".join(_MARKUP_PATTERN.sub("", text).split())
    landmark = _landmark_level(cleaned)
    if landmark is not None:
        level = landmark
    return DocumentBlock(kind="heading", text=cleaned, page_no=page_no, level=level)


def assemble_markdown(pages: list[PageIR]) -> str:
    parts: list[str] = []
    for page in pages:
        parts.append(f"<!-- page {page.page_no} {'(ocr)' if page.is_scan else ''} -->")
        parts.append(page.markdown)
    return "\n\n".join(parts).strip()


def insert_image_blocks(
    pages: list[PageIR],
    blocks: list[DocumentBlock],
    image_refs_by_page: dict[int, list[str]],
    image_regions: dict[str, SourceRegion] | None = None,
) -> list[DocumentBlock]:
    """Place picture markers into the block stream.

    A page's markers come after its text, scanned or not. On a text page that
    is simply where the converter can name them. On a scanned page it is the
    point of the exercise: the figure's caption and its axis labels are lines
    of that page's OCR text, so a description placed before them lands in the
    chunk that comes *before* the page -- the one talking about something
    else -- while a description placed after them lands in the chunk that
    already mentions the chart.
    """
    result: list[DocumentBlock] = []
    by_page: dict[int, list[DocumentBlock]] = {}
    for block in blocks:
        by_page.setdefault(block.page_no, []).append(block)
    for page in pages:
        result.extend(by_page.get(page.page_no, []))
        for ref in image_refs_by_page.get(page.page_no, []):
            region = image_regions.get(ref) if image_regions is not None else None
            result.append(
                DocumentBlock(
                    kind="image",
                    text=picture_marker(ref),
                    page_no=page.page_no,
                    regions=(region,) if region is not None else (),
                )
            )
    return result
