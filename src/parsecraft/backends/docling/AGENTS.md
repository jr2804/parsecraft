# AGENTS.md — src/parsecraft/backends/docling/

Docling backend family: MIT, CPU, layout-aware parsing behind the optional
`docling` extra (engine: docling.rs via the `docling-rs` PyPI package, MIT;
upstream labels the Python bindings experimental).

## Purpose

Expose docling.rs (2.86.x and later) as a `DocumentBackend`: cheap structural `analyze()`
plus a bound-checked `convert()` that maps docling items to typed IR chunks.
`result.document` is a genuine docling-core `DoclingDocument`, so the item
mapping is engine-independent.

## Ownership

- `docling.py` — light factory (`DoclingFactory`), `DOCLING_FORMATS`,
  `DESCRIPTOR`, `DOCLING_BACKEND_VERSION`. Imports no docling code.
- `host.py` — the host check for the engine's import (a child process; see
  the contract below). Imports no docling code.
- `_impl.py` — heavy implementation (`DoclingBackend`, `create`); the only
  module that imports `docling_rs`, `docling_core`, and `pypdfium2`.
- `__init__.py` — package docstring only (entry point lives in `docling.py`).

## Local Contracts

- **Structured table rows** (pc-4u7.40): TABLE chunks carry `rows` built from
  `TableItem.data.grid` (`list[list[TableCell]]` → cell texts), while
  `content` remains the Markdown export — both derive from the same table,
  and tests pin cell agreement. Non-table items carry `rows=None`.
- Entry point: `parsecraft.backends.docling.docling:factory`; heavy imports
  load through `importlib.import_module` at instantiation, never inline
  (`pyreorder` would hoist an inline import to module level and break the
  offline-import gate).
- **The engine's import is checked in a CHILD process** (pc-uvd): the
  `docling-rs` wheels carry AVX2 instructions, and on a pre-AVX2 x86-64 host
  importing the engine terminates the process with SIGILL — an uncatchable
  signal, so nothing in-process can see it coming and the whole CLI died with
  exit 132 (measured 2026-11-06 on a Celeron J6413). `host.ensure_engine_importable()`
  imports the engine in a CHILD and reads its exit status; a SIGILL becomes
  `UnsupportedHostError`, which the executor turns into a typed pass failure
  the planner can route away from. The child imports exactly what the parent
  is about to import, so a child that survives is a promise the parent's own
  import keeps — a cheaper approximation of the import would not. The verdict
  is cached for the process (one child per process), an engine that is NOT
  installed is never probed (the parent's own import reports that better),
  and a probe that cannot run is never a verdict.
  The MECHANISM and the MAPPING are covered apart, and the split is the
  platform's doing: a real child dying of a real SIGILL is POSIX-only (Windows
  has no SIGILL — no child can die of one), so the mechanism is proven there,
  while the mapping — the status the probe reads becoming the typed error — is
  covered on every platform. Without that split the Windows cells lose two
  lines of `host.py` and the 100 % gate turns red there (measured 2026-12-02:
  `host.py` 94 %, total 99.98 %, `ci` red, and the release gated on it stayed
  uncut).
- **No LibreOffice discovery** (removed pc-wl3.4, 2026-10-31): docling.rs
  parses office formats natively in Rust and ignores
  `DOCLING_LIBREOFFICE_CMD` (verified — a real DOCX converts with the
  variable pointing at garbage), so no declared format needs LibreOffice
  and `create()` configures nothing.
- **Constructor options are honoured (pc-fwn).** `BackendConfig.options`
  reaches the engine through `DOCLING_OPTION_KEYS`, a curated subset of the
  `DocumentConverter` keywords — not the ~80-key surface, so upstream additions
  do not silently become our API (liteparse's rule). Unknown keys RAISE: a
  dropped option looks like success, and an operator debugging a memory problem
  would be reading a config that never arrived. Booleans coerce through
  `backends.options.coerce_option_value` and are type-checked; `create()`
  validates eagerly, so a bad value fails before a conversion starts.
- **The option table is the DECLARATION** (pc-23b): `DOCLING_OPTION_KEYS`
  lives in the LIGHT module (`docling.py`), so the registry can check a
  caller's keys against it without importing the engine, and its keys are the
  accepted set the adapter forwards — one owner, no drift. Docling is no
  longer the only backend that rejects an unknown key: every backend does.
- **`offline` is injected into every backend's option map** by
  `pipeline/executor.py` and is NOT a `DocumentConverter` keyword — forwarding
  the map wholesale dies with `TypeError: … unexpected keyword argument
  'offline'` (verified against docling-rs 2.55.4). `_INJECTED_OPTION_KEYS`
  accepts and drops it; the structural fix (a typed field on `BackendConfig`)
  is a separate, wider change.
- **One converter per option set, not per process.** `_CONVERTERS` is keyed by
  the resolved options: docling.rs loads its pipelines inside the converter, so
  a shared instance would serve the second caller the first caller's switches.
- **`do_ocr=false` empties scanned pages silently in the engine** (no warning at
  all — verified), so the adapter supplies `docling-ocr-disabled` for exactly
  the pages it emptied. Distinct from `docling-ocr-unavailable` (models
  missing): the fix is a different one. The executor's
  `degraded-empty-output` skips a page that already carries diagnostics, so the
  specific fact wins and the two never double-speak.
- `supported_formats` lists only inputs **conversion-verified** against the
  real library (PDF/HTML/DOCX: re-verified 2026-10-31 against docling.rs
  2.55.4 through this backend — PDF with models installed, page_range
  honored exactly).
  Legacy Word 97-2003 binary (`.doc`, `application/msword`) joined them
  2026-11-06 on the same evidence — two real OLE2 Word files (an English
  Word 95 document and a Chinese-language one with a heading, a numbered list
  and a table) read natively by docling.rs 2.65.1 with no LibreOffice and no
  models, and through this backend's own CLI path they land as one page with
  4 and 8 typed blocks (paragraph, list, table).
  Markdown and plain text were verified the same way but are withdrawn
  (2026-10-30): both reach docling's marko table matcher, which spins without
  timeout on pipe-heavy content, so they route to ``native-markdown`` /
  ``native-text`` instead — enforced twice: the tuple no longer lists them
  (eligibility-level routing away) and ``convert()`` refuses them with a typed
  ``BACKEND_ERROR`` naming the redirect target (defense-in-depth for direct
  registry use). The legacy binary trio's other two members (`.ppt` /
  `.xls`) joined the claim 2026-12-01 on real files (docling.rs 2.89.1,
  no LibreOffice and no models): a real legacy deck lands as one page with a
  heading and a paragraph (24 chars) and two real legacy spreadsheets as one
  page each with a table — a four-row Chinese province table with a header row
  and three data rows, and a two-table workbook — read natively in Rust and
  mapped to typed TABLE chunks with their Markdown rows, **through this
  backend's own CLI path** (`parsecraft convert --backend docling …`, the
  trace naming `docling`): that is the bar the capability-claims epic
  (pc-f7f) sets — the measurement goes through the public path a consumer
  uses, not only the engine's own API.
  **The measurement ran under CPU emulation** (this host's CPU has no AVX2,
  so the wheel's own instructions are emulated — the engine, the wheel and
  the parse path are the real ones, only the instruction set is not). The
  files were cross-read through the `word` backend's independent OLE2 parser:
  for the deck and the province spreadsheet the two parsers carry the same
  content (the deck's title and header/footer; the table's header row and
  three data rows), which is what makes the claim a fact about the FORMAT.
  One further fixture — a deck the engine reads as empty while the
  independent parser finds 14 characters — is a fixture property, and the
  format's preferred reader (`word`) serves that document either way. The
  library's other registered inputs (pptx, xlsx, odt, ods, odp, rtf,
  images) stay undeclared until a conversion proves them — mirror LiteParse's
  contract.
- `analyze()` is cheap and model-free: PDF page count and text length come
  from `pypdfium2` (a base dependency, ADR-0008), text formats are measured
  directly. It never loads layout models and never downloads.
- `convert()` runs one `DocumentConverter` pass, passes `page_range` only for
  PDF (`convert(page_range=...)`), maps items per page (`TableItem` →
  `export_to_markdown`, `TextItem` labels → `ChunkKind`; titles and section
  headers carry `metadata["heading_level"]` with the author's own level —
  title `"1"`, sections `item.level` verbatim clamped to 6, never the tree
  depth from `iterate_items()`), and returns every
  requested page — empty `PageResult`s included — so the executor's exact
  page-number check holds (`page_range=(1, 1)` yields page 1 only, verified
  against the real package).
- **Figure surface (pc-sc9, live-verified 2026-11-03).** Cropped
  `PictureItem`s (an `image` with a `data:` URI — present by default,
  gone under `keep_picture_images=false`) become one `ExtractedAsset`
  plus one `FIGURE` chunk linked by `metadata["asset_id"]` — the same
  shape `mineru` emits. The asset URI is the engine's crop `data:` URI
  verbatim; `sha256` hashes the DECODED payload bytes; the bbox comes
  from the item's provenance flipped out of docling's BOTTOMLEFT (y-up)
  frame using page heights pypdfium2 reads separately (the engine
  exposes no page sizes; a pypdfium2 failure — e.g. a PDF docling
  repaired — degrades to `bbox=None`, never a dropped asset).
  Uncropped/unusable pictures are skipped entirely (no dangling chunk);
  a document without figures is unchanged. A figure chunk counts as a
  block, so a figure-bearing page does NOT trigger the empty-page
  diagnostics below — those claim the page "came back empty", which a
  page with a figure did not (assets alone never mute them).
- **Missing models** map to a typed `BACKEND_ERROR` naming
  `docling_rs.download_models()` (matched on the `model not found at`
  substring of the real `ConversionError`, verified with an empty model
  cache). Models are never downloaded implicitly (about 1.4 GB measured
  into the docling.rs model cache, not the ~700 MB upstream claims).
  **This covers the LAYOUT models only.** A cache with the layout models but
  without the OCR ones does not raise at all: docling-rs continues without
  OCR and returns pages with zero blocks (pc-04u, verified 2026-10-31 by
  deleting only `ocr_*` from a full cache — a text PDF through the same cache
  is unaffected, so the two paths differ and only one is typed). The adapter
  surfaces that degradation as a `WARNING` page diagnostic
  `docling-ocr-unavailable` naming `docling_rs.download_models()` on every
  page the degradation emptied (zero-block pages only; healthy pages stay
  clean, a text PDF through the same cache carries no warning).
- **The OCR-models-absent fact comes from the ENGINE (pc-b4w), and the engine
  says it.** docling-rs >= 2.86.14 (the extra's floor since 2026-12-02,
  pc-7bs) states it on the conversion result: `ocr_status` is `"available"`,
  `"unavailable"` (the models could not be loaded) or `None` (nothing asked
  for OCR), and `ocr_unavailable_reason` carries the load error behind an
  `"unavailable"`. The adapter reads THAT, and the diagnostic repeats the
  engine's own words. **Nothing in the engine's output is matched for this
  fact any more**: the `_OCR_UNAVAILABLE_FRAGMENT` fallback — the
  "OCR model unavailable" warning the engine used to print, kept while an
  engine without the typed fact was still installable — died with the floor
  that follows the typed fact's publication. The floor is the lowest
  PUBLISHED version carrying the fact: the upstream tag is 2.86.3, but PyPI's
  2.86 line starts at 2.86.14, and a floor naming a version nobody can
  install is a promise the index cannot keep. The fd-2 capture STAYS, for a
  different job: `convert()` still captures fd 2 around the single blocking
  pass (`dup2` to a temp file under a process-global lock, replayed verbatim
  afterwards) so the engine's own warnings reach the operator's stderr — the
  capture observes them, it never swallows them.
  The typed fact wins over a matching warning: the engine says the models
  were there, so the adapter believes the engine. An UNRECOGNISED status is
  never read as "the models were there": the engine's status type is open
  upstream (it is `#[non_exhaustive]`), so a status the adapter does not know
  produces `docling-ocr-status-unknown` on the emptied pages, naming the
  status. It claims neither "the models were missing" (which may be false)
  nor nothing (which is silent). The signal is a page diagnostic, deliberately
  **not** a second `quality` entry: the router's `degraded-blank-page`
  already fires from page-signal classification on both empty and OCR'd
  outcomes, so a second global entry could double-report one page. Live
  verification: `tests/backends/test_docling_live.py` (opt-in
  `--run-live-docling`, every conversion in its own child process —
  docling-rs shares loaded models between live processes, measured). The
  whole tier needs a host the engine can import on (its wheels carry AVX2 —
  see the import contract above).
- Bounds are honored between items: cancellation, `timeout_s` (checked after
  the single blocking pass), and `max_output_chars`. Failures stay typed
  (`CANCELLED`, `TIMEOUT`, `BUDGET_EXCEEDED`, `BACKEND_ERROR`), never raw.
- Rule 10: the `docling` extra must resolve jointly with every other extra —
  no `[tool.uv] conflicts`, no exception pins (`docling-rs>=2.86.14` needs
  only `docling-core>=2.0` + `pydantic>=2.6,<3`; re-verify by dry-run
  resolution if its pins move).

## Verification

`mise test` — `tests/backends/test_docling.py` (offline; the heavy
`docling_rs` / `docling_core` / `pypdfium2` imports are stubs in
`sys.modules`). Live smoke: `uv run --isolated --extra docling
parsecraft convert FIXTURE` in a throwaway environment — dependencies are never
installed with `uv pip install`, the project routes dependency changes through
`uv add` (root rule), and `--isolated --extra` is the idiom for exercising a
real conversion. The figure surface (pc-sc9) is additionally covered by the
opt-in live tier: `pytest tests/backends/test_docling_live.py
--run-live-docling` runs the real engine on a synthesized chart page (figure
asset + linked chunk) and a text-only page (no figure surface), skipping
gracefully without the model cache.

The figure surface answers the SHARED knob: `extract_images` is the
project's name for "produce the picture assets" — the same key `word`,
`liteparse`, `pandoc` and `mineru` accept. OFF means the cropped pictures do
not become `ExtractedAsset`s, and the page says so with the
`images-not-extracted` warning. The key is the adapter's, not the engine's:
`docling_rs`'s converter has no such keyword, so the adapter consumes it.

On-demand measurement (never part of `mise test`/CI, resumable):
`mise run bench-docling` / `scripts/bench_docling.py`; results live in
`docs/benchmarks/` (`benchmark-docling-vs-native.json`).
