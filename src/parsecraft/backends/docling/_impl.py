"""Heavy Docling implementation — ``docling_rs`` imported at top level.

Loaded only from the light factory at instantiation (``importlib``-based,
never an inline import). Conversion-verified against docling.rs 2.55.4 on
2026-10-31 for PDF, HTML and DOCX (Markdown/plain-text withdrawn 2026-10-30:
marko table-matcher CPU spin — see ``_DECLINED_MEDIA_TYPES``; the guard is
kept unchanged until retested against the Rust engine).

PDF/image conversion needs the ONNX layout models (about 1.4 GB measured
into the docling.rs model cache): without them the converter raises, and
``convert()`` maps that to a typed ``BACKEND_ERROR`` naming
``docling_rs.download_models()``. Models are never downloaded implicitly.

Design notes:
- ``analyze()`` stays cheap: PDFs are probed with ``pypdfium2`` (a docling
  dependency), text formats are measured directly — no models are loaded and
  nothing is downloaded.
- ``convert()`` runs one ``DocumentConverter`` pass over the requested
  ``page_range`` (docling accepts it on ``convert``), maps docling items to
  typed IR chunks per page, and enforces cancellation, the timeout deadline,
  and the output budget between items. A document that yields no chunks still
  returns the requested pages as empty ``PageResult``s so the executor's
  page-number check holds.
- Picture items become figure surface (pc-sc9): a picture that carries a
  crop (``image`` as a ``data:`` URI, e.g. from ``keep_picture_images``)
  yields one ``ExtractedAsset`` plus one FIGURE chunk whose metadata links
  the chunk to the asset via ``asset_id`` — the same shape the mineru
  backend emits. A picture without a crop (``keep_picture_images=false``)
  is skipped; a document without pictures is unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import threading
from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import cast

import pypdfium2 as pdfium  # base dependency (ADR-0008 d10), not an extra
from docling_core.types.doc.document import DoclingDocument, PictureItem, TableItem, TextItem  # ty: ignore[unresolved-import]
from docling_rs import ConversionResult, DocumentConverter, DocumentStream  # ty: ignore[unresolved-import]

from parsecraft import paths
from parsecraft.backends.docling.docling import DESCRIPTOR, DOCLING_BACKEND_VERSION, DOCLING_OPTION_KEYS
from parsecraft.backends.errors import BackendError
from parsecraft.backends.options import (
    EXTRACT_IMAGES_OPTION,
    IMAGES_NOT_EXTRACTED_CODE,
    coerce_option_value,
    extract_images_enabled,
    unknown_option_message,
)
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
    AssetKind,
    BBox,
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
from parsecraft.ir.signals import measured_signal

#: docling item label -> IR chunk kind (default ``PARAGRAPH`` for text items).
#: ``result.document`` is a genuine docling-core ``DoclingDocument`` either
#: way, so this mapping is engine-independent.
_LABEL_KINDS: dict[str, ChunkKind] = {
    "title": ChunkKind.HEADING,
    "section_header": ChunkKind.HEADING,
    "paragraph": ChunkKind.PARAGRAPH,
    "text": ChunkKind.PARAGRAPH,
    "list_item": ChunkKind.LIST,
    "code": ChunkKind.CODE,
    "formula": ChunkKind.FORMULA,
    "table": ChunkKind.TABLE,
    "caption": ChunkKind.CAPTION,
    "page_header": ChunkKind.HEADER,
    "page_footer": ChunkKind.FOOTER,
    "footnote": ChunkKind.UNKNOWN,
    "reference": ChunkKind.UNKNOWN,
    "document_index": ChunkKind.UNKNOWN,
}

_PDF_MEDIA_TYPE = "application/pdf"

#: Options the executor injects into every backend's map and that are NOT
#: docling constructor keywords. ``pipeline/executor.py`` builds
#: ``{"offline": offline, **backend_options}``, so forwarding the map wholesale
#: dies with ``TypeError: DocumentConverter.__init__() got an unexpected
#: keyword argument 'offline'`` (verified). ``offline`` is a request fact
#: smuggled through an untyped map; here it is accepted and dropped.
_INJECTED_OPTION_KEYS: frozenset[str] = frozenset({"offline"})

#: The options the ADAPTER reads itself and never forwards to the engine's
#: constructor. ``extract_images`` is the shared figure-surface knob: the
#: engine has no such keyword, and the adapter decides whether the picture
#: assets exist at all.
_BACKEND_ONLY_OPTION_KEYS: frozenset[str] = frozenset({EXTRACT_IMAGES_OPTION})

#: Text types this backend declines at ``convert()``: under the Python engine
#: both reach the marko table matcher, which spins without timeout on
#: pipe-heavy content (2026-10-30), so they route to the dependency-free
#: native family instead. Kept unchanged until retested against Rust.
#: The value names the redirect target for the failure detail.
_DECLINED_MEDIA_TYPES: dict[str, str] = {
    "text/markdown": "native-markdown",
    "text/plain": "native-text",
}
#: Substring of the docling.rs ``ConversionError`` raised when the ONNX layout
#: models are absent (verified against the real package with an empty model
#: cache): the message names ``.models/layout_heron.onnx`` and the
#: ``DOCLING_LAYOUT_ONNX`` override.
# Fragment, not the full sentence: the real error embeds a platform-dependent
# model-cache path (`.models/...` vs an absolute cache dir), so exact-match is
# rejected and matching stays on this stable core.
_MODEL_NOT_FOUND_FRAGMENTS = "model not found at"
#: The engine's typed OCR-availability fact (docling-rs >= 2.86.3): the
#: conversion result carries ``ocr_status`` — ``"available"``,
#: ``"unavailable"`` (the OCR models could not be loaded, so the conversion
#: went on without them) or ``None`` (nothing asked for OCR) — plus
#: ``ocr_unavailable_reason``, the load error behind an ``"unavailable"``.
#:
#: This is where the fact comes from now (pc-b4w): the engine states it, and
#: the reason arrives with it. An engine older than the typed fact has no
#: such attribute at all, which is why the read below needs a sentinel
#: default rather than ``None`` — on a modern engine ``None`` is a fact
#: ("nothing asked for OCR"), and on an old engine it is the absence of one.
_OCR_STATUS_ABSENT = object()
#: The engine's own vocabulary for the two statuses it reports today
#: (``OcrStatus::as_str`` upstream): the models were there, or they could
#: not be loaded. The upstream type is ``#[non_exhaustive]``, so a third
#: status may appear — one the adapter must NOT read as "the models were
#: there" (see :func:`_ocr_availability`).
_ENGINE_OCR_AVAILABLE = "available"
_ENGINE_OCR_UNAVAILABLE = "unavailable"
#: Pre-2.86.3 fallback: the stderr warning the engine printed when the ONNX
#: OCR models were absent while the layout models were present (verified
#: against the real package with a partial model cache, pc-04u): the engine
#: prints ``warning: OCR model unavailable (ocr: load .models/ocr_rec_en.onnx
#: ...); continuing without OCR ...`` and still returns success — empty
#: scanned pages, no exception, no programmatic API.
#:
#: Kept for an engine that does not expose the typed fact: for such an engine
#: that warning line was the ONLY signal the condition existed, and dropping
#: it would leave every scanned page silently empty. It goes with the engine
#: floor that follows the typed fact's publication.
# Same upstream-wording coupling class as ``_MODEL_NOT_FOUND_FRAGMENTS``
# above: the full line embeds cache paths and model file names that drift per
# platform and release, so matching stays on this stable headline fragment.
_OCR_UNAVAILABLE_FRAGMENT = "OCR model unavailable"


class _OcrState(StrEnum):
    """What the adapter concluded about the OCR models for one conversion.

    The adapter's own vocabulary, not the engine's: the engine's status set
    is open (its type is ``#[non_exhaustive]`` upstream), so an unrecognised
    engine status becomes :attr:`UNKNOWN` — never a good state.
    """

    #: The models were there, or nothing asked for OCR.
    AVAILABLE = "available"
    #: The models could not be loaded, so the pages came back empty.
    UNAVAILABLE = "unavailable"
    #: The engine reported a status this adapter does not know.
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class _OcrAvailability:
    """What the engine said about the OCR models for one conversion."""

    #: The adapter's conclusion about the models.
    state: _OcrState
    #: The engine's own load error behind an UNAVAILABLE state.
    reason: str | None = None
    #: The status the engine reported, when it is not one the adapter knows.
    status: str | None = None


#: The OCR models were there (or nothing asked for OCR).
_OCR_AVAILABLE = _OcrAvailability(state=_OcrState.AVAILABLE)
#: The dup2 capture window is process-global (fd 2 has no thread affinity),
#: so concurrent converts serialize their capture instead of interleaving
#: each other's output (pc-04u).
_CAPTURE_LOCK = threading.Lock()
#: One converter per option set, keyed by the resolved options: docling.rs loads
#: its pipelines inside the converter, so two option sets sharing one instance
#: would serve the second caller the first caller's switches (pc-fwn).
_CONVERTERS: dict[tuple[tuple[str, str | int | float | bool], ...], DocumentConverter] = {}
#: Diagnostic code for "the caller turned OCR off and this page came back
#: empty" — distinct from ``docling-ocr-unavailable`` (models missing) because
#: the fix is different: turn the option back on, not download anything.
_OCR_DISABLED_CODE = "docling-ocr-disabled"
#: Diagnostic code for "the engine reported an OCR status this adapter does not
#: know" — neither "the models were missing" nor "the models were there" can
#: be claimed, so the adapter says what it knows.
_OCR_STATUS_UNKNOWN_CODE = "docling-ocr-status-unknown"


class DoclingBackend:
    """Instantiated Docling backend: cheap structural analyze + paged convert."""

    name = DESCRIPTOR.name
    capabilities = DESCRIPTOR.capabilities

    def __init__(self, config: BackendConfig) -> None:
        self._config = config
        self._options = converter_options(config.options)
        #: The shared figure-surface knob: OFF means the picture assets are
        #: not produced at all, and the pages that held pictures say so.
        self._extract_images = extract_images_enabled(config.options)

    def convert(self, request: ConversionRequest) -> BackendResult:
        """Bound-checked conversion into typed IR (never raises)."""
        started = monotonic()
        reference = BackendRef(name=self.name, version=DOCLING_BACKEND_VERSION)
        ocr_disabled = self._options.get("do_ocr", True) is False
        redirect = _DECLINED_MEDIA_TYPES.get(request.source.media_type or "")
        if redirect is not None:
            return _result(
                reference,
                [],
                [
                    _failure(
                        request,
                        started,
                        FailureCode.BACKEND_ERROR,
                        f"docling declines {request.source.media_type} sources "
                        "(marko table-matcher CPU spin on pipe-heavy content, 2026-10-30); "
                        f"convert with {redirect} instead",
                    )
                ],
                started,
            )
        if request.cancellation is not None and request.cancellation():
            return _result(reference, [], [_failure(request, started, FailureCode.CANCELLED, "cancelled before conversion")], started)
        data = source_bytes(request.source)
        try:
            result, ocr = _convert_and_watch(data, request, self._options)
        except Exception as exc:  # docling_rs load/parse boundary — typed, never raw
            if _MODEL_NOT_FOUND_FRAGMENTS in str(exc):
                detail = (
                    "docling-rs layout models are missing: run docling_rs.download_models() once "
                    "(about 1.4 GB into the docling.rs model cache); PDF/image conversion needs "
                    f"them and models are never downloaded implicitly; original error: {exc}"
                )
            else:
                detail = f"docling conversion failed: {type(exc).__name__}: {exc}"
            return _result(reference, [], [_failure(request, started, FailureCode.BACKEND_ERROR, detail)], started)
        if request.timeout_s is not None and monotonic() - started > request.timeout_s:
            return _result(reference, [], [_failure(request, started, FailureCode.TIMEOUT, "conversion exceeded timeout_s")], started)
        page_heights = _pdf_page_heights(data, request.page_range) if request.source.media_type == _PDF_MEDIA_TYPE else {}
        pages, failure = _select(
            request,
            result.document,
            started,
            page_heights=page_heights,
            ocr=ocr,
            ocr_disabled=ocr_disabled,
            extract_images=self._extract_images,
        )
        failures = [] if failure is None else [failure]
        return _result(reference, pages, failures, started)

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        """Cheap per-page signals: page count + native text length, no models."""
        data = source_bytes(source)
        if source.media_type == _PDF_MEDIA_TYPE:
            signals = _pdf_signals(data)
        else:
            text = data.decode("utf-8", errors="replace")
            signals = [measured_signal(1, text, blank=not text.strip())]
        return AnalysisResult(
            source_hash=hashlib.sha256(data).hexdigest(),
            page_count=len(signals),
            signals=signals,
        )


def create(config: BackendConfig) -> DocumentBackend:
    """Instantiate the backend — the sanctioned heavy-import boundary."""
    # docling.rs parses office formats natively in Rust (verified: a real DOCX
    # converts with DOCLING_LIBREOFFICE_CMD pointing at garbage), so there is
    # no LibreOffice discovery and nothing to configure here.
    # Constructor options are validated eagerly: a bad option must fail here,
    # naming it, not several minutes into a conversion.
    converter_options(config.options)
    return DoclingBackend(config)


def converter_options(options: dict[str, str | int | float | bool]) -> dict[str, str | int | float | bool]:
    """The ``DocumentConverter`` keywords a caller may set, validated and coerced.

    Unknown keys are rejected rather than ignored: a silent drop turns
    ``--backend-option do_ocr=false`` into a no-op that looks like success.
    ``_INJECTED_OPTION_KEYS`` are accepted and dropped — the executor puts
    ``offline`` in every backend's map and it is not a constructor keyword.
    """
    resolved: dict[str, str | int | float | bool] = {}
    for key, raw in options.items():
        if key in _INJECTED_OPTION_KEYS:
            continue
        expected = DOCLING_OPTION_KEYS.get(key)
        if expected is None:
            # The same wording the registry uses (pc-23b): one message, so the
            # direct-factory path and the registry path read the same.
            msg = unknown_option_message("docling", key, tuple(DOCLING_OPTION_KEYS))
            raise BackendError(msg)
        typed = _typed_option(key, raw, expected)
        if key in _BACKEND_ONLY_OPTION_KEYS:
            # Validated, then kept: the adapter reads it, the engine never
            # sees it (the engine has no such constructor keyword).
            continue
        resolved[key] = typed
    return resolved


def _typed_option(key: str, raw: str | int | float | bool, expected: type) -> str | int | float | bool:
    """Coerce one option to its declared type, or fail naming the option."""
    value = coerce_option_value(raw)
    if expected is bool:
        if not isinstance(value, bool):
            msg = f"docling option {key!r} must be a boolean (true/false), got {raw!r}"
            raise BackendError(msg)
        return value
    if expected is float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            msg = f"docling option {key!r} must be a number, got {raw!r}"
            raise BackendError(msg)
        return float(value)
    if not isinstance(value, str):
        msg = f"docling option {key!r} must be text, got {raw!r}"
        raise BackendError(msg)
    return value


def _pdf_signals(data: bytes) -> list[PageSignal]:
    """Per-page page count and native text length via pypdfium2 (no models)."""
    document = pdfium.PdfDocument(data)
    try:
        signals: list[PageSignal] = []
        for index in range(len(document)):
            page = document[index]
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_range()
            finally:
                textpage.close()
                page.close()
            signals.append(
                PageSignal(
                    page_number=index + 1,
                    has_native_text=bool(text.strip()),
                    text_chars=len(text),
                    image_count=0,
                    blank=not text.strip(),
                )
            )
        return signals or [PageSignal(page_number=1, has_native_text=False, text_chars=0, image_count=0, blank=True)]
    finally:
        document.close()


def _pdf_page_heights(data: bytes, page_range: PageRange | None) -> dict[int, float]:
    """Point height of each requested page via pypdfium2, for bbox y-flipping.

    docling reports provenance bboxes in a BOTTOMLEFT (y-up) frame while the
    IR ``BBox`` convention follows the raster top-left (y-down) frame the
    mineru backend emits, so flipping needs the page height — which the
    engine does not expose (``ConversionResult.input`` carries only
    ``file``, probed 2026-11-03). pypdfium2 is a docling dependency already
    used by ``_pdf_signals`` and ``get_size`` renders nothing, so the pass
    is cheap. Any pypdfium2 failure (docling repairs damaged PDFs that
    pypdfium2 still rejects) degrades to ``{}`` — assets are emitted with
    ``bbox=None`` rather than dropped (pc-sc9).
    """
    try:
        document = pdfium.PdfDocument(data)
    except Exception:  # noqa: BLE001 — any pypdfium2 parse failure means no heights
        return {}
    numbers = range(1, len(document) + 1) if page_range is None else range(page_range.start, page_range.end + 1)
    heights: dict[int, float] = {}
    try:
        for number in numbers:
            if number < 1 or number > len(document):
                continue
            page = document[number - 1]
            try:
                heights[number] = float(page.get_size()[1])
            finally:
                page.close()
    except Exception:  # noqa: BLE001 — a half-read table is worse than none
        return {}
    finally:
        document.close()
    return heights


def _convert_and_watch(
    data: bytes,
    request: ConversionRequest,
    options: dict[str, str | int | float | bool],
) -> tuple[ConversionResult, _OcrAvailability]:
    """One docling pass plus what the engine said about the OCR models.

    The engine states the fact itself (``result.ocr_status``, pc-b4w); the
    stderr capture is kept because an engine OLDER than that fact has no
    other way to say it — docling-rs emits engine warnings on the process
    stderr (fd 2) only, with no Python-logging bridge, no return value and no
    exception (probed 2026-10-31, pc-04u). The capture window redirects fd 2
    into a temp file around the convert call (process-global, hence
    ``_CAPTURE_LOCK``) and replays everything it caught back to the real
    stderr afterwards: parsecraft observes the warning, it never swallows it.

    The replay sits inside the ``finally`` on purpose: a pass that RAISES has
    already printed whatever the engine wanted to say, and moving the replay
    after the capture block would drop exactly those bytes (measured: an
    engine warning followed by a layout failure reached nothing on stderr
    before this ordering, pc-04u).
    """
    blob = b""
    with _CAPTURE_LOCK:
        backup = os.dup(2)
        with tempfile.TemporaryFile(dir=paths.temp_dir()) as sink:
            os.dup2(sink.fileno(), 2)
            try:
                result = _convert(data, request, options)
            finally:
                sys.stderr.flush()
                os.dup2(backup, 2)
                os.close(backup)
                sink.seek(0)
                blob = sink.read()
                if blob:
                    _replay_stderr(blob)
    return result, _ocr_availability(result, blob)


def _ocr_availability(result: ConversionResult, blob: bytes) -> _OcrAvailability:
    """Whether the OCR models were missing for this conversion, and why.

    The engine's typed fact comes first (docling-rs >= 2.86.3): it states
    whether the OCR models were there and carries the load error behind an
    "unavailable". Only an engine that does not expose the fact at all falls
    back to the warning it printed on stderr — for such an engine that string
    was the only signal there was, and the pages it emptied would otherwise
    come back silently empty.

    A status the adapter does not know is NOT read as "the models were
    there": the upstream status type is open, so a new status would silence
    the diagnostic that explains an empty page. Such a status is reported as
    what it is — unrecognised — instead of as "the models were missing"
    (which may be false) or as nothing (which is silent).
    """
    status = getattr(result, "ocr_status", _OCR_STATUS_ABSENT)
    if status is _OCR_STATUS_ABSENT:
        # An engine that predates the typed fact: its warning is all there is.
        if _OCR_UNAVAILABLE_FRAGMENT.encode() in blob:
            return _OcrAvailability(state=_OcrState.UNAVAILABLE)
        return _OCR_AVAILABLE
    if status is None:
        return _OCR_AVAILABLE  # nothing asked for OCR: no page was emptied by a model
    if status == _ENGINE_OCR_UNAVAILABLE:
        reason = cast("str | None", getattr(result, "ocr_unavailable_reason", None))
        return _OcrAvailability(state=_OcrState.UNAVAILABLE, reason=reason)
    if status == _ENGINE_OCR_AVAILABLE:
        return _OCR_AVAILABLE
    # A status this adapter does not know is NOT read as "the models were
    # there": the upstream status type is open, so a new status would
    # silence the diagnostic that explains an empty page.
    return _OcrAvailability(state=_OcrState.UNKNOWN, status=str(status))


def _convert(data: bytes, request: ConversionRequest, options: dict[str, str | int | float | bool]) -> ConversionResult:
    """Run one docling.rs pass; ``page_range`` is passed only for PDFs."""
    uri = request.source.uri
    name = (_local_path(uri) if uri.startswith("file://") else Path(uri)).name or "document"
    stream = DocumentStream(name=name, stream=BytesIO(data))
    converter = _converter(options)
    if request.source.media_type == _PDF_MEDIA_TYPE and request.page_range is not None:
        return converter.convert(stream, page_range=(request.page_range.start, request.page_range.end))
    return converter.convert(stream)


def _replay_stderr(blob: bytes) -> None:
    """Write captured bytes back to fd 2, handling short writes."""
    view = memoryview(blob)
    while view:
        written = os.write(2, view)
        view = view[written:]


def _converter(options: dict[str, str | int | float | bool]) -> DocumentConverter:
    """One converter per option set; docling.rs pipelines load lazily inside it."""
    key = tuple(sorted(options.items()))
    converter = _CONVERTERS.get(key)
    if converter is None:
        converter = DocumentConverter(**options)
        _CONVERTERS[key] = converter
    return converter


def _select(
    request: ConversionRequest,
    document: DoclingDocument,
    started: float,
    *,
    page_heights: dict[int, float],
    ocr: _OcrAvailability = _OCR_AVAILABLE,
    ocr_disabled: bool = False,
    extract_images: bool = True,
) -> tuple[list[PageResult], PassFailure | None]:
    """Map docling items to typed chunks and figure assets per page.

    Picture items with a crop become one ``ExtractedAsset`` plus one FIGURE
    chunk linking it via ``metadata["asset_id"]`` (mineru parity, pc-sc9);
    the chunk counts as a block, so a figure-only page is NOT empty and the
    ``docling-ocr-disabled`` / ``docling-ocr-unavailable`` page diagnostics
    (which fire on empty pages only) stay quiet — those messages claim the
    page "came back empty", which a page with a figure did not.
    """
    blocks: dict[int, list[StructuredChunk]] = {}
    assets: dict[int, list[ExtractedAsset]] = {}
    #: The pictures the caller's switch kept out, per page — the pages that
    #: say so instead of looking empty.
    skipped: dict[int, int] = {}
    used_chars = 0
    for item, _level in document.iterate_items():
        if request.cancellation is not None and request.cancellation():
            return _filled_pages(blocks, assets, request.page_range, ocr, ocr_disabled, skipped), _failure(
                request, started, FailureCode.CANCELLED, "cancelled between items"
            )
        page_number = item.prov[0].page_no if item.prov else 1
        if isinstance(item, PictureItem):
            if not extract_images:
                # The caller switched the figure surface off: the picture is
                # not extracted, and the page says so (pc-a14).
                skipped[page_number] = skipped.get(page_number, 0) + 1
                continue
            mapped = _picture_item(
                item,
                document,
                page_number,
                asset_index=len(assets.get(page_number, [])),
                chunk_index=len(blocks.get(page_number, [])),
                page_height=page_heights.get(page_number),
            )
            if mapped is not None:
                chunk, asset = mapped
                if request.page_range is not None and not (request.page_range.start <= page_number <= request.page_range.end):
                    continue
                if request.max_output_chars is not None and used_chars + len(chunk.content) > request.max_output_chars:
                    return _filled_pages(blocks, assets, request.page_range, ocr, ocr_disabled, skipped), _failure(
                        request, started, FailureCode.BUDGET_EXCEEDED, "max_output_chars budget reached"
                    )
                used_chars += len(chunk.content)
                chunks = blocks.setdefault(page_number, [])
                chunks.append(chunk)
                assets.setdefault(page_number, []).append(asset)
            continue
        content, kind, rows, metadata = _item_content(item, document)
        if not content:
            continue
        if request.page_range is not None and not (request.page_range.start <= page_number <= request.page_range.end):
            continue
        if request.max_output_chars is not None and used_chars + len(content) > request.max_output_chars:
            return _filled_pages(blocks, assets, request.page_range, ocr, ocr_disabled, skipped), _failure(
                request, started, FailureCode.BUDGET_EXCEEDED, "max_output_chars budget reached"
            )
        used_chars += len(content)
        chunks = blocks.setdefault(page_number, [])
        chunks.append(
            StructuredChunk(
                id=f"docling-{page_number}-b{len(chunks)}",
                kind=kind,
                content=content,
                page_number=page_number,
                reading_order=len(chunks),
                rows=rows,
                metadata=metadata,
            )
        )
    return _filled_pages(blocks, assets, request.page_range, ocr, ocr_disabled, skipped), None


def _picture_item(
    item: PictureItem,
    document: DoclingDocument,
    page_number: int,
    *,
    asset_index: int,
    chunk_index: int,
    page_height: float | None,
) -> tuple[StructuredChunk, ExtractedAsset] | None:
    """Figure chunk + asset for one cropped picture, ``None`` when uncropped.

    The asset URI is the engine's crop ``data:`` URI verbatim; ``sha256``
    hashes the DECODED payload bytes (mineru parity — it hashes the PNG
    bytes, not a serialization of them). Pictures without a crop
    (``keep_picture_images=false``) and pictures with unusable crop data
    are skipped entirely: no asset, no chunk — a figure chunk without its
    asset would dangle.
    """
    uri, payload = _crop_payload(item)
    if uri is None or payload is None:
        return None
    asset = ExtractedAsset(
        id=f"docling-{page_number}-a{asset_index}",
        kind=AssetKind.IMAGE,
        media_type=str(getattr(item.image, "mimetype", None) or "image/png"),
        uri=uri,
        bbox=_bbox_from_prov(item.prov[0], page_height) if item.prov else None,
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    caption = ""
    caption_text = getattr(item, "caption_text", None)
    if callable(caption_text):
        caption = str(caption_text(document) or "").strip()
    chunk = StructuredChunk(
        id=f"docling-{page_number}-b{chunk_index}",
        kind=ChunkKind.FIGURE,
        content=caption,
        page_number=page_number,
        reading_order=chunk_index,
        metadata={"backend": DESCRIPTOR.name, "asset_id": asset.id},
    )
    return chunk, asset


def _crop_payload(item: PictureItem) -> tuple[str | None, bytes | None]:
    """The crop ``(data URI, decoded bytes)``, or ``(None, None)`` when unusable."""
    image = getattr(item, "image", None)
    uri = str(getattr(image, "uri", None) or "")
    if image is None or not uri.startswith("data:"):
        return None, None
    try:
        return uri, base64.b64decode(uri.split("base64,", 1)[1], validate=True)
    except ValueError:  # binascii.Error subclasses ValueError — corrupt payloads vanish
        return None, None


def _bbox_from_prov(prov_item: object, page_height: float | None) -> BBox | None:
    """IR ``BBox`` from one provenance item; malformed boxes vanish (mineru parity).

    docling's provenance frame is BOTTOMLEFT (y-up, ``t > b``), the IR
    convention is the raster top-left frame (y-down, ``y1 > y0``), so the
    y coordinates flip using the page height. A TOPLEFT frame is taken as
    is; a missing ``coord_origin`` is assumed BOTTOMLEFT (the docling-core
    default today). Non-PDF sources have no page height, so their assets
    carry ``bbox=None`` rather than a box in an unverifiable frame.
    """
    bbox = getattr(prov_item, "bbox", None)
    if bbox is None:
        return None
    left, top = getattr(bbox, "l", None), getattr(bbox, "t", None)
    right, bottom = getattr(bbox, "r", None), getattr(bbox, "b", None)
    if None in (left, top, right, bottom):
        return None
    origin = getattr(bbox, "coord_origin", None)
    origin_name = getattr(origin, "name", None) or str(origin or "")
    if origin_name.endswith("TOPLEFT"):
        y0, y1 = float(top), float(bottom)
    else:  # BOTTOMLEFT, or an origin we do not recognize: current-engine default
        if page_height is None:
            return None
        y0, y1 = page_height - float(top), page_height - float(bottom)
    try:
        return BBox(x0=min(float(left), float(right)), y0=min(y0, y1), x1=max(float(left), float(right)), y1=max(y0, y1))
    except ValueError:
        return None


def _item_content(item: object, document: DoclingDocument) -> tuple[str, ChunkKind, tuple[tuple[str, ...], ...] | None, dict[str, str]]:
    """Text + chunk kind for one docling.rs item (tables export to Markdown).

    Table cells come from ``TableItem.data.grid`` — the structured grid
    backs the chunk's ``rows`` while ``content`` stays the Markdown export
    (the projection keeps rendering from ``content``).
    """
    if isinstance(item, TableItem):
        rows = tuple(tuple(cell.text for cell in row) for row in item.data.grid)
        return (item.export_to_markdown(document) or "").strip(), ChunkKind.TABLE, rows, {}
    if isinstance(item, TextItem):
        kind = _LABEL_KINDS.get(str(item.label), ChunkKind.PARAGRAPH)
        metadata = _heading_metadata(item)
        if kind is ChunkKind.LIST:
            metadata.update(_list_metadata(item))
        return (item.text or "").strip(), kind, None, metadata
    return "", ChunkKind.UNKNOWN, None, {}


def _list_metadata(item: TextItem) -> dict[str, str]:
    """The shared LIST convention, read from the item's own fields.

    docling's ``ListItem`` carries the two facts the convention asks for:
    ``enumerated`` says whether the item belongs to a numbered list (so
    ``list_type`` is ``ordered``) or a bulleted one, and ``marker`` is the
    symbol that prefixes the item — the number for an enumerated list, the
    bullet for the other. The marker's number is the item's ordinal, so
    ``item_index`` is the number behind it (pc-7vp).

    A model that carries neither field (an older docling) yields no
    metadata, and the chunk renders as its own text — a backend that cannot
    tell a bullet from a number must not invent one.
    """
    metadata: dict[str, str] = {}
    enumerated = getattr(item, "enumerated", None)
    if isinstance(enumerated, bool):
        metadata["list_type"] = "ordered" if enumerated else "bullet"
    marker = getattr(item, "marker", None)
    if isinstance(marker, str):
        digits = marker.strip().rstrip(".)]").strip()
        if digits.isdigit():
            metadata["item_index"] = str(int(digits) - 1)
    return metadata


def _heading_metadata(item: TextItem) -> dict[str, str]:
    """``heading_level`` for titles and section headers, nothing otherwise.

    Follows the house convention every other backend already uses: the
    author's own level goes into metadata unchanged. ``title`` is level 1;
    section headers carry ``item.level`` verbatim, clamped to 6 —
    ``ir.markdown`` only honours 1–6 and silently renders anything above
    as H2, so the clamp happens here, at the source (the `+1` docling's
    own Markdown exporter applies is a renderer convention and stays out
    of the IR). Only headings carry the key: ``item.level`` is ``None``
    (or absent) on every non-heading ``TextItem``, which falls out for free.
    """
    label = str(item.label)
    if label == "title":
        return {"heading_level": "1"}
    if label == "section_header":
        level = getattr(item, "level", None)
        if level is None:
            return {}
        return {"heading_level": str(min(int(level), 6))}
    return {}


def _filled_pages(
    blocks: dict[int, list[StructuredChunk]],
    assets: dict[int, list[ExtractedAsset]],
    page_range: PageRange | None,
    ocr: _OcrAvailability = _OCR_AVAILABLE,
    ocr_disabled: bool = False,
    skipped: dict[int, int] | None = None,
) -> list[PageResult]:
    """Every requested page, empty when docling produced no chunks for it.

    Pages holding figure assets but no text chunks appear in the list too:
    the page union covers both maps, so an asset-only page is never
    silently dropped from the result (pc-sc9). Assets themselves do not
    mute the diagnostics below — blocks do (a figure-only page produced
    visible content, so an "empty page" warning would be false).

    When the engine says the OCR models were missing, every page that came
    back empty carries a typed WARNING diagnostic naming the fix (and the
    engine's own load error, when it states one). Deliberately
    a page diagnostic, not a second global quality entry: ``degraded-blank-page``
    already fires from signal-based page classification (``routing/rules.py``)
    on both empty and OCR'd outcomes and cannot tell them apart, while this
    entry states the backend's capability state for exactly the pages the
    backend emptied (pc-04u).

    ``ocr_disabled`` covers the caller's own switch (pc-fwn): docling.rs prints
    no warning at all when ``do_ocr=False``, so without this a page the option
    emptied would come back silent — the shape pc-04u and pc-8ti exist to
    remove. The two never both fire: disabling OCR suppresses the warning.
    """
    numbers = (sorted(set(blocks) | set(assets)) or [1]) if page_range is None else list(range(page_range.start, page_range.end + 1))
    return [
        PageResult(
            page_number=number,
            blocks=blocks.get(number, []),
            assets=assets.get(number, []),
            diagnostics=_page_diagnostics(
                number,
                blocks,
                ocr=ocr,
                ocr_disabled=ocr_disabled,
                skipped=(skipped or {}).get(number, 0),
            ),
        )
        for number in numbers
    ]


def _page_diagnostics(
    number: int,
    blocks: dict[int, list[StructuredChunk]],
    *,
    ocr: _OcrAvailability,
    ocr_disabled: bool,
    skipped: int = 0,
) -> list[Diagnostic]:
    """The typed warnings a page that came back empty deserves, if any."""
    if skipped:
        # The page lost its pictures to the caller's switch. That is the
        # reason it looks empty, so that is what it says — the OCR
        # diagnostics below would blame the wrong thing.
        return [_images_not_extracted_diagnostic(skipped)]
    if blocks.get(number):
        return []
    if ocr_disabled:
        return [_ocr_disabled_diagnostic()]
    if ocr.state is _OcrState.UNAVAILABLE:
        return [_ocr_unavailable_diagnostic(ocr.reason)]
    if ocr.state is _OcrState.UNKNOWN:
        return [_ocr_status_unknown_diagnostic(ocr.status)]
    return []


def _images_not_extracted_diagnostic(count: int) -> Diagnostic:
    """The typed per-page warning for the pictures the caller's switch kept out."""
    return Diagnostic(
        level=DiagnosticLevel.WARNING,
        code=IMAGES_NOT_EXTRACTED_CODE,
        message=f"{count} image(s) were not extracted: the caller switched image extraction off",
    )


def _ocr_disabled_diagnostic() -> Diagnostic:
    """The typed per-page warning for a page the caller's ``do_ocr=false`` emptied."""
    return Diagnostic(
        level=DiagnosticLevel.WARNING,
        code=_OCR_DISABLED_CODE,
        message=("OCR disabled by backend option (do_ocr=false); this page has no text layer, so it came back empty — re-run with do_ocr=true to read it"),
    )


def _ocr_unavailable_diagnostic(reason: str | None) -> Diagnostic:
    """The typed per-page warning for the missing-OCR-models condition.

    ``reason`` is the engine's own load error when it states the fact itself
    (docling-rs >= 2.86.3): the diagnostic then names the file the engine
    could not load, which no matched string ever could.
    """
    message = (
        "docling-rs OCR models are missing: run docling_rs.download_models() once "
        "(about 1.4 GB into the docling.rs model cache); scanned pages and text "
        "inside images came back empty for this page"
    )
    if reason:
        message = f"{message}; the engine reported: {reason}"
    return Diagnostic(
        level=DiagnosticLevel.WARNING,
        code="docling-ocr-unavailable",
        message=message,
    )


def _ocr_status_unknown_diagnostic(status: str | None) -> Diagnostic:
    """The warning for an engine OCR status this adapter does not know.

    The engine's status type may grow (it is open upstream), so an
    unrecognised status means the adapter cannot conclude anything about
    the OCR models. It says exactly that, rather than claiming the models
    were missing (they may be there) or staying silent (the page came back
    empty and nothing explains it).
    """
    return Diagnostic(
        level=DiagnosticLevel.WARNING,
        code=_OCR_STATUS_UNKNOWN_CODE,
        message=(
            "the engine reported an OCR status this adapter does not recognise "
            f"({status!r}); whether the OCR models were available could not be "
            "established, so this page came back empty without a diagnosis — "
            "upgrade parsecraft, or report the status to the engine's project"
        ),
    )


def _failure(request: ConversionRequest, started: float, code: FailureCode, detail: str) -> PassFailure:
    return PassFailure(
        code=code,
        pass_kind=PassKind.NATIVE,
        page_range=request.page_range,
        backend=DESCRIPTOR.name,
        backend_version=DOCLING_BACKEND_VERSION,
        budget_s=request.timeout_s if request.timeout_s is not None else 0.0,
        elapsed_s=max(monotonic() - started, 0.0),
        detail=detail,
        occurred_at=utcnow(),
    )


def _result(reference: BackendRef, pages: list[PageResult], failures: list[PassFailure], started: float) -> BackendResult:
    return BackendResult(backend=reference, pages=pages, failures=failures, elapsed_s=max(monotonic() - started, 0.0))


def source_bytes(source: SourceDocument) -> bytes:
    """Raw bytes of a source document (``content`` or a local ``file://`` path)."""
    if source.content is not None:
        return source.content
    try:
        return _local_path(source.uri).read_bytes()
    except OSError as exc:
        msg = f"cannot read source {source.uri!r}: {exc}"
        raise BackendError(msg) from exc


def _local_path(uri: str) -> Path:
    """Filesystem path for a ``file://`` URI via the shared resolver."""
    return path_from_file_uri(uri)
