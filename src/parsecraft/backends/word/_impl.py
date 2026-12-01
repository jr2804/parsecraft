"""Heavy implementation of the ``word`` backend — ``undoc`` imported at top level.

Loaded only from the light factory at instantiation (``importlib``-based,
never an inline import).

WHAT THE ENGINE GIVES US
------------------------
``undoc`` parses an office document into a JSON model:

- ``sections`` — the document's logical divisions: a slide, a worksheet, or a
  Word layout section. **One IR page per section** — the engine reports them,
  so the page range is honored against them;
- ``content`` — typed items per section: a ``Paragraph`` (runs, heading level,
  list info, image references) or a ``Table`` (rows of cells, each with its
  merge spans);
- ``header``/``footer`` — the section's running header and footer;
- ``notes`` — a slide's speaker notes;
- ``resources`` — the document's images with their media type, size and alt
  text. The payload comes from the engine by resource id.

The model is TYPED here, not taken as a raw dict: the JSON is the engine's own
shape, so it is parsed into pydantic models carrying the fields this adapter
reads, and every other field is ignored (root AGENTS.md rule 1).

Design notes:
- ``analyze()`` is a size proxy (the ``pandoc``/``native`` precedent): one
  page, the byte length as the text length — the engine is not run twice.
- ``convert()`` parses once and maps the model onto the IR: paragraphs,
  headings, lists, tables (the merge spans in the metadata, the grid in
  ``rows``), notes, and the images as assets plus figure chunks.
- The page's chunks are in READING ORDER: a figure stands where the paragraph
  that references it stands, not collected at the end of the page.
- The engine's item vocabulary is open and this adapter's is closed: an item
  type the adapter does not model is counted and reported, and its text still
  reaches the IR — never a failed document.
- The image surface is ON by default (pc-a14): a document whose images are
  dropped without saying so reads complete and is not. A caller who switches
  it off — or an image the engine holds no payload for — gets the page's
  ``images-not-extracted`` WARNING diagnostic.
- Failures are typed records, never raises.
"""

from __future__ import annotations

import base64
import hashlib
import json
from enum import StrEnum
from time import monotonic
from typing import Protocol, cast

import undoc  # ty: ignore[import-not-found]
from pydantic import BaseModel, ConfigDict, Field, model_validator

from parsecraft.backends.native._common import source_bytes
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION, IMAGES_NOT_EXTRACTED_CODE, coerce_option_value
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendConfig,
    BackendRef,
    BackendResult,
    ConversionRequest,
    DocumentBackend,
    PageSignal,
    SourceDocument,
)
from parsecraft.backends.word.word import DESCRIPTOR, WORD_BACKEND_VERSION, WORD_FORMATS
from parsecraft.ir.models import (
    AssetKind,
    ChunkKind,
    Diagnostic,
    DiagnosticLevel,
    ExtractedAsset,
    FailureCode,
    PageRange,
    PageResult,
    PassFailure,
    PassKind,
    StructuredChunk,
    utcnow,
)

_UNDOC = cast("_UndocModule", undoc)

#: The media type of an asset whose payload the engine does not describe.
_FALLBACK_MEDIA_TYPE = "application/octet-stream"

#: The role of a resource that is another rendition of the same image.
_ALTERNATE_ROLE = "alternate"

#: Diagnostic code for a page break the one-page-per-section model cannot
#: represent. The engine reports the break; the IR has no chunk for it,
#: because a section is a page and a break inside a section changes nothing
#: about the section's identity. Saying so is better than dropping it.
PAGE_BREAKS_NOT_PAGINATED_CODE: str = "word-page-breaks-not-paginated"

#: Diagnostic code for a content item whose type this adapter does not model.
#: The engine's item vocabulary is open; the adapter's is closed, and the gap
#: is reported rather than turned into a failed document.
UNMODELLED_CONTENT_CODE: str = "word-unmodelled-content"


class _Heading(StrEnum):
    """The outline level the engine reports for a heading paragraph."""

    H1 = "H1"
    H2 = "H2"
    H3 = "H3"
    H4 = "H4"
    H5 = "H5"
    H6 = "H6"


# ── the engine's JSON model, typed ─────────────────────────────────────────


class _ItemType(StrEnum):
    """The kind of a content item in the engine's model.

    The ENGINE's names are an open vocabulary (it grows a type when its parser
    meets a structure we did not know existed); this adapter's set is the
    closed one. An item whose type is not modelled here is not a failed
    document: it is counted and reported, and whatever text it carries still
    reaches the IR — a real legacy ``.doc`` (TS 26.978) carries ``PageBreak``
    and ``Note`` items, and a closed enum that rejects them fails the whole
    conversion.
    """

    PARAGRAPH = "Paragraph"
    TABLE = "Table"
    PAGE_BREAK = "PageBreak"
    NOTE = "Note"
    UNKNOWN = "unknown"


class _ListType(StrEnum):
    """The kind of list a paragraph belongs to."""

    BULLET = "bullet"
    NUMBERED = "numbered"


class _Run(BaseModel):
    """One run of text inside a paragraph."""

    model_config = ConfigDict(extra="ignore")

    text: str = ""
    line_break: bool = False
    page_break: bool = False


class _ImageRef(BaseModel):
    """An image a paragraph references, by resource id."""

    model_config = ConfigDict(extra="ignore")

    resource_id: str
    alt_text: str | None = None


class _ListInfo(BaseModel):
    """The list a paragraph belongs to."""

    model_config = ConfigDict(extra="ignore")

    list_type: _ListType = _ListType.BULLET
    level: int = 0
    number: int | None = None


class _Paragraph(BaseModel):
    """A paragraph: runs, plus the structure the engine reports for it."""

    model_config = ConfigDict(extra="ignore")

    runs: list[_Run] = Field(default_factory=list)
    heading: _Heading | None = None
    list_info: _ListInfo | None = None
    images: list[_ImageRef] = Field(default_factory=list)
    style_name: str | None = None


class _Cell(BaseModel):
    """One table cell: paragraphs, plus the merge spans it occupies."""

    model_config = ConfigDict(extra="ignore")

    content: list[_Paragraph] = Field(default_factory=list)
    col_span: int = 1
    row_span: int = 1
    is_header: bool = False


class _Row(BaseModel):
    """One table row."""

    model_config = ConfigDict(extra="ignore")

    cells: list[_Cell] = Field(default_factory=list)
    is_header: bool = False


class _Item(BaseModel):
    """One content item: a paragraph, a table, a page break or a note.

    The shapes share one model because the engine's model does: a paragraph
    carries ``runs``, a table carries ``rows``, a note carries ``content``
    (its own paragraphs) and a label, and ``type`` says which is which. The
    type is the ENGINE's own name — an open vocabulary, mapped into
    :class:`_ItemType` by :func:`_item_type` rather than validated here.
    """

    model_config = ConfigDict(extra="ignore")

    type: str = _ItemType.PARAGRAPH.value
    runs: list[_Run] = Field(default_factory=list)
    heading: _Heading | None = None
    list_info: _ListInfo | None = None
    images: list[_ImageRef] = Field(default_factory=list)
    style_name: str | None = None
    rows: list[_Row] = Field(default_factory=list)
    content: list[_Paragraph] = Field(default_factory=list)
    label: str | None = None


class _Section(BaseModel):
    """One document section: a slide, a worksheet, or a Word layout section."""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    name: str | None = None
    content: list[_Item] = Field(default_factory=list)
    header: list[_Paragraph] = Field(default_factory=list)
    footer: list[_Paragraph] = Field(default_factory=list)
    notes: list[_Paragraph] = Field(default_factory=list)


class _Resource(BaseModel):
    """One image resource of the document."""

    model_config = ConfigDict(extra="ignore")

    resource_id: str = ""
    resource_type: str = ""
    filename: str | None = None
    mime_type: str | None = None
    size: int | None = None
    width: int | None = None
    height: int | None = None
    alt_text: str | None = None
    role: str | None = None
    companion_of: str | None = None


class _Document(BaseModel):
    """The engine's document model, as this adapter reads it."""

    model_config = ConfigDict(extra="ignore")

    format: str = ""
    sections: list[_Section] = Field(default_factory=list)
    resources: dict[str, _Resource] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _carry_the_resource_ids(self) -> _Document:
        """The engine keys its resources by id; the resource carries its own."""
        for resource_id, resource in self.resources.items():
            resource.resource_id = resource_id
        return self


class _UndocDocument(Protocol):
    """The slice of a parsed document this adapter uses."""

    def to_json(self, compact: bool = False) -> str:
        """The document model as a JSON string."""
        ...

    def get_resource_data(self, resource_id: str) -> bytes | None:
        """The payload of one resource, or ``None`` when it has none."""
        ...


class _UndocModule(Protocol):
    """The slice of the engine module this adapter uses."""

    def parse_bytes(self, data: bytes) -> _UndocDocument:
        """Parse a document from its bytes."""
        ...


# ── the backend ────────────────────────────────────────────────────────────


class WordBackend:
    """Instantiated ``word`` backend: cheap analyze + one parsing pass."""

    name = DESCRIPTOR.name
    capabilities = DESCRIPTOR.capabilities

    def __init__(self, config: BackendConfig) -> None:
        self._config = config

    def convert(self, request: ConversionRequest) -> BackendResult:
        """Convert the requested sections into typed IR pages."""
        started = monotonic()
        reference = BackendRef(name=self.name, version=WORD_BACKEND_VERSION)
        if request.cancellation is not None and request.cancellation():
            return _result(reference, [], [_failure(request, started, FailureCode.CANCELLED, "cancelled before parsing", None)], started)
        media_type = request.source.media_type or ""
        if media_type not in WORD_FORMATS:
            return _result(
                reference,
                [],
                [_failure(request, started, FailureCode.INVALID_INPUT, f"the word backend does not read {media_type!r}", None)],
                started,
            )
        failure = _window_failure(request, started)
        if failure is not None:
            return _result(reference, [], [failure], started)
        data = source_bytes(request.source)
        try:
            engine_document = _UNDOC.parse_bytes(data)
            document = _Document.model_validate(json.loads(engine_document.to_json()))
        except Exception as exc:  # noqa: BLE001 — the engine raises a wide family (format, container, XML) with no common base
            return _result(
                reference,
                [],
                [
                    _failure(
                        request,
                        started,
                        FailureCode.BACKEND_ERROR,
                        f"the engine cannot read {request.source.uri!r}: {type(exc).__name__}: {exc}",
                        None,
                    )
                ],
                started,
            )
        pages = _pages(document, engine_document, request, extract_images=self._extracts_images())
        produced = sum(len(chunk.content) for page in pages for chunk in page.blocks)
        if request.max_output_chars is not None and produced > request.max_output_chars:
            return _result(
                reference,
                [],
                [
                    _failure(
                        request,
                        started,
                        FailureCode.BUDGET_EXCEEDED,
                        f"output budget of {request.max_output_chars} chars exceeded ({produced} produced)",
                        request.page_range,
                    )
                ],
                started,
            )
        return _result(reference, pages, [], started)

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        """Cheap size-proxy pass: one page, text-bearing format, no parsing."""
        data = source_bytes(source)
        return AnalysisResult(
            source_hash=hashlib.sha256(data).hexdigest(),
            page_count=1,
            signals=[
                PageSignal(
                    page_number=1,
                    has_native_text=bool(data),
                    text_chars=len(data),
                    image_count=0,
                    blank=not data,
                    replacement_char_ratio=None,
                )
            ],
        )

    def _extracts_images(self) -> bool:
        """Whether the document's images are extracted (ON by default, pc-a14)."""
        raw = self._config.options.get(EXTRACT_IMAGES_OPTION, True)
        return bool(coerce_option_value(raw))


class _PageBuilder:
    """Collects one page's chunks and assets, in reading order."""

    def __init__(self, page_number: int, base_metadata: dict[str, str]) -> None:
        self.page_number = page_number
        self.base_metadata = base_metadata
        self.blocks: list[StructuredChunk] = []
        self.assets: list[ExtractedAsset] = []
        self.diagnostics: list[Diagnostic] = []
        self.page_breaks = 0
        self.unmodelled: dict[str, int] = {}
        self._order = 0
        self._assets_by_resource: dict[str, str] = {}

    def add(
        self,
        kind: ChunkKind,
        content: str,
        metadata: dict[str, str] | None = None,
        rows: tuple[tuple[str, ...], ...] | None = None,
    ) -> None:
        """Append one chunk with the next reading order."""
        self.blocks.append(
            StructuredChunk(
                id=f"word-{self.page_number}-b{self._order}",
                kind=kind,
                content=content,
                page_number=self.page_number,
                reading_order=self._order,
                metadata={**self.base_metadata, **(metadata or {})},
                rows=rows,
            )
        )
        self._order += 1

    def add_image(self, resource: _Resource, payload: bytes, alt_text: str | None) -> None:
        """Append one image as an asset plus the figure chunk that links it.

        The same image referenced twice on one page is ONE asset with two
        figure chunks: the payload is stored once, and both places in the
        document point at it.
        """
        asset_id = self._assets_by_resource.get(resource.resource_id)
        if asset_id is None:
            media_type = resource.mime_type or _FALLBACK_MEDIA_TYPE
            encoded = base64.b64encode(payload).decode("ascii")
            asset = ExtractedAsset(
                id=f"word-asset-{self.page_number}-a{len(self.assets)}",
                kind=AssetKind.IMAGE,
                media_type=media_type,
                uri=f"data:{media_type};base64,{encoded}",
                sha256=hashlib.sha256(payload).hexdigest(),
            )
            self.assets.append(asset)
            asset_id = asset.id
            self._assets_by_resource[resource.resource_id] = asset_id
        self.add(ChunkKind.FIGURE, alt_text or "", {"asset_id": asset_id})

    def note_page_break(self) -> None:
        """Count a page break — a layout fact the one-page model cannot hold."""
        self.page_breaks += 1

    def note_unmodelled(self, item_type: str) -> None:
        """Count a content item whose type this adapter does not model."""
        self.unmodelled[item_type] = self.unmodelled.get(item_type, 0) + 1


class _ImageContext:
    """The page's images: resolved, extracted, and accounted for.

    Every reference the engine reports is counted, whatever becomes of it —
    an image the caller switched off, an image the engine holds no payload
    for, and an image that became an asset — so the page's diagnostics can
    name exactly what did not arrive.
    """

    def __init__(self, document: _Document, engine_document: _UndocDocument, *, extract_images: bool) -> None:
        self._document = document
        self._engine_document = engine_document
        self._extract_images = extract_images
        self.references = 0
        self.missing = 0

    def emit(self, builder: _PageBuilder, references: list[_ImageRef]) -> None:
        """Emit the figure chunks for these references, where they stand."""
        for reference in references:
            self.references += 1
            if not self._extract_images:
                continue
            resource = _resolve_resource(self._document, reference.resource_id)
            if resource is None:
                self.missing += 1
                continue
            payload = self._engine_document.get_resource_data(resource.resource_id)
            if not payload:
                self.missing += 1
                continue
            builder.add_image(resource, payload, reference.alt_text or resource.alt_text)

    def report(self, builder: _PageBuilder) -> None:
        """Name the images that did not arrive (pc-a14)."""
        if self.references and not self._extract_images:
            builder.diagnostics.append(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    code=IMAGES_NOT_EXTRACTED_CODE,
                    message=f"{self.references} image(s) were not extracted: the caller switched image extraction off",
                )
            )
        if self.missing:
            builder.diagnostics.append(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    code=IMAGES_NOT_EXTRACTED_CODE,
                    message=f"{self.missing} of {self.references} image(s) carry no payload the engine could deliver",
                )
            )


# ── the mapping ────────────────────────────────────────────────────────────


def _pages(
    document: _Document,
    engine_document: _UndocDocument,
    request: ConversionRequest,
    *,
    extract_images: bool,
) -> list[PageResult]:
    """The requested sections, as IR pages."""
    return [
        _section_page(number, section, document, engine_document, extract_images=extract_images)
        for number, section in _selected_sections(document.sections, request.page_range)
    ]


def _selected_sections(sections: list[_Section], page_range: PageRange | None) -> list[tuple[int, _Section]]:
    """The sections the requested range selects, with their page numbers.

    The page number of a section is its ordinal in the document (1-based), so
    a section keeps its identity whatever part of the document was requested.
    """
    numbered = list(enumerate(sections, start=1))
    if page_range is None:
        return numbered
    return [(number, section) for number, section in numbered if page_range.start <= number <= page_range.end]


def _section_page(
    number: int,
    section: _Section,
    document: _Document,
    engine_document: _UndocDocument,
    *,
    extract_images: bool,
) -> PageResult:
    """One section as one IR page.

    The page's chunks are in READING ORDER: a figure stands where the
    paragraph that references it stands, not in a pile at the end of the page.
    A picture-only paragraph (the common shape in a specification) still
    gets its figure chunk, because the figure is the paragraph's content.
    """
    metadata: dict[str, str] = {"backend": DESCRIPTOR.name}
    if section.name:
        metadata["section"] = section.name
    builder = _PageBuilder(number, metadata)
    images = _ImageContext(document, engine_document, extract_images=extract_images)
    for paragraph in section.header:
        _add_paragraph(builder, paragraph, ChunkKind.HEADER, images=images)
    for item in section.content:
        _add_item(builder, item, images=images)
    for paragraph in section.footer:
        _add_paragraph(builder, paragraph, ChunkKind.FOOTER, images=images)
    for paragraph in section.notes:
        _add_paragraph(builder, paragraph, ChunkKind.PARAGRAPH, extra_metadata={"role": "notes"}, images=images)
    images.report(builder)
    _report_layout(builder)
    return PageResult(
        page_number=number,
        blocks=builder.blocks,
        assets=builder.assets,
        diagnostics=builder.diagnostics,
    )


def _add_item(builder: _PageBuilder, item: _Item, *, images: _ImageContext) -> None:
    """One content item, by the kind the engine reports."""
    kind = _item_type(item)
    if kind is _ItemType.TABLE:
        _add_table(builder, item, images=images)
    elif kind is _ItemType.NOTE:
        _add_note(builder, item, images=images)
    elif kind is _ItemType.PAGE_BREAK:
        builder.note_page_break()
    else:
        # A paragraph, or an item of a type this adapter does not model: the
        # text it carries belongs in the document either way.
        _add_paragraph(builder, item, ChunkKind.PARAGRAPH, images=images)
        if kind is _ItemType.UNKNOWN:
            builder.note_unmodelled(item.type)


def _add_table(builder: _PageBuilder, item: _Item, *, images: _ImageContext) -> None:
    """One table as one TABLE chunk: the grid in ``rows``, the spans in metadata.

    The pictures the table's cells hold follow the table, where the cells
    stand.
    """
    grid, spans = _table_grid(item)
    if grid:
        metadata = {"spans": json.dumps(spans)} if spans else None
        builder.add(ChunkKind.TABLE, _markdown_table(grid), metadata, grid)
    images.emit(builder, _table_image_references(item))


def _add_note(builder: _PageBuilder, item: _Item, *, images: _ImageContext) -> None:
    """One note (a footnote or an endnote) as its own paragraphs.

    A note is real text of the document — a specification's footnote carries
    a condition the reader needs — so it is kept, in place, marked with the
    role and the marker the engine reports.
    """
    metadata: dict[str, str] = {"role": "note"}
    if item.label:
        metadata["label"] = item.label
    for paragraph in item.content:
        _add_paragraph(builder, paragraph, ChunkKind.PARAGRAPH, extra_metadata=metadata, images=images)


def _add_paragraph(
    builder: _PageBuilder,
    paragraph: _Paragraph,
    kind: ChunkKind,
    extra_metadata: dict[str, str] | None = None,
    *,
    images: _ImageContext,
) -> None:
    """One paragraph as one chunk (a heading, a list item, or a paragraph).

    The paragraph's images follow it, where it stands — an image-only
    paragraph (a picture with no text of its own) keeps its figure chunk.
    """
    text = _paragraph_text(paragraph)
    metadata: dict[str, str] = dict(extra_metadata or {})
    if kind is ChunkKind.PARAGRAPH and paragraph.heading is not None:
        kind = ChunkKind.HEADING
        metadata["heading_level"] = str(_heading_level(paragraph.heading))
    elif kind is ChunkKind.PARAGRAPH and paragraph.list_info is not None:
        kind = ChunkKind.LIST
        metadata["list_type"] = "ordered" if paragraph.list_info.list_type is _ListType.NUMBERED else "bullet"
        metadata["level"] = str(paragraph.list_info.level)
        if paragraph.list_info.number is not None:
            # The engine reports the item's ordinal within its list; the
            # shared LIST convention keeps it (the projection renders the
            # marker from it).
            metadata["item_index"] = str(paragraph.list_info.number - 1)
    if text:
        builder.add(kind, text, metadata)
    images.emit(builder, paragraph.images)


def _item_type(item: _Item) -> _ItemType:
    """The item's kind, or ``UNKNOWN`` for a type this adapter does not model."""
    try:
        return _ItemType(item.type)
    except ValueError:
        return _ItemType.UNKNOWN


def _report_layout(builder: _PageBuilder) -> None:
    """Name the facts the one-page-per-section model cannot hold."""
    if builder.page_breaks:
        builder.diagnostics.append(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                code=PAGE_BREAKS_NOT_PAGINATED_CODE,
                message=(f"{builder.page_breaks} page break(s) in this section are not represented: the IR models one page per document section"),
            )
        )
    if builder.unmodelled:
        named = ", ".join(f"{name!r} x{count}" for name, count in sorted(builder.unmodelled.items()))
        total = sum(builder.unmodelled.values())
        builder.diagnostics.append(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                code=UNMODELLED_CONTENT_CODE,
                message=(f"{total} content item(s) of a type this adapter does not model ({named}); their text is kept as paragraphs where they have any"),
            )
        )


def _resolve_resource(document: _Document, resource_id: str) -> _Resource | None:
    """The resource an image reference points at.

    A resource that is another rendition of the same image (the vector twin
    of a raster picture, say) resolves to the image it stands for, so the
    document carries one asset per image and not one per rendition.
    """
    resource = document.resources.get(resource_id)
    if resource is None:
        return None
    if resource.role == _ALTERNATE_ROLE and resource.companion_of:
        return document.resources.get(resource.companion_of, resource)
    return resource


def _heading_level(heading: _Heading) -> int:
    """The outline level as a number (``H3`` → ``3``)."""
    return int(heading.value[1:])


def _table_image_references(item: _Item) -> list[_ImageRef]:
    """The pictures the table's cells hold, in cell order."""
    references: list[_ImageRef] = []
    for row in item.rows:
        for cell in row.cells:
            for paragraph in cell.content:
                references.extend(paragraph.images)
    return references


def _table_grid(item: _Item) -> tuple[tuple[tuple[str, ...], ...], list[list[int]]]:
    """The table's cells as a rectangular grid, plus the merge spans.

    A merged cell occupies its span in the grid: the text sits in the first
    position of the span and the rest are empty, and a cell that spans rows
    keeps the rows below it free for their own cells. The spans themselves
    are returned as ``[row, column, col_span, row_span]`` records so the
    merge structure survives the projection.
    """
    occupied: set[tuple[int, int]] = set()
    rows: list[list[str]] = []
    spans: list[list[int]] = []
    for row_index, row in enumerate(item.rows):
        cells: list[str] = []
        column = 0
        for cell in row.cells:
            while (row_index, column) in occupied:
                column += 1
            col_span = max(cell.col_span, 1)
            row_span = max(cell.row_span, 1)
            for offset in range(col_span):
                position = column + offset
                while len(cells) <= position:
                    cells.append("")
                if offset == 0:
                    cells[position] = _cell_text(cell)
                for spanned_row in range(row_index, row_index + row_span):
                    for spanned_column in range(column, column + col_span):
                        occupied.add((spanned_row, spanned_column))
            if col_span > 1 or row_span > 1:
                spans.append([row_index, column, col_span, row_span])
            column += col_span
        rows.append(cells)
    width = max((len(row) for row in rows), default=0)
    grid = tuple(tuple(row) + ("",) * (width - len(row)) for row in rows)
    return grid, spans


def _cell_text(cell: _Cell) -> str:
    """The cell's text: its paragraphs, one per line."""
    lines = [_paragraph_text(paragraph) for paragraph in cell.content]
    return "\n".join(line for line in lines if line)


def _paragraph_text(paragraph: _Paragraph) -> str:
    """The paragraph's text: its runs, with the line breaks between them."""
    parts: list[str] = []
    for run in paragraph.runs:
        parts.append(run.text)
        if run.line_break:
            parts.append("\n")
    return "".join(parts).strip()


def _markdown_table(rows: tuple[tuple[str, ...], ...]) -> str:
    """The grid as a GitHub-style Markdown table — the projection of the rows."""
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    padded = [[_escape_cell(cell) for cell in row] + [""] * (width - len(row)) for row in rows]
    lines = [f"| {' | '.join(padded[0])} |", f"| {' | '.join(['---'] * width)} |"]
    lines.extend(f"| {' | '.join(row)} |" for row in padded[1:])
    return "\n".join(lines)


def _escape_cell(cell: str) -> str:
    """Cell text safe for a Markdown table: pipes escaped, newlines as breaks."""
    return cell.replace("|", "\\|").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br />")


# ── typed failures ─────────────────────────────────────────────────────────


def _window_failure(request: ConversionRequest, started: float) -> PassFailure | None:
    """The deadline check before the (blocking) parse."""
    deadline = started + request.timeout_s if request.timeout_s is not None else None
    if deadline is not None and monotonic() >= deadline:
        return _failure(request, started, FailureCode.TIMEOUT, "time budget exhausted before parsing", request.page_range)
    return None


def _failure(
    request: ConversionRequest,
    started: float,
    code: FailureCode,
    detail: str,
    page_range: PageRange | None,
) -> PassFailure:
    """One typed failure record (ADR-0001 §7) for the processing trace."""
    return PassFailure(
        code=code,
        pass_kind=PassKind.NATIVE,
        page_range=page_range,
        backend=DESCRIPTOR.name,
        backend_version=WORD_BACKEND_VERSION,
        budget_s=request.timeout_s if request.timeout_s is not None else 0.0,
        elapsed_s=max(monotonic() - started, 0.0),
        detail=detail,
        occurred_at=utcnow(),
    )


def _result(
    reference: BackendRef,
    pages: list[PageResult],
    failures: list[PassFailure],
    started: float,
) -> BackendResult:
    return BackendResult(
        backend=reference,
        pages=pages,
        failures=failures,
        elapsed_s=max(monotonic() - started, 0.0),
    )


def create(config: BackendConfig) -> DocumentBackend:
    """Instantiate the backend — the sanctioned heavy-import boundary."""
    return WordBackend(config)
