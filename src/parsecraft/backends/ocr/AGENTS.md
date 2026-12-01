# AGENTS.md — src/parsecraft/backends/ocr/

The OCR backend family: four heavyweight model backends behind `ocr-*` extras,
plus `ocr-tesseract`, the base-install backend that drives an OS binary
(ADR-0008).

## Purpose

Expose OCR as `DocumentBackend`s: a cheap, model-free `analyze()` and a
bound-checked `convert()` that maps recognized text into typed IR chunks — for
scanned pages and page images, which no native backend can read.

## Ownership

- `_common.py` — the shared machinery every OCR backend uses: the raster
  surface, `analyze_source`, `convert_pages` (all per-page bounds live here),
  `ensure_assets`, and the tokenizer/processor corrections VLM backends need.
  The `mineru` family imports the raster surface and the load/chat machinery
  from here too — one raster surface across families (2026-10-26).
- `_models.py` — the model inventory: names, pinned revisions, licences, file
  pins, and the capability records. No heavy imports; consumed by light
  factories and heavy impls alike.
- `ovis.py`, `tele.py`, `unlimited.py`, `qianfan.py` — light factories; the
  heavy work is in `_<name>_impl.py`.
- `tesseract.py` — the base-install backend AND its engine discovery. **There is
  no `_impl` split here, by design** (see the contracts).
- `_vendored/unlimited/` — upstream model code vendored for the unlimited
  backend.

## Local Contracts

- **One raster surface, one resolution.** `rasterize_page` / `count_pages` use
  the base `pypdfium2` engine and nothing else — PyMuPDF was removed under
  ruling B, so the AGPL `pymupdf` extra now gates only `pymupdf` extraction.
  Pages rasterize at `RASTER_DPI = 300` (Tesseract's documented minimum;
  accuracy falls off sharply below ~150), bounded by `MAX_RASTER_PIXELS =
  40_000_000`. Over the cap the scale is reduced **by area**, never by width, so
  the result lands exactly on the cap: A4–A2 raster at full 300 dpi, A1 at
  ~227 dpi, A0 at ~161 dpi — still above the ~150 floor. The cap emits **no
  diagnostic**: there is no convert-time per-page channel for a success-path
  fact, and it is a memory guard, not a routing decision.
  `tests/backends/test_ocr.py` pins the true rendered pixels of A4 against the
  **real** engine, so an engine swap cannot silently change the resolution.
- **The admission is per (backend, page), and it is measured.** `estimated_vram_gb`
  says how big the WEIGHTS are; it says nothing about what one rasterized page
  costs to push through the model — the number that decides whether a page
  fits (pc-da0: on an 8 GiB card, four of the five backends cannot finish one
  A4 page at the shipped resolution, and the router admitted all four because
  it compared weights against a card). `BackendCapabilities.raster_envelope`
  carries the missing half as MEASUREMENTS — the pages a backend converted and
  the pages it died on — and `convert_pages` refuses a page over that envelope
  with a typed `GPU_INSUFFICIENT` failure before the page is rasterized, so the
  planner routes it to a backend that can finish it. The envelope is never a
  curve: the cost crosses the models' own kernel boundaries (2.25× the pixels
  wanted 20× the allocation in the measured run), so the area between two
  measurements is refused rather than guessed. A backend with no envelope
  declared keeps today's behaviour, and a page nobody measured stays a page
  nobody measured.
- **Changing the resolution is gated on a MEASUREMENT, never on an argument.**
  The 300 dpi default is what four of the five OCR backends cannot finish on an
  8 GiB card (pc-da0), so lowering it is the obvious fix - and lowering it
  trades recognition accuracy for memory. The gate is the CER measurement
  (`scripts/ocr_cer.py`, `mise run ocr-cer`): each backend's output at a
  candidate dpi is scored against a hand-authored truth, and the candidate is
  accepted only if `CER(candidate) <= CER(shipped) + margin` for a backend
  that ran both. The truth lives in `tests/fixtures/truth/` and its rules are
  in that directory's README. The measurement needs the models and a GPU; it
  has not been run yet, so the resolution is UNCHANGED until it is.
- **`supported_formats` is a capability claim, never an aspiration.** Only list
  what conversion verified against the real runtime. That is why TIFF is in the
  shared surface (Tesseract reads it via Leptonica) but only `ocr-tesseract`
  declares `image/tiff`.
- **`ocr-tesseract` has no `_impl` split because there is nothing heavy to
  defer**: the engine is a binary, and discovery plus the subprocess call are
  stdlib. The module is light by construction, not by convention. It declares
  `gpu_requirement` NOT_NEEDED and `estimated_vram_gb` None, so it is eligible
  on a CPU-only host through the existing `is_hard_eligible` path — no new
  routing primitive.
- **Engine discovery is declaration-first, and the probe delegates to it.**
  `PARSECRAFT_TESSERACT` is honoured verbatim and never probed; then a bounded,
  non-recursive scan of `%ProgramFiles%`/`%ProgramFiles(x86)%`; then PATH.
  `environment/probe.py` calls `find_tesseract_cmd` through `ENGINE_DISCOVERY`
  instead of reimplementing the check, because tesseract's installer lets a user
  decline PATH registration — a PATH-only probe would report a working install
  as absent and drop the backend on exactly the hosts ADR-0008 targets.
  Eligibility and "the executable we actually run" must never disagree.
- **The engine binary is never fetched** (ADR-0008 decision 4, as amended):
  no upstream publishes a portable, hash-published release, so pulling would be
  unauditable. Absence is a `TesseractUnavailableError`, which derives from
  `DependencyUnavailableError` so the executor records `dependency_missing`
  rather than the misleading `backend_error`, and its message names the OS
  package per platform family.
- **System tessdata wins; the managed cache is the fallback.** `TESSDATA_PREFIX`
  first and alone, then a bounded packaging glob. "Complete" means complete
  **for the languages the backend invokes** (`eng`, `deu`) — requiring `equ`
  would defeat the purpose, since no OS package ships it.
- **The tessdata asset is deliberately NOT `capabilities.model_asset`.**
  `is_hard_eligible` drops any backend carrying a model_asset when
  `constraints.offline` holds, and offline DEFAULTS TRUE at the library level, so
  declaring it would strip the base OCR path from every embedder that had not
  explicitly declared online. The pins live on `TESSERACT_ASSET` and the fetch
  goes through `ensure_assets`, where an offline `AssetManager` refuses BEFORE
  any transfer (the pc-eoa pre-attempt pattern). Accepted cost: the CLI model
  catalogue is capabilities-driven, so this asset is absent from
  `parsecraft models list` and unaddressable by `models install/remove <name>`.
- **`equ` ships but is never selected automatically** (ADR-0008 decision 7).
  Page-type-dependent engine selection would be a new routing primitive for a
  bounded gain, and `equ` recognition is too weak to promise. Formula-critical
  documents belong with the heavyweight `ocr-*` extras.
- **The marker orchestration (text-layer first, the model only where it is
  needed) ships behind the family that can carry it, and a SECOND carrier needs
  a measurement first.** The effort dial with its weight-free text-layer-first
  tier belongs to the `mineru` family (see `../mineru/AGENTS.md`); this
  family's backends are single-model recognisers — a page in, text out — and
  their `analyze()` reports every page as needing OCR (`has_native_text=False`,
  the planner's prior), so a page that HAS a text layer is served by a native
  reader before an OCR backend is ever asked. A second carrier of the same
  orchestration (an effort tier behind `ocr-surya`) would
  need three things this project does not have yet: (a) a benchmark that
  compares the tier's output with the model's on the same pages — the OCR
  family's own CER harness (`scripts/ocr_cer.py`, `mise run ocr-cer`) needs the
  models and a GPU and has not been run, so even the resolution gate is
  unmeasured; (b) the separate layout checkpoints pinned before any layout path
  may use them; and (c) a live run of the engine's real output, because the
  surya page prompt's `data-label`/`data-bbox` spans are phase-2 orchestration
  material that is NOT parsed today (the adapter carries the model's HTML as
  the page's text) — a mapping written against the prompt contract alone would
  be a claim about the ENGINE, and an unproven claim is exactly what the
  capability-claims epic (pc-f7f) exists to prevent.
- Per-page generation budget and tokenizer-kwargs contracts are unchanged and
  live in the parent (`../AGENTS.md`); read them there rather than restating
  them here.

## Verification

`mise all` — green, 100% coverage. The family's own suites are
`tests/backends/test_ocr.py` (the VLM adapters and the shared raster surface;
the heavy imports are stub modules in `sys.modules`) and
`tests/backends/test_tesseract.py` (discovery, engine invocation, tessdata
resolution — the engine is never actually executed).

Engine discovery is tested against a **synthetic host** (a temporary tree plus
the environment variables that point at it): each platform reaches only one
branch, so neither can be asserted by running on the other (memory #1127).
