"""Heavy pandoc implementation — ``pypandoc`` imported at top level.

Loaded only from the light factory at instantiation (``importlib``-based,
never an inline import). Verified against the **pandoc 3.11 binary** on
2026-09-28 — see ``pandoc.py`` for the round-trip table and the licence
gate (ADR-0005: the binary is GPL-2.0-or-later; the MIT wrapper ships in
the optional ``pandoc`` extra only).

Design notes:
- **Single logical page.** Pandoc has no layout/pagination: the result is
  one ``PageResult``; a ``page_range`` starting beyond page 1 is a typed
  ``INVALID_INPUT`` record, and multi-page capabilities stay off.
- **Binary check at instantiation:** ``create()`` asks pypandoc for the
  pandoc version once, so a missing system binary surfaces as a typed
  ``BackendError`` at ``registry.create`` — not mid-convert.
- **Bounds:** cancellation and the timeout deadline are checked before the
  (single, blocking) conversion; the output budget is checked after it. A
  failing conversion is a typed ``BACKEND_ERROR`` record, never a raise.
- **``analyze()`` is a size proxy by design:** office containers are
  zipped XML, so plain text cannot be counted cheaply; ``text_chars`` is
  the byte length (always ≥ the native-text threshold for a real document,
  so routing stays native and never escalates a text-bearing format to
  OCR). Documented, not silent.
- **Media (pc-5ps).** Pandoc NAMES every image it meets in its output and
  writes the payload only when ``--extract-media`` is given: without it the
  output points at files that do not exist. Extraction is therefore ON by
  default, and each extracted image becomes an ``ExtractedAsset`` (the JSON
  surface indexes it, payload and all) plus one ``FIGURE`` chunk linking it
  by ``metadata["asset_id"]`` and carrying its alt text — the shape every
  other backend emits (pc-8xz). The REFERENCE leaves the text: the payload
  lives in the asset and nowhere else, so a result does not carry every
  image twice, and the projection never points at a file that does not
  exist. A reference that cannot be extracted — a remote URL, or a local
  file the engine could not resolve — is reported as an
  ``images-not-extracted`` diagnostic instead of being silently dropped.
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import re
import tempfile
from pathlib import Path
from time import monotonic

import pypandoc

from parsecraft.backends.errors import BackendError
from parsecraft.backends.options import (
    EXTRACT_IMAGES_OPTION,
    IMAGES_NOT_EXTRACTED_CODE,
    coerce_option_value,
)
from parsecraft.backends.pandoc.pandoc import (
    DESCRIPTOR,
    PANDOC_BACKEND_VERSION,
    PANDOC_READERS,
)
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendConfig,
    BackendRef,
    BackendResult,
    ConversionRequest,
    DocumentBackend,
    SourceDocument,
)
from parsecraft.backends.source import path_from_file_uri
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
from parsecraft.ir.signals import proxy_signal

#: Output projection: pandoc's GitHub-flavoured Markdown (deterministic).
_OUTPUT_FORMAT = "gfm"

#: A reference target in pandoc's output: an HTML ``src="..."`` or a Markdown
#: ``](...)``. The target itself carries neither a quote nor a paren.
_MEDIA_TARGET = re.compile(r"(?P<head>\bsrc\s*=\s*[\"']|\]\()(?P<target>[^\"'\s()]+)(?P<tail>[\"']|\))")

#: A Markdown image reference: ``![alt](target)``. The alt text is what the
#: figure chunk carries, the way every other backend carries it.
_MARKDOWN_IMAGE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<target>[^)\s]+)\)")

#: An HTML image reference: the whole ``<img ...>`` tag. Pandoc writes
#: Markdown, but an HTML source can reach the output unchanged.
_HTML_IMAGE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)

#: One HTML attribute of a tag: its quoted or bare value.
_HTML_ATTRIBUTE = re.compile(r"\b(?P<name>[a-zA-Z-]+)\s*=\s*(?:[\"'](?P<value>[^\"']*)[\"']|(?P<bare>[^\s>]+))")

#: Reference targets that point somewhere else entirely: a remote resource or
#: an already-inlined payload. They are not "missing" media — the document
#: links them, it does not carry them.
_EXTERNAL_PREFIXES = ("http://", "https://", "data:", "//", "mailto:", "#")


class PandocBackend:
    """Instantiated pandoc backend: cheap analyze + single-pass conversion."""

    name = DESCRIPTOR.name
    capabilities = DESCRIPTOR.capabilities

    def __init__(self, config: BackendConfig) -> None:
        self._config = config
        try:
            pypandoc.get_pandoc_version()
        except (OSError, RuntimeError) as exc:
            # Missing system binary (GPL, user-installed — ADR-0005).
            msg = "the pandoc binary is not available (a system install; see ADR-0005)"
            raise BackendError(msg) from exc

    def convert(self, request: ConversionRequest) -> BackendResult:
        """Single-page conversion into typed IR (failures are records, never raises)."""
        started = monotonic()
        reference = BackendRef(name=self.name, version=PANDOC_BACKEND_VERSION)
        if request.cancellation is not None and request.cancellation():
            failure = _failure(request, started, FailureCode.CANCELLED, "cancelled before extraction", page_range=None)
            return _result(reference, [], [failure], started)
        source_bytes(request.source)  # the source must be readable before it is converted
        media_type = request.source.media_type or ""
        reader = PANDOC_READERS.get(media_type)
        if reader is None:
            failure = _failure(
                request,
                started,
                FailureCode.INVALID_INPUT,
                f"pandoc has no verified reader for media type {media_type!r}",
                page_range=None,
            )
            return _result(reference, [], [failure], started)
        failure = _window_failure(request, started)
        if failure is not None:
            return _result(reference, [], [failure], started)
        try:
            markdown, assets, alt_texts, missing = _convert_source(request.source, reader, extract_images=self._extracts_images())
        except (OSError, RuntimeError) as exc:
            failure = _failure(
                request,
                started,
                FailureCode.BACKEND_ERROR,
                f"pandoc cannot convert {request.source.uri!r}: {type(exc).__name__}: {exc}",
                page_range=PageRange(start=1, end=1),
            )
            return _result(reference, [], [failure], started)
        if request.max_output_chars is not None and len(markdown) > request.max_output_chars:
            failure = _failure(
                request,
                started,
                FailureCode.BUDGET_EXCEEDED,
                f"output budget of {request.max_output_chars} chars exceeded ({len(markdown)} produced)",
                page_range=PageRange(start=1, end=1),
            )
            return _result(reference, [], [failure], started)
        diagnostics = []
        if missing:
            diagnostics.append(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    code=IMAGES_NOT_EXTRACTED_CODE,
                    message=(
                        f"{missing} image reference(s) in the converted document carry no extracted payload: the source links them instead of embedding them"
                    ),
                )
            )
        return _result(reference, [_page_result(markdown, assets, alt_texts, diagnostics)], [], started)

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        """Cheap size-proxy pass: one page, text-bearing format, no conversion."""
        data = source_bytes(source)
        return AnalysisResult(
            source_hash=hashlib.sha256(data).hexdigest(),
            page_count=1,
            signals=[proxy_signal(1, len(data))],
        )

    def _extracts_images(self) -> bool:
        """Whether the media pandoc names is extracted (ON by default, pc-a14)."""
        raw = self._config.options.get(EXTRACT_IMAGES_OPTION, True)
        return bool(coerce_option_value(raw))


def _convert_source(
    source: SourceDocument,
    reader: str,
    *,
    extract_images: bool,
) -> tuple[str, list[ExtractedAsset], dict[str, str], int]:
    """Run pandoc and return its Markdown, the assets it carries, the misses.

    A source that names a file on disk is handed to pandoc AS THAT FILE, and
    the document's own directory is pandoc's resource path, so the media it
    references resolve (an HTML page's ``<img src="logo.png">`` means "next to
    the document"). A source that only exists in memory is written to a scratch
    file instead — its references cannot resolve, and the missing ones are
    reported.
    """
    with tempfile.TemporaryDirectory(prefix="parsecraft-pandoc-") as workdir:
        source_path = _source_path(source, Path(workdir))
        media_dir = Path(workdir) / "media"
        extra_args = ["--resource-path", str(source_path.parent)]
        if extract_images:
            extra_args += ["--extract-media", str(media_dir)]
        markdown = pypandoc.convert_file(str(source_path), to=_OUTPUT_FORMAT, format=reader, extra_args=extra_args)
        if not extract_images:
            return markdown, [], {}, len(_media_targets(markdown))
        assets, alt_texts, rewritten, missing = _inline_media(markdown, media_dir)
        return rewritten, assets, alt_texts, missing


def _source_path(source: SourceDocument, workdir: Path) -> Path:
    """The file pandoc reads: the source's own, or a scratch copy of the bytes."""
    if source.uri.startswith("file://"):
        return path_from_file_uri(source.uri)
    path = workdir / "source"
    path.write_bytes(source.content or b"")
    return path


def _inline_media(markdown: str, media_dir: Path) -> tuple[list[ExtractedAsset], dict[str, str], str, int]:
    """Every extracted media reference becomes an ASSET, and the text loses it.

    Returns the assets, the alt text of each asset (by asset id), the
    rewritten Markdown, and the number of references that carry no payload (a
    remote link, or a file pandoc could not resolve). The caller reports the
    misses: a reference that names an image the output does not carry is
    exactly the inconsistency this replaces.

    The payload lives in the ASSET and nowhere else, and the image's place in
    the document is a FIGURE chunk linking it — the shape every other backend
    emits. The text keeps no copy of the payload: a result that carried it
    twice (once inline, once as an asset) doubled the JSON for every image
    the document held.
    """
    assets: list[ExtractedAsset] = []
    alt_texts: dict[str, str] = {}
    removed: list[str] = []
    missing = 0
    alts = _alt_texts(markdown)
    for target in _media_targets(markdown):
        if target in removed or _is_external(target):
            continue
        path = _resolve_media(target, media_dir)
        if path is None:
            missing += 1
            continue
        payload = path.read_bytes()
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        uri = f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"
        asset = ExtractedAsset(
            id=f"pandoc-asset-{len(assets)}",
            kind=AssetKind.IMAGE,
            media_type=media_type,
            uri=uri,
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        assets.append(asset)
        alt_texts[asset.id] = alts.get(target, "")
        removed.append(target)
    rewritten = markdown
    for target in removed:
        rewritten = _without_reference(rewritten, target)
    return assets, alt_texts, rewritten, missing


def _without_reference(markdown: str, target: str) -> str:
    """The Markdown with one media reference taken out.

    The image becomes a FIGURE chunk, so the text keeps neither the payload
    nor a link to a file that does not exist.
    """
    rewritten = _MARKDOWN_IMAGE.sub("", markdown) if target in _markdown_targets(markdown) else markdown
    return _HTML_IMAGE.sub("", rewritten) if target in _html_targets(rewritten) else rewritten


def _markdown_targets(markdown: str) -> set[str]:
    """The targets of the Markdown image references."""
    return {match.group("target") for match in _MARKDOWN_IMAGE.finditer(markdown)}


def _html_targets(markdown: str) -> set[str]:
    """The targets of the HTML image references."""
    return {target for match in _HTML_IMAGE.finditer(markdown) if (target := _html_attribute(match.group(0), "src"))}


def _media_targets(markdown: str) -> list[str]:
    """Every media reference in the output, in order, without duplicates."""
    seen: list[str] = []
    for match in _MEDIA_TARGET.finditer(markdown):
        target = match.group("target")
        if target not in seen:
            seen.append(target)
    return seen


def _alt_texts(markdown: str) -> dict[str, str]:
    """The alt text of each media reference, by target.

    Pandoc writes GitHub-flavoured Markdown, so the reference is
    ``![alt](target)``; an HTML ``<img>`` is read too, because the engine
    passes HTML through unchanged in some shapes. A reference with no alt
    text gets none — the figure chunk then carries an empty text, which is
    what the document says.
    """
    alts: dict[str, str] = {}
    for match in _MARKDOWN_IMAGE.finditer(markdown):
        alts.setdefault(match.group("target"), match.group("alt"))
    for match in _HTML_IMAGE.finditer(markdown):
        target = _html_attribute(match.group(0), "src")
        if target and target not in alts:
            alts[target] = _html_attribute(match.group(0), "alt")
    return alts


def _html_attribute(tag: str, name: str) -> str:
    """One attribute's value of an HTML tag ("" when it has none)."""
    for match in _HTML_ATTRIBUTE.finditer(tag):
        if match.group("name").lower() == name.lower():
            return match.group("value") or match.group("bare") or ""
    return ""


def _is_external(target: str) -> bool:
    """Whether the reference points somewhere other than the document's media."""
    return target.startswith(_EXTERNAL_PREFIXES)


def _resolve_media(target: str, media_dir: Path) -> Path | None:
    """The extracted file a reference names, or ``None`` when there is none."""
    candidates = [Path(target), media_dir / Path(target).name, media_dir / "media" / Path(target).name]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _window_failure(request: ConversionRequest, started: float) -> PassFailure | None:
    """Range and deadline checks before the blocking conversion (None = proceed)."""
    if request.page_range is not None and request.page_range.start > 1:
        return _failure(
            request,
            started,
            FailureCode.INVALID_INPUT,
            "requested page range is outside the document (pandoc sources are single-page)",
            page_range=request.page_range,
        )
    deadline = started + request.timeout_s if request.timeout_s is not None else None
    if deadline is not None and monotonic() >= deadline:
        return _failure(request, started, FailureCode.TIMEOUT, "time budget exhausted before conversion", page_range=PageRange(start=1, end=1))
    return None


def create(config: BackendConfig) -> DocumentBackend:
    """Provider entry for the light factory — the sanctioned heavy boundary."""
    return PandocBackend(config)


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


def _page_result(
    content: str,
    assets: list[ExtractedAsset],
    alt_texts: dict[str, str],
    diagnostics: list[Diagnostic],
) -> PageResult:
    """The single converted page: the text, then one figure chunk per image.

    The figure chunks are the shape every other backend emits — one
    ``FIGURE`` chunk per asset, linked by ``metadata["asset_id"]``, carrying
    the image's alt text — so a consumer can tell which image belongs where
    and open the payload from the asset. Pandoc's own output is one blob of
    Markdown, so the figures follow the text rather than sitting inside it.
    """
    blocks = [
        StructuredChunk(
            id="pandoc-p1-b0",
            kind=ChunkKind.PARAGRAPH,
            content=content,
            page_number=1,
            reading_order=0,
            metadata={"backend": "pandoc"},
        )
    ]
    for index, asset in enumerate(assets, start=1):
        blocks.append(
            StructuredChunk(
                id=f"pandoc-p1-b{index}",
                kind=ChunkKind.FIGURE,
                content=alt_texts.get(asset.id, ""),
                page_number=1,
                reading_order=index,
                metadata={"backend": "pandoc", "asset_id": asset.id},
            )
        )
    return PageResult(
        page_number=1,
        blocks=blocks,
        assets=assets,
        diagnostics=diagnostics,
    )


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
        backend="pandoc",
        backend_version=PANDOC_BACKEND_VERSION,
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
