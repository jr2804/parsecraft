"""Deterministic Markdown projection of the canonical IR.

The renderer is in-house and dependency-free: its byte output *is* the
contract consumers diff and test against. Every block appears exactly once —
no silent dropping. Rules: ``AGENTS.md`` next to this file.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from parsecraft.ir.assets import is_inline
from parsecraft.ir.models import ChunkKind, DocumentResult, PageResult, StructuredChunk

#: Fallback heading level when a heading chunk carries no ``heading_level``.
DEFAULT_HEADING_LEVEL = 2

_LEVEL_KEY = "heading_level"
_LANGUAGE_KEY = "language"


def _heading(chunk: StructuredChunk) -> str:
    raw = chunk.metadata.get(_LEVEL_KEY)
    level = DEFAULT_HEADING_LEVEL
    if raw is not None and raw.isdigit() and 1 <= int(raw) <= 6:
        level = int(raw)
    return f"{'#' * level} {chunk.content}"


def _code(chunk: StructuredChunk) -> str:
    language = chunk.metadata.get(_LANGUAGE_KEY, "")
    return f"```{language}\n{chunk.content}\n```"


def _formula(chunk: StructuredChunk) -> str:
    return f"$$\n{chunk.content}\n$$"


def _quote(chunk: StructuredChunk) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in chunk.content.splitlines())


def _header(chunk: StructuredChunk) -> str:
    return _comment("header", chunk.content)


def _footer(chunk: StructuredChunk) -> str:
    return _comment("footer", chunk.content)


def _comment(label: str, content: str) -> str:
    # Keep block content from terminating the HTML comment early.
    safe = content.replace("-->", "-- >")
    return f"<!-- {label}: {safe} -->"


_BY_KIND: dict[ChunkKind, Callable[[StructuredChunk], str]] = {
    ChunkKind.HEADING: _heading,
    ChunkKind.CODE: _code,
    ChunkKind.FORMULA: _formula,
    ChunkKind.QUOTE: _quote,
    ChunkKind.HEADER: _header,
    ChunkKind.FOOTER: _footer,
}


def to_markdown(result: DocumentResult) -> str:
    """Project a full document to deterministic Markdown (trailing newline)."""
    if not result.pages:
        return ""
    return "\n\n".join(render_page(page) for page in result.pages) + "\n"


def render_page(page: PageResult) -> str:
    """Render one page: marker comment, then every block in reading order."""
    assets = _asset_uris(page)
    body = _blocks_text(page.blocks, assets)
    marker = f"<!-- page {page.page_number} -->"
    return f"{marker}\n\n{body}" if body else marker


def _blocks_text(blocks: list[StructuredChunk], assets: Mapping[str, str]) -> str:
    """The page's blocks as one text, separated by a blank line.

    Consecutive LIST chunks are ONE list, so they are joined by a single
    newline: a blank line between them would make the list a "loose" one,
    which every renderer wraps its items in paragraphs.
    """
    parts: list[str] = []
    previous: StructuredChunk | None = None
    for block in blocks:
        rendered = render_block(block, assets)
        if not rendered:
            continue
        if previous is not None and _same_list(previous, block) and parts:
            parts[-1] = f"{parts[-1]}\n{rendered}"
        else:
            parts.append(rendered)
        previous = block
    return "\n\n".join(parts)


def _same_list(previous: StructuredChunk, block: StructuredChunk) -> bool:
    """Whether two chunks are items of ONE list.

    Two list chunks of the same KIND are one list — a deeper level is a
    nested item of it. Two lists of DIFFERENT kinds are not: an ordered list
    that does not start at 1 cannot interrupt the paragraph before it, so
    the two are kept apart by a blank line.
    """
    if previous.kind is not ChunkKind.LIST or block.kind is not ChunkKind.LIST:
        return False
    return previous.metadata.get("list_type") == block.metadata.get("list_type")


def render_block(chunk: StructuredChunk, assets: Mapping[str, str] | None = None) -> str:
    """Render one chunk and its descendants to Markdown, depth-first in order."""
    parts = [render_chunk(chunk, assets), *(render_block(child, assets) for child in chunk.children)]
    return "\n\n".join(part for part in parts if part)


def render_chunk(chunk: StructuredChunk, assets: Mapping[str, str] | None = None) -> str:
    """Render a chunk's own content according to its kind (no descendants)."""
    if chunk.kind is ChunkKind.FIGURE:
        return _figure(chunk, assets)
    if chunk.kind is ChunkKind.LIST:
        return _list(chunk)
    renderer = _BY_KIND.get(chunk.kind)
    if renderer is None:
        return chunk.content
    return renderer(chunk)


def _list(chunk: StructuredChunk) -> str:
    """A list item as a Markdown list item.

    The convention the IR states for a LIST chunk: ``list_type`` says the
    list's kind (``bullet`` or ``ordered``), ``item_index`` the item's
    ordinal within it, and ``level`` the nesting depth (0 = top). One chunk
    is ONE item, so the marker goes on its first line and the rest of the
    content stays as the item's continuation lines.

    A LIST chunk WITHOUT ``list_type`` renders as its own content: a backend
    that cannot tell a bullet from a numbered list must not invent one.
    """
    list_type = chunk.metadata.get("list_type")
    if list_type is None:
        return chunk.content
    marker = _list_marker(list_type, chunk.metadata.get("item_index"))
    indent = _list_indent(chunk.metadata.get("level"))
    lines = chunk.content.split("\n")
    rendered = [f"{indent}{marker}{lines[0]}"]
    rendered.extend(f"{indent}{line}" if line else "" for line in lines[1:])
    return "\n".join(rendered)


def _list_marker(list_type: str, item_index: str | None) -> str:
    """The marker of one list item: a dash, or the item's ordinal."""
    if list_type != "ordered":
        return "- "
    if item_index is not None and item_index.isdigit():
        return f"{int(item_index) + 1}. "
    # CommonMark numbers an ordered list from the first marker, so "1." is
    # the honest rendering of an item whose ordinal is unknown.
    return "1. "


def _list_indent(level: str | None) -> str:
    """The indentation of a nested list item (two spaces per level)."""
    if level is None or not level.isdigit():
        return ""
    return "  " * int(level)


def _asset_uris(page: PageResult) -> dict[str, str]:
    """The page's assets by id, with the URI each payload lives at."""
    return {asset.id: asset.uri for asset in page.assets}


def _figure(chunk: StructuredChunk, assets: Mapping[str, str] | None) -> str:
    """A figure chunk: an image link when its asset is a file, else its text.

    An INLINED asset (a ``data:`` URI) renders as the chunk's own content —
    its alt text — because inlining megabytes of base64 into a Markdown
    document helps nobody. An asset that was written to a FILE renders as an
    image link, which is the only way the picture itself reaches a Markdown
    reader.
    """
    asset_id = chunk.metadata.get("asset_id")
    uri = assets.get(asset_id, "") if assets and asset_id else ""
    if not uri or is_inline(uri):
        return chunk.content
    return f"![{_alt_text(chunk.content)}]({_destination(uri)})"


def _alt_text(content: str) -> str:
    """The alt text of an image link: one line, with the brackets escaped."""
    return " ".join(content.split()).replace("[", "\\[").replace("]", "\\]")


def _destination(uri: str) -> str:
    """A Markdown link destination: angle-bracketed when it needs to be."""
    if any(character in uri for character in " ()<>"):
        return f"<{uri}>"
    return uri
