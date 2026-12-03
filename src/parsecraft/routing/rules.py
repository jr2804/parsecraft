"""Code-owned eligibility rules and the signal→intent rule table.

Everything here is a hard constraint or a documented rule constant — the
judge only ever re-ranks what this module accepts. Rules live in one table
(:data:`INTENT_RULES` order is precedence), never scattered.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from pydantic import BaseModel

from parsecraft.backends.protocol import GPU_REQUIRED, AnalysisResult, BackendDescriptor
from parsecraft.ir.models import PageSignal
from parsecraft.routing.models import EligibilityReason, Exclusion, Intent, RoutingConstraints

#: A page with fewer text characters than this is not natively usable.
NATIVE_MIN_TEXT_CHARS = 40
#: Replacement-character ratio above this means the native text is garbled.
MAX_REPLACEMENT_RATIO = 0.05
#: Total image count at or above this makes a document figures-heavy.
HEAVY_IMAGE_COUNT = 5

#: Diagnostic codes a backend (or a synthesized test analysis) emits to
#: advertise document-level feature hints to the planner.
FEATURE_TABLE_CODE = "feature:tables"
FEATURE_EQUATIONS_CODE = "feature:equations"
FEATURE_FIGURES_CODE = "feature:figures"
#: Convert-time feature code (pc-0uv): the page's text is significantly
#: monospace, so the IR carries CODE chunks and the projection fences them.
#: ``analyze()`` runs on pypdf alone and sees no fonts, so this code reaches the
#: IR but never the planner — no intent rule consumes it, and code pages keep
#: routing NATIVE, which is correct.
FEATURE_CODE_CODE = "feature:code"


#: Degradation codes: mojibake vs thin content vs nothing-at-all mean different
#: things downstream.
DEGRADED_GARBLED_TEXT_CODE = "degraded-garbled-text"
DEGRADED_SHORT_TEXT_CODE = "degraded-short-text"
#: A blank page (pc-ztq): it holds no content, so an empty native page loses
#: nothing — unlike mojibake or thin text, there is no extraction to lose.
DEGRADED_BLANK_PAGE_CODE = "degraded-blank-page"


#: The backend that leads for a source FORMAT, when it is installed and
#: eligible — the format-scoped twin of :data:`PREFERRED_BACKENDS`, which
#: names the reader per INTENT.
#:
#: A format names its preferred reader because the FORMAT has a native
#: reader: the office family is read in process by one light engine, with no
#: system binary and no model weights, while the alternatives either render
#: the document through LibreOffice first, run a heavier parser, or produce a
#: lossy projection of it. Naming the reader here is a POLICY of this project
#: (like the intent table), never a claim a backend makes about itself.
#:
#: The rule is a RANKING fact, not an eligibility fact: the backend is
#: dropped when its extra is absent, and the caller's own choice
#: (``--backend X``) still wins over it — naming a backend is the caller
#: choosing, not the judge ranking.
PREFERRED_BACKENDS_BY_FORMAT: dict[str, str] = {
    "application/msword": "word",
    "application/vnd.ms-excel": "word",
    "application/vnd.ms-powerpoint": "word",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "word",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "word",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word",
}


class IntentRule(BaseModel):
    """One row of the signal→intent table (first match wins)."""

    intent: Intent
    condition: str


#: The signal→intent rule table, in evaluation precedence order.
INTENT_RULES: tuple[IntentRule, ...] = (
    IntentRule(
        intent=Intent.OCR_TABLES,
        condition="page needs OCR AND feature:tables hint AND page_count > 1 → dense multi-page tables",
    ),
    IntentRule(
        intent=Intent.OCR_VISION,
        condition="page needs OCR AND (feature:equations OR feature:figures hint OR image_count sum ≥ 5) → vision OCR",
    ),
    IntentRule(
        intent=Intent.OCR_GENERAL,
        condition="page needs OCR AND no feature hint → generic OCR",
    ),
    IntentRule(
        intent=Intent.NATIVE,
        condition="native text present, text_chars ≥ 40, replacement_char_ratio ≤ 0.05",
    ),
)


class FeatureHints(BaseModel):
    """Document-level hints distilled from analysis diagnostics/signals."""

    tables: bool = False
    equations: bool = False
    figures: bool = False

    model_config = {"frozen": True}


def extract_hints(analysis: AnalysisResult) -> FeatureHints:
    """Distill document-level feature hints (diagnostics codes + image mass)."""
    codes = {diagnostic.code for diagnostic in analysis.diagnostics}
    total_images = sum(signal.image_count for signal in analysis.signals)
    return FeatureHints(
        tables=FEATURE_TABLE_CODE in codes,
        equations=FEATURE_EQUATIONS_CODE in codes,
        figures=FEATURE_FIGURES_CODE in codes or total_images >= HEAVY_IMAGE_COUNT,
    )


def is_hard_eligible(descriptor: BackendDescriptor, constraints: RoutingConstraints) -> bool:
    """Code-owned hard constraints — never delegated to a judge."""
    return exclusion(descriptor, constraints) is None


def is_actionable(descriptor: BackendDescriptor, constraints: RoutingConstraints, reason: EligibilityReason) -> bool:
    """Whether supplying the one missing fact would admit this backend here.

    A missing extra on a backend that could not have served this source anyway
    is not actionable: the extra was never the reason, and telling the user to
    install it would be advice about a conversion that would not have changed.
    The test is a second eligibility run with that one fact supplied.

    A missing ENGINE is actionable for the same reason and with the same
    shape: an OS package is the one fact that would admit the backend (the
    engine gate exists to refuse exactly that).
    """
    if reason not in (EligibilityReason.MISSING_OPTIONAL_DEPENDENCY, EligibilityReason.ENGINE_MISSING):
        return False
    return exclusion(descriptor, constraints, assume=reason) is None


def exclusion(
    descriptor: BackendDescriptor,
    constraints: RoutingConstraints,
    *,
    assume: EligibilityReason | None = None,
) -> Exclusion | None:
    """Why this candidate is ineligible, or ``None`` when it is eligible.

    The same rules :func:`is_hard_eligible` applies, in the same order, with the
    FIRST failing rule reported — the eligibility decision is unchanged, and the
    reason is now a fact the caller can show (pc-mv0).

    ``assume`` names one rule to pretend the host satisfies. It answers "would
    this backend have served the source if that one thing were there?", which
    is what separates an actionable exclusion (the extra is missing, install it)
    from a merely true one (the backend could not have served this source
    anyway).
    """
    capabilities = descriptor.capabilities
    group = capabilities.optional_dependency_group
    formats = set(capabilities.supported_formats)
    model_asset = capabilities.model_asset
    found: Exclusion | None = None
    if not (constraints.allow_ocr or not is_ocr(descriptor)):
        found = _exclusion(descriptor, EligibilityReason.OCR_DISABLED, "OCR backends are disabled for this run")
    elif group is not None and group not in constraints.installed_extras and assume is not EligibilityReason.MISSING_OPTIONAL_DEPENDENCY:
        found = _exclusion(descriptor, EligibilityReason.MISSING_OPTIONAL_DEPENDENCY, f"optional dependency {group!r} is not installed")
    # Only a HARD GPU requirement gates here: a CPU-capable backend stays
    # eligible without a GPU (a slow answer beats no answer), while a hard one
    # is dropped unless the runtime can actually use the GPU *and* fits budget.
    elif not (
        capabilities.gpu_requirement < GPU_REQUIRED
        or (constraints.gpu_usable and capabilities.estimated_vram_gb is not None and capabilities.estimated_vram_gb <= constraints.vram_budget_gb)
    ):
        found = _exclusion(descriptor, EligibilityReason.GPU_UNAVAILABLE, "it needs a usable GPU within the VRAM budget")
    elif constraints.formats and not constraints.formats.issubset(formats):
        missing = sorted(constraints.formats - formats)
        found = _exclusion(descriptor, EligibilityReason.FORMAT_NOT_COVERED, f"it does not cover {', '.join(missing)}")
    # Offline excludes DOWNLOADS, not assets (pc-m0k): a backend whose pinned
    # weights are verified present in the managed cache needs no network, so it
    # stays eligible when offline is declared. The verified-present fact is the
    # probe's pc-u4q marker semantics; anything not verified present counts as
    # absent (fail-safe) and is left to the convert-time pre-attempt refusal.
    elif constraints.offline and model_asset is not None and f"{model_asset.model_id}@{model_asset.model_revision}" not in constraints.cached_assets:
        found = _exclusion(
            descriptor,
            EligibilityReason.MODEL_ASSET_UNAVAILABLE,
            f"model asset {model_asset.model_id}@{model_asset.model_revision} is not in the cache",
        )
    # A language request only narrows backends that DECLARE languages:
    # language-agnostic candidates (native included) are never excluded.
    elif constraints.language is not None and capabilities.languages and constraints.language not in capabilities.languages:
        found = _exclusion(descriptor, EligibilityReason.LANGUAGE_NOT_SUPPORTED, f"it does not support the requested language {constraints.language!r}")
    # A declared engine is a precondition, exactly like a hard GPU requirement:
    # a backend that needs a binary the host does not have cannot answer, and
    # admitting it would route pages into a pass that can only fail. The name is
    # compared against the host's probed engines and nothing else — no backend
    # name is special-cased (ADR-0008 decision 13).
    elif capabilities.required_engine is not None and capabilities.required_engine not in constraints.engines:
        if assume is not EligibilityReason.ENGINE_MISSING:
            found = _exclusion(descriptor, EligibilityReason.ENGINE_MISSING, engine_exclusion_detail([capabilities.required_engine], constraints))
    else:
        engine = format_engine(descriptor, constraints.formats)
        if engine is not None and engine not in constraints.engines and assume is not EligibilityReason.ENGINE_MISSING:
            found = _exclusion(descriptor, EligibilityReason.ENGINE_MISSING, engine_exclusion_detail([engine], constraints))
    return found


def engine_exclusion_detail(engines: Collection[str], constraints: RoutingConstraints) -> str:
    """One sentence naming the engines this run could not use — only what is known.

    A PROBED engine set is the host's own answer: the probe looked and did
    not find the binary, so the engine is genuinely not installed here. A set
    that carries no host facts — a configuration's declaration alone — cannot
    make that claim, because the run never looked: the engine is merely not
    PROVISIONED for it. The two sentences are different facts, and claiming
    the first when only the second is known sends an operator to install
    what they already have (issue #11).

    One owner for the wording, because the exclusion detail and the
    degradation reason report the same cause in different sentences.
    """
    listed = ", ".join(sorted(engines))
    if constraints.engines_probed:
        return f"the {listed} engine is not installed on this host"
    return f"the {listed} engine is not provisioned for this run"


def format_engine(descriptor: BackendDescriptor, formats: Collection[str] | None) -> str | None:
    """The external engine this backend needs to read one of these formats.

    ``None`` when the backend needs no engine for them. The backend-level
    ``required_engine`` covers EVERY format the backend claims, so a
    format-scoped need only ever narrows it: a parser that renders office
    documents through LibreOffice but reads PDFs in-process declares the
    engine per format, and one that needs a binary for everything declares it
    once (ADR-0008 decision 13).
    """
    capabilities = descriptor.capabilities
    if capabilities.required_engine is not None:
        return capabilities.required_engine
    if not formats:
        return None
    for media_type in formats:
        engine = capabilities.format_engines.get(media_type)
        if engine is not None:
            return engine
    return None


def _exclusion(descriptor: BackendDescriptor, reason: EligibilityReason, detail: str) -> Exclusion:
    """One dropped candidate, with its reason."""
    return Exclusion(backend=descriptor.name, reason=reason, detail=detail)


def format_is_last_resort(descriptor: BackendDescriptor, formats: Collection[str] | None) -> bool:
    """Whether this backend claims these formats only as a last resort.

    The per-format twin of the engine need, and the one reader of
    :attr:`~parsecraft.backends.protocol.BackendCapabilities.last_resort_formats`:
    a backend may claim a format and still declare that what it produces for
    that format is a projection of the real thing. The claim is then a
    fallback, not a candidacy: the backend never leads while another candidate
    covers the same format, it serves when nothing else can, and it takes over
    when the candidates ahead of it failed.

    EVERY source format must be a last-resort claim: a backend that reads one
    format of a source natively and another only as a fallback is a normal
    candidate for that source — the fallback applies to the format, not to the
    backend. With no source format known (an empty set) there is nothing to
    scope the claim to, so the backend stays a normal candidate: the
    historical behaviour.
    """
    if not formats:
        return False
    claims = descriptor.capabilities.last_resort_formats
    if not claims:
        return False
    return all(media_type in claims for media_type in formats)


def preferred_backend_for(formats: Collection[str] | None) -> str | None:
    """The backend that leads for these source formats, if one is named.

    The one reader of :data:`PREFERRED_BACKENDS_BY_FORMAT`. A format names
    at most one preferred reader; when the source carries several formats
    they must AGREE — a source that is a Word document and something else has
    no single preferred reader, and the rule does not apply. With no source
    format known (an empty set) there is nothing to scope the rule to, so it
    does not apply either.
    """
    if not formats:
        return None
    names = {PREFERRED_BACKENDS_BY_FORMAT.get(media_type) for media_type in formats}
    if len(names) != 1:
        return None
    return names.pop()


def extraction_tier(descriptor: BackendDescriptor) -> int:
    """A backend's extraction tier: how much modelling stands behind its extraction.

    ``0`` — the dependency-free native family (deterministic text/markdown/html/pdf
    extraction: milliseconds, no model weights).
    ``1`` — an extra-backed intelligent parser (liteparse, docling, pandoc, mineru):
    real structural extraction, no document-VLM.
    ``2`` — an OCR/document-VLM harness (ocr-unlimited, ocr-ovis, ocr-qianfan,
    ocr-tele, plus any future hybrid): the tier chosen for structure extraction on
    figures, tables and equations *regardless of whether the page is native*.

    One source of truth: the ranking order AND the NATIVE-lead rule both read this,
    so "native before OCR" cannot mean two different things in two places. It is a
    quality ladder, not a binary: a hybrid engine that reads both sits at the tier
    its descriptor declares, and the design space between deterministic extraction
    and a document-VLM is expected to grow.
    """
    if is_ocr(descriptor):
        return 2
    return 0 if descriptor.capabilities.optional_dependency_group is None else 1


def in_intent_family(intent: Intent, descriptor: BackendDescriptor) -> bool:
    """OCR intents accept only backends that can read a scan; NATIVE admits them all.

    "Can read a scan" is :func:`serves_ocr_intent` — an OCR harness, or a parser
    that OCRs text-free pages internally (docling, mineru, marker). Membership
    here is necessary, not sufficient: for a NATIVE page such a backend is a
    *fallback*, and ``plan_route`` keeps it behind every native-capable candidate
    (``_validate_order``).
    """
    if intent is Intent.NATIVE:
        return True
    return serves_ocr_intent(descriptor)


def degradation_for(signal: PageSignal) -> tuple[str, float]:
    """``(code, score)`` recorded when an OCR-intent page degrades to native.

    A blank page scores 0.0: it holds none of the text a native pass is asked
    for, and an empty page is the honest result rather than a loss. Garbled pages
    report the clean-text share (``1 - replacement_ratio``); every other
    degrading page reports the share of the native-text threshold met
    (``text_chars / NATIVE_MIN_TEXT_CHARS``) — both in ``[0, 1]``.
    """
    if signal.blank:
        return DEGRADED_BLANK_PAGE_CODE, 0.0
    ratio = signal.replacement_char_ratio
    if ratio is not None and ratio > MAX_REPLACEMENT_RATIO:
        return DEGRADED_GARBLED_TEXT_CODE, round(max(1.0 - ratio, 0.0), 6)
    return DEGRADED_SHORT_TEXT_CODE, round(min(signal.text_chars / NATIVE_MIN_TEXT_CHARS, 1.0), 6)


def can_degrade_to_native(signal: PageSignal, eligible: Sequence[BackendDescriptor]) -> bool:
    """OCR-intent fallback: whether a native pass can honestly stand in.

    Mirror of the planner's NATIVE-lead guard: with no OCR family available
    (missing extras, ``allow_ocr`` off, no usable GPU) a page may degrade to
    NATIVE with a recorded reason — but only when native can tell the truth about
    it. Three shapes differ, and only two may degrade:

    - **blank** — there is nothing to read, so native's empty page *is* the
      result. Refusing here failed a whole document over a page with no content
      (pc-ztq); the OCR intent is untouched, so the page still routes to OCR
      whenever an OCR backend is eligible.
    - **thin or garbled text** — native extracts what is there; the recorded
      degradation keeps the loss visible.
    - **scanned, no native text** — native would emit an empty page for a page
      that visibly has content, so the refusal stays.
    """
    return (signal.blank or signal.has_native_text) and any(not is_ocr(descriptor) for descriptor in eligible)


def serves_ocr_intent(descriptor: BackendDescriptor) -> bool:
    """Whether a backend may be routed a page that needs OCR.

    Wider than :func:`is_ocr` on purpose: a parser can read a text-free page
    without belonging to the OCR family. docling OCRs internally, mineru's VLM
    effort reads scans, marker's document-VLM stack does the same — yet all three
    are also native extractors, so reclassifying them as OCR harnesses would move
    them to tier 2, bar them from native pages when ``allow_ocr`` is off, and
    change the judge's family label for documents they parse perfectly well.

    Without this distinction an OCR-intent page could never reach them
    (pc-04u sibling: a 1-page scan went to ``liteparse`` and came back empty while
    docling read it in the same wall time).
    """
    return is_ocr(descriptor) or descriptor.capabilities.ocr_capable


def is_ocr(descriptor: BackendDescriptor) -> bool:
    """Whether a backend is an OCR/VLM route (by name or dependency group)."""
    group = descriptor.capabilities.optional_dependency_group
    return descriptor.name.startswith("ocr-") or (group is not None and group.startswith("ocr-"))


def classify_page(signal: PageSignal, page_count: int, hints: FeatureHints) -> Intent:
    """Apply the rule table: OCR need first, then the OCR flavor, else NATIVE."""
    if not page_needs_ocr(signal):
        return Intent.NATIVE
    if hints.tables and page_count > 1:
        return Intent.OCR_TABLES
    if hints.equations or hints.figures:
        return Intent.OCR_VISION
    return Intent.OCR_GENERAL


def page_needs_ocr(signal: PageSignal) -> bool:
    """Whether a page's own signals rule out native extraction.

    A classifier verdict is augment-only: it can add OCR-need, never remove
    text-statistics OCR-need (ADR-0004 A2).

    The text test is deliberately COARSE: ``text_chars`` is the analyzer's
    own count of the page's text, and two analyzers of the same PDF differ
    by tens of percent (measured in ``routing/AGENTS.md``), so only a page
    in a narrow band around ``NATIVE_MIN_TEXT_CHARS`` can land
    differently. A container format's byte proxy over-estimates, which
    keeps a text-bearing document native.
    """
    if signal.classifier_needs_ocr is True:
        return True
    if signal.blank or not signal.has_native_text:
        return True
    if signal.text_chars < NATIVE_MIN_TEXT_CHARS:
        return True
    return signal.replacement_char_ratio is not None and signal.replacement_char_ratio > MAX_REPLACEMENT_RATIO
