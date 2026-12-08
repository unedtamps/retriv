"""Pure-Python SVG builder + PyMuPDF PNG rasterizer for ``VisualSpec``.

Produces publication-grade 2x PNG images in ~20-40ms using only ``pymupdf``
(already a core dependency of the API image), so MCP clients receive inline
charts, tables, and KPI cards without adding matplotlib or a headless browser
to the API container.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from xml.sax.saxutils import escape

import pymupdf

from app.visuals.spec import (
    DEFAULT_PALETTE,
    TableCell,
    VisualSpec,
    summarize_visual,
)

_BG = "#fffdfa"
_SURFACE = "#f3f1ec"
_BORDER = "#d9d5cc"
_GRID = "#e8e4dc"
_AXIS = "#b9b3a7"
_INK = "#18222d"
_MUTED = "#5e6872"
_POS_BG = "#e8f0eb"
_POS_INK = "#2e6b4f"
_NEG_BG = "#f8eae5"
_NEG_INK = "#a23a25"
_NEU_BG = "#efede7"
_NEU_INK = "#5e6872"

_FONT_SANS = "DejaVu Sans, Arial, Helvetica, sans-serif"
_FONT_MONO = "DejaVu Sans Mono, Courier New, monospace"

_MAX_STATIC_TABLE_ROWS = 28


@dataclass(frozen=True)
class RenderedVisual:
    spec: VisualSpec
    svg: str
    png: bytes
    width: int
    height: int
    summary: str


def _esc(text: str) -> str:
    return escape(str(text), {'"': "&quot;", "'": "&apos;"})


def _truncate(text: str, max_chars: int) -> str:
    cleaned = str(text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)] + "…"


def _format_number(value: float, unit: str | None = None) -> str:
    abs_v = abs(value)
    if abs_v >= 1_000_000_000:
        formatted = f"{value / 1_000_000_000:.2f}B".rstrip("0").rstrip(".")
        if not formatted.endswith("B"):
            formatted += "B"
    elif abs_v >= 1_000_000:
        formatted = f"{value / 1_000_000:.2f}M".rstrip("0").rstrip(".")
        if not formatted.endswith("M"):
            formatted += "M"
    elif abs_v >= 10_000:
        formatted = f"{value:,.0f}"
    elif abs_v >= 100:
        formatted = f"{value:,.1f}".rstrip("0").rstrip(".")
    elif abs_v == int(abs_v):
        formatted = f"{int(value):,}"
    else:
        formatted = f"{value:,.2f}".rstrip("0").rstrip(".")
    if unit == "%":
        return f"{formatted}%"
    return formatted


def _format_cell(cell: TableCell, fmt: str, unit: str | None = None) -> str:
    if cell is None:
        return "—"
    if isinstance(cell, bool):
        return "Yes" if cell else "No"
    if isinstance(cell, (int, float)):
        if fmt == "percent":
            return f"{cell:,.2f}".rstrip("0").rstrip(".") + "%"
        if fmt == "currency":
            prefix = f"{unit} " if unit and unit != "%" else ""
            return f"{prefix}{cell:,.2f}" if isinstance(cell, float) else f"{prefix}{cell:,}"
        if fmt == "number":
            if isinstance(cell, float):
                return f"{cell:,.2f}".rstrip("0").rstrip(".")
            return f"{cell:,}"
        return f"{cell:,}" if isinstance(cell, int) else f"{cell:,.2f}".rstrip("0").rstrip(".")
    return str(cell)


def _nice_ticks(
    min_val: float, max_val: float, target_ticks: int = 5
) -> tuple[float, float, list[float]]:
    if min_val == max_val:
        if min_val == 0:
            return 0.0, 1.0, [0.0, 0.25, 0.5, 0.75, 1.0]
        pad = abs(min_val) * 0.2
        min_val -= pad
        max_val += pad
    span = max_val - min_val
    if not math.isfinite(span) or span <= 0:
        return 0.0, 1.0, [0.0, 0.25, 0.5, 0.75, 1.0]
    raw_step = span / max(target_ticks - 1, 1)
    exponent = math.floor(math.log10(abs(raw_step))) if raw_step > 0 else 0
    scale = 10.0**exponent
    if not math.isfinite(scale) or scale <= 0:
        return min_val, max_val, [min_val, max_val]
    fraction = raw_step / scale if raw_step > 0 else 1.0
    if fraction <= 1.0:
        nice_frac = 1.0
    elif fraction <= 2.0:
        nice_frac = 2.0
    elif fraction <= 2.5:
        nice_frac = 2.5
    elif fraction <= 5.0:
        nice_frac = 5.0
    else:
        nice_frac = 10.0
    step = nice_frac * scale
    if not math.isfinite(step) or step <= 0:
        return min_val, max_val, [min_val, max_val]
    nice_min = math.floor(min_val / step) * step
    nice_max = math.ceil(max_val / step) * step
    if not (math.isfinite(nice_min) and math.isfinite(nice_max)):
        return min_val, max_val, [min_val, max_val]
    ticks: list[float] = []
    cur = nice_min
    guard = 0
    while cur <= nice_max + step * 1e-6 and guard < 20:
        val = 0.0 if abs(cur) < step * 1e-9 else round(cur, 10)
        ticks.append(val)
        cur += step
        guard += 1
    return nice_min, nice_max, ticks


def _header_and_footer_svg(
    spec: VisualSpec,
    *,
    width: int,
    height: int,
    extra_footer: str | None = None,
) -> tuple[list[str], int, int]:
    """Build outer frame, title/subtitle header, and citation/footnote footer.

    Returns ``(parts, content_top_y, content_bottom_y)``.
    """
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        f'<rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" '
        f'rx="8" fill="{_BG}" stroke="{_BORDER}" stroke-width="1"/>',
    ]
    y = 34
    parts.append(
        f'<text x="28" y="{y}" font-family="{_FONT_SANS}" font-size="17" '
        f'font-weight="700" fill="{_INK}">{_esc(_truncate(spec.title, 78))}</text>'
    )
    if spec.unit:
        parts.append(
            f'<text x="{width - 28}" y="{y}" text-anchor="end" font-family="{_FONT_MONO}" '
            f'font-size="11" fill="{_MUTED}">Unit: {_esc(spec.unit)}</text>'
        )
    if spec.subtitle:
        y += 20
        parts.append(
            f'<text x="28" y="{y}" font-family="{_FONT_SANS}" font-size="12" '
            f'fill="{_MUTED}">{_esc(_truncate(spec.subtitle, 105))}</text>'
        )
    content_top = y + 18

    footer_bits: list[str] = []
    if spec.footnote:
        footer_bits.append(spec.footnote)
    if extra_footer:
        footer_bits.append(extra_footer)
    if spec.citations:
        footer_bits.append("Sources: " + " ".join(f"[{c}]" for c in spec.citations))
    footer_text = "  •  ".join(footer_bits)
    if footer_text:
        content_bottom = height - 34
        parts.append(
            f'<line x1="28" y1="{height - 26}" x2="{width - 28}" y2="{height - 26}" '
            f'stroke="{_GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="28" y="{height - 11}" font-family="{_FONT_SANS}" font-size="10.5" '
            f'fill="{_MUTED}">{_esc(_truncate(footer_text, 120))}</text>'
        )
    else:
        content_bottom = height - 18
    return parts, content_top, content_bottom


def _legend_svg(
    items: list[tuple[str, str]],
    *,
    x: int,
    y: int,
    max_width: int,
) -> tuple[list[str], int]:
    """Render a compact horizontal wrapping legend and return ``(parts, bottom_y)``."""
    parts: list[str] = []
    cur_x: float = float(x)
    cur_y = y
    for name, color in items:
        label = _truncate(name, 26)
        item_w = 18 + len(label) * 6.8 + 16
        if cur_x > x and cur_x + item_w > x + max_width:
            cur_x = x
            cur_y += 18
        parts.append(
            f'<rect x="{cur_x:.1f}" y="{cur_y - 9:.1f}" width="10" height="10" '
            f'rx="2" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{cur_x + 15:.1f}" y="{cur_y:.1f}" font-family="{_FONT_SANS}" '
            f'font-size="11.5" fill="{_INK}">{_esc(label)}</text>'
        )
        cur_x += item_w
    return parts, cur_y + 12


def _render_vertical_bars(spec: VisualSpec) -> str:
    width = 860
    height = 470
    parts, top_y, bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    show_legend = len(spec.series) > 1
    if show_legend:
        legend_items = [
            (s.name, spec.series_color(i, s.color)) for i, s in enumerate(spec.series)
        ]
        leg_parts, top_y = _legend_svg(legend_items, x=28, y=top_y + 6, max_width=width - 56)
        parts.extend(leg_parts)

    n_cats = len(spec.labels)
    n_series = len(spec.series)
    rotate_x = n_cats > 8 or any(len(lbl) > 12 for lbl in spec.labels)

    left_pad = 78
    right_pad = 28
    bottom_pad = 68 if rotate_x else 42
    if spec.x_label:
        bottom_pad += 16
    plot_x = left_pad
    plot_y = top_y + 8
    plot_w = width - left_pad - right_pad
    plot_h = max(120, bottom_y - bottom_pad - plot_y)

    if spec.kind == "stacked_bar":
        totals = [
            sum(s.values[i] or 0.0 for s in spec.series)
            for i in range(n_cats)
        ]
        data_min = 0.0
        data_max = max(totals) if totals else 1.0
    else:
        all_vals = [v for s in spec.series for v in s.values if v is not None]
        data_min = min(0.0, min(all_vals)) if all_vals else 0.0
        data_max = max(0.0, max(all_vals)) if all_vals else 1.0

    y_min, y_max, ticks = _nice_ticks(data_min, data_max, 5)
    y_span = (y_max - y_min) or 1.0

    def y_pos(val: float) -> float:
        return plot_y + plot_h - ((val - y_min) / y_span) * plot_h

    # Grid & Y axis ticks
    for tick in ticks:
        ty = y_pos(tick)
        stroke = _AXIS if tick == 0 else _GRID
        parts.append(
            f'<line x1="{plot_x}" y1="{ty:.1f}" x2="{plot_x + plot_w}" y2="{ty:.1f}" '
            f'stroke="{stroke}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{plot_x - 10}" y="{ty + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT_MONO}" font-size="10.5" fill="{_MUTED}">'
            f"{_esc(_format_number(tick, spec.unit))}</text>"
        )

    if spec.y_label:
        cy = plot_y + plot_h / 2
        parts.append(
            f'<text x="18" y="{cy:.1f}" text-anchor="middle" font-family="{_FONT_SANS}" '
            f'font-size="11" fill="{_MUTED}" transform="rotate(-90 18 {cy:.1f})">'
            f"{_esc(_truncate(spec.y_label, 34))}</text>"
        )

    group_w = plot_w / max(n_cats, 1)
    bar_group_pad = min(group_w * 0.22, 24.0)
    usable_group_w = max(6.0, group_w - bar_group_pad)
    zero_y = y_pos(0.0)
    show_val_labels = (n_cats * (1 if spec.kind == "stacked_bar" else n_series)) <= 14

    for cat_i, label in enumerate(spec.labels):
        gx = plot_x + cat_i * group_w + bar_group_pad / 2
        if spec.kind == "stacked_bar":
            bar_w = min(usable_group_w, 64.0)
            bx = plot_x + cat_i * group_w + (group_w - bar_w) / 2
            running = 0.0
            for s_i, s in enumerate(spec.series):
                val = s.values[cat_i]
                if val is None or val <= 0:
                    continue
                y1 = y_pos(running + val)
                y0 = y_pos(running)
                bh = max(1.0, y0 - y1)
                color = spec.series_color(s_i, s.color)
                parts.append(
                    f'<rect x="{bx:.1f}" y="{y1:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                    f'rx="2" fill="{color}"/>'
                )
                running += val
            if show_val_labels and running > 0:
                parts.append(
                    f'<text x="{bx + bar_w / 2:.1f}" y="{y_pos(running) - 6:.1f}" '
                    f'text-anchor="middle" font-family="{_FONT_MONO}" font-size="10" '
                    f'fill="{_INK}">{_esc(_format_number(running, spec.unit))}</text>'
                )
        else:
            inner_gap = 3.0 if n_series > 1 else 0.0
            bar_w = min(
                (usable_group_w - inner_gap * (n_series - 1)) / max(n_series, 1),
                56.0,
            )
            total_bars_w = bar_w * n_series + inner_gap * (n_series - 1)
            start_x = gx + (usable_group_w - total_bars_w) / 2
            for s_i, s in enumerate(spec.series):
                val = s.values[cat_i]
                if val is None:
                    continue
                bx = start_x + s_i * (bar_w + inner_gap)
                vy = y_pos(val)
                top = min(vy, zero_y)
                bh = max(1.0, abs(zero_y - vy))
                color = spec.series_color(s_i, s.color)
                parts.append(
                    f'<rect x="{bx:.1f}" y="{top:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                    f'rx="2.5" fill="{color}"/>'
                )
                if show_val_labels:
                    ly = top - 5 if val >= 0 else top + bh + 12
                    parts.append(
                        f'<text x="{bx + bar_w / 2:.1f}" y="{ly:.1f}" text-anchor="middle" '
                        f'font-family="{_FONT_MONO}" font-size="9.5" fill="{_INK}">'
                        f"{_esc(_format_number(val, spec.unit))}</text>"
                    )

        # X axis label
        cx = plot_x + (cat_i + 0.5) * group_w
        label_y = plot_y + plot_h + 18
        if rotate_x:
            short = _truncate(label, 18)
            parts.append(
                f'<text x="{cx:.1f}" y="{label_y:.1f}" text-anchor="end" '
                f'font-family="{_FONT_SANS}" font-size="10.5" fill="{_MUTED}" '
                f'transform="rotate(-32 {cx:.1f} {label_y:.1f})">{_esc(short)}</text>'
            )
        else:
            short = _truncate(label, 16)
            parts.append(
                f'<text x="{cx:.1f}" y="{label_y:.1f}" text-anchor="middle" '
                f'font-family="{_FONT_SANS}" font-size="11" fill="{_MUTED}">'
                f"{_esc(short)}</text>"
            )

    if spec.x_label:
        parts.append(
            f'<text x="{plot_x + plot_w / 2:.1f}" y="{bottom_y - 6:.1f}" '
            f'text-anchor="middle" font-family="{_FONT_SANS}" font-size="11" '
            f'fill="{_MUTED}">{_esc(_truncate(spec.x_label, 50))}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_horizontal_bars(spec: VisualSpec) -> str:
    n_cats = len(spec.labels)
    n_series = len(spec.series)
    row_h = max(28, 18 * n_series + 10)
    width = 860
    height = max(320, min(920, 140 + n_cats * row_h + (28 if n_series > 1 else 0)))
    parts, top_y, bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    if n_series > 1:
        legend_items = [
            (s.name, spec.series_color(i, s.color)) for i, s in enumerate(spec.series)
        ]
        leg_parts, top_y = _legend_svg(legend_items, x=28, y=top_y + 6, max_width=width - 56)
        parts.extend(leg_parts)

    max_label_chars = min(28, max((len(lbl) for lbl in spec.labels), default=8))
    left_pad = max(100, min(230, int(max_label_chars * 7.2) + 34))
    right_pad = 76
    bottom_pad = 36 + (16 if spec.x_label else 0)
    plot_x = left_pad
    plot_y = top_y + 6
    plot_w = width - left_pad - right_pad
    plot_h = max(100, bottom_y - bottom_pad - plot_y)

    all_vals = [v for s in spec.series for v in s.values if v is not None]
    data_min = min(0.0, min(all_vals)) if all_vals else 0.0
    data_max = max(0.0, max(all_vals)) if all_vals else 1.0
    x_min, x_max, ticks = _nice_ticks(data_min, data_max, 5)
    x_span = (x_max - x_min) or 1.0

    def x_pos(val: float) -> float:
        return plot_x + ((val - x_min) / x_span) * plot_w

    for tick in ticks:
        tx = x_pos(tick)
        stroke = _AXIS if tick == 0 else _GRID
        parts.append(
            f'<line x1="{tx:.1f}" y1="{plot_y}" x2="{tx:.1f}" y2="{plot_y + plot_h}" '
            f'stroke="{stroke}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{plot_y + plot_h + 16:.1f}" text-anchor="middle" '
            f'font-family="{_FONT_MONO}" font-size="10.5" fill="{_MUTED}">'
            f"{_esc(_format_number(tick, spec.unit))}</text>"
        )

    band_h = plot_h / max(n_cats, 1)
    pad_y = min(band_h * 0.22, 10.0)
    usable_h = max(6.0, band_h - pad_y)
    inner_gap = 2.0 if n_series > 1 else 0.0
    bar_h = min((usable_h - inner_gap * (n_series - 1)) / max(n_series, 1), 24.0)
    zero_x = x_pos(0.0)

    for cat_i, label in enumerate(spec.labels):
        cy = plot_y + (cat_i + 0.5) * band_h
        parts.append(
            f'<text x="{plot_x - 10}" y="{cy + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT_SANS}" font-size="11.5" fill="{_INK}">'
            f"{_esc(_truncate(label, 28))}</text>"
        )
        total_bh = bar_h * n_series + inner_gap * (n_series - 1)
        start_y = cy - total_bh / 2
        for s_i, s in enumerate(spec.series):
            val = s.values[cat_i]
            if val is None:
                continue
            by = start_y + s_i * (bar_h + inner_gap)
            vx = x_pos(val)
            left = min(vx, zero_x)
            bw = max(1.0, abs(vx - zero_x))
            color = spec.series_color(s_i, s.color)
            parts.append(
                f'<rect x="{left:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bar_h:.1f}" '
                f'rx="2.5" fill="{color}"/>'
            )
            label_x = left + bw + 6 if val >= 0 else left - 6
            anchor = "start" if val >= 0 else "end"
            parts.append(
                f'<text x="{label_x:.1f}" y="{by + bar_h / 2 + 3.5:.1f}" '
                f'text-anchor="{anchor}" font-family="{_FONT_MONO}" font-size="10" '
                f'fill="{_INK}">{_esc(_format_number(val, spec.unit))}</text>'
            )

    if spec.x_label:
        parts.append(
            f'<text x="{plot_x + plot_w / 2:.1f}" y="{bottom_y - 4:.1f}" '
            f'text-anchor="middle" font-family="{_FONT_SANS}" font-size="11" '
            f'fill="{_MUTED}">{_esc(_truncate(spec.x_label, 50))}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_line_or_area(spec: VisualSpec) -> str:
    width = 860
    height = 460
    parts, top_y, bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    if len(spec.series) > 1:
        legend_items = [
            (s.name, spec.series_color(i, s.color)) for i, s in enumerate(spec.series)
        ]
        leg_parts, top_y = _legend_svg(legend_items, x=28, y=top_y + 6, max_width=width - 56)
        parts.extend(leg_parts)

    n_cats = len(spec.labels)
    rotate_x = n_cats > 8 or any(len(lbl) > 12 for lbl in spec.labels)
    left_pad = 78
    right_pad = 32
    bottom_pad = 64 if rotate_x else 40
    if spec.x_label:
        bottom_pad += 16
    plot_x = left_pad
    plot_y = top_y + 8
    plot_w = width - left_pad - right_pad
    plot_h = max(120, bottom_y - bottom_pad - plot_y)

    all_vals = [v for s in spec.series for v in s.values if v is not None]
    raw_min = min(all_vals) if all_vals else 0.0
    raw_max = max(all_vals) if all_vals else 1.0
    if spec.kind == "area":
        raw_min = min(0.0, raw_min)
        raw_max = max(0.0, raw_max)
    y_min, y_max, ticks = _nice_ticks(raw_min, raw_max, 5)
    y_span = (y_max - y_min) or 1.0

    def x_pos(idx: int) -> float:
        if n_cats <= 1:
            return plot_x + plot_w / 2
        return plot_x + (idx / (n_cats - 1)) * plot_w

    def y_pos(val: float) -> float:
        return plot_y + plot_h - ((val - y_min) / y_span) * plot_h

    for tick in ticks:
        ty = y_pos(tick)
        stroke = _AXIS if tick == 0 else _GRID
        parts.append(
            f'<line x1="{plot_x}" y1="{ty:.1f}" x2="{plot_x + plot_w}" y2="{ty:.1f}" '
            f'stroke="{stroke}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{plot_x - 10}" y="{ty + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT_MONO}" font-size="10.5" fill="{_MUTED}">'
            f"{_esc(_format_number(tick, spec.unit))}</text>"
        )

    if spec.y_label:
        cy = plot_y + plot_h / 2
        parts.append(
            f'<text x="18" y="{cy:.1f}" text-anchor="middle" font-family="{_FONT_SANS}" '
            f'font-size="11" fill="{_MUTED}" transform="rotate(-90 18 {cy:.1f})">'
            f"{_esc(_truncate(spec.y_label, 34))}</text>"
        )

    # X axis labels (thin out if many points)
    step = max(1, math.ceil(n_cats / 14))
    for i, label in enumerate(spec.labels):
        if i % step != 0 and i != n_cats - 1:
            continue
        cx = x_pos(i)
        ly = plot_y + plot_h + 18
        if rotate_x:
            parts.append(
                f'<text x="{cx:.1f}" y="{ly:.1f}" text-anchor="end" '
                f'font-family="{_FONT_SANS}" font-size="10.5" fill="{_MUTED}" '
                f'transform="rotate(-32 {cx:.1f} {ly:.1f})">{_esc(_truncate(label, 16))}</text>'
            )
        else:
            parts.append(
                f'<text x="{cx:.1f}" y="{ly:.1f}" text-anchor="middle" '
                f'font-family="{_FONT_SANS}" font-size="11" fill="{_MUTED}">'
                f"{_esc(_truncate(label, 14))}</text>"
            )

    baseline_y = y_pos(max(y_min, min(0.0, y_max)))
    show_dots = n_cats <= 24

    for s_i, s in enumerate(spec.series):
        color = spec.series_color(s_i, s.color)
        segments: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        for idx, val in enumerate(s.values):
            if val is None:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((x_pos(idx), y_pos(val)))
        if current:
            segments.append(current)

        for seg in segments:
            if spec.kind == "area" and len(seg) >= 2:
                area_pts = (
                    f"{seg[0][0]:.1f},{baseline_y:.1f} "
                    + " ".join(f"{px:.1f},{py:.1f}" for px, py in seg)
                    + f" {seg[-1][0]:.1f},{baseline_y:.1f}"
                )
                parts.append(
                    f'<polygon points="{area_pts}" fill="{color}" fill-opacity="0.16"/>'
                )
            if len(seg) >= 2:
                line_pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in seg)
                parts.append(
                    f'<polyline points="{line_pts}" fill="none" stroke="{color}" '
                    f'stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>'
                )
            if show_dots or len(seg) == 1:
                for px, py in seg:
                    parts.append(
                        f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.6" fill="{_BG}" '
                        f'stroke="{color}" stroke-width="2"/>'
                    )

    if spec.x_label:
        parts.append(
            f'<text x="{plot_x + plot_w / 2:.1f}" y="{bottom_y - 6:.1f}" '
            f'text-anchor="middle" font-family="{_FONT_SANS}" font-size="11" '
            f'fill="{_MUTED}">{_esc(_truncate(spec.x_label, 50))}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_pie_or_donut(spec: VisualSpec) -> str:
    width = 820
    slices = [
        (lbl, val or 0.0)
        for lbl, val in zip(spec.labels, spec.series[0].values, strict=True)
        if (val or 0.0) > 0
    ]
    legend_rows = min(len(slices), 14)
    height = max(390, 120 + legend_rows * 24)
    parts, top_y, bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    avail_h = bottom_y - top_y
    cx = 215.0
    cy = top_y + avail_h / 2
    radius = min(135.0, avail_h * 0.44)
    inner_r = radius * 0.56 if spec.kind == "donut" else 0.0
    total = sum(v for _, v in slices) or 1.0

    angle = -math.pi / 2
    for i, (_lbl, val) in enumerate(slices):
        color = DEFAULT_PALETTE[i % len(DEFAULT_PALETTE)]
        frac = val / total
        sweep = frac * 2 * math.pi
        if len(slices) == 1 or sweep >= 2 * math.pi - 1e-5:
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="{color}"/>'
            )
            if inner_r > 0:
                parts.append(
                    f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{inner_r:.1f}" fill="{_BG}"/>'
                )
        else:
            end_angle = angle + sweep
            x1 = cx + radius * math.cos(angle)
            y1 = cy + radius * math.sin(angle)
            x2 = cx + radius * math.cos(end_angle)
            y2 = cy + radius * math.sin(end_angle)
            large_arc = 1 if sweep > math.pi else 0
            if inner_r > 0:
                ix1 = cx + inner_r * math.cos(end_angle)
                iy1 = cy + inner_r * math.sin(end_angle)
                ix2 = cx + inner_r * math.cos(angle)
                iy2 = cy + inner_r * math.sin(angle)
                d = (
                    f"M {x1:.2f} {y1:.2f} "
                    f"A {radius:.2f} {radius:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f} "
                    f"L {ix1:.2f} {iy1:.2f} "
                    f"A {inner_r:.2f} {inner_r:.2f} 0 {large_arc} 0 {ix2:.2f} {iy2:.2f} Z"
                )
            else:
                d = (
                    f"M {cx:.2f} {cy:.2f} L {x1:.2f} {y1:.2f} "
                    f"A {radius:.2f} {radius:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f} Z"
                )
            parts.append(
                f'<path d="{d}" fill="{color}" stroke="{_BG}" stroke-width="1.5"/>'
            )
        angle += sweep

    if spec.kind == "donut":
        parts.append(
            f'<text x="{cx:.1f}" y="{cy - 4:.1f}" text-anchor="middle" '
            f'font-family="{_FONT_SANS}" font-size="10.5" fill="{_MUTED}">Total</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{cy + 16:.1f}" text-anchor="middle" '
            f'font-family="{_FONT_MONO}" font-size="14" font-weight="700" fill="{_INK}">'
            f"{_esc(_format_number(total, spec.unit))}</text>"
        )

    # Right-side breakdown table/legend
    lx = 405
    ly = top_y + max(16.0, (avail_h - len(slices[:14]) * 24) / 2)
    for i, (lbl, val) in enumerate(slices[:14]):
        color = DEFAULT_PALETTE[i % len(DEFAULT_PALETTE)]
        pct = (val / total) * 100.0
        parts.append(
            f'<rect x="{lx}" y="{ly - 9:.1f}" width="11" height="11" rx="2.5" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{lx + 18}" y="{ly + 1:.1f}" font-family="{_FONT_SANS}" '
            f'font-size="11.5" fill="{_INK}">{_esc(_truncate(lbl, 26))}</text>'
        )
        parts.append(
            f'<text x="{width - 90}" y="{ly + 1:.1f}" text-anchor="end" '
            f'font-family="{_FONT_MONO}" font-size="11" fill="{_INK}">'
            f"{_esc(_format_number(val, spec.unit))}</text>"
        )
        parts.append(
            f'<text x="{width - 28}" y="{ly + 1:.1f}" text-anchor="end" '
            f'font-family="{_FONT_MONO}" font-size="11" fill="{_MUTED}">{pct:.1f}%</text>'
        )
        ly += 24
    if len(slices) > 14:
        parts.append(
            f'<text x="{lx}" y="{ly + 4:.1f}" font-family="{_FONT_SANS}" '
            f'font-size="10.5" fill="{_MUTED}">+{len(slices) - 14} more slices</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_scatter(spec: VisualSpec) -> str:
    width = 860
    height = 460
    parts, top_y, bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    if len(spec.scatter_series) > 1:
        legend_items = [
            (s.name, spec.series_color(i, s.color))
            for i, s in enumerate(spec.scatter_series)
        ]
        leg_parts, top_y = _legend_svg(legend_items, x=28, y=top_y + 6, max_width=width - 56)
        parts.extend(leg_parts)

    left_pad = 78
    right_pad = 32
    bottom_pad = 44 + (16 if spec.x_label else 0)
    plot_x = left_pad
    plot_y = top_y + 8
    plot_w = width - left_pad - right_pad
    plot_h = max(120, bottom_y - bottom_pad - plot_y)

    xs = [p.x for s in spec.scatter_series for p in s.points]
    ys = [p.y for s in spec.scatter_series for p in s.points]
    x_min, x_max, x_ticks = _nice_ticks(min(xs), max(xs), 5)
    y_min, y_max, y_ticks = _nice_ticks(min(ys), max(ys), 5)
    x_span = (x_max - x_min) or 1.0
    y_span = (y_max - y_min) or 1.0

    def x_pos(val: float) -> float:
        return plot_x + ((val - x_min) / x_span) * plot_w

    def y_pos(val: float) -> float:
        return plot_y + plot_h - ((val - y_min) / y_span) * plot_h

    for tick in y_ticks:
        ty = y_pos(tick)
        parts.append(
            f'<line x1="{plot_x}" y1="{ty:.1f}" x2="{plot_x + plot_w}" y2="{ty:.1f}" '
            f'stroke="{_GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{plot_x - 10}" y="{ty + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT_MONO}" font-size="10.5" fill="{_MUTED}">'
            f"{_esc(_format_number(tick, spec.unit))}</text>"
        )
    for tick in x_ticks:
        tx = x_pos(tick)
        parts.append(
            f'<line x1="{tx:.1f}" y1="{plot_y}" x2="{tx:.1f}" y2="{plot_y + plot_h}" '
            f'stroke="{_GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{plot_y + plot_h + 18:.1f}" text-anchor="middle" '
            f'font-family="{_FONT_MONO}" font-size="10.5" fill="{_MUTED}">'
            f"{_esc(_format_number(tick))}</text>"
        )

    if spec.y_label:
        cy = plot_y + plot_h / 2
        parts.append(
            f'<text x="18" y="{cy:.1f}" text-anchor="middle" font-family="{_FONT_SANS}" '
            f'font-size="11" fill="{_MUTED}" transform="rotate(-90 18 {cy:.1f})">'
            f"{_esc(_truncate(spec.y_label, 34))}</text>"
        )
    if spec.x_label:
        parts.append(
            f'<text x="{plot_x + plot_w / 2:.1f}" y="{bottom_y - 6:.1f}" '
            f'text-anchor="middle" font-family="{_FONT_SANS}" font-size="11" '
            f'fill="{_MUTED}">{_esc(_truncate(spec.x_label, 50))}</text>'
        )

    total_pts = len(xs)
    for s_i, s in enumerate(spec.scatter_series):
        color = spec.series_color(s_i, s.color)
        for pt in s.points:
            px = x_pos(pt.x)
            py = y_pos(pt.y)
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="5" fill="{color}" '
                f'fill-opacity="0.78" stroke="{_BG}" stroke-width="1.2"/>'
            )
            if pt.label and total_pts <= 18:
                parts.append(
                    f'<text x="{px + 7:.1f}" y="{py + 3:.1f}" font-family="{_FONT_SANS}" '
                    f'font-size="10" fill="{_INK}">{_esc(_truncate(pt.label, 18))}</text>'
                )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_kpi(spec: VisualSpec) -> str:
    n = len(spec.metrics)
    cols = min(3, n) if n != 4 else 2
    rows = math.ceil(n / cols)
    width = 820
    card_h = 104
    gap = 14
    height = 112 + rows * card_h + (rows - 1) * gap + (24 if spec.subtitle else 0)
    parts, top_y, _bottom_y = _header_and_footer_svg(spec, width=width, height=height)

    inner_w = width - 56
    card_w = (inner_w - gap * (cols - 1)) / cols

    for idx, metric in enumerate(spec.metrics):
        r = idx // cols
        c = idx % cols
        x = 28 + c * (card_w + gap)
        y = top_y + 4 + r * (card_h + gap)
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="{card_h}" '
            f'rx="6" fill="{_SURFACE}" stroke="{_BORDER}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x + 16:.1f}" y="{y + 24:.1f}" font-family="{_FONT_SANS}" '
            f'font-size="11" font-weight="600" fill="{_MUTED}">'
            f"{_esc(_truncate(metric.label, 34))}</text>"
        )
        parts.append(
            f'<text x="{x + 16:.1f}" y="{y + 60:.1f}" font-family="{_FONT_MONO}" '
            f'font-size="22" font-weight="700" fill="{_INK}">'
            f"{_esc(_truncate(metric.value, 22))}</text>"
        )
        if metric.delta:
            if metric.tone == "positive":
                pill_bg, pill_ink = _POS_BG, _POS_INK
            elif metric.tone == "negative":
                pill_bg, pill_ink = _NEG_BG, _NEG_INK
            else:
                pill_bg, pill_ink = _NEU_BG, _NEU_INK
            delta_txt = _truncate(metric.delta, 24)
            pill_w = min(card_w - 32, max(44.0, len(delta_txt) * 6.8 + 14))
            parts.append(
                f'<rect x="{x + 16:.1f}" y="{y + 72:.1f}" width="{pill_w:.1f}" height="20" '
                f'rx="4" fill="{pill_bg}"/>'
            )
            parts.append(
                f'<text x="{x + 23:.1f}" y="{y + 85.5:.1f}" font-family="{_FONT_MONO}" '
                f'font-size="10.5" font-weight="600" fill="{pill_ink}">{_esc(delta_txt)}</text>'
            )
            if metric.note:
                note_x = x + 16 + pill_w + 8
                avail = max(0, int((x + card_w - 12 - note_x) / 6.2))
                if avail >= 6:
                    parts.append(
                        f'<text x="{note_x:.1f}" y="{y + 85.5:.1f}" font-family="{_FONT_SANS}" '
                        f'font-size="10.5" fill="{_MUTED}">'
                        f"{_esc(_truncate(metric.note, avail))}</text>"
                    )
        elif metric.note:
            parts.append(
                f'<text x="{x + 16:.1f}" y="{y + 85:.1f}" font-family="{_FONT_SANS}" '
                f'font-size="10.5" fill="{_MUTED}">{_esc(_truncate(metric.note, 38))}</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_table(spec: VisualSpec) -> str:
    shown_rows = spec.rows[:_MAX_STATIC_TABLE_ROWS]
    truncated_note = (
        f"Showing {len(shown_rows)} of {len(spec.rows)} rows"
        if len(spec.rows) > len(shown_rows)
        else None
    )
    row_h = 28
    header_h = 32
    width = max(780, min(1160, 56 + len(spec.columns) * 145))
    height = 104 + header_h + len(shown_rows) * row_h + (22 if spec.subtitle else 0)
    parts, top_y, _bottom_y = _header_and_footer_svg(
        spec, width=width, height=height, extra_footer=truncated_note
    )

    table_x = 28
    table_w = width - 56
    # Estimate column weights from header + sample cells
    weights: list[float] = []
    for c_i, col in enumerate(spec.columns):
        sample_len = max(
            [len(col.label)]
            + [
                len(_format_cell(row[c_i], col.format, spec.unit))
                for row in shown_rows[:10]
            ]
        )
        weights.append(float(max(6, min(32, sample_len))))
    total_w = sum(weights) or 1.0
    col_widths = [(w / total_w) * table_w for w in weights]

    # Table outer border + header background
    table_h = header_h + len(shown_rows) * row_h
    parts.append(
        f'<rect x="{table_x}" y="{top_y}" width="{table_w}" height="{table_h}" '
        f'rx="5" fill="{_BG}" stroke="{_BORDER}" stroke-width="1"/>'
    )
    parts.append(
        f'<rect x="{table_x + 0.5}" y="{top_y + 0.5}" width="{table_w - 1}" '
        f'height="{header_h}" rx="4" fill="{_SURFACE}"/>'
    )

    cx = float(table_x)
    for col, cw in zip(spec.columns, col_widths, strict=True):
        max_chars = max(4, int((cw - 16) / 6.8))
        if col.align == "right":
            tx, anchor = cx + cw - 10, "end"
        elif col.align == "center":
            tx, anchor = cx + cw / 2, "middle"
        else:
            tx, anchor = cx + 10, "start"
        parts.append(
            f'<text x="{tx:.1f}" y="{top_y + 20:.1f}" text-anchor="{anchor}" '
            f'font-family="{_FONT_SANS}" font-size="11.5" font-weight="700" fill="{_INK}">'
            f"{_esc(_truncate(col.label, max_chars))}</text>"
        )
        cx += cw

    for r_i, row in enumerate(shown_rows):
        ry = top_y + header_h + r_i * row_h
        if r_i % 2 == 1:
            parts.append(
                f'<rect x="{table_x + 0.5}" y="{ry}" width="{table_w - 1}" '
                f'height="{row_h}" fill="{_SURFACE}" fill-opacity="0.45"/>'
            )
        parts.append(
            f'<line x1="{table_x}" y1="{ry}" x2="{table_x + table_w}" y2="{ry}" '
            f'stroke="{_GRID}" stroke-width="1"/>'
        )
        cx = float(table_x)
        for col, cw, cell in zip(spec.columns, col_widths, row, strict=True):
            formatted = _format_cell(cell, col.format, spec.unit)
            max_chars = max(4, int((cw - 16) / 6.5))
            is_num = col.format in ("number", "currency", "percent") or isinstance(
                cell, (int, float)
            )
            font = _FONT_MONO if is_num else _FONT_SANS
            if col.align == "right" or (col.align == "left" and is_num and col.format != "text"):
                tx, anchor = cx + cw - 10, "end"
            elif col.align == "center":
                tx, anchor = cx + cw / 2, "middle"
            else:
                tx, anchor = cx + 10, "start"
            parts.append(
                f'<text x="{tx:.1f}" y="{ry + 18.5:.1f}" text-anchor="{anchor}" '
                f'font-family="{font}" font-size="11" fill="{_INK}">'
                f"{_esc(_truncate(formatted, max_chars))}</text>"
            )
            cx += cw

    parts.append("</svg>")
    return "\n".join(parts)


def render_visual_svg(spec: VisualSpec) -> str:
    """Render any validated ``VisualSpec`` into a self-contained SVG string."""
    if spec.kind in ("bar", "stacked_bar"):
        return _render_vertical_bars(spec)
    if spec.kind == "horizontal_bar":
        return _render_horizontal_bars(spec)
    if spec.kind in ("line", "area"):
        return _render_line_or_area(spec)
    if spec.kind in ("pie", "donut"):
        return _render_pie_or_donut(spec)
    if spec.kind == "scatter":
        return _render_scatter(spec)
    if spec.kind == "kpi":
        return _render_kpi(spec)
    return _render_table(spec)


def render_visual_png(spec: VisualSpec, *, dpi: int = 144) -> RenderedVisual:
    """Render ``spec`` to SVG and rasterize to a crisp 2x PNG via PyMuPDF."""
    svg = render_visual_svg(spec)
    with pymupdf.open(stream=svg.encode("utf-8"), filetype="svg") as doc:
        pixmap = doc[0].get_pixmap(dpi=dpi, alpha=False)
        png = pixmap.tobytes("png")
        width, height = pixmap.width, pixmap.height
    return RenderedVisual(
        spec=spec,
        svg=svg,
        png=png,
        width=width,
        height=height,
        summary=summarize_visual(spec),
    )
