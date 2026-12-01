"""Heavy LiteParse implementation — ``liteparse`` imported at top level.

Loaded only from the light factory at instantiation (``importlib``-based,
never an inline import). Verified against liteparse 2.14.7 (2026-09-27).

Design notes:
- ``ocr_enabled=False`` on purpose: scanned/image pages are routed to the
  OCR family by the planner (``is_complex`` signals say so), and this keeps
  the backend deterministic with no Tesseract dependency.
- Conversion parses **one page per bound-checked step** (``target_pages``), so
  cancellation, the timeout deadline, and the output budget are enforced
  between pages and a failing page becomes a typed ``BACKEND_ERROR`` record
  for that page's range instead of aborting the document. A single page's
  parse is one blocking call — the deadline cannot interrupt it mid-parse.
- **Figure surface (pc-usi, pc-a14).** The engine returns the document's
  images on the parse result, not on the page, so they are read per page and
  mapped onto the IR's figure surface (``_images``): one ``ExtractedAsset``
  plus one ``FIGURE`` chunk linked by ``asset_id`` — the shape ``docling`` and
  ``mineru`` emit. It is ON by default: a document whose images are dropped
  without saying so reads complete and is not. A caller who switches it off
  gets a page that says so (``images-not-extracted``), never a silent gap.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import cast

from liteparse import LiteParse

from parsecraft.backends.errors import BackendError
from parsecraft.backends.liteparse._images import Figure, ImageLike, figure_chunk, figures_for_page
from parsecraft.backends.liteparse._items import TextItemLike, heading_ys, positioned_chunks_for_page
from parsecraft.backends.liteparse._tables import (
    VectorGraphicsLike,
    VectorLineLike,
    VectorShapeLike,
    detect_table_regions,
)
from parsecraft.backends.liteparse.liteparse import DESCRIPTOR, LITEPARSE_BACKEND_VERSION, LITEPARSE_OPTION_KEYS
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
from parsecraft.backends.source import path_from_file_uri
from parsecraft.ir.models import (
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

#: Shared parser settings: local, quiet, no internal OCR (see module docstring).
_PARSER_KWARGS: dict[str, object] = {
    "quiet": True,
    "ocr_enabled": False,
    "output_format": "markdown",
}


@dataclass(slots=True)
class _ParsedPage:
    """One parsed page: its rendered text, positioned items, geometry, vector graphics."""

    text: str
    items: list[TextItemLike]
    height: float
    width: float = 0.0
    #: Vector records read off the page: rule lines are consumed structurally
    #: (:class:`VectorLineLike`), shapes are carried for a later pass.
    lines: list[VectorLineLike] = field(default_factory=list)
    shapes: list[VectorShapeLike] = field(default_factory=list)
    #: The images the engine extracted for this page (empty unless the caller
    #: asked for them with ``extract_images``).
    images: list[ImageLike] = field(default_factory=list)


class LiteparseBackend:
    """Instantiated LiteParse backend: cheap ``is_complex`` analyze + paged convert."""

    name = DESCRIPTOR.name
    capabilities = DESCRIPTOR.capabilities

    def __init__(self, config: BackendConfig) -> None:
        self._config = config
        self._option_kwargs: dict[str, str | int | float | bool] = {
            key: _coerce_option(config.options[key]) for key in LITEPARSE_OPTION_KEYS if key in config.options
        }
        # Image extraction is ON (pc-a14): a document whose images are dropped
        # without saying so reads complete and is not. The engine's own default
        # is off, so the option is forwarded explicitly — and a caller who
        # switches it off is answered with a warning, not with silence.
        self._option_kwargs.setdefault(EXTRACT_IMAGES_OPTION, True)
        #: Texts emitted on earlier pages of this document, for running-header
        #: detection (a header repeats verbatim; markdown rendering strips them,
        #: the item list does not). One convert() call threads it across pages.
        self._seen_texts: set[str] = set()

    def convert(self, request: ConversionRequest) -> BackendResult:
        """Bound-checked, per-page conversion into typed IR (never raises per page)."""
        started = monotonic()
        reference = BackendRef(name=self.name, version=LITEPARSE_BACKEND_VERSION)
        failures: list[PassFailure] = []
        if request.cancellation is not None and request.cancellation():
            failures.append(_failure(request, started, FailureCode.CANCELLED, "cancelled before extraction", page_range=None))
            return _result(reference, [], failures, started)
        data = source_bytes(request.source)
        try:
            stats = _parser().is_complex(data)
        except Exception as exc:
            failures.append(
                _failure(
                    request,
                    started,
                    FailureCode.INVALID_INPUT,
                    f"liteparse cannot read source {request.source.uri!r}: {type(exc).__name__}: {exc}",
                    page_range=None,
                )
            )
            return _result(reference, [], failures, started)
        page_count = len(stats)
        window = _resolve_window(request.page_range, page_count)
        if window is None:
            failures.append(
                _failure(
                    request,
                    started,
                    FailureCode.INVALID_INPUT,
                    "requested page range is outside the document" if page_count else "source has no pages to convert",
                    page_range=request.page_range,
                )
            )
            return _result(reference, [], failures, started)
        first, last = window
        deadline = started + request.timeout_s if request.timeout_s is not None else None
        kept: list[PageResult] = []
        used_chars = 0
        for number in range(first, last + 1):
            if request.cancellation is not None and request.cancellation():
                failures.append(
                    _failure(
                        request,
                        started,
                        FailureCode.CANCELLED,
                        f"cancelled before page {number}",
                        page_range=PageRange(start=first, end=last),
                    )
                )
                break
            if deadline is not None and monotonic() >= deadline:
                failures.append(
                    _failure(
                        request,
                        started,
                        FailureCode.TIMEOUT,
                        f"time budget exhausted at page {number}",
                        page_range=PageRange(start=first, end=last),
                    )
                )
                break
            try:
                parsed = _parse_page(data, number, **self._option_kwargs)
            except Exception as exc:  # per-page failures are data, never raised
                failures.append(
                    _failure(
                        request,
                        started,
                        FailureCode.BACKEND_ERROR,
                        f"page {number}: {type(exc).__name__}: {exc}",
                        page_range=PageRange(start=number, end=number),
                    )
                )
                continue
            blocks, assets = _page_surface(
                parsed,
                number,
                self._seen_texts,
                images=self._extracts_images(),
            )
            if self._has_vector_graphics():
                blocks = _append_table_chunks(
                    blocks,
                    number=number,
                    lines=parsed.lines,
                    items=parsed.items,
                    page_width=parsed.width,
                    page_height=parsed.height,
                    shapes=parsed.shapes,
                )
            used_chars += sum(len(block.content) for block in blocks)
            if request.max_output_chars is not None and used_chars > request.max_output_chars:
                failures.append(
                    _failure(
                        request,
                        started,
                        FailureCode.BUDGET_EXCEEDED,
                        f"output budget of {request.max_output_chars} chars exceeded at page {number}",
                        page_range=PageRange(start=first, end=last),
                    )
                )
                break
            kept.append(PageResult(page_number=number, blocks=blocks, assets=assets, diagnostics=_image_diagnostics(stats, number, self._extracts_images())))
        return _result(reference, kept, failures, started)

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        """Cheap text-layer pass: real per-page text/image/OCR signals, no conversion."""
        data = source_bytes(source)
        try:
            stats = _parser().is_complex(data)
        except Exception as exc:  # unsupported/undecodable input → typed, never raw
            msg = f"liteparse cannot inspect source {source.uri!r}: {type(exc).__name__}: {exc}"
            raise BackendError(msg) from exc
        signals = [
            PageSignal(
                page_number=entry.page_number,
                has_native_text=not entry.needs_ocr,
                text_chars=entry.text_length,
                image_count=entry.image_block_count,
                blank=entry.text_length == 0,
                replacement_char_ratio=1.0 if entry.is_garbled else None,
            )
            for entry in stats
        ]
        return AnalysisResult(
            source_hash=hashlib.sha256(data).hexdigest(),
            page_count=len(stats),
            signals=signals,
        )

    def _has_vector_graphics(self) -> bool:
        return bool(self._option_kwargs.get("extract_vector_graphics"))

    def _extracts_images(self) -> bool:
        """Whether the document's images are extracted (ON unless the caller opts out)."""
        return bool(self._option_kwargs.get(EXTRACT_IMAGES_OPTION))

    def _make_parser(self, **overrides: str | int | float | bool) -> LiteParse:
        """A parser carrying the caller's format options plus this call's overrides."""
        return _parser(**{**self._option_kwargs, **overrides})


def _coerce_option(value: str | int | float | bool) -> str | int | float | bool:
    """Delegate to the shared coercion (pipeline.options) — one rule, not two."""
    return coerce_option_value(value)


def create(config: BackendConfig) -> DocumentBackend:
    """Provider entry for the light factory — the sanctioned heavy boundary."""
    return LiteparseBackend(config)


def _parse_page(data: bytes, page_number: int, **overrides: str | int | float | bool) -> _ParsedPage:
    """One page's rendered text plus its items, vector graphics and images."""
    result = _parser(target_pages=str(page_number), **overrides).parse(data)
    if not result.pages:
        msg = f"liteparse returned no content for page {page_number}"
        raise RuntimeError(msg)
    page = result.pages[0]
    rendered = page.markdown or page.text or ""
    if not isinstance(rendered, str):
        msg = f"unexpected page content type: {type(rendered).__name__}"
        raise TypeError(msg)
    items = [item for item in (getattr(page, "text_items", None) or []) if str(getattr(item, "text", "") or "")]
    height = getattr(page, "height", 0.0)
    width = getattr(page, "width", 0.0)
    lines, shapes = _vector_graphics(page)
    return _ParsedPage(
        text=rendered,
        items=items,
        height=float(height) if isinstance(height, int | float) else 0.0,
        width=float(width) if isinstance(width, int | float) else 0.0,
        lines=lines,
        shapes=shapes,
        images=_page_images(result, page_number),
    )


def _page_images(result: object, page_number: int) -> list[ImageLike]:
    """The images the engine extracted for one page.

    The engine returns the document's images on the PARSE RESULT, not on the
    page, so they are filtered by the page they belong to. A parse without
    ``extract_images`` carries no images at all.
    """
    raw = cast(list[ImageLike], getattr(result, "images", None) or [])
    return [image for image in raw if getattr(image, "page", None) == page_number]


def _image_diagnostics(stats: list[object], page_number: int, extracts_images: bool) -> list[Diagnostic]:
    """The page's record of images that were NOT extracted (pc-a14).

    The count comes from the inspection pass the conversion already runs, so
    the fact needs no extra work: the engine counted the page's image blocks
    whether or not it was asked for their payloads. When the payloads were
    requested, there is nothing to report.
    """
    if extracts_images:
        return []
    entry = next((item for item in stats if getattr(item, "page_number", None) == page_number), None)
    count = int(getattr(entry, "image_block_count", 0) or 0)
    if count <= 0:
        return []
    return [
        Diagnostic(
            level=DiagnosticLevel.WARNING,
            code=IMAGES_NOT_EXTRACTED_CODE,
            message=f"{count} image(s) on this page were not extracted: image extraction was switched off",
        )
    ]


def _page_surface(
    parsed: _ParsedPage,
    number: int,
    seen_texts: set[str],
    *,
    images: bool,
) -> tuple[list[StructuredChunk], list[ExtractedAsset]]:
    """The page's blocks in reading order, with the figure surface merged in.

    A figure takes its place by its top edge against the text blocks'
    baselines — both in the viewport frame (top-left origin, 72 DPI), so the
    comparison is direct. The merged list is renumbered: a block's id and its
    reading order ARE its position on the page, and a figure pushes the text
    blocks below it down.
    """
    if parsed.items:
        positioned = positioned_chunks_for_page(
            parsed.items,
            page_number=number,
            page_height=parsed.height,
            seen_texts=seen_texts,
        )
    else:
        positioned = [(chunk, 0.0) for chunk in _fallback_chunks(number, parsed.text)]
    figures = figures_for_page(parsed.images, page_number=number) if images else []
    if not figures:
        return [chunk for chunk, _y in positioned], []
    entries: list[tuple[float, int, object]] = [(y, 0, chunk) for chunk, y in positioned]
    entries.extend((figure.top, 1, figure) for figure in figures)
    entries.sort(key=lambda entry: entry[0])
    blocks: list[StructuredChunk] = []
    assets: list[ExtractedAsset] = []
    for index, (_y, _tag, payload) in enumerate(entries):
        if isinstance(payload, Figure):
            blocks.append(figure_chunk(payload, page_number=number, index=index))
            assets.append(payload.asset)
        else:
            blocks.append(_renumbered(cast(StructuredChunk, payload), page_number=number, index=index))
    return blocks, assets


def _renumbered(chunk: StructuredChunk, *, page_number: int, index: int) -> StructuredChunk:
    """The chunk with its position-derived id and reading order refreshed."""
    return chunk.model_copy(update={"id": f"liteparse-p{page_number}-b{index}", "reading_order": index})


def _vector_graphics(page: object) -> tuple[list[VectorLineLike], list[VectorShapeLike]]:
    """Read the page's ``VectorGraphics`` record into a ``(lines, shapes)`` pair.

    liteparse hands back a dataclass whose ``lines``/``shapes`` are ATTRIBUTES;
    a page converted without the option carries ``None``, which yields the empty
    pair (issue #7: reading the record dict-style made every table page fail).
    """
    raw = getattr(page, "vector_graphics", None)
    if raw is None:
        return [], []
    record = cast(VectorGraphicsLike, raw)
    return list(record.lines), list(record.shapes)


def _append_table_chunks(
    blocks: list[StructuredChunk],
    *,
    number: int,
    lines: list[VectorLineLike],
    items: list[TextItemLike],
    page_width: float,
    page_height: float,
    shapes: list[VectorShapeLike] | None = None,
) -> list[StructuredChunk]:
    """Append one ``ChunkKind.TABLE`` per surviving table region to the page's blocks."""
    if not lines or page_width <= 0:
        return blocks
    # Heading-classified lines are structural separators: a bold header row or
    # an intervening section heading ends a table run (pc-4u7.42). Curved vector
    # shapes mark a page as figure content, which carries no tables at all.
    regions = detect_table_regions(
        lines,
        items,
        page_width=page_width,
        separators=heading_ys(items),
        shapes=shapes or (),
    )
    next_index = len(blocks)
    for _y_bounds, rows in regions:
        if not any(cell.strip() for row in rows for cell in row):
            continue
        blocks.append(
            StructuredChunk(
                id=f"liteparse-p{number}-b{next_index}",
                kind=ChunkKind.TABLE,
                content="",
                page_number=number,
                reading_order=next_index,
                metadata={"backend": "liteparse"},
                # The IR documents rows as tuple-of-tuples; consumers convert
                # (a downstream consumer's TABLE element takes list[list[str]]).
                rows=tuple(tuple(cell for cell in row) for row in rows),
            )
        )
        next_index += 1
    _ = page_height  # reserved for future position-aware insertion
    return blocks


def _parser(**overrides: str | int | float | bool) -> LiteParse:
    """A fresh quiet parser (construction is config-only; the work is in parse())."""
    return LiteParse(**{**_PARSER_KWARGS, **overrides})


def _fallback_chunks(page_number: int, content: str) -> list[StructuredChunk]:
    """The blob mapping: one paragraph per page, for pages without item data."""
    return [
        StructuredChunk(
            id=f"liteparse-p{page_number}-b0",
            kind=ChunkKind.PARAGRAPH,
            content=content,
            page_number=page_number,
            reading_order=0,
            metadata={"backend": "liteparse"},
        )
    ]


def _resolve_window(page_range: PageRange | None, page_count: int) -> tuple[int, int] | None:
    """Resolve the requested window against the document; ``None`` means invalid."""
    if page_count == 0:
        return None
    if page_range is None:
        return 1, page_count
    if page_range.start > page_count:
        return None
    return page_range.start, min(page_range.end, page_count)


def source_bytes(source: SourceDocument) -> bytes:
    """Raw payload: in-memory ``content``, else a local ``file://`` read."""
    if source.content is not None:
        return source.content
    if "://" in source.uri and not source.uri.startswith("file://"):
        msg = f"source {source.uri!r} must carry in-memory content (only file:// URIs are read from disk)"
        raise BackendError(msg)
    path = path_from_file_uri(source.uri) if source.uri.startswith("file://") else Path(source.uri)
    try:
        return path.read_bytes()
    except OSError as exc:
        msg = f"cannot read source {source.uri!r}: {exc}"
        raise BackendError(msg) from exc


def _failure(
    request: ConversionRequest,
    started: float,
    code: FailureCode,
    detail: str,
    *,
    page_range: PageRange | None,
) -> PassFailure:
    """One typed failure record (ADR-0001 §7) for the processing trace."""
    return PassFailure(
        code=code,
        pass_kind=PassKind.NATIVE,
        page_range=page_range,
        backend="liteparse",
        backend_version=LITEPARSE_BACKEND_VERSION,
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
