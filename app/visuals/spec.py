"""Typed declarative specification for agent and MCP visuals.

Instead of executing model-written plotting code or raw HTML on the API server,
both the built-in agent and external MCP clients construct a strict JSON spec
validated by these Pydantic models. The web UI renders the spec interactively,
while the MCP server renders the exact same spec to a high-DPI PNG.
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

VisualKind = Literal[
    "bar",
    "horizontal_bar",
    "stacked_bar",
    "line",
    "area",
    "pie",
    "donut",
    "scatter",
    "table",
    "kpi",
]

TableAlign = Literal["left", "right", "center"]
TableFormat = Literal["text", "number", "currency", "percent", "date"]
MetricTone = Literal["neutral", "positive", "negative"]

MAX_LABELS = 100
MAX_SERIES = 12
MAX_SCATTER_POINTS = 500
MAX_TABLE_COLUMNS = 20
MAX_TABLE_ROWS = 500
MAX_KPI_METRICS = 12

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_NAMED_COLORS: dict[str, str] = {
    "blue": "#446e96",
    "teal": "#2f7d6d",
    "coral": "#b3402a",
    "red": "#b3402a",
    "violet": "#5d5a8c",
    "purple": "#5d5a8c",
    "amber": "#8a6e3b",
    "gold": "#8a6e3b",
    "green": "#2e6b4f",
    "slate": "#51616f",
}

DEFAULT_PALETTE: tuple[str, ...] = (
    "#446e96",  # Retriv steel blue
    "#2f7d6d",  # Retriv teal
    "#b3402a",  # Retriv vermilion coral
    "#5d5a8c",  # Retriv muted violet
    "#8a6e3b",  # Retriv warm amber
    "#36788e",  # Deep cyan
    "#c26d4a",  # Terracotta
    "#4e6e58",  # Forest sage
    "#7b5b7a",  # Plum
    "#5a738e",  # Slate blue
    "#9c7a44",  # Ochre
    "#637381",  # Cool grey
)


class VisualValidationError(ValueError):
    """Raised when a model-supplied visual payload fails schema validation."""


def _normalize_color(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    named = _NAMED_COLORS.get(cleaned.lower())
    if named is not None:
        return named
    if _HEX_COLOR_RE.match(cleaned):
        return cleaned.lower()
    raise ValueError(
        f"Invalid color '{cleaned}'. Use a 6-digit hex code like '#446e96' or omit it."
    )


_MAX_ABS_NUMERIC = 1e15


def _check_finite(value: float | int) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Numeric values must be finite (no NaN or Infinity).")
    if abs(number) > _MAX_ABS_NUMERIC:
        raise ValueError(f"Numeric values must be within ±{_MAX_ABS_NUMERIC:g}.")
    return number


class VisualSeries(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    values: list[float | None] = Field(min_length=1, max_length=MAX_LABELS)
    color: str | None = Field(default=None, max_length=32)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Series name cannot be blank.")
        return cleaned

    @field_validator("values")
    @classmethod
    def _validate_values(cls, values: list[float | None]) -> list[float | None]:
        out: list[float | None] = []
        for item in values:
            if item is None:
                out.append(None)
            else:
                out.append(_check_finite(item))
        if all(item is None for item in out):
            raise ValueError("A series must contain at least one numeric value.")
        return out

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str | None) -> str | None:
        return _normalize_color(value)


class ScatterPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float
    y: float
    label: str | None = Field(default=None, max_length=80)

    @field_validator("x", "y")
    @classmethod
    def _validate_coord(cls, value: float) -> float:
        return _check_finite(value)


class ScatterSeries(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    points: list[ScatterPoint] = Field(min_length=1, max_length=MAX_SCATTER_POINTS)
    color: str | None = Field(default=None, max_length=32)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Scatter series name cannot be blank.")
        return cleaned

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str | None) -> str | None:
        return _normalize_color(value)


class TableColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    align: TableAlign = "left"
    format: TableFormat = "text"

    @field_validator("label")
    @classmethod
    def _strip_label(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Column label cannot be blank.")
        return cleaned


class KpiMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=60)
    delta: str | None = Field(default=None, max_length=40)
    tone: MetricTone = "neutral"
    note: str | None = Field(default=None, max_length=120)

    @field_validator("label", "value")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Metric label and value cannot be blank.")
        return cleaned


TableCell = str | int | float | bool | None


class VisualSpec(BaseModel):
    """Canonical validated spec shared across Agent UI, DB persistence, and MCP."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=40)
    kind: VisualKind
    title: str = Field(min_length=1, max_length=160)
    subtitle: str | None = Field(default=None, max_length=240)
    x_label: str | None = Field(default=None, max_length=80)
    y_label: str | None = Field(default=None, max_length=80)
    unit: str | None = Field(default=None, max_length=32)
    labels: list[str] = Field(default_factory=list, max_length=MAX_LABELS)
    series: list[VisualSeries] = Field(default_factory=list, max_length=MAX_SERIES)
    scatter_series: list[ScatterSeries] = Field(default_factory=list, max_length=MAX_SERIES)
    columns: list[TableColumn] = Field(default_factory=list, max_length=MAX_TABLE_COLUMNS)
    rows: list[list[TableCell]] = Field(default_factory=list, max_length=MAX_TABLE_ROWS)
    metrics: list[KpiMetric] = Field(default_factory=list, max_length=MAX_KPI_METRICS)
    citations: list[int] = Field(default_factory=list, max_length=50)
    footnote: str | None = Field(default=None, max_length=240)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Title cannot be blank.")
        return cleaned

    @field_validator("labels")
    @classmethod
    def _clean_labels(cls, labels: list[str]) -> list[str]:
        return [" ".join(str(label).split())[:100] for label in labels]

    @field_validator("citations")
    @classmethod
    def _clean_citations(cls, citations: list[int]) -> list[int]:
        deduped: list[int] = []
        seen: set[int] = set()
        for idx in citations:
            if idx > 0 and idx not in seen:
                seen.add(idx)
                deduped.append(idx)
        return deduped

    @field_validator("rows")
    @classmethod
    def _clean_rows(cls, rows: list[list[TableCell]]) -> list[list[TableCell]]:
        cleaned_rows: list[list[TableCell]] = []
        for row in rows:
            cleaned_row: list[TableCell] = []
            for cell in row:
                if isinstance(cell, float) and not math.isfinite(cell):
                    raise ValueError("Table cells cannot contain NaN or Infinity.")
                if isinstance(cell, str):
                    cleaned_row.append(cell[:400])
                else:
                    cleaned_row.append(cell)
            cleaned_rows.append(cleaned_row)
        return cleaned_rows

    @model_validator(mode="after")
    def _validate_kind_requirements(self) -> VisualSpec:
        categorical_kinds = {
            "bar",
            "horizontal_bar",
            "stacked_bar",
            "line",
            "area",
            "pie",
            "donut",
        }
        if self.kind in categorical_kinds:
            if not self.labels:
                raise ValueError(f"'{self.kind}' charts require non-empty 'labels'.")
            if not self.series:
                raise ValueError(f"'{self.kind}' charts require at least one entry in 'series'.")
            expected = len(self.labels)
            for s in self.series:
                if len(s.values) != expected:
                    raise ValueError(
                        f"Series '{s.name}' has {len(s.values)} values, "
                        f"but 'labels' has {expected} entries."
                    )
            if self.kind in ("pie", "donut"):
                if len(self.series) != 1:
                    raise ValueError(f"'{self.kind}' charts require exactly one series.")
                nums = [v for v in self.series[0].values if v is not None]
                if any(v < 0 for v in nums):
                    raise ValueError(f"'{self.kind}' charts cannot contain negative values.")
                if sum(nums) <= 0:
                    raise ValueError(
                        f"'{self.kind}' charts require a positive sum of slice values."
                    )
            if self.kind == "stacked_bar":
                for s in self.series:
                    if any(v is not None and v < 0 for v in s.values):
                        raise ValueError(
                            "'stacked_bar' charts require non-negative values; "
                            "use 'bar' (grouped) when comparing positive and negative values."
                        )
        elif self.kind == "scatter":
            if not self.scatter_series:
                raise ValueError("'scatter' charts require at least one entry in 'scatter_series'.")
            total_points = sum(len(s.points) for s in self.scatter_series)
            if total_points > MAX_SCATTER_POINTS:
                raise ValueError(
                    f"Scatter plot has {total_points} points; maximum is {MAX_SCATTER_POINTS}."
                )
        elif self.kind == "table":
            if not self.columns:
                raise ValueError("'table' visuals require non-empty 'columns'.")
            if not self.rows:
                raise ValueError("'table' visuals require at least one row in 'rows'.")
            col_count = len(self.columns)
            for row_idx, row in enumerate(self.rows):
                if len(row) != col_count:
                    raise ValueError(
                        f"Table row {row_idx + 1} has {len(row)} cells, "
                        f"but 'columns' defines {col_count} columns."
                    )
        elif self.kind == "kpi" and not self.metrics:
            raise ValueError("'kpi' visuals require at least one entry in 'metrics'.")
        return self

    def series_color(self, index: int, explicit: str | None = None) -> str:
        if explicit:
            return explicit
        return DEFAULT_PALETTE[index % len(DEFAULT_PALETTE)]


def _coerce_table_columns(raw_columns: Any) -> Any:
    """Accept either string column names or full TableColumn dicts for ergonomic LLM calls."""
    if not isinstance(raw_columns, list):
        return raw_columns
    coerced: list[Any] = []
    for col in raw_columns:
        if isinstance(col, str):
            coerced.append({"label": col})
        else:
            coerced.append(col)
    return coerced


def validate_visual_spec(raw: dict[str, Any], *, visual_id: str | None = None) -> VisualSpec:
    """Parse and validate a raw visual dict into a canonical ``VisualSpec``."""
    if not isinstance(raw, dict):
        raise VisualValidationError("Visual specification must be a JSON object.")
    payload = dict(raw)
    if "columns" in payload:
        payload["columns"] = _coerce_table_columns(payload["columns"])
    if visual_id is not None and not payload.get("id"):
        payload["id"] = visual_id
    try:
        return VisualSpec.model_validate(payload)
    except ValidationError as exc:
        messages = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(part) for part in err.get("loc", ()))
            msg = err.get("msg", "Invalid value")
            messages.append(f"{loc}: {msg}" if loc else msg)
        raise VisualValidationError("; ".join(messages)) from exc


def summarize_visual(spec: VisualSpec) -> str:
    """Compact factual summary returned to the model after creating a visual."""
    header = f"Visual created ({spec.kind}): \"{spec.title}\""
    if spec.id:
        header = f"Visual {spec.id} created ({spec.kind}): \"{spec.title}\""
    parts = [header]
    if spec.kind == "table":
        parts.append(f"Columns: {len(spec.columns)}, Rows: {len(spec.rows)}")
    elif spec.kind == "kpi":
        parts.append(
            "Metrics: "
            + ", ".join(f"{m.label}={m.value}" for m in spec.metrics[:6])
        )
    elif spec.kind == "scatter":
        total = sum(len(s.points) for s in spec.scatter_series)
        parts.append(f"Series: {len(spec.scatter_series)}, Points: {total}")
    else:
        series_names = ", ".join(s.name for s in spec.series)
        parts.append(
            f"Categories: {len(spec.labels)}, Series ({len(spec.series)}): {series_names}"
        )
    if spec.unit:
        parts.append(f"Unit: {spec.unit}")
    if spec.citations:
        parts.append("Citations: " + ", ".join(f"[{c}]" for c in spec.citations))
    return "\n".join(parts)
