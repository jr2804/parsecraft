"""Offline tests for the ``word`` backend (the office engine stubbed).

The engine is an EXTRA (``parsecraft[word]``), so the canonical light env has
no ``undoc`` at all: every test here installs a fake engine module and forces
a fresh heavy-impl import (the pandoc/liteparse pattern). The live tier is
``test_word_live.py``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from parsecraft.backends.errors import BackendError, DependencyUnavailableError, UnsupportedHostError
from parsecraft.backends.protocol import BackendConfig, ConversionRequest, SourceDocument
from parsecraft.backends.word.word import (
    DESCRIPTOR,
    WORD_FORMATS,
    WORD_OPTION_KEYS,
    factory,
)
from parsecraft.ir.models import ChunkKind, FailureCode, PageRange

_CONFIG = BackendConfig(name="word")

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: A one-pixel PNG — the smallest picture a real document can carry.
_ONE_PIXEL_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000c49444154789c63606060000000040001f61738550000000049454e44ae426082"
)


# ── descriptor: only verified formats ──────────────────────────────────────


def test_descriptor_declares_exactly_the_verified_formats() -> None:
    assert DESCRIPTOR.name == "word"
    assert DESCRIPTOR.version == "0.1.0"
    assert set(DESCRIPTOR.capabilities.supported_formats) == set(WORD_FORMATS)
    # The office family, in both generations — and nothing else.
    assert set(WORD_FORMATS) == {
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        _DOCX,
    }
    capabilities = DESCRIPTOR.capabilities
    assert capabilities.optional_dependency_group == "word"
    assert capabilities.convert_extra == "word"
    # A section is a page here (a slide, a worksheet, a Word section).
    assert capabilities.supports_page_ranges is True
    assert capabilities.supports_multi_page is True
    # No system binary, no model weights, no GPU: the engine reads the bytes.
    assert capabilities.required_engine is None
    assert capabilities.format_engines == {}
    assert capabilities.model_asset is None
    assert capabilities.gpu_requirement == 0.0
    assert capabilities.ocr_capable is False
    assert capabilities.accepted_options == WORD_OPTION_KEYS


def test_the_backend_is_not_a_last_resort_claim() -> None:
    """The engine reads the office formats natively — it is not a fallback."""
    assert DESCRIPTOR.capabilities.last_resort_formats == []


# ── light factory: typed boundary errors ───────────────────────────────────


def test_factory_missing_extra_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        raise ImportError("No module named 'undoc'", name="undoc")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    with pytest.raises(DependencyUnavailableError) as exc_info:
        factory(_CONFIG)
    assert "undoc" in str(exc_info.value)
    assert "word" in str(exc_info.value)


def test_factory_rejects_impl_without_create(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib, "import_module", lambda name: ModuleType("bare.impl"))
    with pytest.raises(BackendError, match="must expose create"):
        factory(_CONFIG)


def test_a_host_the_engine_cannot_run_on_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine loads its native library at import time.

    On a platform the wheel bundles no build for, the IMPORT fails — and the
    extra is installed, so the error must not send the operator to install
    what they already have.
    """

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        raise OSError("Unsupported Linux architecture: aarch64")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    with pytest.raises(UnsupportedHostError) as exc_info:
        factory(_CONFIG)
    assert "aarch64" in str(exc_info.value)
    assert "not installed" not in str(exc_info.value)


# ── analyze: cheap size proxy ──────────────────────────────────────────────


def test_analyze_reports_single_text_bearing_page(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    payload = b"PK\x03\x04office container bytes"
    analysis = backend.analyze(_source(payload))
    assert analysis.page_count == 1
    signal = analysis.signals[0]
    assert signal.has_native_text is True
    assert signal.blank is False
    assert signal.text_chars == len(payload)  # documented size proxy
    assert signal.replacement_char_ratio is None
    # The engine is not run for the analysis.
    assert undoc_stub == {}


def test_analyze_of_an_empty_source_is_blank(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    analysis = backend.analyze(_source(b""))
    assert analysis.signals[0].blank is True
    assert analysis.signals[0].has_native_text is False


# ── convert: the typed mapping ─────────────────────────────────────────────


def test_convert_maps_the_document_onto_typed_chunks(undoc_stub: dict[str, Any]) -> None:
    """One page per section; paragraphs, headings, lists, tables, images."""
    backend = factory(_CONFIG)
    result = backend.convert(_request())
    assert result.failures == []
    assert len(result.pages) == 2

    page = result.pages[0]
    assert page.page_number == 1
    kinds = [block.kind for block in page.blocks]
    # The figure stands where the paragraph that references it stands — after
    # the table, before the footer — not in a pile at the end of the page.
    assert kinds == [
        ChunkKind.HEADER,
        ChunkKind.HEADING,
        ChunkKind.PARAGRAPH,
        ChunkKind.LIST,
        ChunkKind.TABLE,
        ChunkKind.FIGURE,
        ChunkKind.FOOTER,
        ChunkKind.PARAGRAPH,
    ]
    heading = page.blocks[1]
    assert heading.content == "Title"
    assert heading.metadata["heading_level"] == "1"
    assert heading.metadata["backend"] == "word"
    assert heading.metadata["section"] == "Section 1"
    listing = page.blocks[3]
    assert listing.metadata["list_type"] == "bullet"
    assert listing.metadata["level"] == "1"
    assert page.blocks[6].content == "Page footer"
    assert page.blocks[7].metadata["role"] == "notes"
    # the second section is its own page
    assert result.pages[1].page_number == 2
    assert result.pages[1].blocks[0].content == "Second"
    assert result.pages[1].blocks[0].metadata["section"] == "Slide 2"


def test_a_list_keeps_the_convention_the_projection_renders(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's ordinal and nesting depth reach the IR.

    The shared LIST convention: ``list_type``, ``item_index`` (the ordinal
    within the list) and ``level`` (the nesting depth). The projection
    renders the marker from them, so a numbered list keeps its numbering.
    """
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "Paragraph", "runs": [{"text": "First"}], "list_info": {"list_type": "numbered", "level": 0, "number": 1}},
        {"type": "Paragraph", "runs": [{"text": "Nested"}], "list_info": {"list_type": "numbered", "level": 1, "number": 1}},
        {"type": "Paragraph", "runs": [{"text": "Second"}], "list_info": {"list_type": "numbered", "level": 0, "number": 2}},
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert [(block.metadata["list_type"], block.metadata["level"], block.metadata["item_index"]) for block in page.blocks] == [
        ("ordered", "0", "0"),
        ("ordered", "1", "0"),
        ("ordered", "0", "1"),
    ]


def test_a_table_becomes_a_grid_with_its_merge_spans(undoc_stub: dict[str, Any]) -> None:
    """The merged cell occupies its span; the merge itself survives."""
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    table = next(block for block in page.blocks if block.kind is ChunkKind.TABLE)
    assert table.rows == (
        ("Head", "", "Merged down"),
        ("A2", "", ""),
    )
    assert json.loads(table.metadata["spans"]) == [[0, 0, 2, 1], [0, 2, 1, 2]]
    # the content is the projection of those rows
    assert table.content.splitlines()[0] == "| Head |  | Merged down |"


def test_an_image_is_an_asset_and_a_figure(undoc_stub: dict[str, Any]) -> None:
    """The payload is stored once, and the figure links to it."""
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert len(page.assets) == 1
    asset = page.assets[0]
    assert asset.media_type == "image/png"
    assert asset.sha256 == hashlib.sha256(b"\x89PNG pixels").hexdigest()
    assert asset.uri.startswith("data:image/png;base64,")
    figure = next(block for block in page.blocks if block.kind is ChunkKind.FIGURE)
    assert figure.content == "A logo"
    assert figure.metadata["asset_id"] == asset.id


def test_a_figure_stands_where_its_paragraph_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    """A figure is in reading order — not a pile at the end of the page.

    A picture-only paragraph (the common shape in a specification) produces
    the figure chunk and no text chunk: the picture IS the paragraph.
    """
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "Paragraph", "runs": [{"text": "Before"}]},
        {"type": "Paragraph", "runs": [], "images": [{"resource_id": "rId1", "alt_text": "A logo"}]},
        {"type": "Paragraph", "runs": [{"text": "After"}]},
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert [(block.kind, block.content) for block in page.blocks] == [
        (ChunkKind.PARAGRAPH, "Before"),
        (ChunkKind.FIGURE, "A logo"),
        (ChunkKind.PARAGRAPH, "After"),
    ]
    assert [block.reading_order for block in page.blocks] == [0, 1, 2]


def test_a_header_image_is_extracted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A picture in the running header is a figure like any other."""
    model = _model()
    model["sections"][0]["header"] = [{"runs": [{"text": "Running head"}], "images": [{"resource_id": "rId1"}]}]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    kinds = [block.kind for block in page.blocks]
    assert kinds[:3] == [ChunkKind.HEADER, ChunkKind.FIGURE, ChunkKind.HEADING]
    # The same picture twice on one page is ONE asset with two figures.
    assert len(page.assets) == 1
    assert kinds.count(ChunkKind.FIGURE) == 2


def test_a_table_cell_image_follows_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """A picture inside a cell stands after the table it is in."""
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {
            "type": "Table",
            "rows": [
                {
                    "cells": [
                        {
                            "content": [
                                {"runs": [{"text": "Head"}], "images": [{"resource_id": "rId1", "alt_text": "A logo"}]},
                            ]
                        },
                    ],
                },
            ],
        },
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert [block.kind for block in page.blocks] == [ChunkKind.TABLE, ChunkKind.FIGURE]


def test_a_page_break_is_counted_and_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page break carries no text — the page says it is not represented.

    The IR models one page per document section, so a break inside a section
    cannot become a page of its own; it is counted and reported instead of
    being dropped silently.
    """
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "Paragraph", "runs": [{"text": "Before"}]},
        {"type": "PageBreak"},
        {"type": "Paragraph", "runs": [{"text": "After"}]},
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert [block.content for block in page.blocks] == ["Before", "After"]
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["word-page-breaks-not-paginated"]
    assert "1 page break(s)" in page.diagnostics[0].message


def test_a_note_is_kept_with_its_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A footnote is real text of the document: it stays, in place, marked."""
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "Paragraph", "runs": [{"text": "Body"}]},
        {"type": "Note", "label": "1", "content": [{"runs": [{"text": "A condition"}]}]},
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert [block.content for block in page.blocks] == ["Body", "A condition"]
    note = page.blocks[1]
    assert note.metadata["role"] == "note"
    assert note.metadata["label"] == "1"


def test_a_note_without_a_marker_is_still_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The marker is what the engine reports; the text is what matters."""
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "Note", "content": [{"runs": [{"text": "A condition"}]}]},
    ]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    note = page.blocks[0]
    assert note.content == "A condition"
    assert note.metadata["role"] == "note"
    assert "label" not in note.metadata


def test_an_unmodelled_item_type_keeps_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A type this adapter does not model is reported — and it is not a failure.

    The engine's item vocabulary is open and this adapter's is closed; the
    gap is named in the page's diagnostics, and the text the item carries
    still reaches the IR.
    """
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [
        {"type": "TextBox", "runs": [{"text": "Inside a shape"}]},
    ]
    _install_engine(monkeypatch, model=model)
    result = factory(_CONFIG).convert(_request())
    assert result.failures == []
    page = result.pages[0]
    assert [block.content for block in page.blocks] == ["Inside a shape"]
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["word-unmodelled-content"]
    assert "'TextBox' x1" in page.diagnostics[0].message


def test_an_unmodelled_item_without_text_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """An item the adapter cannot read and that carries nothing is named."""
    model = _model()
    model["sections"][0].pop("header")
    model["sections"][0].pop("footer")
    model["sections"][0].pop("notes")
    model["sections"][0]["content"] = [{"type": "Chart", "runs": []}]
    _install_engine(monkeypatch, model=model)
    page = factory(_CONFIG).convert(_request()).pages[0]
    assert page.blocks == []
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["word-unmodelled-content"]
    assert "'Chart' x1" in page.diagnostics[0].message


def test_an_alternate_rendition_resolves_to_the_image_it_stands_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vector twin of a raster picture is one image, not two."""
    _install_engine(monkeypatch, model=_model_with_alternate())
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert len(page.assets) == 1
    assert page.assets[0].media_type == "image/png"


def test_extraction_off_says_so(undoc_stub: dict[str, Any]) -> None:
    """Without payloads the page says how many images it did not deliver."""
    backend = factory(BackendConfig(name="word", options={"extract_images": False}))
    page = backend.convert(_request()).pages[0]
    assert page.assets == []
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]
    assert "1 image(s) were not extracted" in page.diagnostics[0].message


def test_an_image_without_a_payload_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """An image the engine holds no bytes for is never dropped silently."""
    _install_engine(monkeypatch, payloads={})
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert page.assets == []
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]
    assert "carry no payload" in page.diagnostics[0].message


def test_an_unknown_image_reference_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reference to a resource the model does not describe is missing too."""
    model = _model()
    model["sections"][0]["content"][-1]["images"] = [{"resource_id": "rIdAbsent"}]
    _install_engine(monkeypatch, model=model)
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert page.assets == []
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]


def test_an_empty_paragraph_carries_no_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paragraph with no text is not content — it is skipped, not rendered."""
    model = _model()
    model["sections"][0] = {"index": 0, "content": [{"type": "Paragraph", "runs": []}]}
    _install_engine(monkeypatch, model=model)
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert page.blocks == []


def test_a_table_without_rows_carries_no_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table with no rows is not a table — there is nothing to project."""
    model = _model()
    model["sections"][0] = {"index": 0, "content": [{"type": "Table", "rows": []}]}
    _install_engine(monkeypatch, model=model)
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert page.blocks == []


def test_the_markdown_table_renders_an_empty_grid_empty() -> None:
    """The projection of an empty grid is empty — it never raises."""
    impl = importlib.import_module("parsecraft.backends.word._impl")
    assert impl._markdown_table(()) == ""


def test_a_line_break_inside_a_paragraph_keeps_the_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's line breaks are line breaks in the text."""
    model = _model()
    model["sections"][0] = {
        "index": 0,
        "content": [
            {
                "type": "Paragraph",
                "runs": [{"text": "first", "line_break": True}, {"text": "second"}],
            }
        ],
    }
    _install_engine(monkeypatch, model=model)
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    assert page.blocks[0].content == "first\nsecond"


def test_a_cell_under_a_merged_row_keeps_its_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cell that spans rows owns the column below it; the next one steps over."""
    model = _model()
    model["sections"][0] = {
        "index": 0,
        "content": [
            {
                "type": "Table",
                "rows": [
                    {
                        "cells": [
                            {"content": [{"runs": [{"text": "Spanning"}]}], "row_span": 2},
                            {"content": [{"runs": [{"text": "Beside"}]}]},
                        ]
                    },
                    {"cells": [{"content": [{"runs": [{"text": "Below"}]}]}]},
                ],
            }
        ],
    }
    _install_engine(monkeypatch, model=model)
    backend = factory(_CONFIG)
    page = backend.convert(_request()).pages[0]
    table = page.blocks[0]
    assert table.rows == (("Spanning", "Beside"), ("", "Below"))


def test_a_page_range_selects_the_sections(undoc_stub: dict[str, Any]) -> None:
    """The range is honored against the document's sections."""
    backend = factory(_CONFIG)
    result = backend.convert(_request(page_range=PageRange(start=2, end=2)))
    assert result.failures == []
    assert [page.page_number for page in result.pages] == [2]
    assert result.pages[0].blocks[0].content == "Second"


def test_a_range_beyond_the_last_section_yields_no_page(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(_request(page_range=PageRange(start=9, end=9)))
    assert result.pages == []
    assert result.failures == []


# ── convert: bounds and typed failures ─────────────────────────────────────


def test_convert_unsupported_media_type_is_typed(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(_request(media_type="text/plain"))
    assert result.pages == []
    assert [f.code for f in result.failures] == [FailureCode.INVALID_INPUT]
    assert undoc_stub == {}  # conversion never attempted


def test_convert_cancellation_before_parsing(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(_request(cancellation=lambda: True))
    assert [f.code for f in result.failures] == [FailureCode.CANCELLED]
    assert result.pages == []
    assert undoc_stub == {}


def test_convert_timeout_before_parsing(monkeypatch: pytest.MonkeyPatch, undoc_stub: dict[str, Any]) -> None:
    times = iter([0.0, 100.0, 100.0, 100.0])
    impl_module = importlib.import_module("parsecraft.backends.word._impl")
    monkeypatch.setattr(impl_module, "monotonic", lambda: next(times))
    backend = factory(_CONFIG)
    result = backend.convert(_request(timeout_s=1.0))
    assert [f.code for f in result.failures] == [FailureCode.TIMEOUT]
    assert result.failures[0].budget_s == 1.0


def test_convert_budget_exceeded(undoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(_request(max_output_chars=3))
    assert [f.code for f in result.failures] == [FailureCode.BUDGET_EXCEEDED]
    assert "produced" in result.failures[0].detail


def test_a_document_the_engine_cannot_read_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "undoc", make_fake_undoc({}, parse_error=RuntimeError("Unsupported format")))
    sys.modules.pop("parsecraft.backends.word._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(_request())
    assert [f.code for f in result.failures] == [FailureCode.BACKEND_ERROR]
    assert "Unsupported format" in result.failures[0].detail
    sys.modules.pop("parsecraft.backends.word._impl", None)


def test_a_model_the_adapter_cannot_read_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model whose shape the adapter does not know is a typed failure."""
    monkeypatch.setitem(sys.modules, "undoc", make_fake_undoc({}, model={"sections": "not-a-list"}))
    sys.modules.pop("parsecraft.backends.word._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(_request())
    assert [f.code for f in result.failures] == [FailureCode.BACKEND_ERROR]
    sys.modules.pop("parsecraft.backends.word._impl", None)


# ── the stub ───────────────────────────────────────────────────────────────


@pytest.fixture
def undoc_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Install a fake engine and force a fresh heavy-impl import."""
    records: dict[str, Any] = {}
    _install_engine(monkeypatch, records=records)
    yield records
    sys.modules.pop("parsecraft.backends.word._impl", None)


def _install_engine(monkeypatch: pytest.MonkeyPatch, *, records: dict[str, Any] | None = None, **kwargs: Any) -> None:
    """Install a fake engine module and force a fresh heavy-impl import."""
    monkeypatch.setitem(sys.modules, "undoc", make_fake_undoc(records if records is not None else {}, **kwargs))
    sys.modules.pop("parsecraft.backends.word._impl", None)


def make_fake_undoc(
    records: dict[str, Any],
    *,
    model: dict[str, Any] | None = None,
    payloads: dict[str, bytes] | None = None,
    parse_error: Exception | None = None,
) -> ModuleType:
    """A fake engine module: the JSON model plus the resource payloads."""
    stub = ModuleType("undoc")
    document_model = _model() if model is None else model
    resource_payloads = {"rId1": b"\x89PNG pixels"} if payloads is None else payloads

    class _Document:
        """The parsed document: its model and the payloads it can hand out."""

        def __init__(self) -> None:
            self.model = document_model
            self.payloads = resource_payloads

        def to_json(self, compact: bool = False) -> str:
            return json.dumps(self.model)

        def get_resource_data(self, resource_id: str) -> bytes | None:
            return self.payloads.get(resource_id)

    def parse_bytes(data: bytes) -> Any:
        records["bytes"] = data
        if parse_error is not None:
            raise parse_error
        return _Document()

    stub.parse_bytes = parse_bytes  # ty: ignore[missing-attribute] — fake module
    return stub


def _model_with_alternate() -> dict[str, Any]:
    """A model whose image reference points at the vector twin of the picture."""
    model = _model()
    model["sections"][0]["content"][-1]["images"] = [{"resource_id": "rId2"}]
    model["resources"]["rId2"] = {
        "resource_type": "image",
        "filename": "image1.svg",
        "mime_type": "image/svg+xml",
        "role": "alternate",
        "companion_of": "rId1",
    }
    return model


def _model() -> dict[str, Any]:
    """The engine's model for a two-section document with a table and an image."""
    return {
        "format": "docx",
        "sections": [
            {
                "index": 0,
                "name": "Section 1",
                "header": [{"runs": [{"text": "Running head"}]}],
                "footer": [{"runs": [{"text": "Page footer"}]}],
                "notes": [{"runs": [{"text": "A speaker note"}]}],
                "content": [
                    {"type": "Paragraph", "runs": [{"text": "Title"}], "heading": "H1"},
                    {"type": "Paragraph", "runs": [{"text": "Body text"}]},
                    {"type": "Paragraph", "runs": [{"text": "Item"}], "list_info": {"list_type": "bullet", "level": 1}},
                    {
                        "type": "Table",
                        "rows": [
                            {
                                "cells": [
                                    {"content": [{"runs": [{"text": "Head"}]}], "col_span": 2},
                                    {"content": [{"runs": [{"text": "Merged down"}]}], "row_span": 2},
                                ]
                            },
                            {"cells": [{"content": [{"runs": [{"text": "A2"}]}]}]},
                        ],
                    },
                    {"type": "Paragraph", "runs": [], "images": [{"resource_id": "rId1", "alt_text": "A logo"}]},
                ],
            },
            {
                "index": 1,
                "name": "Slide 2",
                "content": [{"type": "Paragraph", "runs": [{"text": "Second"}]}],
            },
        ],
        "resources": {
            "rId1": {
                "resource_type": "image",
                "filename": "image1.png",
                "mime_type": "image/png",
                "size": 11,
                "role": "primary",
            },
        },
    }


def _source(content: bytes | None, *, media_type: str | None = _DOCX, uri: str = "mem://doc.docx") -> SourceDocument:
    return SourceDocument(uri=uri, media_type=media_type, content=content)


def _request(
    *,
    media_type: str | None = _DOCX,
    uri: str = "mem://doc.docx",
    model: dict[str, Any] | None = None,
    payloads: dict[str, bytes] | None = None,
    **kwargs: Any,
) -> ConversionRequest:
    source = SourceDocument(uri=uri, media_type=media_type, content=b"PK\x03\x04fake-office-bytes")
    return ConversionRequest(source=source, **kwargs)


# ── the live tier (needs the `word` extra) ─────────────────────────────────


def test_the_real_engine_reads_a_real_word_document(tmp_path: Path) -> None:
    """The live engine, on a real Word file this test writes itself.

    The engine is light (no models, no binary), so the live tier needs
    nothing but the extra — the same shape as the pandoc backend's real
    round-trip test.
    """
    pytest.importorskip("undoc", reason="the word extra is not installed")
    docx = pytest.importorskip("docx", reason="the dev group (python-docx) is not installed")
    document = tmp_path / "live.docx"
    word_document = docx.Document()
    word_document.add_heading("Live heading", level=1)
    word_document.add_paragraph("A real paragraph.")
    table = word_document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Head"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Row"
    table.cell(1, 1).text = "42"
    word_document.save(document)

    sys.modules.pop("parsecraft.backends.word._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(
        ConversionRequest(
            source=SourceDocument(uri=f"file://{document}", media_type=_DOCX),
        )
    )
    assert result.failures == []
    page = result.pages[0]
    kinds = {block.kind for block in page.blocks}
    assert ChunkKind.HEADING in kinds
    assert ChunkKind.TABLE in kinds
    heading = next(block for block in page.blocks if block.kind is ChunkKind.HEADING)
    assert heading.content == "Live heading"
    table_block = next(block for block in page.blocks if block.kind is ChunkKind.TABLE)
    assert table_block.rows is not None
    assert table_block.rows[0] == ("Head", "Value")
    sys.modules.pop("parsecraft.backends.word._impl", None)


def test_the_real_engine_places_a_picture_where_it_stands(tmp_path: Path) -> None:
    """The live engine, on a real document with a picture in it.

    The figure stands where the paragraph that holds it stands — the
    property a real specification exposed when every figure was appended to
    the end of the page instead (pc-7g5).
    """
    pytest.importorskip("undoc", reason="the word extra is not installed")
    docx = pytest.importorskip("docx", reason="the dev group (python-docx) is not installed")
    picture = tmp_path / "dot.png"
    picture.write_bytes(_ONE_PIXEL_PNG)
    document = tmp_path / "live-picture.docx"
    word_document = docx.Document()
    word_document.add_paragraph("Before the picture.")
    word_document.add_picture(str(picture))
    word_document.add_paragraph("After the picture.")
    word_document.save(document)

    sys.modules.pop("parsecraft.backends.word._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(
        ConversionRequest(
            source=SourceDocument(uri=f"file://{document}", media_type=_DOCX),
        )
    )
    assert result.failures == []
    page = result.pages[0]
    kinds = [block.kind for block in page.blocks]
    contents = [block.content for block in page.blocks]
    assert kinds.count(ChunkKind.FIGURE) == 1
    # The figure is BETWEEN the two paragraphs, not after them.
    figure_at = kinds.index(ChunkKind.FIGURE)
    assert contents[figure_at - 1] == "Before the picture."
    assert contents[figure_at + 1] == "After the picture."
    # The picture's bytes are the asset's payload.
    assert len(page.assets) == 1
    assert page.assets[0].sha256 == hashlib.sha256(_ONE_PIXEL_PNG).hexdigest()
    sys.modules.pop("parsecraft.backends.word._impl", None)
