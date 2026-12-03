"""Execute a routing plan: plan → contiguous groups → attempts → document.

Keeps :mod:`parsecraft.routing` pure (planning only): this module imports
routing, never the reverse.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from time import monotonic
from typing import Protocol, get_origin

from pydantic import BaseModel, Field

from parsecraft.backends.errors import BackendError, DependencyUnavailableError
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendConfig,
    BackendResult,
    ConversionRequest,
    SourceDocument,
)
from parsecraft.backends.registry import BackendRegistry
from parsecraft.ir.models import (
    Diagnostic,
    DiagnosticLevel,
    DocumentMetadata,
    DocumentResult,
    FailureCode,
    PageRange,
    PageResult,
    PassFailure,
    PassKind,
    PassStatus,
    QualitySignal,
    TraceEntry,
    utcnow,
)
from parsecraft.pipeline.models import PageGroup, PassAttempt, PipelineResult
from parsecraft.routing import (
    DeterministicJudge,
    Intent,
    RoutingConstraints,
    RoutingJudge,
    RoutingPlan,
    judge_cache_identity,
    plan_route,
)
from parsecraft.routing.models import PageRoute

#: Placeholder diagnostic emitted when every candidate of a group failed.
#: The same code names the document-level quality signal, so one greppable name
#: covers the per-page record and the whole-document verdict.
ALL_PASSES_FAILED_CODE = "pipeline-all-passes-failed"

#: Emitted IN ADDITION to :data:`ALL_PASSES_FAILED_CODE` when every failed attempt
#: on a page failed for the same reason: the deadline (:data:`FailureCode.TIMEOUT`).
#: A caller that only needs "this page is missing" keeps reading
#: :data:`ALL_PASSES_FAILED_CODE`; this code is for wording and reporting.
#: Published here, beside its sibling, so consumers import one module for both.
PIPELINE_TIMEOUT_CODE = "pipeline-timeout"

#: Emitted when an OCR-intent page was planned onto a parser that reads scans
#: internally (``capabilities.ocr_capable``) and came back with no blocks at all
#: (pc-8ti). The pipeline seam of the pair: the adapter seam (pc-04u) records
#: WHY its own models could not run, this one guarantees a caller who planned an
#: OCR-capable parser is never told nothing at all. A zero-block page from such a
#: backend is indistinguishable from a page with no content, so it must not exit
#: 0 silently — and it is deliberately NOT a failure, because a legitimately
#: empty page is a valid document.
DEGRADED_EMPTY_OUTPUT_CODE = "degraded-empty-output"

#: Document-level diagnostic naming a candidate the hard constraints dropped
#: (pc-mv0). The pages carry the winner and the trace carries the attempts;
#: what the plan refused to admit is in neither, so it is recorded here.
#: ``WARNING`` marks the actionable case (a missing extra the host could have
#: installed for this source), ``INFO`` the merely true ones.
ROUTING_BACKEND_EXCLUDED_CODE = "routing-backend-excluded"

#: Document-level diagnostic naming the backend the caller ASKED FOR when it
#: served no page (pc-ndc). A preferred backend is a ranking input, not a
#: guarantee: the plan serves a page with another backend whenever the named
#: one is not eligible for it. The pages carry the winner, so the reader can
#: see WHICH backend answered - but not that the one they named did not.
REQUESTED_BACKEND_UNUSED_CODE = "requested-backend-unused"


class CacheProtocol(Protocol):
    """Injectable conversion-cache seam (see ``parsecraft.cache``)."""

    def get(self, key: str) -> DocumentResult | None:
        """Stored document for ``key`` or ``None`` (any miss condition)."""
        ...

    def put(self, key: str, result: DocumentResult) -> None:
        """Store a freshly executed document under ``key``."""
        ...


class RequestOptions(BaseModel):
    """Caller-supplied per-request knobs; the executor merges them with routing facts.

    Carries ONLY caller preferences — ``source`` and ``page_range`` stay
    executor-owned (routing facts, not preferences) and are merged at the
    ``ConversionRequest`` build site. An empty instance builds byte-identical
    requests to today (acceptance: ``model_dump()`` equality).
    """

    timeout_s: float | None = Field(default=None, gt=0)
    cancellation: Callable[[], bool] | None = None
    max_output_chars: int | None = Field(default=None, gt=0)
    max_context_tokens: int | None = Field(default=None, gt=0)
    region_ids: frozenset[str] = Field(default_factory=frozenset)


def execute(
    analysis: AnalysisResult,
    registry: BackendRegistry,
    constraints: RoutingConstraints,
    source: SourceDocument,
    judge: RoutingJudge | None = None,
    *,
    produced_at: datetime | None = None,
    cache: CacheProtocol | None = None,
    ocr_classifier: str | None = None,
    text_classifier: str | None = None,
    options: RequestOptions | None = None,
) -> PipelineResult:
    """Plan the route, dispatch contiguous groups, and aggregate the document.

    Deterministic for fixed inputs and a pinned ``produced_at`` (trace timing
    fields are runtime measurements). Heavy imports happen only inside
    ``registry.create`` — the instantiation boundary.

    A document no page of which could be converted is still returned, but it
    carries one document-level quality signal naming the diagnosis
    (:func:`pipeline_failure` reads it back), so callers can fail loudly instead
    of shipping an empty success. Such a document is never written to ``cache``:
    a missing extra is environment state, not a property of the content.

    ``cache`` (default ``None`` = exactly the previous behaviour) is keyed on
    source bytes + registry fingerprint + canonical constraints + effective
    judge identity + the two classifier spec strings: a hit returns the stored
    ``DocumentResult`` without any dispatch (its ``groups`` record the planned
    groups with no attempts — nothing was executed); a miss executes and
    stores. All filesystem policy lives behind the injected protocol.

    ``options`` (default ``None`` = byte-identical requests to today) carries
    caller-supplied per-request bounds; ``_execute_group`` merges them with
    the routing facts (``source``, ``page_range``) it alone knows when building
    each ``ConversionRequest``.
    """
    plan = plan_route(analysis, registry.list_backends(), constraints, judge)
    key = _cache_key(source, registry, constraints, judge, ocr_classifier, text_classifier, options) if cache is not None else None
    if cache is not None and key is not None:
        cached = cache.get(key)
        if cached is not None and pipeline_failure(cached) is None:
            return PipelineResult(document=cached, plan=plan, groups=_planned_groups(plan, registry))
    pages: list[PageResult] = []
    trace: list[TraceEntry] = []
    groups: list[PageGroup] = []
    for group_routes in _group_pages(plan.pages, registry):
        group_pages, group_trace, group = _execute_group(
            group_routes,
            registry,
            source,
            analysis,
            constraints.offline,
            constraints.backend_options,
            options,
            constraints.vram_budget_gb,
        )
        pages.extend(group_pages)
        trace.extend(group_trace)
        groups.append(group)

    metadata = DocumentMetadata(
        source_uri=source.uri,
        source_hash=analysis.source_hash,
        format=source.media_type or "application/octet-stream",
        page_count=len(pages),
        title=None,
        produced_at=produced_at if produced_at is not None else utcnow(),
        package_version=_package_version(),
    )
    document = DocumentResult(
        metadata=metadata,
        pages=pages,
        trace=trace,
        quality=_document_quality(plan, pages, trace, registry),
        diagnostics=_document_diagnostics(plan, constraints, pages),
    )
    if cache is not None and key is not None and pipeline_failure(document) is None:
        cache.put(key, document)
    return PipelineResult(document=document, plan=plan, groups=groups)


def pipeline_failure(document: DocumentResult) -> PassFailure | None:
    """The failure that left the whole document empty, or ``None``.

    A document counts as failed only when no page produced a single block **and**
    every page carries the all-passes-failed warning. So a source whose pages
    legitimately convert to nothing is not a failure, and a partial degradation
    (some pages with content, some without) is not one either — that stays a
    successful document with a warning.

    Derived from the document alone rather than from ``PipelineResult.groups``,
    because a cache hit records plan-shaped groups with no attempts; the document
    carries its own verdict either way.
    """
    return _total_failure(document.pages, document.trace)


def _document_quality(
    plan: RoutingPlan,
    pages: Sequence[PageResult],
    trace: Sequence[TraceEntry],
    registry: BackendRegistry,
) -> list[QualitySignal]:
    """Plan degradations, empty OCR-capable output, and the total-failure diagnosis."""
    quality = _quality_from_plan(plan)
    quality.extend(_empty_output_signals(plan, pages, registry))
    failure = _total_failure(pages, trace)
    if failure is not None:
        quality.append(_all_passes_failed_signal(failure, len(pages)))
    return quality


def _document_diagnostics(
    plan: RoutingPlan,
    constraints: RoutingConstraints,
    pages: Sequence[PageResult],
) -> list[Diagnostic]:
    """The document-level observations: what the plan refused, and what answered.

    Two facts, one list. The exclusions say which candidates the hard
    constraints dropped and why; the requested-backend record says that the
    backend the caller NAMED served no page, which the pages cannot show (they
    carry the winner, not the absence of the one that was asked for).
    """
    diagnostics = _excluded_diagnostics(plan)
    requested = _requested_backend_diagnostic(plan, constraints, pages)
    if requested is not None:
        diagnostics.append(requested)
    return diagnostics


def _excluded_diagnostics(plan: RoutingPlan) -> list[Diagnostic]:
    """The candidates the host could have run but did not, as document records.

    A dropped backend is an outcome that happened: it was registered, it could
    have served the source, and the plan refused it (pc-mv0). The pages carry
    the winner and the trace carry the attempts — neither shows what was
    refused, so the document records it.

    Only the ACTIONABLE exclusions are recorded. A backend that could not have
    served this source anyway (a CSV reader on a PDF) is not a fact about the
    host, and a document-level list of those is noise; the plan keeps the
    complete list, so ``parsecraft inspect --json`` still shows every dropped
    candidate with its reason.
    """
    return [
        Diagnostic(
            level=DiagnosticLevel.WARNING,
            code=ROUTING_BACKEND_EXCLUDED_CODE,
            message=f"{item.backend} was excluded: {item.detail}",
        )
        for item in plan.excluded
        if item.actionable
    ]


def _requested_backend_diagnostic(
    plan: RoutingPlan,
    constraints: RoutingConstraints,
    pages: Sequence[PageResult],
) -> Diagnostic | None:
    """The named backend served nothing - say so, and say who did (pc-ndc).

    A preferred backend is a ranking input, never a guarantee: the plan
    serves a page with another backend whenever the named one is not eligible
    for it (a missing extra, an absent engine, a format it does not cover).
    That is right, but a reader of the Markdown projection cannot tell that the
    backend they asked for is not the one that answered - the output simply
    looks like its work. The diagnostic closes that gap: it names the
    requested backend, repeats the plan's own reason when the plan refused
    the backend outright, and names the backends that served the document
    instead.
    """
    requested = constraints.preferred_backend
    if requested is None:
        return None
    if any(page.backend == requested for page in pages):
        return None
    served = sorted({page.backend for page in pages if page.backend is not None})
    reason = next((item.detail for item in plan.excluded if item.backend == requested), None)
    message = f"the requested backend {requested!r} served no page"
    if reason is not None:
        message = f"{message}: {reason}"
    if served:
        message = f"{message}; {', '.join(served)} served the document instead"
    return Diagnostic(
        level=DiagnosticLevel.WARNING,
        code=REQUESTED_BACKEND_UNUSED_CODE,
        message=message,
    )


def _total_failure(pages: Sequence[PageResult], trace: Sequence[TraceEntry]) -> PassFailure | None:
    """``pipeline_failure`` over the raw pieces, for the aggregator that has no document yet.

    All-or-nothing on purpose: a document is only a total failure when **every**
    page is typed-failed and no page produced blocks. A partially-empty document
    therefore keeps its exit status and reports per-page signals instead — so
    "some pages empty" and "all pages empty" are deliberately different outcomes,
    and widening one of the two conditions here would silently move documents
    across that boundary.
    """
    if not pages or any(page.blocks for page in pages):
        return None
    flagged = all(any(diagnostic.code == ALL_PASSES_FAILED_CODE for diagnostic in page.diagnostics) for page in pages)
    if not flagged:
        return None
    return next((entry.failure for entry in trace if entry.failure is not None), None)


def _all_passes_failed_signal(failure: PassFailure, page_count: int) -> QualitySignal:
    """One document-level quality signal stating the diagnosis once (``page_number=None``)."""
    return QualitySignal(
        name=ALL_PASSES_FAILED_CODE,
        score=0.0,
        detail=f"all {page_count} page(s) failed: {failure.code.value} in {failure.backend}: {failure.detail}",
        page_number=None,
    )


def _cache_key(
    source: SourceDocument,
    registry: BackendRegistry,
    constraints: RoutingConstraints,
    judge: RoutingJudge | None,
    ocr_classifier: str | None = None,
    text_classifier: str | None = None,
    options: RequestOptions | None = None,
) -> str:
    """sha256 over source bytes, registry fingerprint, constraints, judge id, classifier specs, request bounds.

    The two classifier segments are verbatim spec strings (``"none"`` when absent),
    keyed by configuration rather than resolved identity: a resolved instance does
    not retain its spec, and an explicit text spec can name a model the routing
    judge never uses (so the judge's own identity is the wrong value there). A plan
    digest cannot replace the text segment — classification runs inside
    ``extract_text_pages``, downstream of ``plan_route`` (same plan, different
    chunks). Cf. ``JudgeCacheIdentity``: "a cache keyed on the class alone would
    serve one ranking's artifact for the other's query" — the classifier bug is
    the same sentence with a different noun.
    """
    # ponytail: a content-less source keys on its uri instead of hashing the
    # file (execute must stay I/O-free); upgrade path is hashing the bytes at
    # the read_source boundary, where the file is already open.
    source_bytes = source.content if source.content is not None else source.uri.encode("utf-8")
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    effective_judge = judge if judge is not None else DeterministicJudge()
    judge_id = judge_cache_identity(effective_judge)
    # The bounds segment is omitted when empty: a defaulted request keys
    # exactly as it did before bounds were keyed (6-element material), so no
    # existing cache entry is invalidated by the mere presence of the seam.
    bounds = _bounds_segment(options)
    material = json.dumps(
        [
            source_hash,
            registry.fingerprint(),
            _canonical_constraints(constraints),
            judge_id,
            _classifier_segment(ocr_classifier),
            _classifier_segment(text_classifier),
            *([bounds] if bounds != "{}" else []),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _classifier_segment(spec: str | None) -> str:
    """One key element per classifier: the stripped spec, ``"none"`` when absent."""
    return spec.strip() if spec and spec.strip() else "none"


def _bounds_segment(options: RequestOptions | None) -> str:
    """One canonical key element for the request bounds that change the bytes.

    Only knobs that change the produced document enter the material:
    ``max_output_chars`` truncates pages, ``max_context_tokens`` changes
    generation, ``region_ids`` scopes extraction by intent. ``timeout_s`` is
    deliberately OUT: a deadline changes how long we wait, not what a success
    contains — a cached artifact from a longer deadline is still valid output,
    and keying it would invalidate every entry whenever an operator tightened
    a deadline. ``cancellation`` is a control channel, not an input: a
    cancelled run stores nothing (a full cancel leaves no blocks, and
    ``pipeline_failure`` keeps it out of the cache), so it can never poison a
    later hit.
    Only non-default values enter the segment, and an empty segment is
    omitted from the key material entirely — so ``RequestOptions()`` keys
    exactly as it did before bounds were keyed (today's digest bit-for-bit),
    and no existing cache entry is invalidated by the mere presence of the seam.
    """
    active = options if options is not None else RequestOptions()
    defaults = RequestOptions()
    material: dict[str, object] = {}
    if active.max_output_chars != defaults.max_output_chars:
        material["max_output_chars"] = active.max_output_chars
    if active.max_context_tokens != defaults.max_context_tokens:
        material["max_context_tokens"] = active.max_context_tokens
    if active.region_ids != defaults.region_ids:
        material["region_ids"] = sorted(active.region_ids)
    return json.dumps(material, sort_keys=True, separators=(",", ":"))


def _canonical_constraints(constraints: RoutingConstraints) -> str:
    """Deterministic JSON: stable key order, set-valued fields sorted.

    The REPORTING-ONLY fields are dropped: they shape the explanation of a
    drop, not the plan, so keying them would invalidate every cached artifact
    whenever the wording changed.
    """
    dumped: dict[str, object] = constraints.model_dump(mode="json")
    for name in type(constraints).REPORTING_ONLY:
        dumped.pop(name, None)
    for name, field in type(constraints).model_fields.items():
        value = dumped.get(name)
        if get_origin(field.annotation) is set and isinstance(value, list):
            dumped[name] = sorted(value)
    return json.dumps(dumped, sort_keys=True, separators=(",", ":"))


def _planned_groups(plan: RoutingPlan, registry: BackendRegistry) -> list[PageGroup]:
    """Plan-shaped groups for a cache hit: nothing was dispatched, no attempts."""
    return [
        PageGroup(
            page_numbers=[route.page_number for route in routes],
            intent=routes[0].intent,
            candidates=routes[0].candidates,
            winner=None,
            attempts=[],
        )
        for routes in _group_pages(plan.pages, registry)
    ]


def _quality_from_plan(plan: RoutingPlan) -> list[QualitySignal]:
    """Degradation travels on the document: the plan is transient, quality isn't."""
    quality: list[QualitySignal] = []
    for route in plan.pages:
        code = route.degradation_code
        score = route.degradation_score
        if code is None or score is None:
            continue
        quality.append(
            QualitySignal(
                name=code,
                score=score,
                detail=route.reason,
                page_number=route.page_number,
            )
        )
    return quality


def _empty_output_signals(
    plan: RoutingPlan,
    pages: Sequence[PageResult],
    registry: BackendRegistry,
) -> list[QualitySignal]:
    """One signal per OCR-intent page an ``ocr_capable`` parser returned empty.

    The pipeline half of pc-8ti. Two conditions keep it out of pc-04u's way: the
    page must carry NO diagnostic of its own (the adapter already stated a cause,
    and a second voice would hide which layer said what), and the planned backend
    must be ``ocr_capable`` rather than an OCR harness (harnesses fail with a
    typed ``ALL_PASSES_FAILED_CODE`` instead of returning an empty page, and their
    emptiness is already recorded).
    """
    by_number = {page.page_number: page for page in pages}
    signals: list[QualitySignal] = []
    for route in plan.pages:
        if route.intent is Intent.NATIVE:
            continue
        page = by_number.get(route.page_number)
        if page is None or page.blocks or page.diagnostics:
            continue
        if not registry.get(route.chosen).capabilities.ocr_capable:
            continue
        signals.append(
            QualitySignal(
                name=DEGRADED_EMPTY_OUTPUT_CODE,
                score=0.0,
                detail=f"{route.chosen} returned no content for a page that needs OCR",
                page_number=route.page_number,
            )
        )
    return signals


def _package_version() -> str:
    try:
        return _dist_version("parsecraft")
    except PackageNotFoundError:
        return "0.0.0"


def _group_pages(
    pages: list[PageRoute],
    registry: BackendRegistry,
) -> list[list[PageRoute]]:
    """Bridge per-page plans to per-range dispatch: merge only mergeable neighbors."""
    ordered = sorted(pages, key=lambda route: route.page_number)
    groups: list[list[PageRoute]] = []
    current: list[PageRoute] = []
    for route in ordered:
        if current and _mergeable(current[-1], route, registry):
            current.append(route)
            continue
        if current:
            groups.append(current)
        current = [route]
    if current:
        groups.append(current)
    return groups


def _mergeable(previous: PageRoute, route: PageRoute, registry: BackendRegistry) -> bool:
    same_plan = route.intent is previous.intent and route.chosen == previous.chosen and route.candidates == previous.candidates
    contiguous = route.page_number == previous.page_number + 1
    capabilities = registry.get(previous.chosen).capabilities
    range_capable = capabilities.supports_page_ranges and capabilities.supports_multi_page
    return same_plan and contiguous and range_capable


def _execute_group(
    routes: list[PageRoute],
    registry: BackendRegistry,
    source: SourceDocument,
    analysis: AnalysisResult,
    offline: bool = False,
    backend_options: Mapping[str, Mapping[str, str | int | float | bool]] | None = None,
    options: RequestOptions | None = None,
    vram_budget_gb: float = 0.0,
) -> tuple[list[PageResult], list[TraceEntry], PageGroup]:
    request_options = options if options is not None else RequestOptions()
    page_numbers = [route.page_number for route in routes]
    intent = routes[0].intent
    candidates = routes[0].candidates
    pass_kind = PassKind.NATIVE if intent is Intent.NATIVE else PassKind.VISUAL
    page_range = None if analysis.page_count == 1 else PageRange(start=page_numbers[0], end=page_numbers[-1])
    settings = {"intent": intent.value}
    attempts: list[PassAttempt] = []
    entries: list[TraceEntry] = []
    pages_out: list[PageResult] = []
    winner: str | None = None

    for name in candidates:
        version = registry.get(name).version
        started = monotonic()
        # ponytail: one backend instance at a time — the 8 GB VRAM ceiling
        # forbids two resident models. Deliberate simplification: swap/reload
        # the instance per attempt instead of an instance pool with eviction;
        # upgrade path: a residency-budgeted pool once concurrent models fit.
        try:
            backend = registry.create(
                name,
                BackendConfig(name=name, options={"offline": offline, **dict((backend_options or {}).get(name, {}))}),
            )
        except BackendError as exc:
            failure, elapsed = _exception_failure(name, version, pass_kind, exc, started)
            attempts.append(PassAttempt(backend=name, status=PassStatus.FAILED, failure=failure))
            entries.append(_trace(name, version, pass_kind, page_range, PassStatus.FAILED, failure=failure, elapsed_s=elapsed, settings=settings))
            continue
        try:
            # Wholesale by design (pc-c54): same-named future knobs flow
            # without an executor change. Twin fields must be added together:
            # the splat passes names through, so a RequestOptions field with
            # no ConversionRequest twin must surface, not vanish (enforced via
            # extra="forbid" on the protocol — pc-2 follow-up, forbidden file
            # for this branch).
            result = backend.convert(
                ConversionRequest(
                    source=source,
                    page_range=page_range,
                    # The host's VRAM budget (a routing fact, not a caller
                    # preference): a backend with a measured raster envelope
                    # admits a page against it (pc-da0). 0.0 means "no usable
                    # GPU", which is "no budget known" — the request then says
                    # so with None rather than with a zero that reads as a
                    # budget of nothing.
                    vram_budget_gb=vram_budget_gb if vram_budget_gb > 0 else None,
                    **request_options.model_dump(),
                )
            )
        except BackendError as exc:
            failure, elapsed = _exception_failure(name, version, pass_kind, exc, started)
            attempts.append(PassAttempt(backend=name, status=PassStatus.FAILED, failure=failure))
            entries.append(_trace(name, version, pass_kind, page_range, PassStatus.FAILED, failure=failure, elapsed_s=elapsed, settings=settings))
            continue
        finally:
            del backend  # drop the reference before the next attempt/group (VRAM ceiling)

        failure = _result_failure(result, name, version, pass_kind, page_numbers, page_range)
        if failure is not None:
            elapsed = result.elapsed_s
            attempts.append(PassAttempt(backend=name, status=PassStatus.FAILED, failure=failure))
            entries.append(_trace(name, version, pass_kind, page_range, PassStatus.FAILED, failure=failure, elapsed_s=elapsed, settings=settings))
            for extra in result.failures:
                if extra is not failure:
                    entries.append(
                        _trace(
                            name,
                            version,
                            pass_kind,
                            page_range,
                            PassStatus.FAILED,
                            failure=extra,
                            elapsed_s=elapsed,
                            settings=settings,
                        )
                    )
            continue
        attempts.append(PassAttempt(backend=name, status=PassStatus.OK, failure=None))
        entries.append(_trace(name, version, pass_kind, page_range, PassStatus.OK, failure=None, elapsed_s=result.elapsed_s, settings=settings))
        # The winning pass stamps its name on the pages it produced (pc-5nn):
        # "which backend produced this page" is a per-page question the trace
        # cannot answer once multi-pass routing serves different pages from
        # different backends.
        pages_out = [page.model_copy(update={"backend": name}) for page in result.pages]
        winner = name
        break

    if winner is None:
        detail = f"all {len(candidates)} candidates failed: {', '.join(candidates)}"
        timed_out = _all_attempts_timed_out(attempts)
        pages_out = [
            PageResult(
                page_number=number,
                diagnostics=[
                    Diagnostic(
                        level=DiagnosticLevel.WARNING,
                        code=ALL_PASSES_FAILED_CODE,
                        message=detail,
                    ),
                    *(
                        [
                            Diagnostic(
                                level=DiagnosticLevel.WARNING,
                                code=PIPELINE_TIMEOUT_CODE,
                                message=f"every candidate exceeded its deadline (timeout_s={request_options.timeout_s})",
                            )
                        ]
                        if timed_out
                        else []
                    ),
                ],
            )
            for number in page_numbers
        ]

    group = PageGroup(
        page_numbers=page_numbers,
        intent=intent,
        candidates=candidates,
        winner=winner,
        attempts=attempts,
    )
    return pages_out, entries, group


def _all_attempts_timed_out(attempts: Sequence[PassAttempt]) -> bool:
    """True when every recorded failure was a deadline, and at least one was recorded.

    The narrow condition is the point: a mixed failure set stays exactly as it is
    today, so a page that died of a missing dependency after a timeout is not
    reported as "all timed out". ``FailureCode.CANCELLED`` is deliberately not a
    timeout - a cancelled run was stopped on purpose, not out of budget.
    """
    if not attempts:
        return False
    return all(attempt.failure is not None and attempt.failure.code is FailureCode.TIMEOUT for attempt in attempts)


def _exception_failure(
    name: str,
    version: str,
    pass_kind: PassKind,
    exc: BackendError,
    started: float,
) -> tuple[PassFailure, float]:
    code = FailureCode.DEPENDENCY_MISSING if isinstance(exc, DependencyUnavailableError) else FailureCode.BACKEND_ERROR
    elapsed = max(monotonic() - started, 0.0)
    failure = PassFailure(
        code=code,
        pass_kind=pass_kind,
        backend=name,
        backend_version=version,
        budget_s=0.0,
        elapsed_s=elapsed,
        detail=str(exc),
        occurred_at=utcnow(),
    )
    return failure, elapsed


def _result_failure(
    result: BackendResult,
    name: str,
    version: str,
    pass_kind: PassKind,
    page_numbers: list[int],
    page_range: PageRange | None,
) -> PassFailure | None:
    if result.failures:
        return result.failures[0]
    returned = [page.page_number for page in result.pages]
    if not returned:
        return PassFailure(
            code=FailureCode.BACKEND_ERROR,
            pass_kind=pass_kind,
            backend=name,
            backend_version=version,
            budget_s=0.0,
            elapsed_s=result.elapsed_s,
            detail=f"expected pages {page_numbers}, backend returned none",
            occurred_at=utcnow(),
        )
    # Three accepted shapes, in order of strictness:
    # 1. exact - the requested pages, exactly;
    # 2. a contiguous PREFIX of the expected pages - page counts are
    #    renderer-dependent at the tail (a Word file declares 10 pages, a
    #    renderer may merge the last two into 9), and the single-page office
    #    converters (pandoc, docling) return page 1 for a whole-document range;
    # 3. a whole-document request (page_range None, the single-declared-page
    #    model) where the renderer SUBDIVIDED that page - contiguous from the
    #    first expected page, however many came out.
    # Everything else - the wrong start, a hole, more pages than a RANGED
    # request asked for - is a hard failure.
    if returned == page_numbers or returned == page_numbers[: len(returned)]:
        return None
    if page_range is None and returned[0] == page_numbers[0] and returned == list(range(returned[0], returned[0] + len(returned))):
        return None
    return PassFailure(
        code=FailureCode.BACKEND_ERROR,
        pass_kind=pass_kind,
        backend=name,
        backend_version=version,
        budget_s=0.0,
        elapsed_s=result.elapsed_s,
        detail=f"expected pages {page_numbers}, backend returned {returned}",
        occurred_at=utcnow(),
    )
    return None


def _trace(
    name: str,
    version: str,
    pass_kind: PassKind,
    page_range: PageRange | None,
    status: PassStatus,
    *,
    failure: PassFailure | None,
    elapsed_s: float,
    settings: dict[str, str],
) -> TraceEntry:
    return TraceEntry(
        pass_kind=pass_kind,
        backend=name,
        backend_version=version,
        status=status,
        page_range=page_range,
        elapsed_s=elapsed_s,
        settings=settings,
        failure=failure,
    )
