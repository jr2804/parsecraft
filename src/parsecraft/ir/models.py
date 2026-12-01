"""Canonical intermediate representation for ParseCraft.

Single source of truth for structured document data. Every backend converges
into these types; Markdown, HTML, JSON, and consumer projections render from
them. Rules live in ``AGENTS.md`` next to this file.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: Version of the IR schema itself; bump on breaking changes.
SCHEMA_VERSION = "1"

_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class AssetKind(StrEnum):
    """Kind of an extracted asset."""

    IMAGE = "image"
    LATEX = "latex"
    CSV = "csv"
    OTHER = "other"


# ── Enums ────────────────────────────────────────────────────────────────


class ChunkKind(StrEnum):
    """Kind of a structured chunk."""

    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST = "list"
    TABLE = "table"
    FORMULA = "formula"
    CODE = "code"
    FIGURE = "figure"
    CAPTION = "caption"
    HEADER = "header"
    FOOTER = "footer"
    QUOTE = "quote"
    UNKNOWN = "unknown"


class DiagnosticLevel(StrEnum):
    """Severity of a diagnostic entry."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class FailureCode(StrEnum):
    """Machine-readable cause of a structured pass failure."""

    TIMEOUT = "timeout"
    BUDGET_EXCEEDED = "budget_exceeded"
    DEPENDENCY_MISSING = "dependency_missing"
    GPU_INSUFFICIENT = "gpu_insufficient"
    MODEL_UNAVAILABLE = "model_unavailable"
    CANCELLED = "cancelled"
    BACKEND_ERROR = "backend_error"
    INVALID_INPUT = "invalid_input"


class PassKind(StrEnum):
    """Processing pass that produced or judged a result."""

    NATIVE = "native"
    VISUAL = "visual"
    REPAIR = "repair"
    VERIFY = "verify"


class PassStatus(StrEnum):
    """Outcome of a processing pass."""

    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class RegionKind(StrEnum):
    """Kind of a detected page region."""

    TEXT = "text"
    TABLE = "table"
    FORMULA = "formula"
    FIGURE = "figure"
    HEADER = "header"
    FOOTER = "footer"


class RelationKind(StrEnum):
    """Kind of chunk or cross-page relation."""

    CONTINUATION = "continuation"
    CAPTION_OF = "caption_of"
    CROSS_REFERENCE = "cross_reference"


# ── Value objects ────────────────────────────────────────────────────────


class _ValueModel(BaseModel):
    """Base for immutable value objects."""

    model_config = ConfigDict(frozen=True)


class BBox(_ValueModel):
    """Axis-aligned bounding box in source coordinates (points).

    The FRAME is part of the value, not a detail of the producer: points
    (1/72 inch) with a **top-left origin** — the raster frame every backend
    converts into. ``docling``'s BOTTOMLEFT provenance is flipped into it;
    ``liteparse``'s viewport rect and ``mineru``'s page points already are
    it. A backend with no geometry emits no bbox at all (the OCR family
    rasterizes a page and reads it; the office backends read a document's
    structure, not its page).
    """

    x0: float
    y0: float
    x1: float
    y1: float

    @model_validator(mode="after")
    def _ordered(self) -> BBox:
        if self.x1 < self.x0 or self.y1 < self.y0:
            msg = f"bbox corners must be ordered: {self}"
            raise ValueError(msg)
        return self


class SourceSpan(_ValueModel):
    """Character span in the original text source."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> SourceSpan:
        if self.end < self.start:
            msg = f"span end must be >= start: {self.start} > {self.end}"
            raise ValueError(msg)
        return self


class QualitySignal(_ValueModel):
    """Named quality score in [0, 1] attached to a chunk or document."""

    name: str = Field(min_length=1)
    score: float = Field(ge=0, le=1)
    detail: str | None = None
    #: Page this signal applies to; ``None`` means document-level.
    page_number: int | None = Field(default=None, ge=1)


class ChunkRelation(_ValueModel):
    """Relation from one chunk to another chunk id."""

    kind: RelationKind
    target_id: str = Field(min_length=1)


# ── Chunks ───────────────────────────────────────────────────────────────


class StructuredChunk(BaseModel):
    """One typed content unit — the package's currency.

    ``kind`` decides how :func:`parsecraft.ir.markdown.to_markdown` renders
    ``content``; ``metadata`` carries kind-specific hints (e.g.
    ``heading_level``, ``language``) as stringly-typed JSON-safe values.
    """

    id: str = Field(min_length=1)
    kind: ChunkKind
    content: str
    page_number: int = Field(ge=1)
    reading_order: int = Field(ge=0)
    bbox: BBox | None = None
    source_span: SourceSpan | None = None
    children: list[StructuredChunk] = Field(default_factory=list)
    relations: list[ChunkRelation] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)
    quality: list[QualitySignal] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)
    #: Structured grid for ``kind == "table"`` only — **consumer data**:
    #: ``to_markdown`` keeps rendering from ``content``, rows never change
    #: projection output. Serialized as an array-of-arrays (consumers read
    #: ``list[list[str]]``); ``None`` when no cheap structure exists.
    rows: tuple[tuple[str, ...], ...] | None = None

    @model_validator(mode="after")
    def _rows_only_for_tables(self) -> StructuredChunk:
        if self.rows is not None and self.kind is not ChunkKind.TABLE:
            msg = f"rows are only valid for table chunks, not {self.kind.value!r}"
            raise ValueError(msg)
        return self


class DetectedRegion(BaseModel):
    """A region detected on a page (layout signal, not yet content).

    RESERVED: no shipped backend emits one yet — every backend maps what it
    detects straight onto typed chunks, so the layout signal and the content
    are the same thing here. The surface stays because a backend that
    DETECTS regions (a layout model that reports boxes before it reads
    them) has a place to put them, and because a consumer that finds the
    field empty is not broken by it.
    """

    id: str = Field(min_length=1)
    kind: RegionKind
    bbox: BBox
    confidence: float | None = Field(default=None, ge=0, le=1)


class ExtractedAsset(BaseModel):
    """An asset extracted from a page (image, LaTeX source, CSV, ...)."""

    id: str = Field(min_length=1)
    kind: AssetKind
    media_type: str = Field(min_length=1)
    uri: str = Field(min_length=1)
    bbox: BBox | None = None
    sha256: str | None = Field(default=None, pattern=_SHA256_PATTERN)


class Diagnostic(BaseModel):
    """A recorded, non-fatal observation about a page or the document.

    A page-level diagnostic lives in ``PageResult.diagnostics``; a
    document-level one lives in ``DocumentResult.diagnostics``. The level is
    the severity of the observation, not of the document.
    """

    level: DiagnosticLevel
    code: str = Field(min_length=1)
    message: str


class PageSignal(BaseModel):
    """Deterministic per-page analysis signal (planner input state).

    The fields mean the same thing for every backend, and
    :mod:`parsecraft.ir.signals` is the ONE owner of how a signal is built:
    ``measured_signal`` for an analyzer that HAS the page's text,
    ``proxy_signal`` for one that cannot count the text cheaply (a
    container format) and reports the source's byte length instead.

    ``text_chars`` is therefore the length of the text the analyzer
    extracted, in CHARACTERS — or, for a proxy, the source's byte length,
    which OVER-estimates it (UTF-8 bytes >= characters). The over-estimate
    is the safe direction: it keeps a text-bearing document on the native
    route instead of escalating it to OCR.
    """

    page_number: int = Field(ge=1)
    has_native_text: bool
    #: The characters of the page's native text — or the source's byte
    #: length for an analyzer that reports a proxy (see the class docstring).
    text_chars: int = Field(ge=0)
    #: The pictures the page carries. An analyzer that cannot see them
    #: without parsing the document reports 0.
    image_count: int = Field(ge=0)
    #: No native text (nothing survived stripping) — deliberately NOT "nothing
    #: on the page": an image-only scan is ``blank`` with ``image_count > 0``.
    #: The two are different situations and the router distinguishes them: only
    #: ``blank and image_count == 0`` means there is nothing to lose.
    blank: bool
    replacement_char_ratio: float | None = Field(default=None, ge=0, le=1)
    #: Optional classifier verdict: ``True`` = OCR needed. Augment-only — the
    #: classifier may add OCR-need, never remove it, so ``False`` is never set
    #: (ADR-0004 A2); ``None`` means no classifier opinion.
    classifier_needs_ocr: bool | None = None


class PageResult(BaseModel):
    """All extracted content of one page, in reading order."""

    page_number: int = Field(ge=1)
    width: float | None = Field(default=None, ge=0)
    height: float | None = Field(default=None, ge=0)
    blocks: list[StructuredChunk] = Field(default_factory=list)
    regions: list[DetectedRegion] = Field(default_factory=list)
    assets: list[ExtractedAsset] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    #: The backend whose output this page carries — the winning pass of the
    #: page group (pc-5nn). It is the answer to "which backend produced this
    #: page", which the trace alone cannot answer once multi-pass routing
    #: serves different pages from different backends. ``None`` when no pass
    #: produced the page (every candidate failed) or when the page was built
    #: outside the pipeline.
    backend: str | None = None

    @model_validator(mode="after")
    def _blocks_consistent(self) -> PageResult:
        orders = [b.reading_order for b in self.blocks]
        if orders != sorted(orders):
            msg = f"page {self.page_number}: blocks must be in reading_order"
            raise ValueError(msg)
        wrong = [b.id for b in self.blocks if b.page_number != self.page_number]
        if wrong:
            msg = f"page {self.page_number}: blocks carry wrong page_number: {wrong}"
            raise ValueError(msg)
        return self


# ── Cross-page structure, trace, failures ────────────────────────────────


class PageRange(_ValueModel):
    """Inclusive 1-based page range."""

    start: int = Field(ge=1)
    end: int = Field(ge=1)

    @model_validator(mode="after")
    def _ordered(self) -> PageRange:
        if self.end < self.start:
            msg = f"page range end must be >= start: {self.start} > {self.end}"
            raise ValueError(msg)
        return self


class CrossPageRelation(BaseModel):
    """Relation between content on different pages."""

    kind: RelationKind
    source_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    source_page: int = Field(ge=1)
    target_page: int = Field(ge=1)


class PassFailure(_ValueModel):
    """Structured failure record — typed, never a bare string."""

    code: FailureCode
    pass_kind: PassKind
    page_range: PageRange | None = None
    backend: str = Field(min_length=1)
    backend_version: str = Field(min_length=1)
    budget_s: float = Field(ge=0)
    elapsed_s: float = Field(ge=0)
    detail: str
    occurred_at: datetime


class TraceEntry(BaseModel):
    """One processing pass recorded in the document's trace."""

    pass_kind: PassKind
    backend: str = Field(min_length=1)
    backend_version: str = Field(min_length=1)
    status: PassStatus
    page_range: PageRange | None = None
    elapsed_s: float = Field(ge=0)
    settings: dict[str, str] = Field(default_factory=dict)
    failure: PassFailure | None = None

    @model_validator(mode="after")
    def _failure_matches_status(self) -> TraceEntry:
        if (self.status is PassStatus.FAILED) != (self.failure is not None):
            msg = "status 'failed' and failure record must appear together"
            raise ValueError(msg)
        return self


# ── Document ─────────────────────────────────────────────────────────────


class DocumentMetadata(BaseModel):
    """Document-level metadata and reproducibility anchors."""

    source_uri: str = Field(min_length=1)
    source_hash: str = Field(pattern=_SHA256_PATTERN)
    format: str = Field(min_length=1)
    page_count: int = Field(ge=0)
    title: str | None = None
    produced_at: datetime
    package_version: str = Field(min_length=1)
    schema_version: str = Field(default=SCHEMA_VERSION)


class DocumentResult(BaseModel):
    """Root of the canonical IR — everything projections need."""

    metadata: DocumentMetadata
    pages: list[PageResult] = Field(default_factory=list)
    relations: list[CrossPageRelation] = Field(default_factory=list)
    trace: list[TraceEntry] = Field(default_factory=list)
    quality: list[QualitySignal] = Field(default_factory=list)
    #: Document-level observations (page-level ones live on the page). They
    #: carry what the document itself cannot show: a candidate the plan
    #: dropped, and why (pc-mv0). The Markdown projection carries neither —
    #: the CLI echoes the ones a reader needs on stderr.
    diagnostics: list[Diagnostic] = Field(default_factory=list)

    @model_validator(mode="after")
    def _document_consistent(self) -> DocumentResult:
        numbers = [p.page_number for p in self.pages]
        if numbers != sorted(set(numbers)):
            msg = f"pages must be unique and in ascending order, got {numbers}"
            raise ValueError(msg)
        if self.metadata.page_count != len(self.pages):
            msg = f"metadata.page_count {self.metadata.page_count} != {len(self.pages)} pages"
            raise ValueError(msg)
        seen: set[str] = set()
        duplicates: set[str] = set()

        def _collect(chunks: list[StructuredChunk]) -> None:
            for chunk in chunks:
                if chunk.id in seen:
                    duplicates.add(chunk.id)
                seen.add(chunk.id)
                _collect(chunk.children)

        for page in self.pages:
            _collect(page.blocks)
        if duplicates:
            msg = f"duplicate chunk ids: {sorted(duplicates)}"
            raise ValueError(msg)
        return self


def utcnow() -> datetime:
    """Timezone-aware now — single home for timestamps in IR construction."""
    return datetime.now(UTC)
