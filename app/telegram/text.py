from __future__ import annotations

import re
from typing import Any

TELEGRAM_MAX_MESSAGE_CHARS = 4096
_CODE_FENCE = "```"

_HTML_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})
_FENCE_RE = re.compile(r"^\s*```([A-Za-z0-9_+.-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_QUOTE_RE = re.compile(r"^>\s?(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_LANGUAGE_RE = re.compile(r"[A-Za-z0-9_+-]{1,32}")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BOLD_STAR_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<![\w_])__(?!\s)(.+?)(?<!\s)__(?![\w_])")
_STRIKE_RE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_ITALIC_STAR_RE = re.compile(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])")
_ITALIC_UNDER_RE = re.compile(r"(?<![\w_])_(?![\s_])(.+?)(?<![\s_])_(?![\w])")
_PLACEHOLDER_RE = re.compile("\x00(\\d+)\x00")


def escape_html(value: str) -> str:
    """Escape the three characters Telegram's HTML parser treats as markup."""
    return value.translate(_HTML_ESCAPES)


def render_telegram_html(markdown_text: str) -> str:
    """Render the Markdown subset Telegram understands into its HTML dialect.

    Telegram supports bold, italic, strikethrough, inline code, pre blocks,
    links and blockquotes -- not headings or tables. This keeps the supported
    constructs, escapes everything else, and leaves unsupported syntax as
    literal text instead of producing markup the Bot API would reject.
    """
    lines = markdown_text.split("\n")
    out: list[str] = []
    fence: list[str] | None = None
    fence_language = ""
    for line in lines:
        match = _FENCE_RE.match(line)
        if fence is None:
            if match is not None:
                fence = []
                fence_language = match.group(1)
                continue
            out.append(_render_line(line))
            continue
        if match is not None:
            out.append(_render_pre("\n".join(fence), fence_language))
            fence = None
            fence_language = ""
        else:
            fence.append(line)
    if fence is not None:
        out.append(_render_pre("\n".join(fence), fence_language))
    return "\n".join(out)


def _render_pre(code: str, language: str) -> str:
    escaped = escape_html(code)
    if language and _LANGUAGE_RE.fullmatch(language):
        return f'<pre><code class="language-{language}">{escaped}</code></pre>'
    return f"<pre>{escaped}</pre>"


def _render_line(line: str) -> str:
    heading = _HEADING_RE.match(line)
    if heading is not None:
        return f"<b>{_render_inline(heading.group(2))}</b>"
    quote = _QUOTE_RE.match(line)
    if quote is not None:
        return f"<blockquote>{_render_inline(quote.group(1))}</blockquote>"
    bullet = _BULLET_RE.match(line)
    if bullet is not None:
        return f"{bullet.group(1)}• {_render_inline(bullet.group(2))}"
    return _render_inline(line)


def _render_inline(text: str) -> str:
    stashed: list[str] = []

    def keep(html: str) -> str:
        stashed.append(html)
        return f"\x00{len(stashed) - 1}\x00"

    def stash_code(match: re.Match[str]) -> str:
        return keep(f"<code>{escape_html(match.group(1))}</code>")

    def stash_link(match: re.Match[str]) -> str:
        label = escape_html(match.group(1))
        url = match.group(2).replace('"', "%22")
        return keep(f'<a href="{url}">{label}</a>')

    # Code spans and links are stashed first so their contents are never
    # reinterpreted as emphasis; everything else runs on escaped text.
    text = _INLINE_CODE_RE.sub(stash_code, text)
    text = _LINK_RE.sub(stash_link, text)
    text = escape_html(text)
    text = _BOLD_STAR_RE.sub(r"<b>\1</b>", text)
    text = _BOLD_UNDER_RE.sub(r"<b>\1</b>", text)
    text = _STRIKE_RE.sub(r"<s>\1</s>", text)
    text = _ITALIC_STAR_RE.sub(r"<i>\1</i>", text)
    text = _ITALIC_UNDER_RE.sub(r"<i>\1</i>", text)
    return _PLACEHOLDER_RE.sub(lambda match: stashed[int(match.group(1))], text)


def utf16_units(value: str) -> int:
    """Count what Telegram counts: UTF-16 code units, not Python characters."""
    return sum(2 if ord(character) > 0xFFFF else 1 for character in value)


def _max_prefix_index(value: str, limit: int) -> int:
    units = 0
    for index, character in enumerate(value):
        width = 2 if ord(character) > 0xFFFF else 1
        if units + width > limit:
            return index
        units += width
    return len(value)


def split_message(text: str, limit: int = TELEGRAM_MAX_MESSAGE_CHARS) -> list[str]:
    """Split one answer into Telegram-sized messages without dropping text.

    Telegram caps a message at 4096 UTF-16 code units, so an answer full of
    emoji can exceed the limit sooner than ``len`` suggests. Splits prefer
    paragraph breaks, then newlines, then spaces. A split that would land
    inside a Markdown code fence closes the fence at the end of one part and
    reopens it at the start of the next, so both parts render as code.
    """
    if limit < 16:
        raise ValueError("limit must be at least 16 UTF-16 code units")
    if not text:
        return [""]
    if utf16_units(text) <= limit:
        return [text]

    parts: list[str] = []
    remaining = text
    while utf16_units(remaining) > limit:
        window_end = _max_prefix_index(remaining, limit)
        window = remaining[:window_end]
        split = _preferred_split(window)
        prefix = remaining[:split]
        if prefix.count(_CODE_FENCE) % 2 == 1:
            opening = prefix.rfind(_CODE_FENCE)
            if opening >= window_end // 2:
                split = opening
            else:
                close = "\n" + _CODE_FENCE
                budget = limit - utf16_units(close)
                if utf16_units(prefix) > budget:
                    budget_end = _max_prefix_index(remaining, budget)
                    split = _preferred_split(remaining[:budget_end])
                chunk = remaining[:split].rstrip("\n") + close
                parts.append(chunk)
                remaining = _CODE_FENCE + "\n" + remaining[split:].lstrip("\n")
                continue
        parts.append(remaining[:split])
        remaining = remaining[split:]
    parts.append(remaining)
    return parts


def _preferred_split(window: str) -> int:
    for separator in ("\n\n", "\n", " "):
        index = window.rfind(separator)
        if index >= len(window) // 2:
            return index + len(separator)
    return len(window)


def format_page_numbers(pages: list[Any]) -> str:
    """Compress page numbers into ranges: [3, 4, 5, 7] -> ``p. 3-5, 7``."""
    unique = sorted(
        {
            page
            for page in pages
            if isinstance(page, int) and not isinstance(page, bool) and page > 0
        }
    )
    if not unique:
        return ""
    ranges: list[str] = []
    start = previous = unique[0]
    for page in unique[1:]:
        if page == previous + 1:
            previous = page
            continue
        ranges.append(f"{start}" if start == previous else f"{start}-{previous}")
        start = previous = page
    ranges.append(f"{start}" if start == previous else f"{start}-{previous}")
    return "p. " + ", ".join(ranges)


def format_sources_footer(sources: list[dict[str, Any]]) -> str:
    """A compact reference list keyed by the same ``[n]`` labels the answer uses."""
    lines: list[str] = []
    for source in sources:
        index = source.get("index")
        if not isinstance(index, int):
            continue
        parts = [f"[{index}] {source.get('filename') or 'document'}"]
        pages = format_page_numbers(source.get("page_numbers") or [])
        if pages:
            parts.append(pages)
        section_path = source.get("section_path") or []
        if isinstance(section_path, list) and section_path:
            parts.append(" > ".join(str(section) for section in section_path))
        lines.append(" · ".join(parts))
    if not lines:
        return ""
    return "Sources:\n" + "\n".join(lines)
