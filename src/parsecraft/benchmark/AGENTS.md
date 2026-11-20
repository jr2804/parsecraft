# AGENTS.md — src/parsecraft/benchmark/

Reproducible backend benchmark harness (Phase 2).

## Purpose

`run_benchmark(documents, registry, constraints, judge=None, *, timeout_s=None) -> BenchmarkReport`
measures every eligible backend on every readable local document and renders
diff-clean reports via `to_json`/`to_markdown` (+ `write_json`/`write_markdown`).
`timeout_s` is the same flag-beats-config deadline as `convert` (see
`cli/benchmark.py:benchmark_report`): the harness bounds the same
`backend.convert` calls, so a bound the harness could not carry would be dead.

## Ownership

- `runner.py` — `run_benchmark` and helpers (`_benchmark_document`,
  `_analyze`, `_selected_backend`, `_measure`, `_failure_from_exception`).
- `models.py` — `BenchmarkReport` / `BenchmarkMetrics` / `BenchmarkFailure` /
  `BenchmarkSkip` / `ImportedCommitReason`.
- `provenance.py` — where the measured code came from: `package_version()`
  (the install-time label) and `resolve_imported_tree()` (the tree the run
  imported, with the reason it is unknown).
- `writers.py` — deterministic JSON/Markdown renderers.

## Local Contracts

- **Offline, local paths only.** The pinned corpus in `tests/downloads/`
  (Gutenberg/RFC/CommonMark/NIST + licensed P.863/ETSI PDFs) is READ, never
  fetched; missing/unreadable/unsupported files become `BenchmarkSkip`
  records — never an error, never a download.
- **The report states which code ran.** `package_version` is the install-time
  label; `imported_commit` is the tree the run imported (pc-95c). The two may
  disagree — an editable install can be behind the tree it imports — and
  neither is derived from the other. A commit that cannot be determined is
  `null` plus an `ImportedCommitReason`, never a guess and never a raise.
  A dirty tree is recorded as `resolved-dirty`: the commit alone would let a
  reader assume the code was exactly that commit.
- **No timestamps in reports** (they would break every diff); only stable
  values: sorted keys, results sorted by `(document, backend)`, skips sorted,
  floats rounded to 6 digits, LF newlines. Timing/memory are the measured
  data, not metadata.
- **Canonical analyzer rule** is reused from `parsecraft.cli.convert`
  (`MEDIA_TYPES` suffix map + `analysis_backend`: native first, then name
  order) — single source of truth with `convert --auto`; do not fork those
  heuristics here.
- **Eligibility** = `routing.rules.is_hard_eligible` + the document's media
  type; the judge only affects the `selected` flag (plan primary per
  document) — benchmarking itself forces no backend through the planner,
  because forcing would trip `plan_route._validate_order`'s intent-family
  rule by design.
- One backend instance at a time; instances dropped between analyze/convert
  (8 GB VRAM ceiling, same policy as `pipeline`).
- Peak memory = stdlib `tracemalloc` (Python-alloc proxy, no new deps).
- Failures stay typed: `BackendError` from create/convert →
  `dependency_missing` vs `backend_error` rows; reported `PassFailure`s are
  carried verbatim.

## Verification

`mise test` — `tests/benchmark/test_benchmark.py` (100% coverage gate; tests use stub
backends and `tmp_path` documents — fully offline/CPU), plus
`tests/benchmark/test_provenance.py` (the imported-commit resolver, against a
real git repository in `tmp_path`) and `tests/benchmark/test_report.py` (the
committed artifacts' schema and byte-for-byte pins).
