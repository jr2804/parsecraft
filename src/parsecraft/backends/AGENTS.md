# AGENTS.md — src/parsecraft/backends/

Backend protocol, descriptors, and registry — the extension surface.

## Purpose

Define what a backend is (`DocumentBackend`), how it is instantiated
(`BackendFactory`), and how implementations are discovered (explicit
registration + Python entry points) without editing this package.

## Ownership

- `protocol.py` — public protocol + request/result/descriptor models.
- `registry.py` — `BackendRegistry`, `default_registry`,
  `ENTRY_POINT_GROUP`, the `suffixes()`/`suffixes_for()` projection, and
  `declared_engines()` (the engine vocabulary, one owner).
- `errors.py` — `BackendError` hierarchy incl. recorded `BackendLoadError`,
  `DependencyUnavailableError` (the extra is not installed),
  `UnsupportedDependencyVersionError` (installed, wrong range) and
  `UnsupportedHostError` (installed, this host cannot run it — a wheel built
  for a CPU feature the machine lacks; its message must not claim the extra
  is missing, because that would send an operator to install what they
  already have).
- `__init__.py` — curated re-exports (keep `__all__` sorted).

## Local Contracts

- Frozen entry-point group: `parsecraft.backends`
  (`ENTRY_POINT_GROUP` is the single definition — ADR-0001 §1).
- `supported_formats` is a **capability** statement in **MIME media types** (one
  vocabulary across every backend family), never a file-discovery list — the
  lossy extension→MIME mapping belongs to `pipeline.MEDIA_TYPES`, which stays
  the single source. `registry.suffixes()`/`suffixes_for()` (pc-53p) are the
  public PROJECTION of that table joined with the descriptors; they are never a
  second table, and their `pipeline`/`environment` imports are function-local
  because both packages import `parsecraft.backends`.
- **A capability claim is MEASURED before it ships, through the public path,
  and the numbers and the date go into the row that makes the claim.** Every
  capability the project declares — a format, an activation, a port — is a
  statement about the world, and a statement without evidence is the failure
  shape the option declaration (pc-23b) and the dropped-backend record (pc-mv0)
  already prevent one layer down. The measurement goes through the path a
  CONSUMER uses (`parsecraft convert --backend …`, the CLI entry point), not
  only the engine's own API: an adapter's own `convert()` is the backend's
  path, the CLI's is the consumer's. Three outcomes are legitimate and each is
  a result:
  **DECLARED** — measured, with the numbers and the date in the row that makes
  the claim (the `docling` legacy-office claim reads "a deck lands as one page
  with a heading and a paragraph, two spreadsheets as one page each with a
  table", 2026-12-01, docling.rs 2.89.1, measured through the backend's own
  CLI path);
  **DEFERRED** — the measurement needs a host this one is not (the `mineru`
  activation's conversion half: the checkpoint and a GPU — the row says so and
  the backend's DOX carries the commands to run it elsewhere);
  **DECLINED** — the capability is not claimed at all (the marker-orchestration
  port: the effort dial with its text-layer-first tier already ships behind the
  `mineru` family, so a second carrier is not started, and the bar it must
  clear is in `ocr/AGENTS.md`).
  What is NOT legitimate is closing a claim by assertion.
- **A format may be claimed as a last resort** (`capabilities.last_resort_formats`,
  pc-8be): the backend can read the format, but what it produces for it is a
  projection of the real thing, so the format has a proper owner. The claim is
  a statement about the OUTPUT, never about the host — it excludes nothing.
  Routing reads it per format (`routing.rules.format_is_last_resort`): the
  claim never lets the backend lead while another candidate covers the same
  format, and it does not stop the caller's explicit choice. The per-format
  twin of `capabilities.format_engines` (an engine NEED) and of
  `required_engine` (an engine need for every format).
- **A format may have a PREFERRED reader** (`routing.rules.PREFERRED_BACKENDS_BY_FORMAT`):
  the backend that reads the format natively — in process, with no system
  binary and no model weights — leads the chain for it while it is installed.
  This is a POLICY of this project (like the intent table), not a claim a
  backend makes about itself, and it is a RANKING fact: the backend is dropped
  when its extra is absent, and the caller's explicit choice (`--backend X`)
  still wins. The per-format twin of `PREFERRED_BACKENDS` (an intent's
  preferred reader).
- **The ENGINE VOCABULARY has one owner** (`registry.declared_engines`): the
  backend-level `required_engine` and every format-scoped `format_engines`
  value, unioned and DERIVED from the descriptors — never hand-listed. The
  configuration validator accepts exactly this set, the host probe looks for
  exactly this set, and the routing rules compare against it. They cannot
  drift apart, and a name the rules REQUIRE is a name the configuration
  ACCEPTS (upstream issue #11: the validator read the backend level only, so
  it refused the format-scoped engine — LibreOffice — that the rules compared
  against, and a consumer forwarding the probed engine set got a `ConfigError`
  on every parse).
- Discovery is lazy and never raises: at most one metadata scan per registry
  instance; a broken plugin is recorded in `registry.load_errors`, and
  callers (CLI) MUST surface those — silent omission is a bug.
- **Locking (pc-4u7.32):** registry state (registration, discovery,
  `load_errors`) is guarded by an internal re-entrant lock; discovery is
  single-flight (a concurrent first user waits instead of re-scanning). The
  lock is NEVER held across `factory(config)` or `convert()` — heavy model
  loads and all backend work run outside it, so lookups never stall behind
  a load. Instances are caller-owned: `create()` never memoizes and never
  shares, so residency/VRAM admission stays with the caller — the pipeline
  executor swaps one instance at a time within the 8 GB VRAM ceiling, and a
  concurrent caller must budget for every instance it holds itself (no
  registry-side admission control until Phase 7 GPU).
- Explicit `register()` beats an entry point of the same name (shadowed entry
  point is never loaded).
- Entry-point modules stay light. A backend with heavy or optional dependencies
  keeps them in a **separate implementation module** imported only at
  instantiation via `importlib.import_module(...)` — never an inline `import`,
  which `pyreorder` (`hoist_inline_imports`) hoists to module level and breaks.
  Dependency-free backends may import their implementation at module top level.
- Built-in backends live under `backends/<family>/<name>.py` with a light
  `factory` object (descriptor + `__call__`) declared in `pyproject.toml` under
  `[project.entry-points."parsecraft.backends"]`. Each optional dependency gets
  its own extra.
- `BackendDescriptor` is pure data (no factory field); the registry binds
  descriptor↔factory internally.
- **Every backend declares the option keys it accepts** (pc-23b):
  `capabilities.accepted_options` is the declaration, and
  `BackendRegistry.create` checks a caller's keys against it BEFORE the factory
  runs — an option the backend does not know is a `BackendError` naming the key
  and the accepted set, never a silent no-op. The CLI reports the same
  sentence as a usage error (exit `2`) before it reads the document, so the
  message has one wording in both places
  (`backends.options.unknown_option_message`).
  `accepted_options=None` means the backend declares no surface and stays
  PERMISSIVE — the mode a third-party backend keeps working in until it
  declares its own keys; `()` declares that it accepts none. Every built-in
  backend declares (pinned by `tests/backends/test_backend_options.py`).
  The pipeline's `offline` key is injected into every backend's map, so it is
  accepted everywhere and is not a caller option.
- **A shared option name is a SHARED CONTRACT, not a coincidence.** A concept
  several backends implement has ONE name, owned by `backends.options`:
  `extract_images` (the figure surface) is the spelling every backend with a
  figure surface accepts — `word`, `liteparse`, `pandoc`, `docling` and
  `mineru` — whatever the engine behind it calls its own switch. The backend
  reads it through `options.extract_images_enabled`, the one reader. A
  backend whose own surface differs (`docling`'s crops, `mineru`'s recognized
  figures) still answers the shared question, and the engine's own keyword
  never leaks into the caller-facing surface: the adapter keeps
  `extract_images` for itself.
  The CLI's `--assets-mode none` is the document-level spelling of the same
  switch: it turns the figure surface off for every backend that honours the
  knob AND drops the assets at the IR level, so a backend that does not
  implement the knob still cannot leak its pictures.
- **A shared CONVENTION is a contract every backend answers as far as it
  can, and says where it stops.** The LIST convention (`list_type`,
  `item_index`, `level` — see `ir/AGENTS.md`) is answered by `word`,
  `native-markdown`, `native-html` and `docling` (whose model carries
  `enumerated` and `marker`). A backend whose model cannot tell a bullet
  from a number (`mineru`: its layout vocabulary has ONE list type) leaves
  the keys out and says so in its own DOX — a chunk without `list_type`
  renders as its own text, which is what "unknown" looks like. Inventing a
  marker is worse than admitting the gap.
- `ConversionRequest` carries all bounds (page range, timeout, cancellation,
  output/context budgets) — backends must honor them or return a typed
  `PassFailure`.
- **Per-page generation budget is pinned, never inherited from the pipeline**
  (pc-c8t): both transcribers pass
  `_common.DEFAULT_PAGE_MAX_NEW_TOKENS` when the request names no
  `max_context_tokens`, because the transformers pipeline's own default is an
  undocumented implementation detail and 256 of them truncates a dense page.
  One number for both runtimes so a page cannot get a different budget per
  runtime.
- **OCR page rasterization is one shared surface at a declared resolution.**
  `backends/ocr/_common.rasterize_page` / `count_pages` use the base `pypdfium2`
  engine (ADR-0008 d10) — the only raster engine, since ruling B removed the
  PyMuPDF fallback. Resolution, the pixel cap and the engine-discovery contracts
  are owned by `ocr/AGENTS.md`; read them there.
- **Tokenizer/processor loads of VLM backends go through
  `backends/ocr/_common.tokenizer_load_kwargs()`** (pc-scr): it carries the
  corrections every tokenizer needs, currently `fix_mistral_regex=True` — several
  VLM repos ship a broken Mistral-family pre-tokenizer regex and transformers
  warns that tokenization is wrong until the flag is passed. A load site that
  builds its own kwargs dict silently tokenizes differently from its siblings.
  No runtime fallback is added anywhere: the kwarg is guaranteed by the
  declared `TRANSFORMERS_RANGE` (see `TOKENIZER_FIX_KWARGS` in `_common.py`
  for the canonical statement).
  Corollary verified against transformers 5.18: `pipeline()` resolves the
  processor with only its hub/model kwargs, so the flag CANNOT be passed through
  `pipeline(...)`; a backend that needs it loads the processor itself and hands
  the pipeline the instance.

## Work Guidance

Third-party example: `examples/third_party_backend/` (standalone
distribution, entry point declared in its own `pyproject.toml`).

## Verification

`mise test` — `tests/backends/test_registry.py`,
`tests/test_example_backend.py`, `tests/test_offline_import.py`.

## Child DOX Index

- `native/AGENTS.md` — in-package native family (no optional extra)
- `docling/AGENTS.md` — `docling` extra: light/heavy split, structured table rows
- `word/AGENTS.md` — `word` extra: the light office-native path (no system
  binary, no models); one page per document section
- `trafilatura/AGENTS.md` — `web` extra: asset-free readability extraction, typed Markdown projection
- `pandoc/AGENTS.md` — engine-gated: system binary, single logical page
- `pdf_inspector/AGENTS.md` — core dependency: PDF-only, page-index mapping
- `mineru/AGENTS.md` — `mineru` extra: conditional-licence opt-in, VLM parsing, spawn guard
- `ocr/AGENTS.md` — OCR family: shared raster surface + resolution, the base-install
  `ocr-tesseract` engine backend, engine discovery and tessdata

The `liteparse` family stays under this parent's contract.
