"""Declarative visual specifications and server-side SVG/PNG rendering.

Both the in-server agent harness and the MCP server share this package:
- ``spec.py`` defines and validates the strict Pydantic visual contract.
- ``renderer.py`` turns any validated spec into a crisp SVG and 2x PNG via
  PyMuPDF (zero extra dependencies, safe inside the slim API image).
"""

from app.visuals.renderer import RenderedVisual, render_visual_png, render_visual_svg
from app.visuals.spec import (
    KpiMetric,
    ScatterPoint,
    ScatterSeries,
    TableColumn,
    VisualKind,
    VisualSeries,
    VisualSpec,
    VisualValidationError,
    summarize_visual,
    validate_visual_spec,
)

__all__ = [
    "KpiMetric",
    "RenderedVisual",
    "ScatterPoint",
    "ScatterSeries",
    "TableColumn",
    "VisualKind",
    "VisualSeries",
    "VisualSpec",
    "VisualValidationError",
    "render_visual_png",
    "render_visual_svg",
    "summarize_visual",
    "validate_visual_spec",
]
