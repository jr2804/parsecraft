"""Typed records, enums, and errors for the auto-mode routing harness."""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar

from pydantic import BaseModel, Field, model_validator


class EligibilityReason(StrEnum):
    """Which code-owned hard constraint dropped a candidate.

    One member per rule :func:`parsecraft.routing.rules.exclusion` applies, in
    the order the rules are evaluated. The reason is a reportable fact: a
    candidate that never ran is otherwise invisible (pc-mv0).
    """

    MISSING_OPTIONAL_DEPENDENCY = "missing-optional-dependency"
    OCR_DISABLED = "ocr-disabled"
    GPU_UNAVAILABLE = "gpu-unavailable"
    FORMAT_NOT_COVERED = "format-not-covered"
    MODEL_ASSET_UNAVAILABLE = "model-asset-unavailable"
    LANGUAGE_NOT_SUPPORTED = "language-not-supported"
    ENGINE_MISSING = "engine-missing"


class Intent(StrEnum):
    """What a page needs: native extraction or a specific OCR flavor."""

    NATIVE = "native"
    OCR_GENERAL = "ocr"
    OCR_TABLES = "ocr-tables"
    OCR_VISION = "ocr-vision"


class RoutingPreference(StrEnum):
    """How hard the caller wants the ranking to lean towards capability.

    A *preference*, never a permission: it only orders candidates the hard
    constraints already admitted, and it never crosses the family precedence
    (a native lead stays ahead of OCR for ``Intent.NATIVE``).
    """

    SPEED = "speed"
    BALANCED = "balanced"
    QUALITY = "quality"


class RoutingError(Exception):
    """Base class for all routing-harness failures."""


class Exclusion(BaseModel):
    """One candidate the hard constraints dropped, and why.

    The record of an outcome that happened: the backend was registered, it
    could have served the source, and the plan refused it (pc-mv0). Without it
    the only evidence of a dropped backend is its absence.
    """

    backend: str = Field(min_length=1)
    reason: EligibilityReason
    #: Human-readable detail, naming the fact that decided it (the extra, the
    #: engine, the format) in the vocabulary the routing docs use.
    detail: str = Field(min_length=1)
    #: Whether supplying the one missing fact would admit this backend for
    #: this source. A missing extra on a backend that could not have served the
    #: source anyway is not actionable — the extra was never the reason.
    actionable: bool = False


class NoEligibleBackendError(RoutingError):
    """No backend survives the code-owned hard constraints."""

    def __init__(self, intent: Intent | None, detail: str) -> None:
        self.intent = intent
        self.detail = detail
        suffix = f" for intent {intent.value!r}" if intent is not None else ""
        super().__init__(f"no eligible backend{suffix}: {detail}")


class JudgeViolationError(RoutingError):
    """An injected judge returned a candidate the hard rules reject."""

    def __init__(self, name: str, detail: str, intent: Intent) -> None:
        self.name = name
        self.detail = detail
        self.intent = intent
        super().__init__(f"judge returned invalid candidate {name!r} for intent {intent.value!r}: {detail}")


class RoutingConstraints(BaseModel):
    """Hard, code-owned planning constraints — never delegated to a judge.

    ``formats`` is the set of source **MIME media types** the plan must
    serve; a candidate must support every one of them. An empty set means no
    format restriction.
    """

    #: Fields that shape the EXPLANATION of a drop, not the plan: they change
    #: no eligibility, no backend choice and no output, so they stay OUT of the
    #: conversion cache key. A change in how a drop is reported must not
    #: invalidate every cached artifact — the same reason the request-bounds
    #: segment is omitted when it is empty.
    REPORTING_ONLY: ClassVar[tuple[str, ...]] = ("engines_probed",)

    formats: set[str] = Field(default_factory=set)
    installed_extras: set[str] = Field(default_factory=set)
    #: VRAM the runtime can actually use (0.0 when no usable GPU: see
    #: ``EnvironmentInfo.gpu_usable``, which also consults the torch build).
    vram_budget_gb: float = Field(default=0.0, ge=0)
    #: Whether the installed runtime can use a CUDA GPU at all. A GPU-required
    #: candidate (``gpu_requirement == 1.0``) is dropped without it, so a
    #: machine whose GPU exists but is unusable never gets a CPU-fallback run.
    gpu_usable: bool = False
    #: External engines this host can use (see ``EnvironmentInfo.engines``). A
    #: candidate declaring ``required_engine`` is dropped unless its engine is
    #: in here; every other candidate is unaffected.
    engines: frozenset[str] = Field(default_factory=frozenset)
    #: Whether ``engines`` carries the HOST's PROBED engine set (a fact) rather
    #: than a configuration's declaration (an intent). It decides the exclusion
    #: MESSAGE, because the two answer different questions: a probed set may say
    #: "not installed on this host" (the probe looked and did not find it),
    #: while a declared set may only say "not provisioned for this run" (the
    #: run never looked, so the host's state is unknown — claiming otherwise
    #: would send an operator to install what they already have). Issue #11:
    #: the message claimed a host fact the configuration path never probed.
    engines_probed: bool = False
    #: Asset ids ("model_id@revision") verified present in the managed cache
    #: (mirrors ``EnvironmentInfo.cached_assets``). Offline excludes DOWNLOADS,
    #: not assets (pc-m0k): a candidate whose declared model asset is verified
    #: here stays eligible when ``offline`` is set — offline means "do not
    #: download", literally.
    cached_assets: frozenset[str] = Field(default_factory=frozenset)
    #: How many passes a page may try: ``candidates[0]`` is the pass-1 route and
    #: the rest are ordered fallbacks. A candidate that declared the source
    #: format a last resort is exempt (it never leads, and dropping it would
    #: let the budget decide that an unconvertible document is better than one
    #: the fallback could serve) — see ADR-0004's 2026-12-01 amendment.
    max_passes: int = Field(default=1, ge=1)
    allow_ocr: bool = True
    offline: bool = True
    #: Requested document language (BCP-47); ``None`` places no language
    #: restriction. A language-agnostic candidate is never excluded by it.
    language: str | None = None
    #: Ranking preference *within* the eligible family (see
    #: :class:`RoutingPreference`); it orders candidates, it never widens them.
    preference: RoutingPreference = RoutingPreference.BALANCED
    #: Preferred backend name (CLI ``--backend``, library callers): the planner
    #: moves it to the front of a page's valid order when it is eligible for
    #: that page, and leaves the order untouched when it is not — preference is
    #: a ranking input, never a hard constraint, and never a page-level abort.
    #: For ``NATIVE`` pages an OCR-capable preferred backend never leads (the
    #: non-OCR lead invariant stands); it slots in directly after the lead.
    preferred_backend: str | None = None
    #: Hard pin: the only backend the plan may dispatch (CLI ``--no-auto
    #: --backend X``). Applied as an eligibility filter before intent families
    #: are computed, so a page the pinned backend cannot serve fails loudly
    #: (never silently falls back), while a page it *can* serve keeps the normal
    #: degrade/skip paths — a blank page degrades to native rather than failing
    #: the pin.
    only_backend: str | None = None
    #: Per-backend constructor options, keyed by backend name, spread into the
    #: backend's ``BackendConfig.options`` at dispatch time (e.g.
    #: ``{"mineru": {"effort": "high"}}``). Options are consumer intent, not
    #: planning state: they never change eligibility, and they are part of the
    #: conversion-cache key (a different option is a different conversion).
    backend_options: dict[str, dict[str, str | int | float | bool]] = Field(default_factory=dict)


class PageRoute(BaseModel):
    """One page's plan: ordered candidate passes and the chosen reason.

    ``candidates`` is capped at ``constraints.max_passes``; the first entry
    is the pass-1 route and any later entries are fallback passes. One
    exception: a candidate that declared the source format a last resort
    stays in the chain even when the cap would have dropped it (it never
    leads, so it costs nothing while a capped pass succeeds, and it is the
    only way "the candidates ahead of it failed" is served at all).
    """

    page_number: int = Field(ge=1)
    intent: Intent
    candidates: list[str] = Field(min_length=1)
    chosen: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    #: Set only when ``plan_route`` degraded this page (NATIVE-lead mirror):
    #: distinguishes mojibake (garbled) from thin content (short text).
    degradation_code: str | None = None
    #: Threshold fraction met, in [0, 1]; set together with ``degradation_code``.
    degradation_score: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def _chosen_is_first(self) -> PageRoute:
        if self.chosen != self.candidates[0]:
            msg = f"chosen {self.chosen!r} must be candidates[0] {self.candidates[0]!r}"
            raise ValueError(msg)
        if (self.degradation_code is None) != (self.degradation_score is None):
            msg = "degradation_code and degradation_score must appear together"
            raise ValueError(msg)
        return self


class RoutingPlan(BaseModel):
    """Deterministic outcome of ``plan_route``: identical inputs → identical plan."""

    primary: str = Field(min_length=1)
    pages: list[PageRoute] = Field(min_length=1)
    #: The candidates the hard constraints dropped, with the reason each was
    #: dropped (pc-mv0). A backend that never ran is an outcome, not an
    #: absence: this is where the evidence lives.
    excluded: list[Exclusion] = Field(default_factory=list)
