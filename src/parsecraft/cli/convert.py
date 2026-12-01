"""``parsecraft convert`` — analyze, route, execute, render the IR.

Auto mode builds host constraints from :mod:`parsecraft.environment`, plans
with :mod:`parsecraft.routing`, and executes through
:mod:`parsecraft.pipeline`. The non-auto path (``--backend``) uses a CLI-owned
judge that leads with the named backend while keeping other eligible candidates
as fallbacks. Both optional routing seams accept spec strings: ``--judge``
(re-rank eligible candidates) and ``--classifier`` (fold OCR-need facts into the
analysis).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path

import typer

from parsecraft.assets.errors import AssetError
from parsecraft.backends import default_registry
from parsecraft.backends.errors import (
    BackendError,
    BackendNotFoundError,
    DependencyUnavailableError,
    UnsupportedDependencyVersionError,
)
from parsecraft.backends.options import (
    EXTRACT_IMAGES_OPTION,
    RESERVED_OPTION_KEYS,
    reserved_option_message,
    unknown_option_message,
)
from parsecraft.backends.protocol import SourceDocument
from parsecraft.cache import ConversionCache
from parsecraft.cli.config import ParsecraftConfig, config_scope, effective_settings
from parsecraft.cli.errors import CliError
from parsecraft.config import ConfigError
from parsecraft.environment import EnvironmentInfo, constraints_from_environment, cuda_runtime_note, probe_environment
from parsecraft.ir import DocumentResult, to_markdown
from parsecraft.ir.models import DiagnosticLevel, PassFailure
from parsecraft.pipeline import execute, pipeline_failure
from parsecraft.pipeline.analysis import (
    NoAnalyzerError,
    UnsupportedSourceError,
    analyze_source,
    choose_analyzer,
    media_type_for,
    sniff_text_plain,
)
from parsecraft.pipeline.executor import (
    DEGRADED_EMPTY_OUTPUT_CODE,
    REQUESTED_BACKEND_UNUSED_CODE,
    ROUTING_BACKEND_EXCLUDED_CODE,
    RequestOptions,
)
from parsecraft.providers._endpoints import override_endpoint, select_judge_spec, select_text_classifier_spec
from parsecraft.routing import (
    JudgeViolationError,
    MachineProfile,
    NoEligibleBackendError,
    RoutingConstraints,
    RoutingError,
    RoutingJudge,
    RoutingPreference,
)
from parsecraft.routing.classifier import (
    ClassifierError,
    ClassifierSpecError,
    PageOcrClassifier,
    resolve_classifier,
)
from parsecraft.routing.judge_providers import JudgeError, JudgeSpecError, resolve_judge

_USAGE_EXIT_CODE = 2

#: Header of a combined provider-resolution failure (two or more seams failed).
_PROVIDERS_UNAVAILABLE_HEADER = "routing providers unavailable:"


class ConvertError(CliError):
    """A ``convert`` request that cannot be served; carries a CLI exit code."""


class ProviderResolutionError(ConvertError):
    """A provider seam failed to resolve; carries what a combined diagnosis needs.

    ``str(error)`` is exactly what a lone failure prints — ``prefix: body`` for an
    unavailable provider, the bare body for a malformed spec — so the single-seam
    message shape is preserved by construction. The parts are kept separate so the
    aggregate can list ``flag spec: body`` per failure without re-parsing a message:
    ``body`` is the typed provider error's own text, the part that names the missing
    extra.
    """

    def __init__(self, *, flag: str, spec: str, body: str, prefix: str | None = None, exit_code: int = 1) -> None:
        self.flag = flag
        self.spec = spec
        self.body = body
        message = body if prefix is None else f"{prefix}: {body}"
        super().__init__(message, exit_code=exit_code)


def convert_source(
    path: Path,
    *,
    backend: str | None = None,
    judge: str | None = None,
    classifier: str | None = None,
    judge_base_url: str | None = None,
    judge_api_key: str | None = None,
    max_passes: int = 1,
    timeout_s: float | None = None,
    allow_ocr: bool | None = None,
    preference: RoutingPreference = RoutingPreference.BALANCED,
    use_cache: bool = False,
    backend_options: dict[str, dict[str, str | int | float | bool]] | None = None,
    only_backend: str | None = None,
    settings: ParsecraftConfig | None = None,
) -> DocumentResult:
    """Analyze, plan, and execute a source, returning the aggregated IR.

    The suffix check runs first, then ONE host probe feeds the analyzer choice,
    the routing constraints, and the seams. ``judge``/``classifier`` are seam
    spec strings (``provider/model`` or ``provider:model``, model token verbatim) resolved from that probe before
    the source is read: a malformed spec is a usage error (exit 2), an
    unavailable provider is a runtime failure (exit 1). ``judge`` may also come
    from ``PARSECRAFT_JUDGE_MODEL`` or the ``[judge]`` config section when the
    flag is absent; ``judge_base_url``/``judge_api_key`` override the endpoint
    the same way. ``backend`` and ``judge`` are mutually exclusive — both choose
    the lead candidate. ``timeout_s`` is resolved by :func:`_effective_timeout_s`:
    an explicit flag wins, otherwise the ``timeout_s`` config key applies.
    ``preference`` reaches the plan both as a constraint (the judge the planner
    builds itself) and as the resolved judge's ranking axis, so one flag drives
    both paths. All flags default to their neutral values, which is exactly the
    historical behaviour. ``timeout_s`` bounds each backend attempt (the CLI
    flag wins, otherwise the ``timeout_s`` config key); ``None`` means unbounded,
    exactly as before.

    ``settings`` is the effective configuration of this run (pc-8e6): the
    judge spec, the judge endpoint, the text-classifier spec and the request
    timeout all read it, so they cannot disagree with the routing constraints
    the caller derived from the very same settings. ``None`` keeps the default
    layer set — the global file, the working directory's project file, and the
    environment.
    """
    with config_scope(settings):
        unknown_error: UnsupportedSourceError | None = None
        try:
            media_type = media_type_for(path)
        except UnsupportedSourceError as exc:
            unknown_error = exc
            # Provisional: the sniff decides below; never used for routing unless text.
            media_type = "text/plain"
        environment = probe_environment()  # a single probe per invocation, shared by analysis and the seams
        warn_unusable_gpu(environment)
        registry_names = frozenset(descriptor.name for descriptor in default_registry.list_backends())
        resolved_classifier, resolved_judge, preferred_backend = _resolve_providers(
            classifier, backend, judge, environment, preference, registry_names, judge_base_url, judge_api_key
        )
        _validate_backend_options(backend_options)
        source = read_unknown_source(path, unknown_error) if unknown_error is not None else read_source(path, media_type)
        registry = default_registry
        try:
            analyzer = choose_analyzer(
                registry.list_backends(),
                media_type,
                installed_extras=environment.installed_extras,
                engines=environment.engines,
            )
        except NoAnalyzerError as exc:
            raise ConvertError(str(exc), exit_code=_USAGE_EXIT_CODE) from exc
        try:
            analysis = analyze_source(
                source,
                registry,
                media_type=media_type,
                installed_extras=environment.installed_extras,
                engines=environment.engines,
                classifier=resolved_classifier,
                offline=environment.offline,
            )
        except DependencyUnavailableError as exc:
            raise ConvertError(f"optional dependency missing: {exc}") from exc  # exit 1
        except UnsupportedDependencyVersionError as exc:
            raise ConvertError(f"unsupported dependency version: {exc}") from exc  # exit 1
        except AssetError as exc:
            # A backend that must acquire a model refuses an uncached download while
            # offline; the asset error already names the model (pc-e38).
            raise ConvertError(f"model assets unavailable: {exc}") from exc  # exit 1
        except BackendError as exc:
            raise ConvertError(f"analysis with {analyzer.name!r} failed: {exc}") from exc
        constraints = build_constraints(
            media_type,
            max_passes=max_passes,
            allow_ocr=allow_ocr,
            environment=environment,
            preference=preference,
            preferred_backend=preferred_backend,
            backend_options=backend_options,
            only_backend=only_backend,
        )
        try:
            cache = ConversionCache() if use_cache else None
            pipeline = execute(
                analysis,
                registry,
                constraints,
                source,
                resolved_judge,
                cache=cache,
                ocr_classifier=classifier,
                text_classifier=_text_classifier_spec(),
                # Empty options build byte-identical requests to the old bare call
                # (RequestOptions(timeout_s=None).model_dump() == RequestOptions().model_dump()).
                options=RequestOptions(timeout_s=_effective_timeout_s(timeout_s)),
            )
        except JudgeViolationError as exc:
            raise ConvertError(f"judge returned an invalid order: {exc}", exit_code=1) from exc
        except AssetError as exc:
            raise ConvertError(f"model assets unavailable: {exc}") from exc  # exit 1, same mapping as the analyzer path
        except (NoEligibleBackendError, RoutingError) as exc:
            raise ConvertError(f"routing failed: {exc}") from exc
        failure = pipeline_failure(pipeline.document)
        if failure is not None:
            raise ConvertError(no_content_message(failure, pipeline.document))  # exit 1
        return pipeline.document


def _validate_backend_options(backend_options: dict[str, dict[str, str | int | float | bool]] | None) -> None:
    """Reject an option the named backend does not accept, before any work.

    The registry validates the same map when it instantiates the backend, so a
    library caller is guarded too (pc-23b). This is the early half: a usage
    mistake must not cost a document read and a conversion to discover. The
    message is the registry's, word for word — one policy, one sentence.
    """
    for name, options in (backend_options or {}).items():
        try:
            descriptor = default_registry.get(name)
        except BackendNotFoundError as exc:
            raise ConvertError(str(exc), exit_code=_USAGE_EXIT_CODE) from exc
        accepted = descriptor.capabilities.accepted_options
        if accepted is None:
            continue  # a backend that declares no option surface stays permissive
        for key in options:
            if key in RESERVED_OPTION_KEYS:
                raise ConvertError(reserved_option_message(key), exit_code=_USAGE_EXIT_CODE)
            if key not in accepted:
                raise ConvertError(unknown_option_message(name, key, accepted), exit_code=_USAGE_EXIT_CODE)


def no_content_message(failure: PassFailure, document: DocumentResult) -> str:
    """Diagnosis for a document no page of which converted — never an empty success.

    The failure detail already names what is missing (a backend's
    ``DependencyUnavailableError`` text carries the extra and the command that
    installs it), so it is relayed verbatim rather than re-parsed.
    """
    pages = document.metadata.page_count
    return f"conversion produced no content: every pass failed for all {pages} page(s) ({failure.code.value} in {failure.backend}) — {failure.detail}"


def warn_unusable_gpu(environment: EnvironmentInfo) -> None:
    """Warn once on stderr when a GPU is present but this runtime cannot use it.

    The common shape is a machine with an NVIDIA card and a CPU-only torch
    wheel: routing then excludes every ``GPU_REQUIRED`` backend, and without
    this line the user sees a CPU fallback with no explanation. Silent when
    there is no GPU to use (nothing to recover) and when the GPU works.
    """
    if environment.vram_budget_gb <= 0 or environment.gpu_usable:
        return
    note = cuda_runtime_note() or "the runtime could not use it"
    typer.echo(
        f"warning: {environment.vram_budget_gb:g} GiB GPU detected but unusable: {note} — GPU-only backends are excluded from routing",
        err=True,
    )


def _resolve_providers(
    classifier: str | None,
    backend: str | None,
    judge: str | None,
    environment: EnvironmentInfo,
    preference: RoutingPreference,
    registry_names: frozenset[str],
    judge_base_url: str | None = None,
    judge_api_key: str | None = None,
) -> tuple[PageOcrClassifier | None, RoutingJudge | None, str | None]:
    """Resolve both provider seams, reporting every failure in one diagnosis.

    Each seam is attempted independently, so a command naming two providers with
    two missing extras learns both in one run instead of one install round-trip
    each. A lone failure re-raises its original error untouched — the
    single-provider message shape is a contract — while two or more combine into
    the header plus one line per failure, carrying the usage exit code when any of
    them was a malformed spec (a caller bug still outranks environment state).
    Both seams resolve before the source is read, so the timing is unchanged.
    The third return slot is the CLI's preferred backend (``--backend``) for
    the constraints builder, or ``None``.
    """
    failures: list[ProviderResolutionError] = []
    resolved_classifier: PageOcrClassifier | None = None
    resolved_judge: RoutingJudge | None = None
    preferred_backend: str | None = None
    try:
        resolved_classifier = _resolve_classifier(classifier)
    except ProviderResolutionError as exc:
        failures.append(exc)
    try:
        resolved_judge, preferred_backend = _resolve_judge(backend, judge, environment, preference, registry_names, judge_base_url, judge_api_key)
    except ProviderResolutionError as exc:
        failures.append(exc)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise _combined_provider_error(failures)
    return resolved_classifier, resolved_judge, preferred_backend


def _combined_provider_error(failures: Sequence[ProviderResolutionError]) -> ConvertError:
    """One diagnosis listing every provider that failed to resolve.

    The per-provider ``body`` — the typed error's own text, which names the
    missing extra — is relayed verbatim, so the combined message adds no new
    wording to re-verify.
    """
    lines = [_PROVIDERS_UNAVAILABLE_HEADER]
    lines.extend(f"  {failure.flag} {failure.spec}: {failure.body}" for failure in failures)
    exit_code = _USAGE_EXIT_CODE if any(failure.exit_code == _USAGE_EXIT_CODE for failure in failures) else 1
    return ConvertError("\n".join(lines), exit_code=exit_code)


def _resolve_classifier(spec: str | None) -> PageOcrClassifier | None:
    """Resolve a classifier spec: malformed is a usage error, unavailable is not."""
    if spec is None:
        return None
    try:
        return resolve_classifier(spec)
    except ClassifierSpecError as exc:
        raise ProviderResolutionError(flag="--classifier", spec=spec, body=str(exc), exit_code=_USAGE_EXIT_CODE) from exc
    except ClassifierError as exc:
        raise ProviderResolutionError(flag="--classifier", spec=spec, body=str(exc), prefix="classifier unavailable") from exc


def _resolve_judge(
    backend: str | None,
    spec: str | None,
    environment: EnvironmentInfo,
    preference: RoutingPreference,
    registry_names: frozenset[str],
    judge_base_url: str | None = None,
    judge_api_key: str | None = None,
) -> tuple[RoutingJudge | None, str | None]:
    """Resolve the judge seam and the CLI's preferred backend.

    ``--backend`` is a preference, not a custom judge: the planner rotates
    the named backend to the front of each page's valid order, and the
    conversion-cache key carries the preference so different ``--backend``
    values never share a cached artifact. The judge (a provider, or
    ``None`` for the default) is returned alongside. A backend name that is
    not in the registry is a usage error raised before any source is read.
    A missing spec falls back to ``PARSECRAFT_JUDGE_MODEL`` and the ``[judge]``
    config section, so a configured default resolves without a flag.
    """
    selected = select_judge_spec(spec)
    if backend is not None and selected is not None:
        msg = "--backend and --judge are mutually exclusive: both choose the lead candidate"
        raise ProviderResolutionError(flag="--judge", spec=selected, body=msg, exit_code=_USAGE_EXIT_CODE)
    if backend is not None and registry_names and backend not in registry_names:
        raise ConvertError(
            f"backend {backend!r} is not a registered backend: pick from {sorted(registry_names)}",
            exit_code=_USAGE_EXIT_CODE,
        )
    if selected is None:
        return None, backend
    machine = MachineProfile(vram_budget_gb=environment.vram_budget_gb, gpu_usable=environment.gpu_usable)
    try:
        with override_endpoint(judge_base_url, judge_api_key):
            return resolve_judge(selected, machine=machine, preference=preference), backend
    except JudgeSpecError as exc:
        raise ProviderResolutionError(flag="--judge", spec=selected, body=str(exc), exit_code=_USAGE_EXIT_CODE) from exc
    except JudgeError as exc:
        raise ProviderResolutionError(flag="--judge", spec=selected, body=str(exc), prefix="judge unavailable") from exc


def _text_classifier_spec() -> str | None:
    """Spec string the plain-text backend will consume (pc-9p6.5).

    Mirrors what ``resolve_text_classifier(None)`` resolves through
    (``select_text_classifier_spec``) so the cache key and the extract agree
    by construction: the backend sees the dedicated ``[text_classifier]``
    section — never the routing ``[judge]`` configuration. There is no CLI
    flag by design (pc-2): the flag value could not reach the extract, which
    only reads configuration, so a flag would key cache entries on a choice
    the extract never sees. An unreadable configuration keys as
    ``unusable:<reason>`` — distinct from ``None``, because the fallback
    still stamps an INFO diagnostic the unconfigured path lacks. The reason
    string is not guaranteed stable across versions, so a reworded message
    can cause a spurious cache miss; that is the safe direction (a miss
    re-converts, a wrong hit would serve stale output).
    """
    # pc-9p6.5 satisfied: the value now comes from the dedicated section,
    # not from the routing judge config — the ambient-default hazard is gone.
    try:
        spec = select_text_classifier_spec()
    except JudgeError as exc:
        return f"unusable:{exc}"
    return spec.strip() if spec else None


def _effective_timeout_s(cli_value: float | None) -> float | None:
    """CLI flag wins; otherwise the ``timeout_s`` config key; ``None`` when unset.

    The config key comes from the run's effective configuration — the scope
    this conversion installed, or the default layer set when it installed
    none (pc-8e6).
    """
    if cli_value is not None:
        return cli_value
    try:
        return effective_settings().timeout_s
    except ConfigError as exc:
        raise ConvertError(f"cannot read timeout configuration: {exc}") from exc


def read_source(path: Path, media_type: str) -> SourceDocument:
    """Read a source file into an in-memory ``SourceDocument``."""
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ConvertError(f"cannot read source {path}: {exc}") from exc
    return SourceDocument(uri=path.absolute().as_uri(), media_type=media_type, content=content)


def read_unknown_source(path: Path, unsupported: UnsupportedSourceError) -> SourceDocument:
    """Read a source whose suffix has no MIME mapping, sniffing for text (pc-9p6.14).

    The file is read exactly once; binary (or unreadable) input keeps the
    original usage error so the call site still exits 2 with the same
    message. Text input becomes a ``text/plain`` document with the ORIGINAL
    bytes — byte-identical to converting the same bytes from a ``.txt`` —
    so the raw source hash is preserved and downstream caching matches.
    """
    try:
        content = path.read_bytes()
    except OSError:
        raise ConvertError(str(unsupported), exit_code=_USAGE_EXIT_CODE) from unsupported
    if not sniff_text_plain(content):
        raise ConvertError(str(unsupported), exit_code=_USAGE_EXIT_CODE) from unsupported
    return SourceDocument(uri=path.absolute().as_uri(), media_type="text/plain", content=content)


def warn_text_encoding_notes(document: DocumentResult) -> None:
    """Echo each distinct heuristic-charset note once on stderr (pc-9p6.14).

    Page diagnostics never reach the Markdown/stdout rendering, so without
    this the heuristic decode stays silent to the default CLI user. The IR
    keeps the per-page records; stderr gets one line per distinct message.
    Called from the ``convert`` command only — the library stays quiet and
    library consumers read the IR diagnostics.
    """
    # Call-time import (import_module, never an import statement): the sorter
    # cannot hoist it, so importing the backend module (adapters stack) stays
    # deferred until a conversion actually produced pages.
    encoding_code = str(import_module("parsecraft.backends.native.text").ENCODING_CODE)

    seen: set[str] = set()
    for page in document.pages:
        for diagnostic in page.diagnostics:
            if diagnostic.code == encoding_code and diagnostic.message not in seen:
                seen.add(diagnostic.message)
                typer.echo(f"warning: {diagnostic.message}", err=True)


def warn_empty_output_notes(document: DocumentResult) -> None:
    """Echo each empty-output quality entry once on stderr (pc-8ti).

    The Markdown projection carries no quality signals, so an OCR-capable parser
    that returned nothing would reach a default CLI user as a successful, empty
    document. ``convert --json`` already ships the entries (they live on the IR),
    and library callers read them there; this is the human channel, the same
    shape as :func:`warn_text_encoding_notes`.
    """
    seen: set[tuple[int | None, str]] = set()
    for signal in document.quality:
        if signal.name != DEGRADED_EMPTY_OUTPUT_CODE or signal.detail is None:
            continue
        key = (signal.page_number, signal.detail)
        if key in seen:  # defensive: one entry per page is the contract, not a promise
            continue
        seen.add(key)
        typer.echo(f"warning: page {signal.page_number}: {signal.detail}", err=True)


def warn_excluded_backend_notes(document: DocumentResult) -> None:
    """Echo each actionable exclusion once on stderr (pc-mv0).

    The Markdown projection carries no diagnostics, so a backend the plan
    dropped for a missing extra would reach a default CLI user as a document
    that simply used another parser. ``convert --json`` already ships the
    records (they live on the IR), and library callers read them there; this is
    the human channel, the same shape as :func:`warn_empty_output_notes`.

    Only the actionable ones are echoed: a backend that could not have served
    this source anyway is not advice, it is a fact about the host.
    """
    excluded = [
        diagnostic for diagnostic in document.diagnostics if diagnostic.code == ROUTING_BACKEND_EXCLUDED_CODE and diagnostic.level is DiagnosticLevel.WARNING
    ]
    for diagnostic in excluded:
        typer.echo(f"warning: {diagnostic.message}", err=True)


def warn_requested_backend_notes(document: DocumentResult) -> None:
    """Echo the requested backend that served no page, once, on stderr (pc-ndc).

    ``--backend`` is a preference: the plan serves a page with another backend
    whenever the named one is not eligible for it. The Markdown projection
    carries no diagnostics and no backend names, so a reader would take the
    output for the named backend's work. ``convert --json`` already ships the
    record (it lives on the IR), and library callers read it there; this is the
    human channel, the same shape as :func:`warn_excluded_backend_notes`.
    """
    for diagnostic in document.diagnostics:
        if diagnostic.code == REQUESTED_BACKEND_UNUSED_CODE:
            typer.echo(f"warning: {diagnostic.message}", err=True)


def build_constraints(
    media_type: str,
    *,
    max_passes: int,
    allow_ocr: bool | None,
    environment: EnvironmentInfo | None = None,
    preference: RoutingPreference = RoutingPreference.BALANCED,
    preferred_backend: str | None = None,
    backend_options: dict[str, dict[str, str | int | float | bool]] | None = None,
    only_backend: str | None = None,
) -> RoutingConstraints:
    """Distill detected host facts plus plan inputs into routing constraints.

    ``environment`` lets a caller that already probed the host reuse that one
    result; ``None`` probes here (the library default). ``preferred_backend``
    is the CLI's ``--backend`` name (or the library caller's): the planner
    moves it to the front of a page's valid order when it is eligible for
    that page, and it enters the conversion-cache key so two requests for
    different preferred backends never share a cached artifact.
    ``backend_options`` are per-backend constructor options (``--backend-option``
    on the CLI), spread into the backend's ``BackendConfig.options`` at dispatch.
    ``only_backend`` is the strict pin (``--no-auto --backend X``): a hard
    eligibility filter, so pages the pinned backend cannot serve fail loudly.
    """
    return constraints_from_environment(
        environment if environment is not None else probe_environment(),
        formats={media_type},
        allow_ocr=allow_ocr,
        max_passes=max_passes,
        preference=preference,
        preferred_backend=preferred_backend,
        backend_options=backend_options,
        only_backend=only_backend,
    )


def figure_surface_off() -> dict[str, dict[str, bool]]:
    """The figure surface switched off, for every backend that honours it.

    The shared knob (``extract_images``) is the project's vocabulary: a
    backend with a figure surface accepts it, whatever the engine behind it
    calls its own switch. A backend that declares NO option surface
    (``accepted_options is None``) is left alone — it might not know the
    key, and the IR-level drop is the safety net for it.
    """
    off: dict[str, dict[str, bool]] = {}
    for descriptor in default_registry.list_backends():
        accepted = descriptor.capabilities.accepted_options
        if accepted is not None and EXTRACT_IMAGES_OPTION in accepted:
            off[descriptor.name] = {EXTRACT_IMAGES_OPTION: False}
    return off


def render(document: DocumentResult, *, as_json: bool) -> str:
    """Markdown projection by default; the full IR as JSON on request."""
    if as_json:
        return json.dumps(document.model_dump(mode="json"), indent=2, sort_keys=True)
    return to_markdown(document)
