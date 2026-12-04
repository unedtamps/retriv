"""What on this page is a figure, answered by a layout model.

PP-DocLayout is trained for this exact question, and answers it once: what
kind of region is each part of the page, and where is it. `image` and `chart`
are the figures. `table`, `header`, `footer`, `figure_title` and the rest come
back too, which is how a table stops being mistaken for a figure at all.

It runs on the render alone -- no OCR -- so a page's layout costs about a
third of a second against the four its words cost.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import pymupdf

FIGURE_KINDS = frozenset({"image", "chart"})
"""The classes worth a vision call. A table's cells are already text; a seal
or a header image says nothing a question would ask about."""

LAYOUT_DPI = 150
"""The resolution the layout model reads a page at."""

DEFAULT_MIN_SCORE = 0.5


class LayoutUnavailable(Exception):
    """The layout model could not be loaded."""


@dataclass(frozen=True)
class LayoutRegion:
    """One region of a page: what it is, how sure, and where -- in page points."""

    kind: str
    score: float
    x0: float
    y0: float
    x1: float
    y1: float


class FigureFinder(Protocol):
    """Whatever answers "where are the figures on this page"."""

    def find(self, pixmap: pymupdf.Pixmap, *, dpi: float) -> list[LayoutRegion]: ...


def pixmap_to_bgr(pixmap: pymupdf.Pixmap) -> Any:
    """Convert a PyMuPDF pixmap directly to an OpenCV-order BGR ndarray.

    RapidOCR and RapidLayout both accept BGR numpy arrays directly, skipping
    full-page PNG compression and PIL decompression on every scanned page.
    Test doubles that only expose ``tobytes("png")`` fall back to PNG bytes.
    """
    samples = getattr(pixmap, "samples", None)
    if samples is None:
        return pixmap.tobytes("png")
    import numpy as np

    if getattr(pixmap, "alpha", 0) or getattr(pixmap, "n", 0) != 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
        samples = pixmap.samples
    rgb = np.frombuffer(samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, 3
    )
    try:
        import cv2

        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    except ImportError:  # pragma: no cover - cv2 ships with rapidocr/rapid-layout
        return np.ascontiguousarray(rgb[:, :, ::-1])


def downscale_bgr(bgr: Any, *, source_dpi: float, target_dpi: float) -> Any:
    """Downscale an in-memory BGR page image to ``target_dpi`` without re-rasterizing."""
    if not hasattr(bgr, "shape") or source_dpi <= 0 or target_dpi <= 0:
        return bgr
    if abs(source_dpi - target_dpi) < 1e-6:
        return bgr
    scale = target_dpi / source_dpi
    height, width = bgr.shape[:2]
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    import cv2

    return cv2.resize(bgr, (new_width, new_height), interpolation=cv2.INTER_AREA)


@dataclass(frozen=True)
class LayoutFigureFinder:
    """The layout model, as the extractor uses it."""

    model_path: str | None = None
    min_score: float = DEFAULT_MIN_SCORE

    def find(self, pixmap: pymupdf.Pixmap, *, dpi: float) -> list[LayoutRegion]:
        """The figures on one rendered page, in reading order."""
        return self.find_bgr(pixmap_to_bgr(pixmap), dpi=dpi)

    def find_bgr(self, image: Any, *, dpi: float) -> list[LayoutRegion]:
        """The figures on one already-converted BGR image (or PNG bytes)."""
        engine = _engine(self.model_path)
        result = engine(image)
        scale = 72.0 / dpi
        figures: list[LayoutRegion] = []
        for box, score, kind in zip(
            result.boxes, result.scores, result.class_names, strict=True
        ):
            if kind not in FIGURE_KINDS or float(score) < self.min_score:
                continue
            figures.append(
                LayoutRegion(
                    kind=str(kind),
                    score=float(score),
                    x0=float(box[0]) * scale,
                    y0=float(box[1]) * scale,
                    x1=float(box[2]) * scale,
                    y1=float(box[3]) * scale,
                )
            )
        figures.sort(key=lambda region: (round(region.y0, 1), round(region.x0, 1)))
        return figures


_ENGINE: Any = None
_ENGINE_KEY: str | None = None


def _engine(model_path: str | None) -> Any:
    """The model, loaded once per process and shared by every page.

    ``model_path`` points at an ONNX file; left empty, the package resolves
    and downloads its own copy the first time a page is read, the way the OCR
    models already arrive.
    """
    global _ENGINE, _ENGINE_KEY
    if _ENGINE is not None and model_path == _ENGINE_KEY:
        return _ENGINE
    try:
        from rapid_layout import ModelType, RapidLayout

        options: dict[str, Any] = {"model_type": ModelType.PP_DOC_LAYOUTV3}
        if model_path:
            options["model_dir_or_path"] = model_path
        _ENGINE = RapidLayout(**options)
    except Exception as exc:  # pragma: no cover - depends on the installed model
        raise LayoutUnavailable(
            f"The layout model could not be loaded ({exc}). It is baked into the "
            "worker image at build time; a worker without it cannot read a "
            "scanned page's figures."
        ) from exc
    _ENGINE_KEY = model_path
    return _ENGINE
