from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

import pymupdf
import pytest

from app.telegram.citations import (
    COMPACT_CITATION_THRESHOLD,
    DEFAULT_MAX_CITATION_BUTTONS,
    DEFAULT_MAX_DOWNLOAD_BUTTONS,
    MAX_CALLBACK_DATA_BYTES,
    CitationCallback,
    _truncate_middle,
    build_citation_keyboard,
    decode_citation_callback,
    encode_citation_callback,
    extract_pdf_regions,
    format_citation_excerpt,
    format_citation_excerpt_html,
    render_highlighted_pdf_pages,
)
from app.telegram.text import render_telegram_html

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _make_pdf(page_count: int = 3) -> bytes:
    document = pymupdf.open()
    for page_number in range(1, page_count + 1):
        page = document.new_page(width=400, height=500)
        page.insert_text((72, 72), f"Page {page_number} heading", fontsize=20)
        page.insert_text(
            (72, 120),
            "The quick brown fox jumps over the lazy dog. " * 12,
            fontsize=12,
        )
    data = document.tobytes()
    document.close()
    return data


def _source(
    index: Any,
    *,
    document_id: Any = None,
    workspace_id: Any = None,
    filename: Any = "document.pdf",
    page_numbers: Any = None,
) -> dict[str, Any]:
    return {
        "index": index,
        "document_id": document_id or uuid4(),
        "workspace_id": workspace_id or uuid4(),
        "filename": filename,
        "page_numbers": page_numbers or [],
    }


def _buttons(keyboard: dict[str, Any]) -> list[dict[str, str]]:
    return [button for row in keyboard["inline_keyboard"] for button in row]


class TestCallbackCodec:
    def test_round_trip_for_both_kinds(self) -> None:
        message_id = uuid4()
        for kind in ("cit", "doc"):
            encoded = encode_citation_callback(cast(Any, kind), message_id, 7)
            assert encoded == f"{kind}:{message_id.hex}:7"
            decoded = decode_citation_callback(encoded)
            assert decoded == CitationCallback(
                kind=cast(Any, kind), message_id=message_id, source_index=7
            )

    def test_callback_stays_within_byte_limit(self) -> None:
        encoded = encode_citation_callback("cit", uuid4(), 123456789)
        assert len(encoded.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES

    def test_rejects_non_positive_and_oversized_indices(self) -> None:
        message_id = uuid4()
        for index in (0, -1):
            with pytest.raises(ValueError):
                encode_citation_callback("cit", message_id, index)
        with pytest.raises(ValueError):
            encode_citation_callback("cit", message_id, 10**80)

    def test_rejects_unknown_kind(self) -> None:
        with pytest.raises(ValueError):
            encode_citation_callback(cast(Any, "bad"), uuid4(), 1)

    @pytest.mark.parametrize(
        "data",
        [
            "",
            "cit",
            "cit:abc:1",
            "cit:not-hex-not-hex-not-hex-not-hex1:1",
            f"bad:{uuid4().hex}:1",
            f"cit:{uuid4().hex}:0",
            f"cit:{uuid4().hex}:-2",
            f"cit:{uuid4().hex}:x",
            f"cit:{uuid4().hex}:01",
            f"cit:{uuid4().hex}:1:extra",
        ],
    )
    def test_decode_rejects_malformed_payloads(self, data: str) -> None:
        assert decode_citation_callback(data) is None


class TestCitationKeyboard:
    def test_two_citation_buttons_per_row(self) -> None:
        message_id = uuid4()
        sources = [_source(index) for index in range(1, 5)]
        keyboard = build_citation_keyboard(message_id, sources)
        assert keyboard is not None
        assert [len(row) for row in keyboard["inline_keyboard"]] == [2, 2]

    def test_caps_citation_buttons(self) -> None:
        sources = [_source(index) for index in range(1, 8)]
        keyboard = build_citation_keyboard(
            sources=sources, message_id=uuid4(), max_citation_buttons=3
        )
        assert keyboard is not None
        assert len(_buttons(keyboard)) == 3
        assert len(keyboard["inline_keyboard"]) == 2

    def test_skips_duplicate_and_invalid_indices(self) -> None:
        sources = [_source(1), _source(1), _source(0), _source("2"), _source(3)]
        keyboard = build_citation_keyboard(uuid4(), sources)
        assert keyboard is not None
        assert len(_buttons(keyboard)) == 2

    def test_labels_are_compact_and_truncated(self) -> None:
        long_name = "Microsoft annual report and financial statements 2024 final version.pdf"
        keyboard = build_citation_keyboard(
            uuid4(),
            [_source(1, filename=long_name, page_numbers=[38])],
        )
        assert keyboard is not None
        label = _buttons(keyboard)[0]["text"]
        assert len(label) <= 34
        assert "…" in label
        assert label.startswith("📄 [1] ")

    def test_label_includes_page_range_and_omits_empty_pages(self) -> None:
        keyboard = build_citation_keyboard(
            uuid4(),
            [
                _source(1, filename="Microsoft.pdf", page_numbers=[3, 4, 5]),
                _source(2, filename="Other.pdf", page_numbers=[]),
            ],
        )
        assert keyboard is not None
        labels = [button["text"] for button in _buttons(keyboard)]
        assert labels[0] == "📄 [1] Microsoft.pdf · p. 3-5"
        assert "p." not in labels[1]

    def test_download_buttons_respect_workspace_access(self) -> None:
        allowed_workspace = uuid4()
        denied_workspace = uuid4()
        shared_document = uuid4()
        sources = [
            _source(
                1,
                document_id=shared_document,
                workspace_id=allowed_workspace,
                filename="Allowed.pdf",
            ),
            _source(
                2,
                document_id=shared_document,
                workspace_id=allowed_workspace,
                filename="Allowed.pdf",
            ),
            _source(
                3,
                document_id=uuid4(),
                workspace_id=denied_workspace,
                filename="Denied.pdf",
            ),
        ]
        keyboard = build_citation_keyboard(
            uuid4(), sources, downloadable_workspace_ids={allowed_workspace}
        )
        assert keyboard is not None
        download_buttons = [
            button for button in _buttons(keyboard) if button["text"].startswith("📎")
        ]
        assert len(download_buttons) == 1
        assert download_buttons[0]["text"] == "📎 Full file: Allowed.pdf"
        decoded = decode_citation_callback(download_buttons[0]["callback_data"])
        assert decoded is not None
        assert decoded.kind == "doc"
        assert decoded.source_index == 1

    def test_caps_download_buttons(self) -> None:
        workspace = uuid4()
        sources = [_source(index, workspace_id=workspace) for index in range(1, 6)]
        keyboard = build_citation_keyboard(
            uuid4(),
            sources,
            downloadable_workspace_ids={workspace},
            max_download_buttons=2,
        )
        assert keyboard is not None
        downloads = [button for button in _buttons(keyboard) if button["text"].startswith("📎")]
        assert len(downloads) == 2

    def test_default_caps_match_constants(self) -> None:
        assert DEFAULT_MAX_CITATION_BUTTONS == 24
        assert DEFAULT_MAX_DOWNLOAD_BUTTONS == 5
        assert COMPACT_CITATION_THRESHOLD == 6

    def test_six_citations_stay_detailed_two_per_row(self) -> None:
        sources = [
            _source(index, filename="Report.pdf", page_numbers=[index]) for index in range(1, 7)
        ]
        keyboard = build_citation_keyboard(uuid4(), sources)
        assert keyboard is not None
        assert [len(row) for row in keyboard["inline_keyboard"]] == [2, 2, 2]
        assert _buttons(keyboard)[0]["text"] == "📄 [1] Report.pdf · p. 1"

    def test_more_than_six_citations_switch_to_compact_four_per_row(self) -> None:
        sources = [
            _source(1, filename="Report.pdf", page_numbers=[4]),
            _source(2, filename="Report.pdf", page_numbers=[3, 4, 5]),
            _source(3, filename="Notes.docx", page_numbers=[]),
            _source(4, filename="Report.pdf", page_numbers=[1, 3, 5, 7, 9, 11]),
            *[
                _source(index, filename="Report.pdf", page_numbers=[index])
                for index in range(5, 11)
            ],
        ]
        keyboard = build_citation_keyboard(uuid4(), sources)
        assert keyboard is not None
        assert [len(row) for row in keyboard["inline_keyboard"]] == [4, 4, 2]
        labels = [button["text"] for button in _buttons(keyboard)]
        assert labels[:4] == [
            "📄 [1] p.4",
            "📄 [2] p.3-5",
            "📄 [3]",
            "📄 [4] p.1+",
        ]
        assert labels[-1] == "📄 [10] p.10"

    def test_default_caps_include_up_to_24_citations_and_5_downloads(self) -> None:
        workspace = uuid4()
        sources = [_source(index, workspace_id=workspace) for index in range(1, 30)]
        keyboard = build_citation_keyboard(uuid4(), sources, downloadable_workspace_ids={workspace})
        assert keyboard is not None
        citation_buttons = [b for b in _buttons(keyboard) if b["text"].startswith("📄")]
        download_buttons = [b for b in _buttons(keyboard) if b["text"].startswith("📎")]
        assert len(citation_buttons) == 24
        assert len(download_buttons) == 5
        assert [len(row) for row in keyboard["inline_keyboard"]] == [
            4,
            4,
            4,
            4,
            4,
            4,
            1,
            1,
            1,
            1,
            1,
        ]

    def test_empty_or_invalid_sources_return_none(self) -> None:
        assert build_citation_keyboard(uuid4(), []) is None
        assert build_citation_keyboard(uuid4(), [_source(0), _source(-1)]) is None

    def test_every_callback_data_is_within_limit(self) -> None:
        workspace = uuid4()
        sources = [_source(index, workspace_id=workspace) for index in range(1, 10)]
        keyboard = build_citation_keyboard(uuid4(), sources, downloadable_workspace_ids={workspace})
        assert keyboard is not None
        for button in _buttons(keyboard):
            assert len(button["callback_data"].encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES
            assert decode_citation_callback(button["callback_data"]) is not None


class TestExtractPdfRegions:
    def test_groups_valid_bboxes_by_page(self) -> None:
        provenance = {
            "regions": [
                {"page_no": 2, "bbox": [10, 20, 110, 70]},
                {"page_no": 2, "bbox": (5, 6, 7, 8)},
                {"page_no": 3, "bbox": [1.5, 2.5, 3.5, 4.5]},
            ]
        }
        assert extract_pdf_regions(provenance) == {
            2: [(10.0, 20.0, 110.0, 70.0), (5.0, 6.0, 7.0, 8.0)],
            3: [(1.5, 2.5, 3.5, 4.5)],
        }

    def test_skips_anchored_entries(self) -> None:
        provenance = {
            "regions": [
                {"anchor": "heading-1", "page_no": 1, "bbox": [1, 2, 3, 4]},
                {"anchor": "   ", "page_no": 1, "bbox": [1, 2, 3, 4]},
            ]
        }
        assert extract_pdf_regions(provenance) == {1: [(1.0, 2.0, 3.0, 4.0)]}

    def test_ignores_inverted_and_malformed_boxes(self) -> None:
        provenance = {
            "regions": [
                {"page_no": 0, "bbox": [1, 2, 3, 4]},
                {"page_no": "1", "bbox": [1, 2, 3, 4]},
                {"page_no": 1, "bbox": [4, 2, 1, 4]},
                {"page_no": 1, "bbox": [1, 4, 3, 2]},
                {"page_no": 1, "bbox": [1, 2, 3]},
                {"page_no": 1, "bbox": [1, 2, 3, "4"]},
                {"page_no": 1, "bbox": [1, 2, 3, float("inf")]},
            ]
        }
        assert extract_pdf_regions(provenance) == {}

    def test_handles_missing_or_invalid_provenance(self) -> None:
        assert extract_pdf_regions(None) == {}
        assert extract_pdf_regions({}) == {}
        assert extract_pdf_regions({"regions": "nope"}) == {}
        assert extract_pdf_regions({"regions": [None, "bad"]}) == {}


class TestRenderHighlightedPages:
    def test_renders_png_with_signature(self) -> None:
        pages = render_highlighted_pdf_pages(_make_pdf(), page_numbers=[1])
        assert len(pages) == 1
        assert pages[0].page_number == 1
        assert pages[0].png.startswith(_PNG_SIGNATURE)

    def test_highlight_scales_normalized_bbox_to_page_coordinates(self) -> None:
        pdf = _make_pdf()
        plain = render_highlighted_pdf_pages(pdf, page_numbers=[1])
        # Normalized (0..1) region covering the center band of the 400x500 page.
        highlighted = render_highlighted_pdf_pages(
            pdf,
            page_numbers=[1],
            regions_by_page={1: [(0.2, 0.4, 0.8, 0.6)]},
        )
        assert len(plain) == 1
        assert len(highlighted) == 1
        assert plain[0].png != highlighted[0].png

        plain_pix = pymupdf.Pixmap(plain[0].png)
        hi_pix = pymupdf.Pixmap(highlighted[0].png)
        # Center pixel (50%, 50%) is inside the scaled region and tinted yellow.
        cx, cy = hi_pix.width // 2, hi_pix.height // 2
        assert hi_pix.pixel(cx, cy) != plain_pix.pixel(cx, cy)
        r, g, b = hi_pix.pixel(cx, cy)[:3]
        assert r > b + 40 and g > b + 20
        # Top-left corner (1%, 1%) is outside the highlight and remains untouched.
        assert hi_pix.pixel(4, 4) == plain_pix.pixel(4, 4)

    def test_prefers_region_pages_and_caps_output(self) -> None:
        pages = render_highlighted_pdf_pages(
            _make_pdf(5),
            page_numbers=[5],
            regions_by_page={1: [(0.1, 0.1, 0.5, 0.3)], 2: [(0.1, 0.1, 0.5, 0.3)]},
            max_pages=1,
        )
        assert [page.page_number for page in pages] == [1]

    def test_falls_back_to_page_numbers_when_regions_empty(self) -> None:
        pdf = _make_pdf()
        regions: dict[int, list[tuple[float, float, float, float]]] | None
        for regions in (None, {}):
            pages = render_highlighted_pdf_pages(pdf, page_numbers=[2], regions_by_page=regions)
            assert [page.page_number for page in pages] == [2]

    def test_downsamples_when_png_is_too_large(self) -> None:
        pdf = _make_pdf(1)
        document = pymupdf.open(stream=pdf, filetype="pdf")
        try:
            page = document.load_page(0)
            size_at_two = len(
                page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), alpha=False).tobytes("png")
            )
            width_at_two = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), alpha=False).width
        finally:
            document.close()
        assert size_at_two > 0
        pages = render_highlighted_pdf_pages(
            pdf,
            page_numbers=[1],
            regions_by_page={1: [(0.15, 0.08, 0.8, 0.2)]},
            max_png_bytes=size_at_two - 1,
        )
        assert len(pages) == 1
        assert len(pages[0].png) <= size_at_two - 1
        rendered_width = pymupdf.Pixmap(pages[0].png).width
        assert rendered_width < width_at_two

    def test_caps_pixel_dimensions_for_oversized_pdf_page(self) -> None:
        doc = pymupdf.open()
        try:
            doc.new_page(width=10_000, height=10_000)
            huge_pdf = doc.tobytes()
        finally:
            doc.close()
        pages = render_highlighted_pdf_pages(huge_pdf, page_numbers=[1])
        assert len(pages) == 1
        pix = pymupdf.Pixmap(pages[0].png)
        assert max(pix.width, pix.height) <= 4096
        assert pix.width * pix.height <= 16_000_000

    def test_skips_page_when_every_scale_is_too_large(self) -> None:
        pages = render_highlighted_pdf_pages(_make_pdf(1), page_numbers=[1], max_png_bytes=10)
        assert pages == []

    def test_invalid_pdf_bytes_return_empty(self) -> None:
        assert render_highlighted_pdf_pages(b"not a pdf", page_numbers=[1]) == []
        assert render_highlighted_pdf_pages(b"", page_numbers=[1]) == []

    def test_ignores_out_of_range_pages(self) -> None:
        pages = render_highlighted_pdf_pages(
            _make_pdf(2), page_numbers=[0, 9], regions_by_page={3: [(1, 1, 20, 20)]}
        )
        assert pages == []

    def test_bboxes_are_clamped_to_the_page(self) -> None:
        pages = render_highlighted_pdf_pages(
            _make_pdf(1),
            page_numbers=[1],
            regions_by_page={1: [(-100, -100, 5000, 5000)]},
        )
        assert len(pages) == 1
        assert pages[0].png.startswith(_PNG_SIGNATURE)


class TestFormatCitationExcerpt:
    def test_header_with_pages_and_section_path(self) -> None:
        excerpt = format_citation_excerpt(
            index=1,
            filename="Microsoft.pdf",
            text="Excerpt body",
            page_numbers=[3, 4, 5],
            section_path=["Chapter 1", "Intro"],
        )
        assert excerpt.startswith("**[1] Microsoft.pdf** · p. 3-5 · Chapter 1 > Intro")
        assert "> Excerpt body" in excerpt

    def test_quotes_each_line(self) -> None:
        excerpt = format_citation_excerpt(
            index=2, filename="doc.txt", text="first line\nsecond line"
        )
        assert "> first line" in excerpt
        assert "> second line" in excerpt

    def test_truncates_to_max_chars_with_ellipsis(self) -> None:
        excerpt = format_citation_excerpt(index=1, filename="doc.txt", text="x" * 500, max_chars=10)
        quoted = excerpt.splitlines()[-1]
        assert quoted == "> " + "x" * 9 + "…"

    def test_empty_text_returns_header_only(self) -> None:
        excerpt = format_citation_excerpt(index=1, filename="doc.txt", text="   ")
        assert excerpt == "**[1] doc.txt**"

    def test_renders_as_telegram_html_blockquote(self) -> None:
        excerpt = format_citation_excerpt(
            index=1,
            filename="Microsoft.pdf",
            text="Revenue grew 12%.",
            page_numbers=[38],
        )
        html = render_telegram_html(excerpt)
        assert "<b>[1] Microsoft.pdf</b>" in html
        assert "<blockquote>Revenue grew 12%.</blockquote>" in html

    def test_html_excerpt_escapes_markdown_links_and_crossing_tags(self) -> None:
        html = format_citation_excerpt_html(
            index=1,
            filename="[click](https://evil.example).pdf",
            text="**a _b** c_ [link](https://evil.example) <script>",
            page_numbers=[True, 3],
            section_path=["[sec](https://evil.example)"],
        )
        assert "<a " not in html
        assert "<b>[1] [click](https://evil.example).pdf</b>" in html
        assert "· p. 3 ·" in html
        assert "&lt;script&gt;" in html
        assert (
            "<blockquote>**a _b** c_ [link](https://evil.example) &lt;script&gt;</blockquote>"
            in html
        )

    def test_edge_case_guards_bool_truncate_and_huge_index(self) -> None:
        assert (
            build_citation_keyboard(
                uuid4(),
                [{"index": True, "filename": "x.pdf", "document_id": str(uuid4())}],
            )
            is None
        )
        assert (
            extract_pdf_regions({"regions": [{"page_no": True, "bbox": [0.1, 0.2, 0.5, 0.6]}]})
            == {}
        )
        assert len(_truncate_middle("abcdefghij", 2)) <= 2
        assert decode_citation_callback(f"cit:{uuid4().hex}:{'9' * 5000}") is None
