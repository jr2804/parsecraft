"""The judge seam, its deterministic default, and provider spec types.

A judge only RE-RANKS candidates the planner already deemed eligible; it
cannot add candidates or override hard constraints. ``DeterministicJudge``
is the default. Provider-prefixed model strings (``typesafe-ai/jev-latest``)
resolve to judges via :mod:`parsecraft.routing.judge_providers` — provider
modules import only at resolve time; this package never imports a provider
implementation. Shipped providers: ``typesafe-ai/<model>`` (the TypeSafe cloud
serving System One models), ``zen/<model>`` (OpenCode Zen) and
``ollama/<model>`` (local Ollama) — three System One endpoints sharing one
implementation. A token names the provider, never the model type.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, override, runtime_checkable

from pydantic import BaseModel, Field

from parsecraft.backends.protocol import BackendDescriptor
from parsecraft.ir.models import PageSignal
from parsecraft.routing.models import Intent, RoutingPreference
from parsecraft.routing.rules import FeatureHints, format_engine, format_is_last_resort, is_ocr, preferred_backend_for

#: Preferred backend per OCR flavor (code-owned naming contract).
#:
#: A FLAVOUR ranking, not a capacity ranking, and the distinction is load-bearing:
#: an entry says "for this kind of page this backend is the best reader", never
#: "this backend runs on this host". Whether one can run at all is decided before
#: ranking, by :func:`parsecraft.routing.rules.is_hard_eligible` against the
#: declared ``estimated_vram_gb``; this table is consulted only over the
#: candidates that survived it. Do not repoint an entry at whichever backend
#: survives a small card — measured 2026-10-31, the low-VRAM survivor returns
#: roughly a third of the text of the preferred one and does so more slowly, and
#: both paths succeed, so nothing flags the loss. The declared figures for the OCR
#: four are known to understate real allocation on an 8 GiB card (pc-da0); that is
#: a per-backend, per-page measurement and belongs in the eligibility gate.
PREFERRED_BACKENDS: dict[Intent, str | None] = {
    Intent.NATIVE: None,
    Intent.OCR_GENERAL: None,
    Intent.OCR_TABLES: "ocr-unlimited",
    Intent.OCR_VISION: "ocr-ovis",
}

#: Chars/page at which the A9 density fact saturates to 1.0. Deliberately NOT
#: ``NATIVE_MIN_TEXT_CHARS`` (40) — that constant is the classification's
#: ≥-chars binary and must not move. Calibrated on the consumer corpus range
#: (121 sparse median … 6066 dense max, a 17× range): 1000 ≈ one full typeset
#: page of prose, so sparse pages land ≈0.12 and only genuinely dense pages
#: saturate. May be re-calibrated when the 2026.10.3 corpus rerun lands.
DENSITY_REFERENCE_CHARS = 1000


@runtime_checkable
class JudgeCacheIdentity(Protocol):
    """A judge that names its ranking state for the conversion cache.

    Two judges of one class can rank differently (a preference axis, a model
    spec); a cache keyed on the class alone would serve one ranking's artifact
    for the other's query. Implementations return a short deterministic string
    naming everything that changes their ranking.
    """

    def cache_identity(self) -> str: ...


@runtime_checkable
class RoutingJudge(Protocol):
    """Orders eligible candidates best-first; returns backend names.

    ``context`` (A8) is the bounded page class for **every** page the planner
    ranks — a NATIVE page carries one too, with ``needs_ocr`` false (A9's
    pc-86l widening: gh#6's corpus is all-NATIVE, so the judge must
    discriminate sparse from dense native pages as well). ``None`` means the
    caller had no page to offer, not "this page is native".
    """

    def rank(
        self,
        intent: Intent,
        candidates: Sequence[BackendDescriptor],
        context: PageContext | None = None,
    ) -> Sequence[str]:
        """Return backend names, best pass first, as a subset of ``candidates``."""
        ...


class DeterministicJudge(RoutingJudge):
    """Cheapest sufficient, family first: the format's preferred reader →
    preferred model → native family (dependency-free first, extra-backed
    parsers after) → OCR → VRAM → name.

    ``preference`` turns the VRAM tiebreak inside one family: ``SPEED`` and
    ``BALANCED`` (the default) take the smallest declared
    ``estimated_vram_gb`` first, ``QUALITY`` the largest. **VRAM is a proxy,
    not a measurement** — parsecraft holds no quality metadata for backends, so
    the declared model size stands in for strength; it is a real if crude
    signal, not a benchmark. An undeclared size sorts last in *both*
    directions: unknown strength is not zero strength, and inventing a score
    for it would be worse than admitting we have none. The declared size is
    the WEIGHTS, and it is the admission's only budget term: what a page costs
    to run is a separate, measured fact (``capabilities.raster_envelope``,
    pc-da0), and the two never stand in for each other.

    Preference never reorders across families: for ``Intent.NATIVE`` a
    native-capable candidate stays ahead of every OCR one however large that
    model is, and a preferred backend for an OCR flavor stays first.

    ``installed_extras`` (A10) makes the NATIVE tier host-fact aware: a
    candidate whose declared ``convert_extra`` is absent from this set is
    demoted to the extra-backed tier for this host — demoted, never hidden.
    The default empty set is the honest shape for a caller with no host facts:
    every extra-gated convert is then ranked as extra-backed.

    ``formats`` names the source's media types, and it is what the three
    format-scoped rules hang on: the format's PREFERRED reader leads the
    chain, a backend that needs a system binary for THIS source is a parser
    among parsers, and a backend that claims this source only as a last
    resort never leads while another candidate covers it. All three are
    scoped to the format, so the same backend keeps its place for the formats
    it reads in-process.
    """

    def __init__(
        self,
        preference: RoutingPreference = RoutingPreference.BALANCED,
        installed_extras: frozenset[str] = frozenset(),
        formats: frozenset[str] = frozenset(),
    ) -> None:
        self._preference = preference
        self._installed_extras = installed_extras
        #: The source's media types — the one fact the format-scoped rules
        #: hang on (an engine needed for THIS format, a claim that is only a
        #: last resort for THIS format). Empty (the default) means "no source
        #: known", and the format-scoped rules are then not judged: the
        #: historical behaviour.
        self._formats = formats

    def cache_identity(self) -> str:
        """Cache-key slice: two preference axes must never share an entry."""
        return f"preference={self._preference.value}"

    @override
    def rank(
        self,
        intent: Intent,
        candidates: Sequence[BackendDescriptor],
        context: PageContext | None = None,
    ) -> Sequence[str]:
        """Order the family deterministically; ``context`` is deliberately unused.

        The fallback judge must stay a pure function of the family and the
        preference, so the page context a provider judge weighs cannot change
        what happens when no provider is configured (A8).
        """
        ordered = sorted(
            candidates,
            key=lambda descriptor: _sort_key(
                descriptor,
                intent,
                self._preference,
                self._installed_extras,
                self._formats,
            ),
        )
        return [descriptor.name for descriptor in ordered]


class PageContext(BaseModel):
    """Bounded, class-level page facts a judge may weigh (ADR-0004 A8).

    The rule table's flavor label is the call's ``intent``; what this adds is
    whether the page needs OCR at all and whether it carried any text. No page
    text, no document content, nothing unbounded.

    ``hints`` is document-level, hence constant for a whole plan, and for that
    reason deliberately **absent from** :meth:`memo_key`: a judge keyed by it
    would still share verdicts across pages that differ only in hints, which is
    correct, while two pages whose class differs never share one.
    """

    #: Code/classifier-owned verdict (augment-only, A2) — the judge may weigh it,
    #: never contradict it.
    needs_ocr: bool
    #: The page carried no text at all.
    blank: bool
    #: Document-level structural hints (``FeatureHints``).
    hints: FeatureHints
    #: Normalized text density of the page, ``[0.0, 1.0]`` — ``text_chars``
    #: over :data:`DENSITY_REFERENCE_CHARS`, saturated (A9). No bucket: the
    #: model buckets it itself; classification stays the ≥40-char binary.
    #: The default ``0.0`` is the honest "no text signal" for callers that
    #: construct a context without a page behind it.
    density: float = Field(default=0.0, ge=0.0, le=1.0)

    model_config = {"frozen": True}

    def memo_key(self) -> tuple[bool, bool, float]:
        """The per-page-variable slice of this context, for a judge's memo key.

        Two calls may share a stored verdict only when it matches; plan-constant
        facts (``hints`` here, ``machine``/``preference`` on the judge) never
        enter it, so they cannot fragment the memo. Density is per-page-variable
        (A9), so two pages that differ only by density never share a verdict.
        """
        return (self.needs_ocr, self.blank, self.density)


class JudgeSpec(BaseModel):
    """Parsed ``provider/model`` (or ``provider:model``) judge-spec string (config/CLI input).

    The model token is everything after the first separator, verbatim —
    registry paths and ``:tag`` suffixes pass through untouched, exactly as
    the model is named upstream (``ollama/hf.co/darkgoatie/TinyJev-4B-GGUF:Q8_0``).
    """

    provider: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    model: str = Field(min_length=1)


class MachineProfile(BaseModel):
    """Host facts a judge may use when ranking already-eligible candidates.

    Deliberately narrow: the judge sees the VRAM budget and GPU usability the
    planner itself enforces, so it can prefer a candidate that fits and runs on
    this machine. It is a ranking input only — a judge never widens, adds, or
    drops candidates (``plan_route``'s ``_validate_order`` keeps that
    authority), and ``None`` in the profile's place means the host is unknown,
    not that it has no GPU.
    """

    vram_budget_gb: float = Field(default=0.0, ge=0)
    #: Whether the installed runtime can use that VRAM at all. A GPU declared
    #: but unusable (``+cpu`` torch build) must reach the judge as such, or it
    #: reasonably prefers a GPU-only candidate that would crawl on this CPU.
    gpu_usable: bool = False


class JudgeProviderLoader(Protocol):
    """What a registered judge provider exports: spec, host facts, preference → judge.

    ``machine`` and ``preference`` are optional so a loader stays callable with
    the spec alone: ``machine=None`` means the caller had no host facts to offer
    (a library embedding), which is not the same as a host with no GPU, and the
    defaulted ``preference`` is the neutral one.
    """

    def __call__(
        self,
        spec: JudgeSpec,
        machine: MachineProfile | None = None,
        preference: RoutingPreference = RoutingPreference.BALANCED,
    ) -> RoutingJudge: ...


def judge_cache_identity(judge: RoutingJudge) -> str:
    """Cache-safe judge identity: class path plus ranking state when declared.

    Judges without :class:`JudgeCacheIdentity` fall back to the class path —
    correct exactly when the class has no ranking state beyond its type.
    """
    path = f"{type(judge).__module__}.{type(judge).__qualname__}"
    if isinstance(judge, JudgeCacheIdentity):
        return f"{path}:{judge.cache_identity()}"
    return path


def page_context(intent: Intent, signal: PageSignal, hints: FeatureHints) -> PageContext:
    """Bounded judge context for a page — every intent gets one.

    The original A8 rule returned ``None`` for a ``NATIVE`` intent (ranking
    native was "a native-ordering question", so the judge state and the memo
    key stayed what they were). **Superseded** (gh#6, pc-86l): gh#6's corpus
    is all-NATIVE — sparse pages (121–623 chars) want a different lead than
    dense ones (4894–6200) — so a native page now carries its class too:
    ``needs_ocr`` is true only for OCR intents (an OCR intent implies
    :func:`page_needs_ocr`, so this gate and "the page needs OCR" still agree
    by construction), plus ``blank``, ``hints``, and the normalized
    ``density`` (A9): ``text_chars`` over :data:`DENSITY_REFERENCE_CHARS`,
    saturated to ``[0.0, 1.0]`` — a typed fact, no bucket; the bucket is the
    model's call.
    """
    return PageContext(
        needs_ocr=intent is not Intent.NATIVE,
        blank=signal.blank,
        hints=hints,
        density=min(signal.text_chars / DENSITY_REFERENCE_CHARS, 1.0),
    )


def _sort_key(
    descriptor: BackendDescriptor,
    intent: Intent,
    preference: RoutingPreference,
    installed_extras: frozenset[str] = frozenset(),
    formats: frozenset[str] = frozenset(),
) -> tuple[int, int, int, int, float, str]:
    preferred = PREFERRED_BACKENDS[intent]
    ocr = is_ocr(descriptor)
    if intent is Intent.NATIVE:
        # Execution tier: the dependency-free native family leads, real parsers
        # (liteparse, docling, ...) follow, OCR is the last resort.
        # Name order alone would hand plain text to a heavyweight engine just
        # because it sorts earlier. A10: "dependency-free" is a fact about THIS
        # host — a backend whose convert extra is absent here behaves like an
        # extra-backed parser for that host (tier 1), so it never leads while a
        # deliverable alternative exists, yet stays a candidate (demote, never
        # hide).
        if ocr:
            family_rank = 2
        elif descriptor.capabilities.convert_extra is not None and descriptor.capabilities.convert_extra not in installed_extras:
            family_rank = 1  # extra-backed for THIS host
        elif descriptor.capabilities.optional_dependency_group is not None:
            family_rank = 1
        elif _engine_gated(descriptor, formats):
            # A backend that needs a system binary for THIS source is not
            # dependency-free for it: the same library reads a PDF in-process
            # and renders a DOCX through LibreOffice. Such a backend is a
            # parser among parsers, never the lead over an in-process reader.
            family_rank = 1
        else:
            family_rank = 0
    elif preferred is not None:
        family_rank = 0 if descriptor.name == preferred else (1 if ocr else 2)
    else:
        family_rank = 0 if ocr else 1
    return (
        _format_preference(descriptor, formats, intent),
        family_rank,
        _not_deliverable(descriptor, installed_extras),
        _last_resort(descriptor, formats),
        _strength(descriptor.capabilities.estimated_vram_gb, preference),
        descriptor.name,
    )


def _format_preference(descriptor: BackendDescriptor, formats: frozenset[str], intent: Intent) -> int:
    """0 when this backend is the preferred reader for the source format.

    The format-scoped preference comes FIRST in the key, ahead of the
    execution tier: a format's native reader leads even over a
    dependency-free candidate that could only serve the document by
    rendering it through another tool. It applies to a NATIVE page only —
    a page that needs OCR is served by the harness that reads it, and the
    OCR-lead guard would refuse the order otherwise.
    """
    if intent is not Intent.NATIVE:
        return 1
    preferred = preferred_backend_for(formats)
    if preferred is None:
        return 1
    return 0 if descriptor.name == preferred else 1


def _engine_gated(descriptor: BackendDescriptor, formats: frozenset[str]) -> bool:
    """Whether this backend needs an external engine to read THIS source."""
    return format_engine(descriptor, formats) is not None


def _last_resort(descriptor: BackendDescriptor, formats: frozenset[str]) -> int:
    """1 when this backend claims the source format only as a last resort.

    A last-resort claim is a statement about the OUTPUT: the backend can read
    the format, but what it produces is a projection of it. It therefore never
    leads while another candidate covers the same format — it is a fallback
    that serves when nothing else can, when the caller names it, and when the
    candidates ahead of it failed.

    The key places it AFTER deliverability: a backend that can actually
    produce the document on this host outranks one that cannot, whatever each
    of them claims about the format.
    """
    return 1 if format_is_last_resort(descriptor, formats) else 0


def _not_deliverable(descriptor: BackendDescriptor, installed_extras: frozenset[str]) -> int:
    """1 when this backend cannot deliver on this host, 0 when it can.

    A backend whose convert extra is absent here cannot produce the document
    at all — its import boundary is missing. It stays a candidate (demote,
    never hide) but it never leads while a deliverable candidate is there.
    """
    convert_extra = descriptor.capabilities.convert_extra
    if convert_extra is None or convert_extra in installed_extras:
        return 0
    return 1


def _strength(vram: float | None, preference: RoutingPreference) -> float:
    """Sort value for a candidate's declared size: bigger is stronger for QUALITY.

    An undeclared size is unknown strength rather than zero strength, so it sorts
    last in both directions.
    """
    if vram is None:
        return float("inf")
    return -vram if preference is RoutingPreference.QUALITY else vram
