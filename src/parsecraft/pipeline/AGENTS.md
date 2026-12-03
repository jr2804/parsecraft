# AGENTS.md — src/parsecraft/pipeline/

Auto-mode executor: routing plan → grouped dispatch → aggregated IR document.

## Purpose

`execute(analysis, registry, constraints, source, judge=None, *,
produced_at=None) -> PipelineResult` plans via `plan_route`, bridges
per-page plans to per-range execution, runs fallback passes, and aggregates
a `DocumentResult` with `TraceEntry` records — no silent drops.

## Ownership

- `analysis.py` — public analysis entry points (`MEDIA_TYPES`,
  `media_type_for`, `choose_analyzer`, `analyze_source`) plus the pure
  `apply_classifier` fold. `MEDIA_TYPES` is the single extension→MIME table:
  a suffix may enter it only together with a backend that claims its MIME
  (invariant-tested), because an unclaimed suffix is refused before any
  backend is asked — the discovery table is the only gate a source passes.
- `executor.py` — `execute` and helpers `_group_pages`, `_mergeable`,
  `_execute_group`, `_exception_failure`, `_result_failure`, `_trace`.
- `models.py` — `PassAttempt`, `PageGroup`, `PipelineResult`.
- `__init__.py` — curated re-exports (`execute`, `PageGroup`,
  `PassAttempt`, `PipelineResult`).

## Local Contracts

- Dependency direction: `pipeline` imports `routing`; `routing` stays pure
  (planning only) and never imports `pipeline`.
- `apply_classifier(analysis, facts)` is a pure fold at the analysis boundary:
  it sets `PageSignal.classifier_needs_ocr` (`True` only, never `False`),
  appends the classifier provenance diagnostic, and emits `feature:tables`
  when the classifier reports table pages (`feature:figures` never).
  `analyze_source` takes an optional keyword-only `classifier`; a seam
  `ClassifierError` falls back to the unmodified analysis (ADR-0004 A3).
  `plan_route` is unchanged.
- **The analyzer must be able to run.** `choose_analyzer` takes the host's
  engines next to its installed extras and only picks a claimer that can
  analyze THIS format on THIS host: a claimer that needs a system binary for
  the format (or a format-scoped engine like LibreOffice) is skipped while a
  sibling can do the job. An analyzer that cannot run fails the whole
  conversion with "the X binary is not available" while another claimer
  could have read the document. The historical behaviour (no host facts
  given) is unchanged. Among the backends that need an extra, the format's
  PREFERRED reader (`routing.rules.PREFERRED_BACKENDS_BY_FORMAT`) analyzes
  it — name order alone would let a sibling engine that this host cannot run
  decide that the document is unreadable, and the analyzer's failure is fatal
  to the whole conversion.
- Unknown suffixes and extensionless files use `sniff_text_plain` before the
  CLI routes them as `text/plain`; `MEDIA_TYPES` remains the suffix map.
  The bounded BOM/binaryornot check is heuristic, not a security gate: it can
  miss binary in unsampled bytes or reject text, including BOM-less UTF-16.
  Keep binaryornot lazy on known-suffix paths and preserve the original bytes.
- Grouping: contiguous pages merge into one range iff they share
  `(intent, chosen, candidates)` AND the chosen descriptor has
  `supports_page_ranges` AND `supports_multi_page`; otherwise one page per
  group. Range = IR `PageRange`; single-page documents get
  `page_range=None`. Returned page numbers must equal the group's pages
  exactly or the attempt fails typed.
- Fallbacks: candidates are tried in plan order; an attempt fails on
  `BackendError` from `create`/`convert` (typed code: `DEPENDENCY_MISSING`
  vs `BACKEND_ERROR`), reported `PassFailure`s (preserved verbatim in the
  trace), or the page-number check. Every attempt emits one `PassAttempt`
  AND `TraceEntry` (`status` ↔ `failure` bijective; `pass_kind` NATIVE for
  native intent, VISUAL for OCR; `settings={"intent": ...}`). A candidate
  that declared the source format a LAST RESORT stays in the chain even when
  the pass cap would have dropped it (the rule lives in routing): the
  executor reaches it only after the candidates ahead of it failed.
- Exhaustion is loud, not silent, on two levels: `winner=None`, every page of
  the group gets a `WARNING` diagnostic `pipeline-all-passes-failed` (the
  per-page record), and when **no** page of the document produced a block the
  document gains one `QualitySignal` of the same name with `page_number=None`.
  `pipeline_failure(document)` reads that verdict back (a partial degradation —
  some pages with content — is deliberately *not* a failure), and such a failed
  document is never written to the cache: a missing extra is environment state,
  not a property of the content.
- When every failed attempt on those pages failed of the **deadline**, a second
  `WARNING` `pipeline-timeout` (`PIPELINE_TIMEOUT_CODE`) is added after it:
  control flow keeps reading `ALL_PASSES_FAILED_CODE` alone, and the extra code
  is for wording. Mixed causes (a timeout then a missing extra) keep the single
  diagnostic exactly, and `CANCELLED` is never a timeout.
- Silent emptiness is a signal, not a success (pc-8ti): when the chosen
  backend of a page declares `capabilities.ocr_capable` (it read a scan —
  docling, `mineru`, vendor parsers) and its page has **zero blocks**, the
  document gains `QualitySignal(name="degraded-empty-output", score=0.0,
  detail="<backend> returned no content for a page that needs OCR",
  page_number=N)`. It is a quality entry, never a `FailureCode`: an empty page
  is not a failed document, and `--json` already ships it. Skipped when the
  page carries a diagnostic of its own (pc-04u: the adapter said why — one
  voice per page) and for OCR *harnesses* (an `ocr-*` name/extra is not this
  seam; their emptiness has its own record). The default Markdown projection
  carries no quality signals, so the CLI echoes these on stderr via
  `cli.convert.warn_empty_output_notes` — the human channel, same shape as the
  text-encoding notes.
- **The dropped candidates reach the document** (pc-mv0): the executor turns
  the plan's actionable exclusions into document-level
  `routing-backend-excluded` diagnostics (the pages carry the winner and the
  trace the attempts, so nothing else shows what the plan refused). Only the
  actionable ones — the plan keeps the complete list for
  `parsecraft inspect --json`.
- One backend instance at a time (8 GB VRAM ceiling): instances are created
  per attempt and dropped (`del backend`) before the next one — no pool.
  Marked with a `ponytail:` comment at the creation site.
- The winning pass stamps its name on the pages it produced
  (`PageResult.backend`, pc-5nn): "which backend produced this page" is a
  per-page question the trace cannot answer once multi-pass routing serves
  different pages from different backends. A group with no winner leaves the
  field `None` — the field never guesses.
- Constraints come from outside (pc-4's `environment` package via
  `constraints_from_environment`); `execute` never builds its own.
- Request seam (pc-c54): `execute` accepts keyword-only
  `options: RequestOptions | None` (caller preferences only) and threads it
  to `_execute_group`, which builds each `ConversionRequest` as
  `ConversionRequest(source=source, page_range=page_range,
  **options.model_dump())`. `source`/`page_range` stay executor-owned routing
  facts, never caller knobs; an empty `RequestOptions` builds byte-identical
  requests to the old two-argument call. `region_ids` is carried with zero
  backend consumers (deleting the declared field is a separate decision).
  Request bounds ARE part of the conversion-cache key (pc-9p6.7) — see the
  conversion-cache identity bullet below.
- Heavy imports happen only inside `registry.create` — the instantiation
  boundary; tests isolate the registry by stubbing entry-point discovery.
- Conversion-cache identity (pc-9p6.4): `_cache_key` hashes source bytes +
  registry fingerprint + canonical constraints + judge id + two classifier
  segments. The segments are verbatim spec strings (``"none"`` when absent),
  keyed by configuration rather than resolved identity; a plan digest cannot
  replace the text segment because classification runs inside
  ``extract_text_pages``, downstream of ``plan_route``. The CLI threads
  `--classifier` and the env/file judge spec into `execute`; the backend and
  the key resolve through the same source by construction. Request bounds join
  the material as ONE canonicalised segment (`_bounds_segment`, pc-9p6.7):
  `max_output_chars` and `max_context_tokens` change the bytes, `region_ids`
  is keyed by intent so a future consumer inherits no stale hit, `timeout_s`
  is OUT (a deadline changes how long we wait, not what a success contains),
  `cancellation` is OUT (a control channel — a fully cancelled run stores
  nothing). Only non-default bounds enter the material, so `RequestOptions()`
  yields today's exact digest bit-for-bit. The constraint segment drops the
  REPORTING-ONLY fields (`RoutingConstraints.REPORTING_ONLY`): they shape the
  EXPLANATION of a drop, not the plan, so keying them would invalidate every
  cached artifact whenever the wording changed.

## Verification

`mise test` — `tests/pipeline/test_pipeline.py` (100% coverage gate applies; tests
are fully offline with stub factories/backends).
