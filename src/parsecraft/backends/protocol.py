"""Public backend protocol: what a backend is and what a request carries.

Third parties implement :class:`DocumentBackend` and expose a
:class:`BackendFactory` — see ``AGENTS.md`` next to this file for the
registration contract. Heavy runtimes (vLLM, Transformers, model code) must be
imported *inside* factory/backend methods, never at module import time.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from parsecraft.ir.models import (
    Diagnostic,
    PageRange,
    PageResult,
    PageSignal,
    PassFailure,
)

#: ``gpu_requirement`` anchors — the soft scale a backend declares.
GPU_NOT_NEEDED = 0.0
#: Runs on CPU or GPU alike: a GPU is a speedup, never a precondition.
GPU_OPTIONAL = 0.5
#: Must not run on CPU: without a usable GPU this backend is ineligible.
GPU_REQUIRED = 1.0


class ModelSource(StrEnum):
    """Which upstream publishes a pinned asset (ADR-0008 decision 11).

    The Hugging Face Hub is what every descriptor written before this field
    already assumed; ``GITHUB`` names an asset whose publisher is a git host.
    Provenance for a hashed download belongs with the upstream that publishes
    the file — a mirror can re-tag it or vanish, and a mirror that lacks a file
    (the Hub copy of ``tessdata_fast`` has no ``equ``) would silently void the
    asset's own formula decision.
    """

    HUGGINGFACE = "huggingface"
    GITHUB = "github"


class SourceDocument(BaseModel):
    """A document handed to a backend: path-based or in-memory."""

    uri: str = Field(min_length=1)
    media_type: str | None = None
    content: bytes | None = None


class AssetFilePin(BaseModel):
    """One pinned file of a model asset: repo path, sha256, size in bytes."""

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int | None = Field(default=None, ge=0)


class ModelAssetDescriptor(BaseModel):
    """Pinned model-asset metadata (license + reproducibility contract)."""

    model_id: str = Field(min_length=1)
    model_revision: str = Field(min_length=1)
    model_license: str = Field(min_length=1)
    code_license: str = Field(min_length=1)
    asset_license: str = Field(min_length=1)
    requires_user_acceptance: bool = False
    source_urls: list[str] = Field(default_factory=list)
    size_bytes: int | None = Field(default=None, ge=0)
    quantization: str | None = None
    estimated_vram_gb: float | None = Field(default=None, ge=0)
    #: Per-file integrity manifest for downloads (empty until pinned).
    file_pins: tuple[AssetFilePin, ...] = ()
    #: Which upstream the pinned files are fetched from. Defaulted, so a
    #: descriptor that says nothing keeps the historical Hub behaviour and
    #: every existing backend is unaffected.
    model_source: ModelSource = ModelSource.HUGGINGFACE


class RasterPoint(BaseModel):
    """One MEASURED point of a backend's raster/VRAM envelope (pc-da0).

    A point is a fact about a real run on a real card, never a prediction:

    - ``vram_gb`` — the VRAM budget of that run.
    - ``pixels`` — the raster AREA of the page it ran on, in pixels.
    - ``converted`` — whether the run converted the page or died on it.
    """

    vram_gb: float = Field(gt=0)
    pixels: int = Field(gt=0)
    converted: bool = True


class RasterEnvelope(BaseModel):
    """The measured raster/VRAM envelope of one backend family (pc-da0).

    ``estimated_vram_gb`` says how big the WEIGHTS are; it says nothing about
    what one rasterized page costs to run through the model, and that is the
    number that decides whether a page fits (pc-da0: four of five OCR backends
    cannot finish one A4 page at the shipped resolution on an 8 GiB card).

    The envelope is the missing half, stated as measurements: the pages a
    backend converted, and the pages it died on. From those points the OCR
    family derives the largest raster that fits a given budget, and a backend
    is not admitted to a page beyond it.

    An empty envelope means "no activation model declared" — the area cap
    stays exactly as it is today.
    """

    points: tuple[RasterPoint, ...] = ()


class BackendCapabilities(BaseModel):
    """Static, import-free facts about a backend."""

    #: MIME media types this backend can parse — a *capability* statement, not a
    #: file-discovery list. Walking a filesystem needs extension→MIME mapping,
    #: which is lossy and OS-dependent and therefore the consumer's job.
    supported_formats: list[str] = Field(default_factory=list)
    supports_page_ranges: bool = True
    supports_multi_page: bool = True
    #: How much this backend depends on a *usable* CUDA GPU, 0.0–1.0 (the
    #: ``GPU_*`` scale). Only :data:`GPU_REQUIRED` is a hard gate: the planner
    #: drops it when no usable GPU is present, whatever ranking says. The
    #: intermediate values are ranking and explanation facts — a CPU-capable
    #: backend stays eligible either way, because a slow answer beats none.
    gpu_requirement: float = Field(default=GPU_NOT_NEEDED, ge=0.0, le=1.0)
    estimated_vram_gb: float | None = Field(default=None, ge=0)
    #: The measured raster/VRAM envelope of this backend family: what a page
    #: costs to run through the model, stated as measurements rather than as a
    #: number of weights. ``None`` (the default) means the backend declares no
    #: activation model, and the raster area cap stays exactly as it is today
    #: (pc-da0).
    raster_envelope: RasterEnvelope | None = None
    optional_dependency_group: str | None = None

    #: True when ``analyze()`` delegates to this backend's own library instead of
    #: being parsecraft's own inspection over core dependencies. The analyzer pool
    #: prefers in-package inspection: it is cheap, deterministic, and — the reason
    #: this field exists (pc-s7g) — a licence-driven packaging promotion must not
    #: decide which parser produces the routing signals. Promoting ``liteparse``
    #: and ``pdf-inspector`` from extra to base did exactly that, because name
    #: order among base claimers handed PDFs to ``liteparse``.
    delegated_analysis: bool = False
    #: The optional extra whose import boundary the CONVERT path crosses — its
    #: absence makes conversion un-deliverable on this host (``pymupdf``
    #: analyzes on core pypdf but converts via ``parsecraft[pymupdf]``/PyMuPDF).
    #: ``None`` means convert needs nothing beyond core/base deps. This is the
    #: convert path's import boundary, not every import: analyze()-only imports
    #: never appear here (ADR-0004 A10).
    convert_extra: str | None = None
    model_asset: ModelAssetDescriptor | None = None
    #: True when the backend reads pages that carry no text layer of their own —
    #: it runs OCR/VLM recognition, whatever else it can do. This is an ADMISSION
    #: fact (an OCR-intent page may be routed here), never a ranking fact: the
    #: backend keeps its extraction tier, its ``allow_ocr`` gate and its judge
    #: family, because ``is_ocr`` answers "is this an OCR harness", not "can this
    #: backend read a scan". A backend whose *name* says it is an OCR harness
    #: declares nothing here; the predicate already sees it.
    ocr_capable: bool = False
    #: BCP-47 tags this backend declares support for; empty = language-agnostic.
    languages: tuple[str, ...] = ()
    #: External engine this backend cannot run without — an OS package or other
    #: binary, discovered rather than imported. ``None`` (the default) means the
    #: backend needs nothing beyond its Python dependencies. The name is
    #: generic on purpose: routing compares it against the host's probed
    #: engines and special-cases no backend name (ADR-0008 decision 13).
    required_engine: str | None = None
    #: External engine this backend needs to read ONE SPECIFIC format, keyed by
    #: MIME media type. It is the per-format twin of ``required_engine``: a
    #: backend may need a system binary for one format and nothing at all for
    #: another (a parser that renders office documents through LibreOffice but
    #: reads PDFs in-process). A backend-level ``required_engine`` already
    #: covers every format it claims, so the two never disagree — the
    #: format-scoped map only adds the formats whose need is narrower.
    #: Routing compares the engine name against the host's probed engines and
    #: special-cases no backend name (ADR-0008 decision 13).
    format_engines: dict[str, str] = Field(default_factory=dict)
    #: The formats this backend claims ONLY as a last resort, keyed by MIME
    #: media type. A last-resort claim is a statement about the OUTPUT, not
    #: about the host: the backend can read the format, but what it produces
    #: is a projection of it — a converter whose office output is a lossy HTML
    #: rendering of a format another backend reads natively. Such a backend
    #: never LEADS while another candidate covers the same format; it serves
    #: when nothing else can, when the caller names it explicitly, and when
    #: the candidates ahead of it failed.
    last_resort_formats: list[str] = Field(default_factory=list)
    #: The constructor option keys this backend accepts through
    #: ``BackendConfig.options``. ``None`` (the default) means the backend does
    #: not declare its option surface — the permissive mode a third-party
    #: backend stays in until it declares one (pc-23b). ``()`` declares that
    #: the backend accepts no option at all, which is a declaration like any
    #: other: it makes an unknown key an error instead of a silent no-op.
    accepted_options: tuple[str, ...] | None = None


class BackendDescriptor(BaseModel):
    """What the registry hands out: identity + capabilities, no code."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    version: str = Field(default="0.0.0", min_length=1)
    capabilities: BackendCapabilities

    # `factory` is deliberately NOT a field: the registry binds descriptor to
    # factory internally, keeping this a pure data record (serializable, no
    # callable on the model). Deviation from the plan's descriptor sketch.


class BackendConfig(BaseModel):
    """Per-instance backend configuration passed to the factory."""

    name: str = Field(min_length=1)
    options: dict[str, str | int | float | bool] = Field(default_factory=dict)


class AnalysisResult(BaseModel):
    """Output of ``DocumentBackend.analyze`` — planner input state."""

    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    page_count: int = Field(ge=0)
    signals: list[PageSignal] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class ConversionRequest(BaseModel):
    """Everything a backend may do — bounds live here, not in global state.

    ``cancellation`` is polled for a ``True`` result; timeouts and budgets are
    hard expectations a backend must honor or return a structured failure.

    ``extra="forbid"`` is load-bearing, not hygiene: the executor builds this
    object from ``**RequestOptions().model_dump()`` (pc-c54), so a knob that
    exists on ``RequestOptions`` but not here would otherwise be silently
    dropped by pydantic's default and the caller would never learn. Forbidding
    extras turns that silent loss into an error at the only construction site
    that can hit it.
    """

    model_config = ConfigDict(extra="forbid")

    source: SourceDocument
    page_range: PageRange | None = None
    region_ids: frozenset[str] = Field(default_factory=frozenset)
    timeout_s: float | None = Field(default=None, gt=0)
    cancellation: Callable[[], bool] | None = None
    max_output_chars: int | None = Field(default=None, gt=0)
    max_context_tokens: int | None = Field(default=None, gt=0)
    #: The VRAM budget of the card this run may use, in GiB. The executor owns
    #: it (a host fact, like ``source`` and ``page_range`` — never a caller
    #: preference), and it is what a backend with a measured raster envelope
    #: admits a page against (pc-da0). ``None`` means "no budget known": the
    #: backend then keeps today's behaviour.
    vram_budget_gb: float | None = Field(default=None, gt=0)


class BackendRef(BaseModel):
    """Identity of the backend that produced a result (provenance anchor)."""

    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    model_id: str | None = None
    model_revision: str | None = None


class BackendResult(BaseModel):
    """Converged IR output of ``DocumentBackend.convert``."""

    backend: BackendRef
    pages: list[PageResult] = Field(default_factory=list)
    failures: list[PassFailure] = Field(default_factory=list)
    elapsed_s: float = Field(ge=0)


@runtime_checkable
class DocumentBackend(Protocol):
    """A backend: analyzes a source and converts bounded slices of it."""

    name: str
    capabilities: BackendCapabilities

    def analyze(self, source: SourceDocument) -> AnalysisResult:
        """Collect deterministic signals without converting content."""
        ...

    def convert(self, request: ConversionRequest) -> BackendResult:
        """Convert the requested slice into canonical IR pages."""
        ...


@runtime_checkable
class BackendFactory(Protocol):
    """What registration accepts: a light module-level object.

    ``descriptor`` must carry the registry name; ``__call__`` is the *only*
    place heavy imports may happen.
    """

    descriptor: BackendDescriptor

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        """Build a backend instance for ``config``."""
        ...


__all__ = [
    "AnalysisResult",
    "BackendCapabilities",
    "BackendConfig",
    "BackendDescriptor",
    "BackendFactory",
    "BackendRef",
    "BackendResult",
    "ConversionRequest",
    "DocumentBackend",
    "ModelAssetDescriptor",
    "PageSignal",
    "SourceDocument",
]
