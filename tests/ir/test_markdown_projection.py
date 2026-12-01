"""Deterministic Markdown projection — every kind, no silent drops."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from parsecraft.ir import (
    AssetKind,
    ChunkKind,
    DocumentMetadata,
    DocumentResult,
    ExtractedAsset,
    PageResult,
    StructuredChunk,
    to_markdown,
)
from parsecraft.ir.markdown import render_block

_SHA = "b" * 64


@pytest.mark.parametrize(
    ("kind", "content", "metadata", "expected"),
    [
        (ChunkKind.PARAGRAPH, "plain text", {}, "plain text"),
        (ChunkKind.LIST, "- one\n- two", {}, "- one\n- two"),
        (ChunkKind.TABLE, "| a | b |\n| - | - |", {}, "| a | b |\n| - | - |"),
        (ChunkKind.FIGURE, "diagram", {}, "diagram"),
        (ChunkKind.CAPTION, "figure 1: a diagram", {}, "figure 1: a diagram"),
        (ChunkKind.UNKNOWN, "mystery", {}, "mystery"),
        (ChunkKind.HEADING, "Title", {"heading_level": "1"}, "# Title"),
        (ChunkKind.HEADING, "Title", {"heading_level": "2"}, "## Title"),
        (ChunkKind.HEADING, "Title", {}, "## Title"),
        (ChunkKind.HEADING, "Title", {"heading_level": "9"}, "## Title"),
        (ChunkKind.HEADING, "Title", {"heading_level": "0"}, "## Title"),
        (ChunkKind.HEADING, "Title", {"heading_level": "x"}, "## Title"),
        (ChunkKind.CODE, "print(1)", {}, "```\nprint(1)\n```"),
        (ChunkKind.CODE, "print(1)", {"language": "python"}, "```python\nprint(1)\n```"),
        (ChunkKind.FORMULA, "E = mc^2", {}, "$$\nE = mc^2\n$$"),
        (ChunkKind.QUOTE, "line one\nline two", {}, "> line one\n> line two"),
        (ChunkKind.QUOTE, "a\n\nb", {}, "> a\n>\n> b"),
        (ChunkKind.HEADER, "ACME Corp", {}, "<!-- header: ACME Corp -->"),
        (ChunkKind.FOOTER, "page footer", {}, "<!-- footer: page footer -->"),
    ],
)
def test_every_chunk_kind_renders_deterministically(
    kind: ChunkKind,
    content: str,
    metadata: dict[str, str],
    expected: str,
) -> None:
    assert render_block(_chunk(kind, content, **metadata)) == expected


def test_a_list_chunk_renders_as_a_markdown_list() -> None:
    """The shared LIST convention: the marker comes from the metadata."""
    page = _document(_chunk(ChunkKind.LIST, "one", list_type="bullet"))
    assert to_markdown(page).strip().endswith("- one")


def test_an_ordered_list_renders_its_ordinal() -> None:
    """The item's ordinal is the metadata the projection renders."""
    page = _document(*_list_items("first", "second", list_type="ordered"))
    assert "1. first\n2. second" in to_markdown(page)


def test_a_nested_list_item_is_indented() -> None:
    """The nesting depth is the metadata the projection renders."""
    page = _document(
        _chunk(ChunkKind.LIST, "parent", list_type="ordered", item_index="0", level="0"),
        StructuredChunk(
            id="c-LIST-child",
            kind=ChunkKind.LIST,
            content="child",
            page_number=1,
            reading_order=1,
            metadata={"list_type": "ordered", "item_index": "0", "level": "1"},
        ),
    )
    assert "1. parent\n  1. child" in to_markdown(page)


def test_consecutive_items_of_one_list_are_joined_tightly() -> None:
    """A blank line between the items would make the list a loose one."""
    page = _document(*_list_items("one", "two", list_type="bullet"))
    assert "- one\n- two" in to_markdown(page)


def test_two_lists_of_different_kinds_are_kept_apart() -> None:
    """An ordered list that does not start at 1 cannot interrupt a paragraph."""
    page = _document(
        _chunk(ChunkKind.LIST, "one", list_type="bullet", item_index="0"),
        StructuredChunk(
            id="c-LIST-two",
            kind=ChunkKind.LIST,
            content="two",
            page_number=1,
            reading_order=1,
            metadata={"list_type": "ordered", "item_index": "0"},
        ),
    )
    assert "- one\n\n1. two" in to_markdown(page)


def test_a_list_without_a_type_renders_as_its_own_text() -> None:
    """A backend that cannot tell a bullet from a number must not invent one."""
    assert render_block(_chunk(ChunkKind.LIST, "one")) == "one"


def test_an_ordered_list_without_an_ordinal_starts_at_one() -> None:
    """CommonMark numbers an ordered list from its first marker."""
    page = _document(_chunk(ChunkKind.LIST, "one", list_type="ordered"))
    assert "1. one" in to_markdown(page)


def test_an_unknown_level_leaves_the_item_unindented() -> None:
    """A level that is not a number is no level."""
    page = _document(_chunk(ChunkKind.LIST, "one", list_type="bullet", level="x"))
    assert "- one" in to_markdown(page)


def test_header_footer_cannot_break_out_of_comment() -> None:
    rendered = render_block(_chunk(ChunkKind.HEADER, "evil --> drop"))
    assert rendered == "<!-- header: evil -- > drop -->"
    assert rendered.count("-->") == 1


def test_a_figure_with_an_inline_asset_renders_its_text() -> None:
    """An inlined payload is not inlined into the Markdown — its text is."""
    page = PageResult(page_number=1, blocks=[_chunk(ChunkKind.FIGURE, "a diagram", asset_id="a1")])
    page = page.model_copy(
        update={
            "assets": [
                ExtractedAsset(
                    id="a1",
                    kind=AssetKind.IMAGE,
                    media_type="image/png",
                    uri="data:image/png;base64,AAAA",
                )
            ]
        }
    )
    assert "a diagram" in to_markdown(DocumentResult(metadata=_metadata(page_count=1), pages=[page]))
    assert "data:image" not in to_markdown(DocumentResult(metadata=_metadata(page_count=1), pages=[page]))


def test_a_figure_with_a_file_asset_renders_an_image_link() -> None:
    """The picture itself reaches the Markdown when its asset is a file."""
    page = PageResult(page_number=1, blocks=[_chunk(ChunkKind.FIGURE, "a diagram", asset_id="a1")])
    page = page.model_copy(
        update={
            "assets": [
                ExtractedAsset(
                    id="a1",
                    kind=AssetKind.IMAGE,
                    media_type="image/png",
                    uri="assets/a1.png",
                )
            ]
        }
    )
    markdown = to_markdown(DocumentResult(metadata=_metadata(page_count=1), pages=[page]))
    assert "![a diagram](assets/a1.png)" in markdown


def test_a_figure_without_an_asset_renders_its_text() -> None:
    """A dangling figure is still content — it is not a broken link."""
    assert render_block(_chunk(ChunkKind.FIGURE, "a diagram")) == "a diagram"


def test_an_image_link_escapes_its_alt_text_and_brackets_its_path() -> None:
    """Brackets in the alt text and spaces in the path stay readable."""
    page = PageResult(page_number=1, blocks=[_chunk(ChunkKind.FIGURE, "a [bracket]\nsecond line", asset_id="a1")])
    page = page.model_copy(
        update={
            "assets": [
                ExtractedAsset(
                    id="a1",
                    kind=AssetKind.IMAGE,
                    media_type="image/png",
                    uri="my assets/a1.png",
                )
            ]
        }
    )
    markdown = to_markdown(DocumentResult(metadata=_metadata(page_count=1), pages=[page]))
    assert "![a \\[bracket\\] second line](<my assets/a1.png>)" in markdown


def test_document_projection_has_page_marker_and_trailing_newline() -> None:
    doc = _document(_chunk(ChunkKind.PARAGRAPH, "body"))
    markdown = to_markdown(doc)
    assert markdown.startswith("<!-- page 1 -->\n\nbody\n")
    assert markdown.endswith("\n")


def test_empty_document_renders_empty_string() -> None:
    doc = DocumentResult(metadata=_metadata(page_count=0))
    assert to_markdown(doc) == ""


def test_page_without_blocks_renders_marker_only() -> None:
    doc = DocumentResult(metadata=_metadata(page_count=1), pages=[PageResult(page_number=1)])
    assert to_markdown(doc) == "<!-- page 1 -->\n"


def test_projection_is_deterministic_across_calls() -> None:
    doc = _document(
        _chunk(ChunkKind.HEADING, "H", heading_level="3"),
        _chunk(ChunkKind.PARAGRAPH, "p"),
    )
    assert to_markdown(doc) == to_markdown(doc)


def test_no_silent_drops_every_content_appears() -> None:
    chunks = [
        _chunk(ChunkKind.HEADING, "unique-heading-text"),
        _chunk(ChunkKind.PARAGRAPH, "unique-paragraph-text"),
        _chunk(ChunkKind.TABLE, "unique-table-text"),
        _chunk(ChunkKind.FORMULA, "unique-formula-text"),
        _chunk(ChunkKind.CODE, "unique-code-text"),
        _chunk(ChunkKind.HEADER, "unique-header-text"),
        _chunk(ChunkKind.FOOTER, "unique-footer-text"),
    ]
    markdown = to_markdown(_document(*chunks))
    for chunk in chunks:
        assert chunk.content in markdown


def test_no_silent_drops_nested_children() -> None:
    grandchild = _node("gc", "CHARLIE-GRANDCHILD")
    child = _node("child", "BRAVO-CHILD", children=[grandchild])
    sibling = _node("sibling", "DELTA-SIBLING")
    parent = _node("parent", "ALPHA-PARENT", children=[child, sibling])
    markdown = to_markdown(_document(parent))
    for content in ("ALPHA-PARENT", "BRAVO-CHILD", "CHARLIE-GRANDCHILD", "DELTA-SIBLING"):
        assert markdown.count(content) == 1, content
    # Depth-first: parent, then its subtree, in declaration order.
    order = [markdown.index(text) for text in ("ALPHA-PARENT", "BRAVO-CHILD", "CHARLIE-GRANDCHILD", "DELTA-SIBLING")]
    assert order == sorted(order)


def test_nested_children_keep_their_own_chunk_kind() -> None:
    child = _node("child", "Nested title", kind=ChunkKind.HEADING, metadata={"heading_level": "4"})
    parent = _node("parent", "container", children=[child])
    markdown = to_markdown(_document(parent))
    assert "#### Nested title" in markdown
    assert "container" in markdown


def test_empty_content_container_renders_only_children() -> None:
    first = _node("first", "FIRST-CHILD")
    second = _node("second", "SECOND-CHILD")
    container = _node("container", "", children=[first, second])
    markdown = to_markdown(_document(container))
    assert markdown.count("FIRST-CHILD") == 1
    assert markdown.count("SECOND-CHILD") == 1
    assert "\n\n\n" not in markdown  # no stray blank block for the empty container


def test_empty_leaf_block_renders_page_marker_only() -> None:
    empty = _node("empty", "")
    markdown = to_markdown(_document(empty))
    assert markdown == "<!-- page 1 -->\n"


def test_projection_is_byte_identical_for_equal_documents() -> None:
    first = _document(
        _node("a", "Alpha", kind=ChunkKind.HEADING, metadata={"heading_level": "2"}),
        _node("b", "Beta", children=[_node("b-1", "nested beta")]),
    )
    second = _document(
        _node("a", "Alpha", kind=ChunkKind.HEADING, metadata={"heading_level": "2"}),
        _node("b", "Beta", children=[_node("b-1", "nested beta")]),
    )
    assert to_markdown(first).encode() == to_markdown(second).encode()


def test_every_block_of_every_page_appears_exactly_once() -> None:
    pages = [
        PageResult(
            page_number=page_number,
            blocks=[
                _node(f"p{page_number}-a", f"page-{page_number}-block-a", page=page_number, order=0),
                _node(f"p{page_number}-b", f"page-{page_number}-block-b", page=page_number, order=1),
            ],
        )
        for page_number in (1, 2, 3)
    ]
    doc = DocumentResult(metadata=_metadata(page_count=3), pages=pages)
    markdown = to_markdown(doc)
    for page_number in (1, 2, 3):
        for label in ("a", "b"):
            assert markdown.count(f"page-{page_number}-block-{label}") == 1


def _node(
    node_id: str,
    content: str,
    *,
    kind: ChunkKind = ChunkKind.PARAGRAPH,
    metadata: dict[str, str] | None = None,
    children: list[StructuredChunk] | None = None,
    page: int = 1,
    order: int = 0,
) -> StructuredChunk:
    return StructuredChunk(
        id=node_id,
        kind=kind,
        content=content,
        page_number=page,
        reading_order=order,
        metadata={} if metadata is None else metadata,
        children=[] if children is None else children,
    )


def _chunk(kind: ChunkKind, content: str, **metadata: str) -> StructuredChunk:
    return StructuredChunk(
        id=f"c-{kind}",
        kind=kind,
        content=content,
        page_number=1,
        reading_order=0,
        metadata=metadata,
    )


def _items(kind: ChunkKind, *contents: str, **metadata: str) -> list[StructuredChunk]:
    """Several chunks of one kind, numbered so their ids stay unique."""
    return [
        StructuredChunk(
            id=f"c-{kind}-{index}",
            kind=kind,
            content=content,
            page_number=1,
            reading_order=index,
            metadata=metadata,
        )
        for index, content in enumerate(contents)
    ]


def _list_items(*contents: str, list_type: str, level: str | None = None) -> list[StructuredChunk]:
    """List items carrying the shared LIST convention, one ordinal each."""
    return [
        StructuredChunk(
            id=f"c-LIST-{index}",
            kind=ChunkKind.LIST,
            content=content,
            page_number=1,
            reading_order=index,
            metadata={
                "list_type": list_type,
                "item_index": str(index),
                **({} if level is None else {"level": level}),
            },
        )
        for index, content in enumerate(contents)
    ]


def _document(*chunks: StructuredChunk) -> DocumentResult:
    page = PageResult(page_number=1, blocks=list(chunks))
    return DocumentResult(metadata=_metadata(page_count=1), pages=[page])


def test_multipage_projection_keeps_page_order() -> None:
    doc = DocumentResult(
        metadata=_metadata(page_count=3),
        pages=[PageResult(page_number=n) for n in (1, 2, 3)],
    )
    markdown = to_markdown(doc)
    positions = [markdown.index(f"<!-- page {n} -->") for n in (1, 2, 3)]
    assert positions == sorted(positions)


def _metadata(page_count: int) -> DocumentMetadata:
    return DocumentMetadata(
        source_uri="file:///sample.pdf",
        source_hash=_SHA,
        format="pdf",
        page_count=page_count,
        produced_at=datetime(2026, 1, 1, tzinfo=UTC),
        package_version="0.0.0",
    )
