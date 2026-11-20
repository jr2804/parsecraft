"""Shared light machinery for the OCR family: bounds, failures, page access.

No heavy imports live here. Model stacks belong in the ``_<name>_impl`` modules
(loaded only via :func:`load_impl`); optional tooling (vLLM) is imported on
demand through :func:`optional_module`. The base pypdfium2 raster engine is a
base dependency (ADR-0008 d10) and imports at module level.

**Raster resolution contract.** Pages are rasterized at :data:`RASTER_DPI` (300),
which is Tesseract's own stated minimum and where accuracy stops degrading
sharply (below ~150 it falls off). The value used to be inherited from
PyMuPDF's ``get_pixmap()`` default of 72 dpi — an accident, not a decision, and a
real accuracy defect on exactly the scanned-page path OCR exists for.

That resolution is bounded by :data:`MAX_RASTER_PIXELS`. Measured page areas at
300 dpi: A4 8.7 Mpx, A3 17.4, A2 34.8 — so ordinary and large-format office
pages raster at full resolution — while A1 reaches 70 Mpx and A0 139 Mpx
(209/418 MB as RGB), enough to turn one page into an out-of-memory kill or a
multi-minute OCR run. Over the cap the scale is reduced *proportionally* rather
than the page being rejected: A1 lands at 227 dpi and A0 at 161 dpi, both still
above the ~150 dpi threshold. The cap is a memory guard, not a routing decision,
so it emits no diagnostic: there is no existing convert-time per-page channel for
a success-path fact (``PassFailure.detail`` is for failures), and inventing one
for this would be a new channel the guard does not need.
"""

from __future__ import annotations

import hashlib
import importlib
import time
from collections.abc import Callable
from enum import StrEnum
from importlib.metadata import version as _package_version
from io import BytesIO
from math import sqrt
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast, runtime_checkable

import pypdfium2 as pdfium
from packaging.specifiers import SpecifierSet
from PIL import Image

from parsecraft.assets.downloader import downloader_for
from parsecraft.assets.manager import AssetManager
from parsecraft.assets.models import AssetPin
from parsecraft.backends.errors import BackendError, DependencyUnavailableError, UnsupportedDependencyVersionError
from parsecraft.backends.ocr._models import RUNTIME_OPTION, TRANSFORMERS_RANGE
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendCapabilities,
    BackendConfig,
    BackendRef,
    BackendResult,
    ConversionRequest,
    DocumentBackend,
    ModelAssetDescriptor,
    PageSignal,
    SourceDocument,
)
from parsecraft.backends.source import path_from_file_uri
from parsecraft.ir.models import (
    ChunkKind,
    FailureCode,
    PageRange,
    PageResult,
    PassFailure,
    PassKind,
    StructuredChunk,
    utcnow,
)


class OcrRuntime(StrEnum):
    """Runtimes an OCR backend may select through the ``runtime`` option.

    A StrEnum (not a bare string tuple) per the type-rigor rule: the domain,
    its validator and its error message all read one named set.
    """

    TRANSFORMERS = "transformers"
    VLLM = "vllm"


#: Runtime names as plain strings, for callers that only need the domain's values.
RUNTIMES: tuple[str, ...] = tuple(member.value for member in OcrRuntime)

#: The load kwarg that corrects a known-broken Mistral-family tokenizer regex.
#: Several VLM repos ship a pre-tokenizer whose Split pattern mishandles case
#: runs; transformers rewrites it (and skips its ``MistralCommonBackend``
#: shortcut) when this is passed, and warns loudly otherwise. Verified in
#: transformers 5.18.0 (``tokenization_utils_tokenizers._patch_mistral_regex``,
#: which pops this kwarg; ``AutoTokenizer``/``AutoProcessor.from_pretrained``
#: both forward it to the tokenizer). The declared ``TRANSFORMERS_RANGE`` is
#: what guarantees the kwarg exists — no runtime fallback is needed.
TOKENIZER_FIX_KWARGS: dict[str, object] = {"fix_mistral_regex": True}

#: Per-page generation budget when the request names none (pc-c8t).
#:
#: Sized for a DENSE page: its Markdown runs to a few thousand characters, which
#: is roughly a thousand tokens in this family's tokenizers — the pipeline's own
#: default (256, undocumented) truncates such a page, and truncation is a
#: correctness defect, not cosmetics. The cap only bounds a runaway: generation
#: still stops at EOS. One number for both runtimes (``transformers`` and
#: ``vllm``) so a page cannot get a different budget per runtime; a caller that
#: wants a tighter or looser cap sets ``ConversionRequest.max_context_tokens``.
#:
#: Pinning it does NOT silence transformers' "Both `max_new_tokens` and
#: `max_length` seem to have been set" advisory: that one comes from the
#: pipeline's own generation config, not from us (pc-c8t attribution). It is
#: cosmetic by upstream's own precedence rule — our `max_new_tokens` takes
#: precedence over the config's `max_length=20`, so the effective page cap is
#: this value.
DEFAULT_PAGE_MAX_NEW_TOKENS = 2048

#: One page transcription: raster bytes + generation cap → page text.
type Transcriber = Callable[[bytes, int | None], str]

#: Raster resolution for OCR input, in dots per inch. Tesseract's documented
#: minimum is ~300, and accuracy degrades sharply below ~150.
RASTER_DPI = 300
#: PDF user space is 72 units to the inch, so this is the multiplier that turns
#: :data:`RASTER_DPI` into pypdfium2's ``scale``.
_POINTS_PER_INCH = 72
#: Hard ceiling on one rasterized page, in pixels (~120 MB as RGB). Justified by
#: the measured areas in the module docstring.
MAX_RASTER_PIXELS = 40_000_000

_DEFAULT_RUNTIME = OcrRuntime.TRANSFORMERS
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
#: TIFF has two byte-order marks: ``II*\0`` (little-endian) and ``MM\0*`` (big).
_TIFF_MAGIC = (b"II\x2a\x00", b"MM\x00\x2a")
_PDF_MAGIC = b"%PDF-"

#: Source payloads that are already images and need no rasterization.
_IMAGE_MAGIC: tuple[bytes, ...] = (_PNG_MAGIC, _JPEG_MAGIC, *_TIFF_MAGIC)


@runtime_checkable
class ImplModule(Protocol):
    """Contract a heavy ``_<name>_impl`` module must satisfy (public seam)."""

    def create(self, config: BackendConfig) -> DocumentBackend:
        """Instantiate the backend — the sanctioned heavy-import boundary."""
        ...


class Pypdfium2Bitmap(Protocol):
    """Bitmap surface of the base pypdfium2 engine (``page.render()``)."""

    def to_pil(self) -> PilImage:
        """Hand the rendered page to Pillow (the base-dep image bridge)."""
        ...

    def close(self) -> None:
        """Release the native bitmap."""
        ...


class Pypdfium2Page(Protocol):
    """One page of the base pypdfium2 engine."""

    def get_size(self) -> tuple[float, float]:
        """Page size in PDF points (72 per inch) — width, then height."""
        ...

    def render(self, **options: object) -> Pypdfium2Bitmap:
        """Rasterize the page. Callers MUST pass ``scale`` from :func:`_raster_scale`.

        pypdfium2's own default is ``scale=1`` (72 dpi) — that default is exactly
        the resolution defect :data:`RASTER_DPI` exists to replace, so it is never
        relied on here.
        """


class Pypdfium2Document(Protocol):
    """Document surface of the base pypdfium2 engine."""

    def __len__(self) -> int:
        """Page count."""
        ...

    def __getitem__(self, index: int) -> Pypdfium2Page:
        """One zero-based page."""
        ...

    def close(self) -> None:
        """Release the document handle."""
        ...


class PilImage(Protocol):
    """Pillow image surface: the ``to_pil()`` result, saved to PNG bytes."""

    def save(self, buffer: BytesIO, format: str) -> None:
        """Encode the image into ``buffer`` in ``format``."""
        ...


class VllmCompletion(Protocol):
    """One generated completion of a vLLM output."""

    text: str


class VllmOutput(Protocol):
    """One vLLM generation output."""

    outputs: list[VllmCompletion]


class VllmEngine(Protocol):
    """vLLM engine surface used by the OCR adapters (stub-friendly seam)."""

    def get_tokenizer(self) -> ChatTemplateSource:
        """The engine's tokenizer — renders chat templates for multimodal prompts."""
        ...

    def generate(self, requests: list[dict[str, object]], sampling: object) -> list[VllmOutput]:
        """Generate text for one batch of multimodal prompts."""
        ...


class ChatTemplateSource(Protocol):
    """Tokenizer/processor surface needed to render a model's chat template."""

    def apply_chat_template(self, conversation: list[dict[str, object]], **options: object) -> str:
        """Render a conversation to a templated prompt string."""
        ...


class ImageTextPipeline(Protocol):
    """transformers ``image-text-to-text`` pipeline surface (stub-friendly seam)."""

    @property
    def tokenizer(self) -> ChatTemplateSource:
        """The pipeline's tokenizer — renders chat templates."""
        ...

    def __call__(self, *, text: str, images: object, **generation: object) -> object:
        """Transcribe one page image under ``text``."""
        ...


def load_impl(module_name: str, *, extra: str) -> ImplModule:
    """Import a heavy impl module at instantiation time — the only heavy boundary."""
    module = optional_module(module_name, extra=extra)
    if not isinstance(module, ImplModule):
        msg = f"impl module {module_name!r} must expose create(config)"
        raise BackendError(msg)
    return module


def runtime_choice(config: BackendConfig) -> str:
    """Validate the pluggable ``runtime`` option; defaults to ``transformers``."""
    raw = config.options.get(RUNTIME_OPTION, _DEFAULT_RUNTIME)
    if not isinstance(raw, str):
        msg = f"runtime option must be a string, got {type(raw).__name__}"
        raise BackendError(msg)
    if raw not in RUNTIMES:
        msg = f"unknown runtime {raw!r}; expected one of: {', '.join(RUNTIMES)}"
        raise BackendError(msg)
    return raw


def load_vllm() -> ModuleType:
    """Import the optional vLLM runtime for ``runtime = "vllm"`` backends."""
    return optional_module("vllm", extra="vllm")


def model_source_and_revision(descriptor: ModelAssetDescriptor, config: BackendConfig) -> tuple[str, str | None]:
    """Managed local dir when assets are ensured; else hub id + pinned revision."""
    local_dir = ensure_assets(descriptor, config)
    if local_dir is not None:
        return local_dir, None
    return descriptor.model_id, descriptor.model_revision


def ensure_assets(descriptor: ModelAssetDescriptor, config: BackendConfig) -> str | None:
    """Acquire a pinned model through :class:`AssetManager`; return its local dir.

    Order of operations is the manager's (offline gate → license acceptance →
    disk check → resumable download → checksum verification). ``config.options``
    may set ``offline`` (boolean) to force the offline gate. An unpinned
    descriptor keeps the legacy hub path (``None``) — integrity data is never
    fabricated.
    """
    if not descriptor.file_pins:
        return None
    offline = config.options.get("offline", False)
    if not isinstance(offline, bool):
        msg = f"offline option must be a boolean, got {type(offline).__name__}"
        raise BackendError(msg)
    pin = AssetPin(
        descriptor=descriptor,
        filenames=[file_pin.path for file_pin in descriptor.file_pins],
        expected_sha256={file_pin.path: file_pin.sha256 for file_pin in descriptor.file_pins},
    )
    manager = AssetManager(offline=offline, downloader=downloader_for(descriptor.model_source))
    manager.ensure(pin)
    return str(manager.revision_dir(descriptor.model_id, descriptor.model_revision))


def rasterize_page(source: SourceDocument, page_number: int) -> bytes:
    """Raster for one page: PNG bytes (images pass through unchanged)."""
    payload = source_bytes(source)
    if is_image_payload(payload):
        return payload
    return _raster_pdf_page(payload, page_number)


def analyze_source(source: SourceDocument) -> AnalysisResult:
    """Deterministic planner signals — no model calls, no layout heuristics.

    OCR backends target page images, so every page reports
    ``has_native_text=False`` (the planner's OCR-routing prior) with one raster
    image per page; ``text_chars`` stays 0 until a conversion pass runs.
    """
    payload = source_bytes(source)
    page_count = count_pages(source)
    signals = [
        PageSignal(
            page_number=number,
            has_native_text=False,
            text_chars=0,
            image_count=1,
            blank=False,
            replacement_char_ratio=None,
        )
        for number in range(1, page_count + 1)
    ]
    return AnalysisResult(
        source_hash=hashlib.sha256(payload).hexdigest(),
        page_count=page_count,
        signals=signals,
    )


def convert_pages(
    *,
    backend_name: str,
    backend_version: str,
    asset: ModelAssetDescriptor | None,
    capabilities: BackendCapabilities,
    source: SourceDocument,
    request: ConversionRequest,
    infer_page: Callable[[int, ConversionRequest], str],
) -> BackendResult:
    """Run ``infer_page`` over the requested window, honoring every request bound.

    Bounds: ``page_range`` (out-of-window → ``INVALID_INPUT``), ``timeout_s``
    (``TIMEOUT``), ``cancellation`` (``CANCELLED``), ``max_output_chars``
    (``BUDGET_EXCEEDED``). Per-page inference errors become ``BACKEND_ERROR``
    records for that page only and the run continues; nothing raises once
    conversion has started. ``max_context_tokens`` is handed through to
    ``infer_page`` as the per-page generation budget (stateless OCR has no
    cross-page context).

    ``capabilities`` carries the MEASURED raster envelope (pc-da0): a page
    whose raster area does not fit the host's VRAM budget is refused with a
    typed ``GPU_INSUFFICIENT`` failure instead of being run into an
    out-of-memory kill. The planner routes away from a refused page, so the
    refusal is the admission decision — the page goes to a backend that can
    finish it, and the shipped resolution is never traded away silently.

    ``asset`` is ``None`` for a backend that ships no weights: an engine-driven
    backend has no model to attribute a page to, and its provenance is the engine
    alone. Recording a placeholder model id would put a name in the trace that
    identifies nothing.
    """
    started = time.monotonic()
    reference = BackendRef(
        name=backend_name,
        version=backend_version,
        model_id=asset.model_id if asset is not None else None,
        model_revision=asset.model_revision if asset is not None else None,
    )
    budget_s = request.timeout_s if request.timeout_s is not None else 0.0

    def _finish(
        pages: list[PageResult],
        failures: list[PassFailure],
    ) -> BackendResult:
        return BackendResult(
            backend=reference,
            pages=pages,
            failures=failures,
            elapsed_s=time.monotonic() - started,
        )

    try:
        page_count = count_pages(source)
    except BackendError as exc:
        failure = _failure(
            code=FailureCode.INVALID_INPUT,
            backend=backend_name,
            backend_version=backend_version,
            budget_s=budget_s,
            started=started,
            detail=str(exc),
        )
        return _finish([], [failure])
    if page_count == 0:
        failure = _failure(
            code=FailureCode.INVALID_INPUT,
            backend=backend_name,
            backend_version=backend_version,
            budget_s=budget_s,
            started=started,
            detail="source has no pages to convert",
        )
        return _finish([], [failure])
    first, last, window = _resolve_window(request, page_count)
    if window is None:
        failure = _failure(
            code=FailureCode.INVALID_INPUT,
            backend=backend_name,
            backend_version=backend_version,
            budget_s=budget_s,
            started=started,
            detail=f"requested page range is outside the document ({page_count} pages)",
            page_range=request.page_range,
        )
        return _finish([], [failure])

    failures: list[PassFailure] = []
    pages: list[PageResult] = []
    deadline = started + request.timeout_s if request.timeout_s is not None else None
    output_chars = 0
    for number in range(first, last + 1):
        if request.cancellation is not None and request.cancellation():
            failures.append(
                _failure(
                    code=FailureCode.CANCELLED,
                    backend=backend_name,
                    backend_version=backend_version,
                    budget_s=budget_s,
                    started=started,
                    detail=f"conversion cancelled before page {number}",
                    page_range=window,
                )
            )
            break
        if deadline is not None and time.monotonic() >= deadline:
            failures.append(
                _failure(
                    code=FailureCode.TIMEOUT,
                    backend=backend_name,
                    backend_version=backend_version,
                    budget_s=budget_s,
                    started=started,
                    detail=f"time budget exhausted at page {number}",
                    page_range=window,
                )
            )
            break
        refusal = _raster_refusal(source, number, capabilities, request.vram_budget_gb)
        if refusal is not None:
            failures.append(
                _failure(
                    code=FailureCode.GPU_INSUFFICIENT,
                    backend=backend_name,
                    backend_version=backend_version,
                    budget_s=budget_s,
                    started=started,
                    detail=refusal,
                    page_range=PageRange(start=number, end=number),
                )
            )
            continue
        try:
            text = infer_page(number, request)
        except Exception as exc:  # per-page failures are data, never raised
            failures.append(
                _failure(
                    code=FailureCode.BACKEND_ERROR,
                    backend=backend_name,
                    backend_version=backend_version,
                    budget_s=budget_s,
                    started=started,
                    detail=f"page {number}: {type(exc).__name__}: {exc}",
                    page_range=PageRange(start=number, end=number),
                )
            )
            continue
        output_chars += len(text)
        if request.max_output_chars is not None and output_chars > request.max_output_chars:
            failures.append(
                _failure(
                    code=FailureCode.BUDGET_EXCEEDED,
                    backend=backend_name,
                    backend_version=backend_version,
                    budget_s=budget_s,
                    started=started,
                    detail=f"output budget of {request.max_output_chars} chars exceeded at page {number}",
                    page_range=window,
                )
            )
            break
        pages.append(_render_page(backend_name, number, text))
    return _finish(pages, failures)


def _raster_refusal(
    source: SourceDocument,
    page_number: int,
    capabilities: BackendCapabilities,
    vram_budget_gb: float | None,
) -> str | None:
    """Why this page does not fit the host's VRAM budget, or ``None`` if it does.

    The message names the three numbers an operator needs: the page's raster
    area, the area this backend can convert within the budget, and the budget
    itself. An out-of-memory kill names none of them.
    """
    if vram_budget_gb is None:
        return None
    budget = raster_pixel_budget(capabilities, vram_budget_gb)
    if budget is None:
        return None
    pixels = page_raster_pixels(source, page_number)
    if pixels <= budget:
        return None
    return (
        f"page {page_number} needs a {pixels / 1e6:.2f} Mpx raster at {RASTER_DPI} dpi, "
        f"which exceeds the {budget / 1e6:.2f} Mpx this backend can convert within "
        f"{vram_budget_gb:g} GiB of VRAM"
    )


def count_pages(source: SourceDocument) -> int:
    """Page count without running the model: images are one page, PDFs defer to the raster engine."""
    payload = source_bytes(source)
    if is_image_payload(payload):
        return 1
    if not payload.startswith(_PDF_MAGIC):
        msg = f"unsupported source {source.uri!r}: expected a PDF or a PNG/JPEG/TIFF image"
        raise BackendError(msg)
    return _pdf_page_count(payload)


def load_transformers_pipeline(
    factory: Callable[..., ImageTextPipeline],
    *,
    processor_loader: Callable[..., object],
    model_source: str,
    model_revision: str | None,
    trust_remote_code: bool = False,
    require_gpu: bool = False,
) -> ImageTextPipeline:
    """Build the image-to-text pipeline; load failures become typed BackendErrors.

    ``model_source`` is a managed local directory (revision omitted — the
    files were pinned and verified by :func:`ensure_assets`) or a hub id
    together with its pinned ``model_revision``.

    The processor is loaded HERE, through ``processor_loader`` (the caller's
    ``AutoProcessor.from_pretrained``), instead of letting the pipeline fetch it:
    ``pipeline()`` resolves the processor with only its hub/model kwargs
    (``pipelines.__init__._resolve_processor``), so a correction flag passed to
    ``pipeline()`` never reaches the tokenizer and the regex warning returns. An
    instance passed in is reused as-is, and this task loads no separate tokenizer
    (``ImageTextToTextPipeline._load_tokenizer`` is ``False``), so this is the
    only tokenizer load for this path.

    ``require_gpu`` refuses a silent CPU fallback. ``device_map="auto"`` sends
    a GPU-declared model to the CPU when the runtime cannot use the GPU, which
    for a multi-billion-parameter VLM means hours instead of seconds (measured:
    a 9.5 GB checkpoint loading into RAM). A backend that declares
    ``GPU_REQUIRED`` passes ``require_gpu=True`` and gets a typed failure the
    planner can fall back from, not a conversion that never finishes.
    """
    require_transformers()
    kwargs: dict[str, object] = {
        "task": "image-text-to-text",
        "model": model_source,
        "device_map": "auto",
        "dtype": "auto",  # transformers>=5 removed torch_dtype; the >=4.56 floor accepts dtype
        "trust_remote_code": trust_remote_code,
    }
    if model_revision is not None:
        kwargs["revision"] = model_revision
    try:
        processor_kwargs = tokenizer_load_kwargs(trust_remote_code=trust_remote_code)
        if model_revision is not None:
            processor_kwargs["revision"] = model_revision
        kwargs["processor"] = processor_loader(model_source, **processor_kwargs)
        pipe = factory(**kwargs)
    except Exception as exc:  # model/stack load boundary — typed, never raw
        where = f" at revision {model_revision[:12]}" if model_revision is not None else ""
        msg = f"failed to load model {model_source!r}{where}: {type(exc).__name__}: {exc}"
        raise BackendError(msg) from exc
    _require_device(pipe, model_source=model_source, required=require_gpu)
    return pipe


def tokenizer_load_kwargs(**extra: object) -> dict[str, object]:
    """Load kwargs every tokenizer/processor load in this family must carry.

    One home for the tokenizer corrections (see :data:`TOKENIZER_FIX_KWARGS`),
    so a load site cannot forget one and silently tokenize differently from its
    siblings. Callers add their own kwargs (``revision`` and the like) here
    rather than building a loose dict alongside it.
    """
    return {**TOKENIZER_FIX_KWARGS, **extra}


def require_cuda_device(holder: object, *, model_source: str) -> None:
    """Reject a CPU placement for a backend that declares ``GPU_REQUIRED``.

    Called by the loaders that build their stack by hand (a vendored model
    class rather than a pipeline); ``holder`` is whatever carries ``.device``.
    """
    _require_device(holder, model_source=model_source, required=True)


def _require_device(holder: object, *, model_source: str, required: bool) -> None:
    """Shared tail of the CUDA check: no-op unless the backend requires a GPU."""
    if not required:
        return
    device = getattr(holder, "device", None)
    if getattr(device, "type", None) == "cuda":
        return
    msg = (
        f"model {model_source!r} declares a hard GPU requirement but loaded on {device!r} — "
        'install a CUDA build of torch (check: python -c "import torch; torch.cuda.is_available()")'
    )
    raise BackendError(msg)


def require_transformers() -> None:
    """Typed guard: the installed transformers must satisfy the unified window.

    Runs on every model load so a host with an incompatible version gets an
    actionable :class:`UnsupportedDependencyVersionError` instead of a crash
    deep inside weight loading. ``packaging`` ships with transformers and is
    importable by the time this runs; the import stays lazy either way.
    """
    actual = _package_version("transformers")
    # SpecifierSet.contains() returns False for versions it cannot parse (it does
    # not raise), so garbage versions land in the same typed error below.
    satisfied = SpecifierSet(TRANSFORMERS_RANGE, prereleases=True).contains(actual, prereleases=True)
    if not satisfied:
        raise UnsupportedDependencyVersionError("transformers", actual, TRANSFORMERS_RANGE)


def chat_prompt(
    source: ChatTemplateSource,
    *,
    user_text: str,
    system: str | None = None,
    enable_thinking: bool | None = None,
) -> str:
    """Render the model's chat prompt with its image slot — the shape models require.

    A raw prompt yields ``Image features and image tokens do not match, tokens: 0``
    (verified live on OvisOCR2): the processor only inserts image tokens when the
    templated conversation carries the image content part. ``enable_thinking=False``
    matches templates exposing a thinking switch (qwen3_5, per the OvisOCR2 card);
    templates without it raise :class:`TypeError` and are retried plain.
    """
    messages: list[dict[str, object]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": [{"type": "image"}, {"type": "text", "text": user_text}]})
    if enable_thinking is None:
        return source.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    try:
        return source.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=enable_thinking,
        )
    except TypeError:
        return source.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)


def transformers_transcriber(pipe: ImageTextPipeline, *, prompt: str, image_extra: str) -> Transcriber:
    """Bind an (already chat-templated) prompt to a pipeline: image bytes → page text.

    The pipeline's image loader accepts URLs, base64, paths, or PIL images —
    but NOT raw bytes (verified against transformers 5.17) — so each raster is
    decoded to a PIL image first.

    The generation budget is ALWAYS passed: falling back to the pipeline's own
    default would make the page budget an upstream implementation detail
    (see :data:`DEFAULT_PAGE_MAX_NEW_TOKENS`).
    """

    def transcribe(image: bytes, max_new_tokens: int | None) -> str:
        budget = DEFAULT_PAGE_MAX_NEW_TOKENS if max_new_tokens is None else max_new_tokens
        text = extract_generated(pipe(text=prompt, images=pil_image(image, extra=image_extra), max_new_tokens=budget))
        # The pipeline echoes the templated prompt inside generated_text (verified
        # live on OvisOCR2 + transformers 5.17); removeprefix is a no-op if absent.
        return text.removeprefix(prompt)

    return transcribe


def vllm_transcriber(
    engine: VllmEngine,
    *,
    module: ModuleType,
    prompt: str,
    image_extra: str,
) -> Transcriber:
    """Bind a prompt to a vLLM engine: image bytes → page text (``runtime='vllm'``)."""

    def transcribe(image: bytes, max_new_tokens: int | None) -> str:
        budget = DEFAULT_PAGE_MAX_NEW_TOKENS if max_new_tokens is None else max_new_tokens
        sampling = module.SamplingParams(max_tokens=budget, temperature=0.0)
        request: list[dict[str, object]] = [{"prompt": prompt, "multi_modal_data": {"image": pil_image(image, extra=image_extra)}}]
        outputs = engine.generate(request, sampling)
        return str(outputs[0].outputs[0].text)

    return transcribe


def pil_image(payload: bytes, *, extra: str) -> object:
    """Decode PNG/JPEG bytes to a PIL image (pillow ships with the OCR extras)."""
    image_module = optional_module("PIL.Image", extra=extra)
    return image_module.open(BytesIO(payload))


def extract_generated(result: object) -> str:
    """Normalize pipeline output: chat part lists, plain strings, or garbage.

    Pipeline results are JSON-shaped (dicts/lists), not typed models, hence the
    structural checks; anything unexpected raises and becomes a per-page
    ``BACKEND_ERROR`` record in :func:`convert_pages`.
    """
    if not isinstance(result, list) or not result:
        msg = f"unexpected pipeline output: {type(result).__name__}"
        raise RuntimeError(msg)
    first = result[0]
    if not isinstance(first, dict):
        msg = f"unexpected pipeline entry: {type(first).__name__}"
        raise RuntimeError(msg)
    generated = first.get("generated_text")
    if isinstance(generated, str):
        return generated
    if isinstance(generated, list):
        contents: list[str] = []
        for part in generated:
            if isinstance(part, dict):
                content = part.get("content")
                if isinstance(content, str):
                    contents.append(content)
        if contents:
            return contents[-1]
    msg = f"unexpected generated_text shape: {type(generated).__name__}"
    raise RuntimeError(msg)


def _pdf_page_count(payload: bytes) -> int:
    """Page count: the base pypdfium2 engine (ADR-0008 d10); an undecodable PDF is a typed failure."""
    document = _open_pdfium(payload)
    try:
        return len(document)
    finally:
        document.close()


def _raster_pdf_page(payload: bytes, page_number: int) -> bytes:
    """PNG for one PDF page: the base pypdfium2 engine (ADR-0008 d10/d14)."""
    document = _open_pdfium(payload)
    try:
        page = document[page_number - 1]
        width, height = page.get_size()
        bitmap = page.render(scale=_raster_scale(width, height))
        try:
            image = bitmap.to_pil()
        finally:
            bitmap.close()
    finally:
        document.close()
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _raster_scale(width_points: float, height_points: float) -> float:
    """Render scale for :data:`RASTER_DPI`, reduced proportionally past the cap.

    Rendered area scales with the square of the factor, so the reduction is
    ``sqrt(cap / requested)``: a page twice as wide as another at the same
    height needs the same reduction, and the result lands exactly on the cap.
    A degenerate zero-sized page cannot be divided by, so it keeps full scale.
    """
    scale = RASTER_DPI / _POINTS_PER_INCH
    requested = width_points * height_points * scale * scale
    if width_points <= 0 or height_points <= 0 or requested <= MAX_RASTER_PIXELS:
        return scale
    return scale * sqrt(MAX_RASTER_PIXELS / requested)


# ── the measured raster/VRAM envelope (pc-da0) ───────────────────────────────


def raster_pixel_budget(capabilities: BackendCapabilities, vram_budget_gb: float | None) -> int | None:
    """The largest raster AREA this backend may convert within the host's budget.

    ``estimated_vram_gb`` says how big the WEIGHTS are and nothing about what
    one rasterized page costs to push through the model — which is the number
    that decides whether a page fits (pc-da0: on an 8 GiB card, four of five
    OCR backends cannot finish one A4 page at the shipped resolution). The
    ENVELOPE is that missing half, and it is stated as measurements: the pages
    a backend converted, and the pages it died on.

    The rule reads those measurements and nothing else. The cost of a page is
    a property of the PAGE, not of the card: a page that converted on an
    8 GiB card fits on any bigger card, and a page that died there dies on any
    smaller one. So a measurement applies to every card of that size or
    larger (a conversion) or smaller (a failure), and the areas between the
    two are UNKNOWN — the run that measured them did not measure them, and the
    cost does not follow a curve the run established: at 200 dpi the model
    wanted 5.86 GiB and at 300 dpi it wanted 118.03 GiB for 2.25× the pixels,
    so the allocation crosses the model's own kernel boundaries rather than
    following a curve. A gap is therefore refused, not guessed.

    ``None`` — no envelope declared, or no budget known — leaves the area cap
    exactly as it is today.
    """
    envelope = capabilities.raster_envelope
    if envelope is None or vram_budget_gb is None:
        return None
    converted: int | None = None
    failed: int | None = None
    for point in envelope.points:
        if point.converted:
            if point.vram_gb <= vram_budget_gb and (converted is None or point.pixels > converted):
                converted = point.pixels
        elif point.vram_gb >= vram_budget_gb and (failed is None or point.pixels < failed):
            failed = point.pixels
    limits = [limit for limit in (converted, None if failed is None else failed - 1) if limit is not None]
    if not limits:
        return None
    return max(0, min(limits))


def page_raster_pixels(source: SourceDocument, page_number: int) -> int:
    """The raster AREA of one page, in pixels.

    A PDF page's area is its size in points at :data:`RASTER_DPI`; an image
    source arrives at its own resolution, so its area is its pixel count. What
    the model's activation cost follows is the AREA either way.
    """
    payload = source_bytes(source)
    if is_image_payload(payload):
        return _image_pixels(payload)
    return _pdf_page_pixels(payload, page_number)


def is_image_payload(payload: bytes) -> bool:
    """Whether a source is an image the OCR family can read without decoding.

    TIFF is included because it is an image the *engine* reads natively (and
    Pillow reads it too), so it belongs to the family surface — while
    ``supported_formats`` still names it per backend, since a declared format is
    a capability claim, not a family-wide truth.
    """
    return payload.startswith(_IMAGE_MAGIC)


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


def _pdf_page_pixels(payload: bytes, page_number: int) -> int:
    """The raster area of one PDF page at the shipped resolution."""
    document = _open_pdfium(payload)
    try:
        page = document[page_number - 1]
        width, height = page.get_size()
    finally:
        document.close()
    scale = RASTER_DPI / _POINTS_PER_INCH
    return int(width * height * scale * scale)


def _image_pixels(payload: bytes) -> int:
    """The pixel count of an image source, read from its header alone."""
    with Image.open(BytesIO(payload)) as image:
        width, height = image.size
    return width * height


def _open_pdfium(payload: bytes) -> Pypdfium2Document:
    """Open an in-memory PDF with the base pypdfium2 engine.

    pypdfium2 is a base dependency (ADR-0008 d10), so no engine is ever
    missing: a document the engine cannot decode is the caller's content
    problem, surfaced as a typed source failure rather than an install hint.
    """
    try:
        document = pdfium.PdfDocument(payload)
    except pdfium.PdfiumError as exc:
        msg = f"could not open the PDF: {exc}"
        raise BackendError(msg) from exc
    return cast("Pypdfium2Document", document)


def optional_module(module_name: str, *, extra: str) -> ModuleType:
    """Import an optional dependency on demand, or fail with the public typed error."""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise DependencyUnavailableError(exc.name or module_name, extra) from exc


def _resolve_window(
    request: ConversionRequest,
    page_count: int,
) -> tuple[int, int, PageRange | None]:
    """Resolve the requested window against the document; ``None`` means out of bounds."""
    if request.page_range is None:
        return 1, page_count, PageRange(start=1, end=page_count)
    first = request.page_range.start
    last = min(request.page_range.end, page_count)
    if first > page_count:
        return first, last, None
    return first, last, PageRange(start=first, end=last)


def _failure(
    *,
    code: FailureCode,
    backend: str,
    backend_version: str,
    budget_s: float,
    started: float,
    detail: str,
    page_range: PageRange | None = None,
) -> PassFailure:
    """One typed failure record (ADR-0001 §7) for the processing trace."""
    return PassFailure(
        code=code,
        pass_kind=PassKind.VISUAL,
        page_range=page_range,
        backend=backend,
        backend_version=backend_version,
        budget_s=budget_s,
        elapsed_s=time.monotonic() - started,
        detail=detail,
        occurred_at=utcnow(),
    )


def _render_page(backend_name: str, page_number: int, text: str) -> PageResult:
    """One converted page: a single paragraph chunk, ids globally unique."""
    return PageResult(
        page_number=page_number,
        blocks=[
            StructuredChunk(
                id=f"{backend_name}-p{page_number}-b0",
                kind=ChunkKind.PARAGRAPH,
                content=text,
                page_number=page_number,
                reading_order=0,
                metadata={"backend": backend_name},
            )
        ],
    )
