# AGENTS.md — src/parsecraft/routing/

Auto-mode routing harness: deterministic signal → intent → plan with a
judge seam.

## Purpose

`plan_route(analysis, backends, constraints, judge=None) -> RoutingPlan`
turns `AnalysisResult` page signals into a per-page route: an ordered
candidate list (≤ `max_passes`), the chosen backend, and a deterministic
reason. Pure function — no network, no heavy imports, identical inputs →
identical plan.

## Ownership

- `models.py` — `Intent`, `RoutingConstraints`, `PageRoute`, `RoutingPlan`,
  `RoutingError` hierarchy.
- `rules.py` — the single signal→intent rule table (`INTENT_RULES`,
  thresholds `NATIVE_MIN_TEXT_CHARS` / `MAX_REPLACEMENT_RATIO` /
  `HEAVY_IMAGE_COUNT`), feature-hint extraction, hard eligibility.
- The signals themselves are built by `ir.signals` (`measured_signal` /
  `proxy_signal`) — the ONE owner of what a signal means, so the router
  compares the same thing whatever analyzer produced it.
- `judge.py` — `RoutingJudge` Protocol + `DeterministicJudge` + `JudgeSpec`,
  `MachineProfile` (the host facts a judge may rank with), and the
  `JudgeProviderLoader` protocol (spec + optional host facts → judge).
- `classifier.py` — the optional OCR-need classifier seam (`PageOcrClassifier`
  Protocol, `OcrFacts`, `parse`/`register`/`resolve_classifier`); see
  ADR-0004 A1-A7.
- `planner.py` — `plan_route` and its validation helpers.

## Local Contracts

- **The thresholds are coarse ON PURPOSE, and the divergence is measured.**
  `NATIVE_MIN_TEXT_CHARS` (40) is compared against `text_chars`, and two
  analyzers of the SAME PDF count the text their own engine extracted — a
  markdown rendering, the raw text layer, a PDFium extraction. Measured
  2026-12-01 on the same 492-page PDF (`text_chars` of page 1):
  `liteparse` 197, `pymupdf` 267, `pdf-inspector` 287 — tens of percent
  apart. Only a page in a narrow band around the threshold can therefore
  land differently, and the page classifier's verdict
  (`classifier_needs_ocr`, augment-only) is what settles that band. The
  container formats' byte proxy over-estimates instead, which is the safe
  direction — and it cannot escalate anything, because no OCR backend
  claims the office or text formats. The signal's meaning lives in ONE
  place (`ir.signals`), so a reader does not have to know which analyzer
  produced a number to know what it says.
- Hard constraints are code-owned and never delegated: extras installed,
  GPU usability *and* VRAM budget vs `gpu_requirement` (only
  `GPU_REQUIRED` = 1.0 is hard-gated, and only with a usable runtime and a
  fitting declared estimate), source-format coverage, `allow_ocr`,
  `offline` (excludes model-asset carriers), and `language` (a BCP-47
  request only narrows backends that *declare* `capabilities.languages` —
  language-agnostic candidates such as the native family are never
  excluded). Plus code-owned intent family:
  OCR intents accept OCR backends only; NATIVE admits native + OCR
  fallbacks but requires at least one eligible non-OCR backend — otherwise
  `plan_route` raises `NoEligibleBackendError(intent=NATIVE, "no native
  backend covers the source format")`, never silently routing a
  native-intent page to OCR. A judge returning an ineligible/duplicate/
  empty candidate raises `JudgeViolationError` — it can re-rank, never
  widen. **Ordering is contractual too**: for a NATIVE page the order must
  keep every OCR candidate behind every native-capable one (they are
  admitted as fallbacks), so `_validate_native_fallbacks` rejects an order
  that promotes one — closing the hole where a provider judge could spend
  minutes on a VLM for text a native backend reads in milliseconds. The
  mirror rule holds for OCR pages: when any eligible candidate is a harness,
  `_validate_ocr_lead` requires the lead to be a harness, so an injected
  provider judge cannot promote a scan-reading parser over the harness the
  operator installed (ADR-0010 amendment 3). It applies to every
  non-`NATIVE` intent and deliberately exempts `preferred_backend`: naming a
  backend with `--backend` is the caller's own choice, not a judge's verdict.
- **An engine may be required PER FORMAT** (`capabilities.format_engines`):
  a backend can need a system binary for one format and nothing at all for
  another — a parser that renders office documents through LibreOffice but
  reads PDFs in-process. The backend-level `required_engine` covers EVERY
  format the backend claims, so the format-scoped map only narrows it.
  `rules.format_engine(descriptor, formats)` is the one reader of both, and
  the exclusion it produces is `ENGINE_MISSING` — which is **actionable**,
  because the missing engine is the one fact that would admit the backend
  (an OS package). The host lookup mirrors the backend's own
  (`environment/probe.py`), so the gate and the backend cannot disagree.
- **The engine exclusion may claim the HOST only when the host was probed.**
  `constraints.engines_probed` records whether the engine set is the probe's
  answer (a fact) or a configuration's declaration (an intent), and
  `rules.engine_exclusion_detail` is the one owner of the wording: a probed
  set may say "the X engine is not installed on this host" (the probe looked
  and did not find it), while a declared set may only say "the X engine is
  not provisioned for this run" (the run never looked, so the host's state
  is unknown — claiming otherwise sends an operator to install what they
  already have; upstream issue #11). The flag is REPORTING-ONLY: it shapes
  the explanation, not the plan, so it stays out of the conversion cache key
  (`RoutingConstraints.REPORTING_ONLY`) — a wording change must not
  invalidate every cached artifact.
- **A backend that needs an engine for THIS source is not dependency-free
  for it** (the judge's NATIVE tier): such a backend is ranked among the
  parsers, never over one that reads the format in-process. It is a
  FORMAT-scoped rule — the same library keeps the native tier for a PDF it
  reads without a binary. The judge needs the source's media types for it,
  which the planner passes in (`DeterministicJudge(..., formats=...)`).
  A backend whose `convert_extra` is absent on this host is likewise never
  the lead while a deliverable candidate is there: it cannot produce the
  document at all (its import boundary is missing), so it is demoted behind
  the candidates that can — demoted, never hidden.
- **A format may be claimed as a LAST RESORT** (pc-8be,
  `capabilities.last_resort_formats`): the backend can read the format, but
  what it produces for it is a projection of the real thing, so the format has
  a proper owner. `rules.format_is_last_resort` is the one reader, and the
  deterministic judge's `_last_resort` component ranks such a candidate
  behind every candidate that claims the same source format normally — after
  deliverability, so a backend that cannot produce the document on this host
  never outranks one that can. The claim is scoped to the FORMAT: a backend
  that reads one format of a source natively and another only as a fallback is
  a normal candidate for that source. It changes no eligibility, and the
  caller's explicit choice (`preferred_backend`) still puts the backend first
  — naming it is the caller choosing, not the judge ranking. **Boundary:** the
  rule is the DETERMINISTIC judge's; an injected judge carries its own ranking
  policy, and the provider judges are not told the source's media types at
  all, so they cannot rank by format. The planner never re-ranks a judge's
  verdict to enforce it (a planner-level demotion can turn a legal order into
  an illegal one — the tier-cap and OCR-lead guards would then see an order
  the judge never returned).
- **A format may have a PREFERRED reader** (`PREFERRED_BACKENDS_BY_FORMAT`):
  a format whose native reader is installed gets that reader as its LEAD, and
  the rule is scoped to the FORMAT: the office family is read in process by
  one light engine (`word`), so it leads there instead of a backend that
  renders the document through LibreOffice first or runs a heavier parser.
  `rules.preferred_backend_for` is the one reader; the DETERMINISTIC judge
  applies it as the FIRST component of its sort key, ahead of the execution
  tier (a dependency-free candidate that could only serve the document by
  rendering it elsewhere is not the format's native reader) and behind
  deliverability (a backend that cannot produce the document on this host is
  demoted, never hidden). It applies to a NATIVE page only — a page that needs
  OCR is served by the harness that reads it, and the OCR-lead guard would
  refuse the order otherwise. It changes no eligibility: the backend is
  dropped when its extra is absent, and the caller's explicit choice
  (`preferred_backend`) still puts the backend the caller named first — naming
  a backend is the caller choosing, not the judge ranking. The ANALYZER follows
  the same table (`pipeline.analysis.choose_analyzer`), because name order
  alone would let a sibling engine that cannot run on this host decide that
  the document is unreadable.
- **The pass cap keeps the declared last resort** (pc-8be): `max_passes` caps
  the passes the caller pays for, and a candidate that declared the source
  format a last resort stays in the chain anyway. It never leads, so it costs
  nothing while a capped pass succeeds (the executor stops at the first pass
  that delivers), and dropping it would let the caller's pass budget decide
  that a document nobody could convert is better than one the fallback could
  have served. ADR-0004's 2026-12-01 amendment records the exception.
- **A dropped candidate is recorded, not just absent** (pc-mv0):
  `rules.exclusion(descriptor, constraints)` returns the reason the code-owned
  constraints refused a candidate (one `EligibilityReason` per rule, in
  evaluation order) or `None`; `is_hard_eligible` is that answer read as a
  bool, so the decision and the reason cannot drift. `RoutingPlan.excluded`
  carries every refused candidate with its reason, and `Exclusion.actionable`
  marks the case where supplying the one missing fact would have admitted the
  backend for THIS source — a missing extra on a backend that could not have
  served the source anyway is not actionable, and the flag is what keeps the
  document-level report free of advice that would not have changed the
  conversion.
- Feature hints are document-level diagnostics codes
  `feature:tables` / `feature:equations` / `feature:figures` (or
  `image_count` mass ≥ `HEAVY_IMAGE_COUNT`); backends/tests emit them.
- The judge is an injectable seam: `DeterministicJudge` is the default
  (preferred model → native before OCR → VRAM direction → name; the NATIVE tier
  is host-fact aware per ADR-0004 A10 — `convert_extra` absent on the host
  ranks as extra-backed). Shipped judge
  providers live in `parsecraft.providers` (the three System One endpoints
  `typesafe-ai`/`zen`/`ollama` sharing `providers/_jev.py`); this
  package must never import one.
- `rank(intent, candidates, context=None)` is the seam's call shape (A8).
  `context` is a `PageContext` — bounded, class-level page facts (`needs_ocr`,
  `blank`) plus the document-level `FeatureHints` — and it is built by
  `page_context(...)` for an OCR intent only; a native page (including one
  degraded to native) passes `None`, so native ranking sees exactly what it saw
  before. `PageContext.memo_key()` is the contract that keeps a judge's memo
  sound: whatever enters the state as a per-page fact enters the key, while
  plan-constant facts (`hints`, `machine`, `preference`) stay out of it.
  `DeterministicJudge` ignores the context on purpose — the fallback must stay a
  pure function of family and preference.
- `RoutingConstraints.preference` (`RoutingPreference`, default `BALANCED`) is a
  ranking axis, never a permission: it reorders candidates inside the family the
  rules already picked and never moves one across a family boundary. The judge
  the planner builds itself honours it (`DeterministicJudge(constraints.preference)`);
  an injected judge carries its own policy, resolved by the caller with the same
  value. `QUALITY` flips the VRAM direction — a **documented proxy** for model
  strength, not a measurement (an undeclared size sorts last either way).
- Degradation is the mirror of the NATIVE-lead tier cap: when an OCR-intent
  page finds no OCR family (missing extras / `allow_ocr` off / no usable GPU)
  but native can tell the truth about it, `plan_route` degrades that page to
  NATIVE with a recorded reason ("OCR unavailable … degraded to native …")
  instead of failing a valid document. Two shapes may degrade: a page with
  native text, and a **blank** page (pc-ztq — nothing to read, so the empty
  native page is the honest result; refusing there once failed whole documents
  over a page with no content). A blank page with no images degrades even when
  the OCR family IS eligible — nothing to read is not a reason to spend a VLM
  pass — and then the reason carries **no cause clause** ("page 1: blank page:
  no text or images to lose; first pass native-text"): OCR was available and
  skipped, so blaming the host would be false. A page that visibly holds
  content but has no text layer keeps raising `NoEligibleBackendError`: native
  would silently emit an empty page for a scan. Rule lives in
  `rules.can_degrade_to_native`; classification itself is unchanged, so blank
  pages still route to OCR whenever an OCR backend is eligible. Codes:
  `degraded-garbled-text`, `degraded-short-text`, `degraded-blank-page` (score
  0.0).
- Language detection is an injectable seam the same way:
  `language.LanguageDetector` (`detect_language(text) -> str | None`). The
  requested language arrives as plain data on `RoutingConstraints.language`
  and the core never imports a detector implementation — none ships; callers
  implement the protocol or set the constraint directly.
- The OCR-need classifier is a second injectable seam
  (`classifier.PageOcrClassifier` → `OcrFacts`; `resolve_classifier(None)` is
  `None` — there is NO default impl, unlike the judge). Facts are augment-only:
  `page_needs_ocr` ORs `signal.classifier_needs_ocr is True`, so a verdict can
  add OCR-need, never remove it. Implementations must be local-only,
  model-free structural scans; the core never imports one. `OcrFacts.source`
  MUST carry the classifier name and upstream version (e.g.
  `pdf-inspector 1.25.2`) — the fold records it as provenance. The fold lives
  in `pipeline.analysis.apply_classifier`; `plan_route` is untouched. See
  ADR-0004 A1-A7.
- Judge resolution lives in `judge_providers.py`:
  `resolve_judge(spec: str | RoutingJudge | None, *, machine: MachineProfile |
  None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge` —
  `None` → `DeterministicJudge`, instance → passthrough, else parse
  `provider/model` (or `provider:model`; model token verbatim)
  (`parse_judge_spec` → `JudgeSpec` in `judge.py`) and dispatch. Loaders register via
  `register_judge_provider(name, loader)` (last wins; explicit beats the
  lazy path); unresolved providers lazy-load
  `parsecraft.providers.<provider>.load_judge(spec, machine, preference)` through
  `import_module` at resolve time only — never at module import, never
  inline (pyreorder), never network. Typed errors: `JudgeSpecError` (malformed
  spec), `JudgeProviderUnavailableError` (names the package or extra that
  ships it), `JudgeProviderLoadError` (loader failed / non-judge return).
  Resolution only produces a judge — `plan_route`'s `_validate_order`
  remains the sole eligibility enforcement point.
- Determinism: backends sorted before use, signals sorted by page number,
  `primary` tie-break by name; no dict/set iteration leaks into output order.

## Verification

`mise test` — `tests/routing/test_routing.py` (100% coverage gate applies; tests
build synthetic analyses from `tests/fixtures/sources.toml` expectations).
