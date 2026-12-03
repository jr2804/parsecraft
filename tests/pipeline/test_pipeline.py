"""Offline tests for the routing executor: grouping, fallbacks, aggregation."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from parsecraft import pipeline as public_pipeline
from parsecraft.backends import default_registry
from parsecraft.backends.errors import BackendError, DependencyUnavailableError
from parsecraft.backends.native._common import NATIVE_BACKEND_VERSION
from parsecraft.backends.ocr.tesseract import TesseractUnavailableError
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    BackendRef,
    BackendResult,
    ConversionRequest,
    DocumentBackend,
    SourceDocument,
)
from parsecraft.backends.registry import BackendRegistry
from parsecraft.cache import ConversionCache
from parsecraft.ir import to_markdown
from parsecraft.ir.models import (
    ChunkKind,
    Diagnostic,
    DiagnosticLevel,
    FailureCode,
    PageRange,
    PageResult,
    PageSignal,
    PassFailure,
    PassKind,
    PassStatus,
    StructuredChunk,
)
from parsecraft.ir.models import PageSignal as _PS
from parsecraft.pipeline import ALL_PASSES_FAILED_CODE as public_code
from parsecraft.pipeline import (
    MEDIA_TYPES,
    NoAnalyzerError,
    PageGroup,
    PassAttempt,
    PipelineResult,
    UnsupportedSourceError,
    analyze_source,
    choose_analyzer,
    execute,
    media_type_for,
    pipeline_failure,
)
from parsecraft.pipeline import PIPELINE_TIMEOUT_CODE as public_timeout_code
from parsecraft.pipeline import executor as executor_module
from parsecraft.pipeline.analysis import apply_classifier
from parsecraft.pipeline.executor import (
    ALL_PASSES_FAILED_CODE,
    DEGRADED_EMPTY_OUTPUT_CODE,
    PIPELINE_TIMEOUT_CODE,
    ROUTING_BACKEND_EXCLUDED_CODE,
    RequestOptions,
    _all_attempts_timed_out,
    _bounds_segment,
    _cache_key,
    _exception_failure,
)
from parsecraft.routing import DeterministicJudge, Intent, OcrFacts, RoutingConstraints, RoutingError, RoutingPreference

PRODUCED = datetime(2026, 9, 27, tzinfo=UTC)
_VERSION = "9.9.9"


class _StubBackend:
    def __init__(self, name: str, capabilities: BackendCapabilities, convert_fn: Any, calls: list[ConversionRequest]) -> None:
        self.name = name
        self.capabilities = capabilities
        self._convert_fn = convert_fn
        self._calls = calls

    def convert(self, request: ConversionRequest) -> BackendResult:
        self._calls.append(request)
        return self._convert_fn(request, self.name)

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        raise AssertionError("pipeline must not call analyze()")


class _StubFactory:
    def __init__(
        self,
        descriptor: BackendDescriptor,
        convert_fn: Any,
        calls: list[ConversionRequest],
        create_error: Exception | None = None,
    ) -> None:
        self.descriptor = descriptor
        self._convert_fn = convert_fn
        self._calls = calls
        self._create_error = create_error

    def __call__(self, config: Any) -> _StubBackend:
        if self._create_error is not None:
            raise self._create_error
        return _StubBackend(self.descriptor.name, self.descriptor.capabilities, self._convert_fn, self._calls)


class _WorkingAnalyzer:
    name = "native-a"

    def __init__(self) -> None:
        self.capabilities = make_descriptor("native-a").capabilities

    @staticmethod
    def analyze(source: SourceDocument) -> AnalysisResult:
        return make_analysis(1)

    @staticmethod
    def convert(request: ConversionRequest) -> BackendResult:
        raise AssertionError("analyze_source must not convert")


# ── grouping: per-page plan → per-range dispatch ───────────────────────────


def test_contiguous_pages_group_into_one_range(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert len(result.groups) == 1
    assert result.groups[0].page_numbers == [1, 2, 3]
    assert len(calls) == 1
    assert calls[0].page_range == PageRange(start=1, end=3)
    assert [page.page_number for page in result.document.pages] == [1, 2, 3]
    assert len(result.document.trace) == 1
    assert result.document.trace[0].status is PassStatus.OK
    assert result.document.trace[0].page_range == PageRange(start=1, end=3)


def test_range_incapable_backend_converts_single_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a", ranges=False, multi=False))
    result = execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert [group.page_numbers for group in result.groups] == [[1], [2], [3]]
    assert [call.page_range for call in calls] == [PageRange(start=n, end=n) for n in (1, 2, 3)]
    assert [page.page_number for page in result.document.pages] == [1, 2, 3]


def test_groups_split_when_route_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    add_stub(registry, make_descriptor("ocr-stub", group="ocr-stub"))
    # Page 2 carries a figure and no text: an OCR page that is NOT blank (a blank
    # page with no images degrades now, which would collapse the split).
    analysis = AnalysisResult(
        source_hash="0" * 64,
        page_count=2,
        signals=[
            make_signal(1),
            PageSignal(page_number=2, has_native_text=False, text_chars=0, image_count=3, blank=False, replacement_char_ratio=None),
        ],
        diagnostics=[],
    )
    result = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert [group.page_numbers for group in result.groups] == [[1], [2]]
    assert result.groups[0].intent is Intent.NATIVE
    assert result.groups[1].intent is Intent.OCR_GENERAL
    kinds = [entry.pass_kind for entry in result.document.trace]
    assert kinds == [PassKind.NATIVE, PassKind.VISUAL]
    settings = [entry.settings for entry in result.document.trace]
    assert settings == [{"intent": "native"}, {"intent": "ocr"}]


def test_single_page_document_uses_whole_document_request(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert calls[0].page_range is None


def test_execute_threads_the_vram_budget_to_every_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's VRAM budget reaches the backend: a page is admitted against it (pc-da0)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))

    execute(make_analysis(1), registry, make_constraints(vram_budget_gb=8.0), make_source(), produced_at=PRODUCED)

    assert calls[0].vram_budget_gb == 8.0


def test_a_host_without_a_usable_gpu_states_no_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """No budget known is ``None``, not a zero that reads as a budget of nothing."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))

    execute(make_analysis(1), registry, make_constraints(vram_budget_gb=0.0), make_source(), produced_at=PRODUCED)

    assert calls[0].vram_budget_gb is None


# ── fallbacks ──────────────────────────────────────────────────────────────


def test_fallback_on_typed_pass_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    calls_a = add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    calls_b = add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.candidates[0] == "native-a"
    assert group.winner == "native-b"
    assert [attempt.status for attempt in group.attempts] == [PassStatus.FAILED, PassStatus.OK]
    assert group.attempts[0].failure is not None
    assert group.attempts[0].failure.code.value == "timeout"
    assert len(calls_a) == 1
    assert len(calls_b) == 1  # fallback actually dispatched
    statuses = [entry.status for entry in result.document.trace]
    assert statuses == [PassStatus.FAILED, PassStatus.OK]
    assert result.document.trace[0].failure is not None  # failure preserved verbatim
    assert result.document.pages[0].blocks[0].id == "native-b-1"


def test_fallback_on_create_dependency_error(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(
        registry,
        make_descriptor("native-a"),
        create_error=DependencyUnavailableError("some.module", "some-extra"),
    )
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-b"
    assert group.attempts[0].failure is not None
    assert group.attempts[0].failure.code.value == "dependency_missing"
    assert "some.module" in group.attempts[0].failure.detail
    assert "some-extra" in group.attempts[0].failure.detail


def test_fallback_on_convert_raising_backend_error(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=boom)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-b"
    assert group.attempts[0].failure is not None
    assert group.attempts[0].failure.code.value == "backend_error"
    assert "convert exploded" in group.attempts[0].failure.detail


def test_fallback_on_wrong_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=wrong_pages)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(2), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-b"
    assert group.attempts[0].failure is not None
    assert "expected pages [1, 2]" in group.attempts[0].failure.detail
    assert "returned [2]" in group.attempts[0].failure.detail


def test_tail_merged_prefix_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contiguous prefix is a complete-enough conversion (pc-4u7.44).

    Page counts are renderer-dependent at the tail: a Word file declares 10
    pages, a renderer may merge the last two into 9. The first backend wins and
    no fallback fires.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=prefix_pages)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(2), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-a"
    assert group.attempts[0].failure is None


def prefix_pages(request: ConversionRequest, name: str) -> BackendResult:
    page = PageResult(
        page_number=1,
        blocks=[
            StructuredChunk(
                id=f"{name}-1",
                kind=ChunkKind.PARAGRAPH,
                content="tail pages merged into this one",
                page_number=1,
                reading_order=0,
            )
        ],
    )
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=[page], elapsed_s=0.01)


def test_whole_document_subdivision_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A None-range request may return MORE pages than declared (pc-4u7.44).

    The single-declared-page office model sends page_range=None; the renderer
    may legitimately subdivide that logical page (a docx whose app.xml says one
    page but whose content flows to two). Contiguous from the first expected
    page is complete; the old code failed exactly this shape.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=two_pages)
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-a"
    assert group.attempts[0].failure is None


def two_pages(request: ConversionRequest, name: str) -> BackendResult:
    pages = [
        PageResult(
            page_number=number,
            blocks=[
                StructuredChunk(
                    id=f"{name}-{number}",
                    kind=ChunkKind.PARAGRAPH,
                    content=f"renderer subdivision page {number}",
                    page_number=number,
                    reading_order=0,
                )
            ],
        )
        for number in (1, 2)
    ]
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=pages, elapsed_s=0.01)


def wrong_pages(request: ConversionRequest, name: str) -> BackendResult:
    """Page 2 only: the wrong START, which no accepted shape covers."""
    page = PageResult(
        page_number=2,
        blocks=[
            StructuredChunk(
                id=f"{name}-2",
                kind=ChunkKind.PARAGRAPH,
                content="wrong start: page two only",
                page_number=2,
                reading_order=0,
            )
        ],
    )
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=[page], elapsed_s=0.01)


def test_all_candidates_fail_is_loud_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    result = execute(make_analysis(2), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner is None
    assert len(group.attempts) == 1
    document = result.document
    assert document.metadata.page_count == len(document.pages) == 2
    for page in document.pages:
        assert page.blocks == []
        # fail_timeout is a TIMEOUT, so the timeout code rides along (pc-ua7);
        # the failure code stays FIRST so a consumer reading [0] is unaffected.
        assert [d.code for d in page.diagnostics] == [ALL_PASSES_FAILED_CODE, PIPELINE_TIMEOUT_CODE]
        assert page.diagnostics[0].level is DiagnosticLevel.WARNING
    assert all(entry.status is PassStatus.FAILED for entry in document.trace)


def test_total_failure_records_one_document_signal_and_reads_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty document says why ONCE at document level, and ``pipeline_failure`` finds it."""
    registry = make_registry(monkeypatch)
    add_stub(
        registry,
        make_descriptor("pymupdf"),
        create_error=DependencyUnavailableError("parsecraft.backends.native.pdf_text", "pdf"),
    )
    result = execute(make_analysis(2), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    document = result.document

    assert [signal.name for signal in document.quality] == [ALL_PASSES_FAILED_CODE]
    signal = document.quality[0]
    assert signal.page_number is None  # document level, not one whisper per page
    assert signal.score == 0.0
    assert signal.detail is not None
    assert "dependency_missing in pymupdf" in signal.detail
    assert "install the 'pdf' extra" in signal.detail  # the fix is named once, at document level

    failure = pipeline_failure(document)
    assert failure is not None
    assert failure.code is FailureCode.DEPENDENCY_MISSING
    assert failure.backend == "pymupdf"
    # the per-page record stays for machine consumers
    assert all([d.code for d in page.diagnostics] == [ALL_PASSES_FAILED_CODE] for page in document.pages)


def test_a_missing_ocr_engine_is_reported_as_a_dependency_failure() -> None:
    """An absent OS binary is a missing DEPENDENCY, not a broken backend.

    Pinned end-to-end through the executor's own mapping rather than by
    inspecting the exception type, because the observable outcome is the failure
    CODE: ``dependency_missing`` points the operator at a package, while the
    generic ``backend_error`` points them at our code.
    """
    failure, _ = _exception_failure(
        "ocr-tesseract",
        "0.1.0",
        PassKind.VISUAL,
        TesseractUnavailableError("the tesseract engine was not found on this host"),
        time.monotonic(),
    )

    assert failure.code is FailureCode.DEPENDENCY_MISSING
    assert "tesseract engine" in failure.detail


def test_partial_failure_is_a_successful_document_not_a_pipeline_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """One page converted, one page failed: degraded (exit 0), not a document failure."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a", ranges=False, multi=False), convert_fn=fail_on_second_page)
    result = execute(make_analysis(2), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    document = result.document

    assert pipeline_failure(document) is None
    assert [page.page_number for page in document.pages] == [1, 2]
    assert document.pages[0].blocks  # page 1 converted
    assert document.pages[1].blocks == []
    assert [d.code for d in document.pages[1].diagnostics] == [ALL_PASSES_FAILED_CODE]
    assert document.quality == []  # nothing document-level to report


def test_an_empty_but_converted_document_is_not_a_pipeline_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """No content and no failure records: a legitimate empty conversion, not a failure.

    The predicate keys on the all-passes-failed warning, never on emptiness plus a
    page count — otherwise a source whose pages convert to nothing would exit 1.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=empty_ok)
    result = execute(make_analysis(2), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    document = result.document

    assert document.pages
    assert all(page.blocks == [] for page in document.pages)
    assert all(page.diagnostics == [] for page in document.pages)
    assert pipeline_failure(document) is None
    assert document.quality == []


def empty_ok(request: ConversionRequest, name: str) -> BackendResult:
    """Convert to pages that genuinely carry no blocks and no failure."""
    page_range = request.page_range
    numbers = list(range(page_range.start, page_range.end + 1)) if page_range is not None else [1]
    return BackendResult(
        backend=BackendRef(name=name, version=_VERSION),
        pages=[PageResult(page_number=number) for number in numbers],
        elapsed_s=0.01,
    )


def fail_on_second_page(request: ConversionRequest, name: str) -> BackendResult:
    page_range = request.page_range
    if page_range is not None and page_range.start == 2:
        raise BackendError("page 2 exploded")
    return echo_ok(request, name)


def test_a_total_failure_is_never_cached(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A missing extra is environment state, not content: a failed document is not cacheable."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"), convert_fn=boom)
    store = ConversionCache(root=tmp_path / "conversions")
    for _ in range(2):
        result = execute(
            make_analysis(1),
            registry,
            make_constraints(max_passes=1),
            make_source(),
            produced_at=PRODUCED,
            cache=store,
        )
        assert pipeline_failure(result.document) is not None
    assert len(calls) == 2  # neither served from cache nor stored: every run dispatches


def boom(request: ConversionRequest, name: str) -> BackendResult:
    raise BackendError("convert exploded")


def test_all_reported_failures_reach_the_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_twice(request: ConversionRequest, name: str) -> BackendResult:
        first = PassFailure(
            code=FailureCode.TIMEOUT,
            pass_kind=PassKind.NATIVE,
            backend=name,
            backend_version=_VERSION,
            budget_s=5.0,
            elapsed_s=5.1,
            detail="first failure",
            occurred_at=PRODUCED,
        )
        second = PassFailure(
            code=FailureCode.BACKEND_ERROR,
            pass_kind=PassKind.NATIVE,
            backend=name,
            backend_version=_VERSION,
            budget_s=0.0,
            elapsed_s=5.1,
            detail="second failure",
            occurred_at=PRODUCED,
        )
        return BackendResult(
            backend=BackendRef(name=name, version=_VERSION),
            pages=[],
            failures=[first, second],
            elapsed_s=5.1,
        )

    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_twice)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    failed_entries = [entry for entry in result.document.trace if entry.status is PassStatus.FAILED]
    assert len(failed_entries) == 2
    assert [entry.failure.detail for entry in failed_entries if entry.failure is not None] == [
        "first failure",
        "second failure",
    ]
    assert result.groups[0].winner == "native-b"


def test_injected_judge_controls_dispatch_order(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    calls_a = add_stub(registry, make_descriptor("native-a"))
    calls_b = add_stub(registry, make_descriptor("native-b"))

    class PreferB:
        @staticmethod
        def rank(intent: Intent, candidates: Any, context: Any = None) -> list[str]:
            names = sorted(descriptor.name for descriptor in candidates)
            return sorted(names, key=lambda name: (name != "native-b", name))

    result = execute(make_analysis(1), registry, make_constraints(), make_source(), PreferB(), produced_at=PRODUCED)
    assert result.groups[0].winner == "native-b"
    assert calls_a == []
    assert len(calls_b) == 1


# ── aggregation + determinism ──────────────────────────────────────────────


# ── per-page winner (pc-5nn) ───────────────────────────────────────────────


def test_the_winning_backend_is_stamped_on_the_pages_it_produced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which backend produced a page is a per-page fact the trace cannot carry."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert [page.backend for page in result.document.pages] == ["native-a", "native-a", "native-a"]
    assert result.groups[0].winner == "native-a"


def test_each_page_carries_its_own_winner_when_the_route_splits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multi-pass routing serves different pages from different backends."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    add_stub(registry, make_descriptor("ocr-stub", group="ocr-stub"))
    analysis = AnalysisResult(
        source_hash="0" * 64,
        page_count=2,
        signals=[
            make_signal(1),
            PageSignal(page_number=2, has_native_text=False, text_chars=0, image_count=3, blank=False, replacement_char_ratio=None),
        ],
        diagnostics=[],
    )
    result = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert [page.backend for page in result.document.pages] == ["native-a", "ocr-stub"]


def test_a_page_no_pass_produced_carries_no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """No winner means no backend: the field never guesses."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    result = execute(make_analysis(2), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    assert [page.backend for page in result.document.pages] == [None, None]


# ── the dropped backend is on the document too (pc-mv0) ───────────────────


def test_a_dropped_backend_is_recorded_on_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pages carry the winner; the document also carries what was refused."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    add_stub(registry, make_descriptor("extra-b", group="extra-b"))
    result = execute(make_analysis(1), registry, make_constraints(installed_extras=set()), make_source(), produced_at=PRODUCED)

    diagnostics = result.document.diagnostics
    assert [diagnostic.code for diagnostic in diagnostics] == [ROUTING_BACKEND_EXCLUDED_CODE]
    assert "extra-b" in diagnostics[0].message
    assert "extra-b" in diagnostics[0].message  # the backend, named
    assert diagnostics[0].level is DiagnosticLevel.WARNING  # installable: actionable


def test_an_exclusion_that_is_not_actionable_stays_off_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """A backend that could not have served this source is not a fact about the host.

    The plan keeps every dropped candidate; the document carries the ones the
    host could have run, so a CSV reader on a PDF does not become a warning.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    add_stub(registry, make_descriptor("extra-b", group="extra-b"))
    add_stub(registry, make_descriptor("pdf-a", formats=("application/pdf",)))
    result = execute(make_analysis(1), registry, make_constraints(installed_extras=set(), formats={"application/pdf"}), make_source(), produced_at=PRODUCED)

    assert result.document.diagnostics == []
    # The plan still records them, with the reason.
    assert {item.backend for item in result.plan.excluded} >= {"extra-b", "native-a"}
    assert all(item.actionable is False for item in result.plan.excluded)


def test_aggregates_metadata_format_and_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    metadata = result.document.metadata
    assert metadata.source_uri == "mem://pipeline"
    assert metadata.source_hash == "0" * 64
    assert metadata.format == "text/plain"
    assert metadata.page_count == 3
    assert metadata.produced_at == PRODUCED
    assert metadata.package_version
    assert result.plan.pages[0].chosen == "native-a"
    assert [page.reading_order for page in result.document.pages[0].blocks] == [0]


def test_media_type_falls_back_to_octet_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(media_type=None), produced_at=PRODUCED)
    assert result.document.metadata.format == "application/octet-stream"


def test_package_version_falls_back_when_metadata_missing(monkeypatch: pytest.MonkeyPatch) -> None:

    def raise_missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("parsecraft.pipeline.executor._dist_version", raise_missing)
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert result.document.metadata.package_version == "0.0.0"


def test_execute_is_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    add_stub(registry, make_descriptor("native-b"))
    analysis = make_analysis(3)
    constraints = make_constraints()
    first = execute(analysis, registry, constraints, make_source(), produced_at=PRODUCED)
    second = execute(analysis, registry, constraints, make_source(), produced_at=PRODUCED)
    assert normalized(first) == normalized(second)


def normalized(result: PipelineResult) -> dict[str, Any]:
    """Determinism view: runtime timing/timestamps wiped, structure kept."""
    data = result.model_dump(mode="json")

    def wipe(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key == "elapsed_s":
                    obj[key] = 0
                elif key == "occurred_at":
                    obj[key] = "FIXED"
                else:
                    wipe(value)
        elif isinstance(obj, list):
            for item in obj:
                wipe(item)

    wipe(data)
    return data


def test_empty_signals_propagates_routing_error(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    analysis = AnalysisResult(source_hash="0" * 64, page_count=0, signals=[], diagnostics=[])
    with pytest.raises(RoutingError, match="no page signals"):
        execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)


# ── model validators ───────────────────────────────────────────────────────


def test_pass_attempt_status_failure_bijection() -> None:
    with pytest.raises(ValidationError, match="must appear together"):
        PassAttempt(backend="x", status=PassStatus.FAILED, failure=None)
    with pytest.raises(ValidationError, match="must appear together"):
        PassAttempt(backend="x", status=PassStatus.OK, failure=make_failure())


def test_page_group_validators() -> None:
    with pytest.raises(ValidationError, match="contiguous"):
        PageGroup(page_numbers=[1, 3], intent=Intent.NATIVE, candidates=["a"])
    with pytest.raises(ValidationError, match="winner missing"):
        PageGroup(
            page_numbers=[1],
            intent=Intent.NATIVE,
            candidates=["a"],
            attempts=[PassAttempt(backend="a", status=PassStatus.OK)],
        )
    with pytest.raises(ValidationError, match="must be an OK-attempted"):
        PageGroup(page_numbers=[1], intent=Intent.NATIVE, candidates=["a", "b"], winner="b")
    with pytest.raises(ValidationError, match="must be an OK-attempted"):
        PageGroup(
            page_numbers=[1],
            intent=Intent.NATIVE,
            candidates=["a"],
            winner="a",
            attempts=[PassAttempt(backend="a", status=PassStatus.FAILED, failure=make_failure())],
        )


# ── public analysis API (parsecraft.pipeline) ──────────────────────────────


def test_public_analysis_names_are_exported_from_pipeline() -> None:
    for name in ("MEDIA_TYPES", "analyze_source", "choose_analyzer", "media_type_for"):
        assert name in public_pipeline.__all__
        assert hasattr(public_pipeline, name)
    assert public_pipeline.analyze_source is analyze_source
    assert public_pipeline.media_type_for is media_type_for


def test_every_published_diagnostic_code_is_exported_from_pipeline() -> None:
    # Consumers key on these strings by name (``degraded-empty-output`` is in use
    # downstream), so the facade must export each code the executor defines.
    # Set equality rather than membership: a new code that skips the facade —
    # which is how this one was missed — fails here instead of at a consumer.
    exported = {name for name in public_pipeline.__all__ if name.endswith("_CODE")}
    defined = {name for name, value in vars(executor_module).items() if name.endswith("_CODE") and isinstance(value, str)}
    assert exported == defined
    for name in defined:
        assert getattr(public_pipeline, name) is getattr(executor_module, name)


def test_analyze_source_uses_the_canonical_analyzer(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)

    class Factory:
        descriptor = make_descriptor("native-a")

        @staticmethod
        def __call__(config: BackendConfig) -> _WorkingAnalyzer:
            return _WorkingAnalyzer()

    registry.register("native-a", Factory())
    analysis = analyze_source(make_source(), registry, media_type="text/plain")
    assert analysis.page_count == 1
    assert analysis.source_hash == "0" * 64


def test_analyze_source_propagates_backend_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)

    class FailingFactory:
        descriptor = make_descriptor("native-a")

        @staticmethod
        def __call__(config: BackendConfig) -> _WorkingAnalyzer:
            raise BackendError("analyzer exploded")

    registry.register("native-a", FailingFactory())
    with pytest.raises(BackendError, match="analyzer exploded"):
        analyze_source(make_source(), registry, media_type="text/plain")


def test_analyze_source_threads_offline_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline reaches the analyzer's factory as options["offline"] (pc-e38)."""
    registry = make_registry(monkeypatch)
    seen: list[bool] = []

    class Factory:
        descriptor = make_descriptor("native-a")

        @staticmethod
        def __call__(config: BackendConfig) -> _WorkingAnalyzer:
            seen.append(bool(config.options.get("offline", False)))
            return _WorkingAnalyzer()

    registry.register("native-a", Factory())
    analyze_source(make_source(), registry, media_type="text/plain", offline=True)
    assert seen == [True]
    analyze_source(make_source(), registry, media_type="text/plain")
    assert seen == [True, False]  # default is unchanged behaviour


def test_execute_threads_offline_to_every_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each per-pass create() receives the host's offline state (pc-e38)."""
    registry = make_registry(monkeypatch)
    seen: list[bool] = []

    class Factory:
        def __init__(self, descriptor: BackendDescriptor) -> None:
            self.descriptor = descriptor

        def __call__(self, config: BackendConfig) -> DocumentBackend:
            seen.append(bool(config.options.get("offline", False)))
            return _StubFactory(self.descriptor, echo_ok, [], None)(config)

    registry.register("native-a", Factory(make_descriptor("native-a")))
    analysis = make_analysis(1)
    execute(analysis, registry, make_constraints(offline=True), make_source(), produced_at=PRODUCED)
    assert seen
    assert all(seen)  # every pass create() saw offline=True
    seen.clear()
    execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert seen
    assert all(seen)  # the library default is offline=True, so every pass sees it
    seen.clear()
    execute(analysis, registry, make_constraints(offline=False), make_source(), produced_at=PRODUCED)
    assert seen
    assert not any(seen)  # an explicitly online host clears the flag


def test_media_type_for_covers_extended_families(tmp_path: Path) -> None:
    assert media_type_for(tmp_path / "script.py") == "text/plain"
    assert media_type_for(tmp_path / "scan.PNG") == "image/png"
    assert media_type_for(tmp_path / "page.tiff") == "image/tiff"
    with pytest.raises(UnsupportedSourceError, match="unsupported source"):
        media_type_for(tmp_path / "data.xyz")


def test_matlab_sources_map_to_plain_text(tmp_path: Path) -> None:
    """`.m` is MATLAB, and IVAS trees ship .m test vectors (pc-74p)."""
    assert media_type_for(tmp_path / "olaVectors.m") == "text/plain"


def test_legacy_word_sources_map_to_their_own_media_type(tmp_path: Path) -> None:
    """`.doc` is the Word 97-2003 binary type, not a docx alias (pc-9p6.9)."""
    assert media_type_for(tmp_path / "memo.doc") == "application/msword"


def test_the_text_family_is_pinned_by_count() -> None:
    """The host-facing text family has a deliberate size — hosts build file filters.

    Adding or removing a text suffix changes this number on purpose; the count
    is here so an accidental rename or deletion fails loudly. (22 = 16 plain +
    2 markdown + 2 html + 1 csv + 1 tsv.)
    """
    text_family = [suffix for suffix, media_type in MEDIA_TYPES.items() if media_type.startswith("text/")]
    assert len(text_family) == 22
    assert len([suffix for suffix, media_type in MEDIA_TYPES.items() if media_type == "text/plain"]) == 16


def test_media_types_values_are_claimed_by_registered_backends() -> None:
    # Classifier ⇄ capability invariant: no MIME in the table may drift away
    # from what installed backends actually declare.
    claimed: set[str] = set()
    for descriptor in default_registry.list_backends():
        claimed.update(descriptor.capabilities.supported_formats)
    unclaimed = set(MEDIA_TYPES.values()) - claimed
    assert unclaimed == set()


def test_choose_analyzer_prefers_dependency_free_then_name() -> None:
    native = make_descriptor("native-z")
    other = make_descriptor("aaa-first", group="aaa-extra")
    assert choose_analyzer([other, native], "text/plain") is native
    with pytest.raises(NoAnalyzerError, match="no installed backend can analyze"):
        choose_analyzer([native], "application/pdf")


def test_choose_analyzer_none_keeps_historical_behaviour() -> None:
    claimers = _claimers()
    assert choose_analyzer(claimers, "image/png") is choose_analyzer(claimers, "image/png", installed_extras=None)
    # dependency-free first, then name; native-a is the base-install claimer here
    assert choose_analyzer(claimers, "image/png").name == "native-a"


def test_choose_analyzer_prefers_installed_extra_over_name_order() -> None:
    claimers = [make_descriptor("liteparse", formats=("image/png",), group="liteparse"), make_descriptor("ocr-z", formats=("image/png",), group="ocr-z")]
    # name order alone would pick liteparse; availability flips it
    assert choose_analyzer(claimers, "image/png").name == "liteparse"
    chosen = choose_analyzer(claimers, "image/png", installed_extras={"ocr-z"})
    assert chosen.name == "ocr-z"


def test_choose_analyzer_prefers_dependency_free_over_extra_claimers() -> None:
    claimers = [
        make_descriptor("liteparse", formats=("image/png",), group="liteparse"),
        make_descriptor("native-a", formats=("image/png",)),
    ]
    # no extras installed: the dependency-free native analyzer must win
    chosen = choose_analyzer(claimers, "image/png", installed_extras=set())
    assert chosen.name == "native-a"


def test_choose_analyzer_all_unavailable_falls_back_to_name_order() -> None:
    claimers = [
        make_descriptor("liteparse", formats=("image/png",), group="liteparse"),
        make_descriptor("ocr-z", formats=("image/png",), group="ocr-z"),
        make_descriptor("native-b", formats=("image/png",), group="missing-extra"),
    ]
    chosen = choose_analyzer(claimers, "image/png", installed_extras=set())
    # fallback pool; every claimer here is extra-backed, so the base-install key degrades to name order
    assert chosen.name == "liteparse"


def test_choose_analyzer_uses_the_base_install_analyzer_per_real_format() -> None:
    """pc-hav regression guard: the base-install analyzer per real format, on the real registry.

    The synthetic fixtures above missed the pc-kwh rename because none was named
    ``pymupdf``: a real PDF must be analyzed by the base-install ``pymupdf`` (core
    pypdf), never by the alphabetically-first extra-backed claimer.
    """
    registry = default_registry.list_backends()
    extras = {"docling", "liteparse", "mineru", "pandoc", "ocr", "web", "marker"}
    expectations = {
        "application/pdf": "pymupdf",
        "text/csv": "native-csv",
        "text/html": "native-html",
        "text/markdown": "native-markdown",
        "text/plain": "native-text",
        "text/tab-separated-values": "native-csv",
    }
    for media_type, expected in expectations.items():
        chosen = choose_analyzer(registry, media_type, installed_extras=extras)
        assert chosen.name == expected, media_type


def test_choose_analyzer_prefers_the_formats_preferred_reader() -> None:
    """The format's preferred reader analyzes it, when only extras claim it.

    A legacy Word file has two extra-backed claimers, and name order alone
    would pick the alphabetically first one — which may be an engine this
    host cannot run at all. The preferred reader is the one the format
    names, so it analyzes the format too.
    """
    claimers = [
        make_descriptor("docling", formats=("application/msword",), group="docling"),
        make_descriptor("word", formats=("application/msword",), group="word"),
    ]
    chosen = choose_analyzer(claimers, "application/msword", installed_extras={"docling", "word"})
    assert chosen.name == "word"


def test_choose_analyzer_keeps_the_base_install_analyzer_over_the_preferred_one() -> None:
    """The base-install analyzer still wins: cheap inspection beats a preference."""
    claimers = [
        make_descriptor("pymupdf", formats=("application/vnd.openxmlformats-officedocument.wordprocessingml.document",)),
        make_descriptor("word", formats=("application/vnd.openxmlformats-officedocument.wordprocessingml.document",), group="word"),
    ]
    chosen = choose_analyzer(
        claimers,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        installed_extras={"word"},
    )
    assert chosen.name == "pymupdf"


def test_choose_analyzer_is_deterministic_across_input_order() -> None:
    claimers = _claimers()
    expected = choose_analyzer(claimers, "image/png", installed_extras={"ocr-z"}).name
    assert choose_analyzer(list(reversed(claimers)), "image/png", installed_extras={"ocr-z"}).name == expected
    fallback = choose_analyzer(claimers, "image/png", installed_extras=set()).name
    assert choose_analyzer(list(reversed(claimers)), "image/png", installed_extras=set()).name == fallback


def test_choose_analyzer_still_raises_no_analyzer_with_extras() -> None:
    with pytest.raises(NoAnalyzerError):
        choose_analyzer(_claimers(), "application/pdf", installed_extras={"ocr-z"})


# ── availability-aware analyzer selection (pc-4u7.27) ──────────────────────


def _claimers() -> list[BackendDescriptor]:
    return [
        make_descriptor("liteparse", formats=("image/png",), group="liteparse"),
        make_descriptor("ocr-z", formats=("image/png",), group="ocr-z"),
        make_descriptor("native-a", formats=("image/png",)),
    ]


def test_analyze_source_threads_installed_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)

    class ImageAnalyzer:
        def __init__(self, name: str, pages: int) -> None:
            self.name = name
            self.capabilities = make_descriptor(name, formats=("image/png",), group="ocr-z" if name == "ocr-z" else "liteparse").capabilities
            self._pages = pages

        def analyze(self, source: SourceDocument) -> AnalysisResult:
            return make_analysis(self._pages)

        @staticmethod
        def convert(request: ConversionRequest) -> BackendResult:
            raise AssertionError("analyze_source must not convert")

    class Factory:
        descriptor = make_descriptor("liteparse", formats=("image/png",), group="liteparse")

        def __init__(self, name: str, pages: int) -> None:
            self.descriptor = make_descriptor(name, formats=("image/png",), group="ocr-z" if name == "ocr-z" else "liteparse")
            self._pages = pages

        def __call__(self, config: BackendConfig) -> ImageAnalyzer:
            return ImageAnalyzer(self.descriptor.name, self._pages)

    registry.register("liteparse", Factory("liteparse", 1))
    registry.register("ocr-z", Factory("ocr-z", 2))

    picked = analyze_source(make_source(), registry, media_type="image/png", installed_extras={"ocr-z"})
    assert picked.page_count == 2  # ocr-z is available and was preferred
    default = analyze_source(make_source(), registry, media_type="image/png")
    assert default.page_count == 1  # None → historical name order → liteparse


# ── conversion-cache seam (execute) ────────────────────────────────────────


def _run_with_cache(
    tmp_path: Path,
    registry: BackendRegistry,
    calls: list[ConversionRequest],
    **kwargs: Any,
) -> Any:
    store = ConversionCache(root=tmp_path / "conversions")
    source = kwargs.pop("source", None) or make_source()
    produced_at = kwargs.pop("produced_at", PRODUCED)
    first = execute(make_analysis(1), registry, make_constraints(), source, produced_at=produced_at, cache=store, **kwargs)
    dispatched_after_first = len(calls)
    second = execute(make_analysis(1), registry, make_constraints(), source, produced_at=produced_at, cache=store, **kwargs)
    return first, second, dispatched_after_first


def test_cache_hit_returns_identical_ir_without_redispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    first = execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 1
    second = execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 1  # no re-dispatch on hit
    assert first.document == second.document  # byte-identical stored IR
    assert first.plan == second.plan
    # hit groups are plan-shaped: nothing was dispatched, no attempts
    for group in second.groups:
        assert group.winner is None
        assert group.attempts == []


def test_cache_miss_on_changed_fingerprint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 1
    add_stub(registry, make_descriptor("native-b"))  # registry fingerprint changes
    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 2  # changed fingerprint must miss, never stale reuse


def test_cache_miss_on_changed_constraints(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    execute(
        make_analysis(1),
        registry,
        make_constraints(max_passes=2),
        source,
        produced_at=PRODUCED,
        cache=store,
    )
    assert len(calls) == 2  # different constraints ⇒ different key


def test_cache_miss_on_changed_judge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)

    class ReverseJudge:
        @staticmethod
        def rank(intent: Intent, candidates: Any, context: Any = None) -> list[str]:
            return [descriptor.name for descriptor in sorted(candidates, key=lambda d: d.name, reverse=True)]

    execute(
        make_analysis(1),
        registry,
        make_constraints(),
        source,
        judge=ReverseJudge(),
        produced_at=PRODUCED,
        cache=store,
    )
    assert len(calls) == 2  # judge identity is part of the key


def test_cache_miss_on_changed_max_output_chars(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A bounded run must not reuse bytes produced under different bounds (pc-9p6.7)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    _execute_bounded(registry, store, source)
    assert len(calls) == 1
    _execute_bounded(registry, store, source, options=RequestOptions(max_output_chars=10**6))
    assert len(calls) == 2  # different bound ⇒ different key (removing the knob from the material would hit here)
    _execute_bounded(registry, store, source, options=RequestOptions(max_output_chars=10**6))
    assert len(calls) == 2  # same bound hits


def test_cache_miss_on_changed_max_context_tokens(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """max_context_tokens changes generation, so it changes the key (pc-9p6.7)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    _execute_bounded(registry, store, source, options=RequestOptions(max_context_tokens=4000))
    assert len(calls) == 1
    _execute_bounded(registry, store, source, options=RequestOptions(max_context_tokens=8000))
    assert len(calls) == 2
    _execute_bounded(registry, store, source, options=RequestOptions(max_context_tokens=8000))
    assert len(calls) == 2  # same bound hits


def test_cache_hit_on_timeout_s_only_difference(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A deadline changes how long we wait, not what a success contains (pc-9p6.7)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    _execute_bounded(registry, store, source)
    assert len(calls) == 1
    _execute_bounded(registry, store, source, options=RequestOptions(timeout_s=30.0))
    assert len(calls) == 1  # timeout_s is OUT of the key by ruling


def test_cache_miss_on_changed_region_ids(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """region_ids is keyed by intent: a future consumer must not inherit a hit (pc-9p6.7)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    _execute_bounded(registry, store, source, options=RequestOptions(region_ids=frozenset({"a"})))
    assert len(calls) == 1
    _execute_bounded(registry, store, source, options=RequestOptions(region_ids=frozenset({"b"})))
    assert len(calls) == 2
    _execute_bounded(registry, store, source, options=RequestOptions(region_ids=frozenset({"b"})))
    assert len(calls) == 2


def _execute_bounded(registry: BackendRegistry, store: ConversionCache, source: SourceDocument, **kwargs: Any) -> None:
    """One cached execute with request bounds; the stub ignores them (key-only test)."""
    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store, **kwargs)


def test_uncached_default_digest_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """RequestOptions() produces today's exact digest — pin the hex, not self-equality."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    digest = _cache_key(make_source(), registry, make_constraints(), None)
    assert digest == "26194e6e5cd75ed3e5b297ce3e6507a4c959da0c50cd68b3ab19136b3fa02565"


def test_the_reporting_only_constraints_stay_out_of_the_cache_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A change in how a drop is REPORTED must not invalidate cached artifacts.

    ``engines_probed`` shapes the exclusion MESSAGE, not the plan: it changes
    no eligibility, no backend choice and no output. Keying it would throw
    every cached artifact away for a wording change.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    probed = _cache_key(make_source(), registry, make_constraints(engines_probed=True), None)
    unprobed = _cache_key(make_source(), registry, make_constraints(engines_probed=False), None)
    assert probed == unprobed


def test_native_version_bump_changes_the_cache_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """0.1.2 → 0.1.3 decoder/output changes must not reuse 0.1.2-cached documents."""
    old = BackendDescriptor(name="native-text", version="0.1.2", capabilities=make_caps())
    new = BackendDescriptor(name="native-text", version=NATIVE_BACKEND_VERSION, capabilities=make_caps())
    keys = []
    for descriptor in (old, new):
        registry = make_registry(monkeypatch)
        add_stub(registry, descriptor)
        keys.append(_cache_key(make_source(), registry, make_constraints(), None))
    assert keys[0] != keys[1]


def test_empty_bounds_segment_is_omitted_from_the_key() -> None:
    """A defaulted request keys exactly as it did before bounds were keyed.

    Without the omission, the next person re-adds ``"{}"`` unconditionally
    and silently invalidates every existing entry (cf. pc-9p6.7 review).
    """
    assert _bounds_segment(None) == "{}"
    assert _bounds_segment(RequestOptions()) == "{}"


def test_cancelled_run_stores_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Cancellation is a control channel: a fully cancelled run leaves no cache entry."""

    def _cancel_immediately(request: ConversionRequest, name: str) -> BackendResult:
        assert request.cancellation is not None
        assert request.cancellation()
        return BackendResult(
            backend=BackendRef(name=name, version=_VERSION),
            pages=[],
            failures=[
                PassFailure(
                    code=FailureCode.CANCELLED,
                    pass_kind=PassKind.NATIVE,
                    backend=name,
                    backend_version=_VERSION,
                    budget_s=0.0,
                    elapsed_s=0.0,
                    detail="cancelled before extraction",
                    occurred_at=datetime.now(UTC),
                )
            ],
            elapsed_s=0.0,
        )

    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"), convert_fn=_cancel_immediately)
    store = ConversionCache(root=tmp_path / "conversions")
    result = execute(
        make_analysis(1),
        registry,
        make_constraints(),
        make_source(),
        produced_at=PRODUCED,
        cache=store,
        options=RequestOptions(cancellation=lambda: True),
    )
    assert len(calls) == 1  # dispatched once…
    assert not store.root.exists()  # …and stored never
    assert pipeline_failure(result.document) is not None


def test_cache_hit_survives_corrupt_entry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    for entry in (tmp_path / "conversions").iterdir():
        entry.write_text("garbage not json", encoding="utf-8")
    # corrupt entry = miss, never an error: it re-executes and overwrites
    result = execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 2
    assert result.document.pages


def test_execute_without_cache_writes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert not store.root.exists()


def test_cache_key_falls_back_to_uri_for_content_less_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = SourceDocument(uri="mem://content-less", media_type="text/plain", content=None)
    result = execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED, cache=store)
    assert result.document.pages
    assert store.entries()


# ── degradation travels on the document (pc-4u7.35) ────────────────────────


def test_degradation_quality_signal_ride_on_the_document(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    analysis = make_analysis(1)  # good signals by default…

    analysis = AnalysisResult(
        source_hash="0" * 64,
        page_count=1,
        signals=[_PS(page_number=1, has_native_text=True, text_chars=34, image_count=0, blank=False, replacement_char_ratio=None)],
        diagnostics=[],
    )
    first = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED, cache=store)
    quality = first.document.quality
    assert [signal.name for signal in quality] == ["degraded-short-text"]
    signal = quality[0]
    assert signal.page_number == 1
    assert signal.score == round(34 / 40, 6)
    assert "degraded to native" in (signal.detail or "")

    # cache hit: the stored document carries the same record (schema v2)
    second = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED, cache=store)
    assert second.document.quality == quality


def test_blank_page_degrades_into_a_document_level_quality_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-ztq end to end: the blank page converts instead of failing the document."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    analysis = AnalysisResult(
        source_hash="0" * 64,
        page_count=1,
        signals=[_PS(page_number=1, has_native_text=False, text_chars=0, image_count=0, blank=True, replacement_char_ratio=None)],
        diagnostics=[],
    )

    result = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)

    assert pipeline_failure(result.document) is None  # an empty-ish document, not a failure
    quality = result.document.quality
    assert [signal.name for signal in quality] == ["degraded-blank-page"]
    assert quality[0].page_number == 1
    assert quality[0].score == 0.0  # nothing to extract, so nothing lost
    assert "degraded to native" in (quality[0].detail or "")


def test_non_degraded_document_has_empty_quality(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert result.document.quality == []


def test_an_ocr_capable_parser_that_returns_nothing_is_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-8ti: a scan-reading parser produced no blocks — say so, do not exit silently.

    Before this, the plan admitted docling to an OCR-intent page (ADR-0010) and a
    zero-block result was byte-identical to a page with no content: exit 0,
    ``quality == []``, nothing in the trace.
    """
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("scan-reader", ocr_capable=True), empty_page)

    result = execute(_scan_analysis(), registry, make_constraints(), make_source(), produced_at=PRODUCED)

    assert pipeline_failure(result.document) is None  # an empty page is not a failed document
    quality = result.document.quality
    assert [signal.name for signal in quality] == [DEGRADED_EMPTY_OUTPUT_CODE]
    assert quality[0].page_number == 1
    assert quality[0].score == 0.0
    assert quality[0].detail == "scan-reader returned no content for a page that needs OCR"


def test_an_adapter_diagnosis_is_not_repeated_as_a_quality_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-04u composes with this instead of duplicating: one voice per page."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("scan-reader", ocr_capable=True), empty_page_with_a_note)

    result = execute(_scan_analysis(), registry, make_constraints(), make_source(), produced_at=PRODUCED)

    assert result.document.quality == []
    assert result.document.pages[0].diagnostics[0].code == "docling-ocr-unavailable"


def test_an_ocr_harness_returning_nothing_adds_no_empty_output_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A harness is not the ``ocr_capable`` seam: its emptiness has its own record."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("ocr-stub", group="ocr-stub"), empty_page)

    result = execute(_scan_analysis(), registry, make_constraints(), make_source(), produced_at=PRODUCED)

    assert result.document.quality == []


def _scan_analysis(images: int = 1) -> AnalysisResult:
    """One image-only page: OCR intent, nothing native to lose, not blank."""
    return AnalysisResult(
        source_hash="0" * 64,
        page_count=1,
        signals=[_PS(page_number=1, has_native_text=False, text_chars=0, image_count=images, blank=False, replacement_char_ratio=None)],
        diagnostics=[],
    )


def test_a_native_page_from_an_ocr_capable_parser_is_not_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flag is about OCR intent: native pages have their own degradation path."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("scan-reader", ocr_capable=True), empty_page)

    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)

    assert result.document.quality == []


def test_all_attempts_timed_out_requires_at_least_one_attempt() -> None:
    """The empty case is defensive, not reachable through ``execute``: no attempts is not a timeout.

    ``all([])`` is True in Python, so without this guard an empty attempt list would
    be reported as "every candidate timed out" - a claim about work that never ran.
    Pinned directly because planning guarantees at least one candidate, which means
    ``execute`` can never reach this line.
    """
    assert _all_attempts_timed_out([]) is False
    (timeout_attempt,) = [
        PassAttempt(
            backend="a",
            status=PassStatus.FAILED,
            failure=PassFailure(
                code=FailureCode.TIMEOUT,
                pass_kind=PassKind.NATIVE,
                backend="a",
                backend_version=_VERSION,
                budget_s=1.0,
                elapsed_s=1.1,
                detail="timed out",
                occurred_at=PRODUCED,
            ),
        )
    ]
    assert _all_attempts_timed_out([timeout_attempt]) is True


def test_all_passes_failed_code_is_public_and_matches_executor() -> None:

    assert public_code == ALL_PASSES_FAILED_CODE
    assert public_pipeline.ALL_PASSES_FAILED_CODE == "pipeline-all-passes-failed"


def test_timeout_code_is_public_and_matches_executor() -> None:
    """A consumer imports both codes from one module and gets the same strings."""
    assert public_timeout_code == PIPELINE_TIMEOUT_CODE
    assert public_pipeline.PIPELINE_TIMEOUT_CODE == "pipeline-timeout"


def test_all_timeouts_add_the_timeout_code_beside_the_failure_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every candidate timed out: the page says WHY, not just THAT, and keeps the old code."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    result = execute(
        make_analysis(2),
        registry,
        make_constraints(max_passes=1),
        make_source(),
        produced_at=PRODUCED,
        options=RequestOptions(timeout_s=5.0),
    )
    for page in result.document.pages:
        assert [d.code for d in page.diagnostics] == [ALL_PASSES_FAILED_CODE, PIPELINE_TIMEOUT_CODE]
        assert all(d.level is DiagnosticLevel.WARNING for d in page.diagnostics)
        assert page.diagnostics[1].message is not None
        assert "timeout_s=5.0" in page.diagnostics[1].message
    # the document-level verdict is unchanged: control flow keeps reading ONE code
    assert [signal.name for signal in result.document.quality] == [ALL_PASSES_FAILED_CODE]
    failure = pipeline_failure(result.document)
    assert failure is not None
    assert failure.code is FailureCode.TIMEOUT


def test_every_candidate_timing_out_still_gets_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_passes=2 with BOTH candidates timing out: every attempt timed out, so the code applies."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    add_stub(registry, make_descriptor("native-b"), convert_fn=fail_timeout)
    result = execute(make_analysis(1), registry, make_constraints(max_passes=2), make_source(), produced_at=PRODUCED)
    assert len(result.groups[0].attempts) == 2
    page = result.document.pages[0]
    assert [d.code for d in page.diagnostics] == [ALL_PASSES_FAILED_CODE, PIPELINE_TIMEOUT_CODE]


def test_mixed_failure_causes_keep_todays_output_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    """One timeout then one dependency failure is NOT "all timed out" - unchanged output."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    add_stub(
        registry,
        make_descriptor("native-b"),
        create_error=DependencyUnavailableError("parsecraft.backends.native.b", "fake"),
    )
    result = execute(make_analysis(1), registry, make_constraints(max_passes=2), make_source(), produced_at=PRODUCED)
    assert len(result.groups[0].attempts) == 2
    assert [d.code for d in result.document.pages[0].diagnostics] == [ALL_PASSES_FAILED_CODE]


def test_cancellation_is_not_reported_as_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """CANCELLED is a deliberate stop, not a deadline: no timeout code is added."""
    registry = make_registry(monkeypatch)

    def fail_cancelled(request: ConversionRequest, name: str) -> BackendResult:
        failure = PassFailure(
            code=FailureCode.CANCELLED,
            pass_kind=PassKind.NATIVE,
            backend=name,
            backend_version=_VERSION,
            budget_s=0.0,
            elapsed_s=0.1,
            detail="cancelled by caller",
            occurred_at=PRODUCED,
        )
        return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=[], failures=[failure], elapsed_s=0.1)

    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_cancelled)
    result = execute(make_analysis(1), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    assert [d.code for d in result.document.pages[0].diagnostics] == [ALL_PASSES_FAILED_CODE]


def test_a_successful_page_never_carries_the_timeout_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A timeout on candidate A with candidate B winning is a normal fallback, not a timeout page."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=fail_timeout)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert result.groups[0].winner == "native-b"
    assert result.document.pages[0].diagnostics == []


def fail_timeout(request: ConversionRequest, name: str) -> BackendResult:
    failure = PassFailure(
        code=FailureCode.TIMEOUT,
        pass_kind=PassKind.NATIVE,
        backend=name,
        backend_version=_VERSION,
        budget_s=5.0,
        elapsed_s=5.1,
        detail="convert exceeded budget",
        occurred_at=PRODUCED,
    )
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=[], failures=[failure], elapsed_s=5.1)


def test_canonical_group_discriminator() -> None:
    # winner None + attempts ⇒ all passes failed; winner None + no attempts
    # ⇒ cache hit / not dispatched (the canonical consumer discriminator).
    failed = PageGroup(
        page_numbers=[1],
        intent=Intent.NATIVE,
        candidates=["a"],
        winner=None,
        attempts=[PassAttempt(backend="a", status=PassStatus.FAILED, failure=make_failure())],
    )
    assert failed.winner is None
    assert failed.attempts
    cached = PageGroup(page_numbers=[1], intent=Intent.NATIVE, candidates=["a"], winner=None, attempts=[])
    assert cached.winner is None
    assert not cached.attempts


def make_failure() -> PassFailure:
    return PassFailure(
        code=FailureCode.BACKEND_ERROR,
        pass_kind=PassKind.NATIVE,
        backend="a",
        backend_version=_VERSION,
        budget_s=0.0,
        elapsed_s=0.0,
        detail="boom",
        occurred_at=PRODUCED,
    )


def test_quality_is_data_only_in_the_markdown_projection(monkeypatch: pytest.MonkeyPatch) -> None:

    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    analysis = AnalysisResult(
        source_hash="0" * 64,
        page_count=1,
        signals=[
            PageSignal(
                page_number=1,
                has_native_text=True,
                text_chars=34,
                image_count=0,
                blank=False,
                replacement_char_ratio=None,
            )
        ],
        diagnostics=[],
    )
    result = execute(analysis, registry, make_constraints(), make_source(), produced_at=PRODUCED)
    assert result.document.quality  # present as data …
    assert "degraded" not in to_markdown(result.document)  # … never projected to markdown


def test_cache_miss_on_changed_preferred_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Bug 1 regression: the conversion-cache key includes the preferred
    backend, so two requests for the same source with different ``--backend``
    values produce different keys and never share a cached artifact.
    """
    registry = make_registry(monkeypatch)
    calls_a = add_stub(registry, make_descriptor("native-a"))
    calls_b = add_stub(registry, make_descriptor("native-b"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(preferred_backend="native-a"), source, produced_at=PRODUCED, cache=store)
    assert len(calls_a) == 1
    assert len(calls_b) == 0  # the preferred backend was the only one dispatched

    execute(make_analysis(1), registry, make_constraints(preferred_backend="native-b"), source, produced_at=PRODUCED, cache=store)
    assert len(calls_a) == 1  # native-a was NOT re-dispatched (cache miss on native-b)
    assert len(calls_b) == 1  # native-b was dispatched — different preferred, different key


def test_cache_miss_on_changed_judge_cache_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two judges of one class but different ranking state must not share a key."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(
        make_analysis(1),
        registry,
        make_constraints(),
        source,
        judge=DeterministicJudge(RoutingPreference.SPEED),
        produced_at=PRODUCED,
        cache=store,
    )
    assert len(calls) == 1
    execute(
        make_analysis(1),
        registry,
        make_constraints(),
        source,
        judge=DeterministicJudge(RoutingPreference.QUALITY),
        produced_at=PRODUCED,
        cache=store,
    )
    assert len(calls) == 2  # different preference axes ⇒ different key ⇒ miss, not stale reuse


def test_backend_options_reach_the_backend_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-backend options are spread into ``BackendConfig.options`` at dispatch."""
    registry = make_registry(monkeypatch)
    seen: list[BackendConfig] = []
    descriptor = make_descriptor("native-a")
    inner = _StubFactory(descriptor, echo_ok, [])

    class _CapturingFactory:
        descriptor = make_descriptor("native-a")

        def __call__(self, config: BackendConfig) -> Any:
            seen.append(config)
            return inner(config)

    registry.register("native-a", _CapturingFactory())
    execute(
        make_analysis(1),
        registry,
        make_constraints(backend_options={"native-a": {"effort": "high", "n": 3}}),
        make_source(),
        produced_at=PRODUCED,
    )
    assert seen, "the backend factory was never called"
    assert seen[0].options["effort"] == "high"
    assert seen[0].options["n"] == 3
    assert seen[0].options["offline"] is True  # the pipeline's own key survives


def test_cache_miss_on_changed_backend_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A different backend option is a different conversion: distinct cache keys."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()

    execute(make_analysis(1), registry, make_constraints(backend_options={"native-a": {"effort": "flash"}}), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 1
    execute(make_analysis(1), registry, make_constraints(backend_options={"native-a": {"effort": "high"}}), source, produced_at=PRODUCED, cache=store)
    assert len(calls) == 2  # changed option ⇒ miss, never stale reuse


def test_cache_key_classifier_segments_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two classifier segments key configuration, not identity; blanks mean none."""
    registry = make_registry(monkeypatch)
    constraints = make_constraints()
    source = make_source()
    base = _cache_key(source, registry, constraints, None)
    assert base == _cache_key(source, registry, constraints, None, None, None)
    assert base == _cache_key(source, registry, constraints, None, "", "  ")
    ocr_only = _cache_key(source, registry, constraints, None, "ocr-stub", None)
    text_only = _cache_key(source, registry, constraints, None, None, "stub-x/model")
    assert ocr_only != base
    assert text_only != base
    assert ocr_only != text_only
    assert _cache_key(source, registry, constraints, None, "ocr-stub", None) == ocr_only  # stable


def test_cache_miss_on_changed_ocr_classifier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A classifier-folded plan must not serve the unclassifiered run's document."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"))
    ocr = add_stub(registry, make_descriptor("ocr-stub", group="ocr-stub"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()
    constraints = make_constraints()

    r1 = execute(make_analysis(1), registry, constraints, source, produced_at=PRODUCED, cache=store)
    assert r1.plan.pages[0].chosen == "native-a"
    assert len(ocr) == 0
    folded = apply_classifier(
        make_analysis(1),
        OcrFacts(source="probe", pdf_type=None, confidence=None, pages_needing_ocr=frozenset({1}), pages_with_tables=frozenset()),
    )
    r2 = execute(folded, registry, constraints, source, produced_at=PRODUCED, cache=store, ocr_classifier="ocr-stub")
    assert r2.plan.pages[0].chosen == "ocr-stub"
    assert len(ocr) == 1  # miss: the OCR pass actually ran, not a stale native document
    assert r2.document.pages[0].blocks[0].id.startswith("ocr-stub-")


def test_cache_miss_on_changed_text_classifier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Same plan, different text-classifier spec: the key must still differ."""
    registry = make_registry(monkeypatch)
    native = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()
    constraints = make_constraints()

    r1 = execute(make_analysis(1), registry, constraints, source, produced_at=PRODUCED, cache=store)
    assert len(native) == 1
    r2 = execute(make_analysis(1), registry, constraints, source, produced_at=PRODUCED, cache=store, text_classifier="stub-x/model")
    assert r2.plan.pages[0].chosen == r1.plan.pages[0].chosen  # the plan cannot see text-kind
    assert len(native) == 2  # same plan, changed spec ⇒ miss, never stale reuse


def test_cache_hit_on_blank_classifier_specs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """None, empty, and whitespace-only classifier specs all key as absent."""
    registry = make_registry(monkeypatch)
    native = add_stub(registry, make_descriptor("native-a"))
    store = ConversionCache(root=tmp_path / "conversions")
    source = make_source()
    constraints = make_constraints()

    execute(make_analysis(1), registry, constraints, source, produced_at=PRODUCED, cache=store)
    assert len(native) == 1
    execute(make_analysis(1), registry, constraints, source, produced_at=PRODUCED, cache=store, ocr_classifier="", text_classifier="   ")
    assert len(native) == 1  # hit: blanks must never become meaningful


def test_no_pages_returned_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty page set is never an accepted shape, whatever the range."""
    registry = make_registry(monkeypatch)
    add_stub(registry, make_descriptor("native-a"), convert_fn=no_pages)
    add_stub(registry, make_descriptor("native-b"))
    result = execute(make_analysis(1), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    group = result.groups[0]
    assert group.winner == "native-b"
    assert group.attempts[0].failure is not None
    assert "backend returned none" in group.attempts[0].failure.detail


def test_execute_forwards_request_options_to_the_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stub observes a non-default value for every forwarded knob (pc-c54.1)."""

    def _not_cancelled() -> bool:
        return False

    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    options = RequestOptions(
        timeout_s=30.0,
        cancellation=_not_cancelled,
        max_output_chars=1000,
        max_context_tokens=500,
        region_ids=frozenset({"title"}),
    )
    execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED, options=options)
    (request,) = calls
    assert request.page_range == PageRange(start=1, end=3)
    assert request.timeout_s == 30.0
    assert request.cancellation is _not_cancelled
    assert request.max_output_chars == 1000
    assert request.max_context_tokens == 500
    assert request.region_ids == frozenset({"title"})


def test_execute_without_options_builds_todays_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """No options: page_range stays executor-owned, every knob at its default (pc-c54.2/3)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    source = make_source()
    execute(make_analysis(1), registry, make_constraints(), source, produced_at=PRODUCED)
    (request,) = calls
    assert request.page_range is None
    # The VRAM budget is a HOST fact, executor-owned like the source and the
    # page range: a backend admits a page against it (pc-da0).
    assert request.model_dump() == ConversionRequest(source=source, page_range=None, vram_budget_gb=8.0).model_dump()


def test_execute_without_options_keeps_group_page_range(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty options: the executor-owned page_range still arrives (pc-c54.3)."""
    registry = make_registry(monkeypatch)
    calls = add_stub(registry, make_descriptor("native-a"))
    execute(make_analysis(3), registry, make_constraints(), make_source(), produced_at=PRODUCED)
    (request,) = calls
    assert request.page_range == PageRange(start=1, end=3)
    assert (request.timeout_s, request.cancellation, request.max_output_chars, request.max_context_tokens) == (None, None, None, None)
    assert request.region_ids == frozenset()


def test_empty_request_options_match_a_bare_request() -> None:
    """Unit level: ``**RequestOptions().model_dump()`` adds nothing (pc-c54.2)."""
    source = make_source()
    page_range = PageRange(start=2, end=5)
    assert (
        ConversionRequest(source=source, page_range=page_range, **RequestOptions().model_dump()).model_dump()
        == ConversionRequest(source=source, page_range=page_range).model_dump()
    )


def test_request_options_timeout_s_none_matches_the_default() -> None:
    """The default convert path builds byte-identical requests (pc-7aw)."""
    assert RequestOptions(timeout_s=None).model_dump() == RequestOptions().model_dump()


def test_timeout_falls_through_to_the_next_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """TIMEOUT is a failed attempt, not a lost page — with max_passes=2 (pc-7aw)."""
    registry = make_registry(monkeypatch)
    slow_calls = add_stub(registry, make_descriptor("aaa-slow"), convert_fn=_timeout_failure)
    fast_calls = add_stub(registry, make_descriptor("zzz-fast"))
    result = execute(
        make_analysis(1),
        registry,
        make_constraints(max_passes=2),
        make_source(),
        produced_at=PRODUCED,
        options=RequestOptions(timeout_s=30.0),
    )
    assert slow_calls[0].timeout_s == 30.0  # the value arrived at backend.convert
    assert fast_calls  # the next candidate was actually called
    attempt = result.groups[0].attempts[0]
    assert attempt.status == PassStatus.FAILED
    assert attempt.failure is not None
    assert attempt.failure.code == FailureCode.TIMEOUT
    assert result.groups[0].winner == "zzz-fast"
    assert len(result.document.pages[0].blocks) == 1


def test_timeout_with_default_passes_loses_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_passes=1 (the default): no fallback is planned — page lost, warning kept (pc-7aw)."""
    registry = make_registry(monkeypatch)
    slow_calls = add_stub(registry, make_descriptor("aaa-slow"), convert_fn=_timeout_failure)
    fast_calls = add_stub(registry, make_descriptor("zzz-fast"))
    result = execute(make_analysis(1), registry, make_constraints(max_passes=1), make_source(), produced_at=PRODUCED)
    assert slow_calls  # the attempt ran
    assert not fast_calls  # the second candidate was never in the plan
    (page,) = result.document.pages
    assert page.blocks == []
    failure_diagnostic, timeout_diagnostic = page.diagnostics
    assert failure_diagnostic.level == DiagnosticLevel.WARNING
    assert failure_diagnostic.code == ALL_PASSES_FAILED_CODE
    # pc-ua7: the page also says the cause was the deadline, not a broken backend.
    assert timeout_diagnostic.code == PIPELINE_TIMEOUT_CODE


def _timeout_failure(request: ConversionRequest, name: str) -> BackendResult:
    """A stub that received the deadline but blew it: returns TIMEOUT, never raises."""
    return BackendResult(
        backend=BackendRef(name=name, version=_VERSION),
        pages=[],
        failures=[
            PassFailure(
                code=FailureCode.TIMEOUT,
                pass_kind=PassKind.NATIVE,
                backend=name,
                backend_version=_VERSION,
                budget_s=0.0,
                elapsed_s=0.1,
                detail="stub blew the 30s deadline",
                occurred_at=datetime.now(UTC),
            )
        ],
        elapsed_s=0.1,
    )


def test_convert_request_rejects_a_knob_it_does_not_declare() -> None:
    """A ``RequestOptions`` field without a twin must surface, not vanish (pc-c54).

    The executor splats ``**RequestOptions().model_dump()`` into the request, so
    pydantic's default ``extra="ignore"`` would silently drop such a field — the
    exact bug class this bead closed. ``extra="forbid"`` is what makes the loss
    loud; this test is what keeps it forbidden.
    """
    stray: dict[str, object] = {"source": make_source(), "a_knob_this_request_does_not_declare": 1}
    with pytest.raises(ValidationError):
        ConversionRequest.model_validate(stray)


def make_analysis(pages: int, *, blank_pages: tuple[int, ...] = ()) -> AnalysisResult:
    signals = [make_signal(page, text_chars=5 if page in blank_pages else 500, blank=page in blank_pages) for page in range(1, pages + 1)]
    return AnalysisResult(source_hash="0" * 64, page_count=pages, signals=signals, diagnostics=[])


def make_signal(page: int, *, text_chars: int = 500, blank: bool = False) -> PageSignal:
    return PageSignal(
        page_number=page,
        has_native_text=not blank,
        text_chars=text_chars,
        image_count=0,
        blank=blank,
        replacement_char_ratio=None,
    )


def make_source(media_type: str | None = "text/plain") -> SourceDocument:
    return SourceDocument(uri="mem://pipeline", media_type=media_type, content=b"data")


def add_stub(
    registry: BackendRegistry,
    descriptor: BackendDescriptor,
    convert_fn: Any | None = None,
    create_error: Exception | None = None,
) -> list[ConversionRequest]:
    # Resolved at call time, not def time: pyreorder's stepdown reorders functions.
    behavior = convert_fn if convert_fn is not None else echo_ok
    calls: list[ConversionRequest] = []
    registry.register(descriptor.name, _StubFactory(descriptor, behavior, calls, create_error))
    return calls


def echo_ok(request: ConversionRequest, name: str) -> BackendResult:
    page_range = request.page_range
    numbers = list(range(page_range.start, page_range.end + 1)) if page_range is not None else [1]
    pages = [
        PageResult(
            page_number=number,
            blocks=[
                StructuredChunk(
                    id=f"{name}-{number}",
                    kind=ChunkKind.PARAGRAPH,
                    content=f"content {number}",
                    page_number=number,
                    reading_order=0,
                )
            ],
        )
        for number in numbers
    ]
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=pages, elapsed_s=0.01)


def make_constraints(**overrides: Any) -> RoutingConstraints:
    base: dict[str, Any] = {
        "formats": {"text/plain"},
        "installed_extras": {"ocr-stub"},
        "vram_budget_gb": 8.0,
        "max_passes": 3,
    }
    base.update(overrides)
    return RoutingConstraints(**base)


def make_registry(monkeypatch: pytest.MonkeyPatch) -> BackendRegistry:
    """Fresh registry with entry-point discovery stubbed out (offline, isolated)."""
    monkeypatch.setattr("parsecraft.backends.registry.entry_points", lambda **kwargs: [])
    return BackendRegistry()


def make_descriptor(name: str, **kwargs: Any) -> BackendDescriptor:
    return BackendDescriptor(name=name, version=_VERSION, capabilities=make_caps(**kwargs))


def make_caps(
    formats: tuple[str, ...] = ("text/plain",),
    *,
    ranges: bool = True,
    multi: bool = True,
    gpu: bool = False,
    vram: float | None = None,
    group: str | None = None,
    ocr_capable: bool = False,
) -> BackendCapabilities:
    return BackendCapabilities(
        supported_formats=list(formats),
        supports_page_ranges=ranges,
        supports_multi_page=multi,
        gpu_requirement=1.0 if gpu else 0.0,
        estimated_vram_gb=vram,
        optional_dependency_group=group,
        ocr_capable=ocr_capable,
    )


def no_pages(request: ConversionRequest, name: str) -> BackendResult:
    return BackendResult(backend=BackendRef(name=name, version=_VERSION), pages=[], elapsed_s=0.01)


def empty_page_with_a_note(request: ConversionRequest, name: str) -> BackendResult:
    """The pc-04u shape: empty, but the adapter said why — no second voice needed."""
    note = Diagnostic(level=DiagnosticLevel.WARNING, code="docling-ocr-unavailable", message="OCR models missing")
    page_range = request.page_range
    numbers = list(range(page_range.start, page_range.end + 1)) if page_range is not None else [1]
    return BackendResult(
        backend=BackendRef(name=name, version=_VERSION),
        pages=[PageResult(page_number=number, diagnostics=[note]) for number in numbers],
        elapsed_s=0.01,
    )


def empty_page(request: ConversionRequest, name: str) -> BackendResult:
    """Pages that exist and hold nothing: the silent-empty shape pc-8ti is about."""
    page_range = request.page_range
    numbers = list(range(page_range.start, page_range.end + 1)) if page_range is not None else [1]
    return BackendResult(
        backend=BackendRef(name=name, version=_VERSION),
        pages=[PageResult(page_number=number) for number in numbers],
        elapsed_s=0.01,
    )
