# AGENTS.md — src/parsecraft/ir/

Canonical intermediate representation (IR) and Markdown projection.

## Purpose

Single source of truth for structured document data. Every backend converges
into these types; all outputs (Markdown, HTML, JSON, consumer trees) render
from them.

## Ownership

- `models.py` — the IR schema (enums, value objects, chunks, pages, document,
  trace/failure records). `SCHEMA_VERSION` lives here.
- `markdown.py` — deterministic projection (`to_markdown`,
  `render_page`, `render_block`).
- `signals.py` — the ONE owner of what an analysis signal means: the two
  builders every analyzer uses (`measured_signal` for one that HAS the
  page's text, `proxy_signal` for one that cannot count it cheaply and
  reports the source's byte length instead).
- `assets.py` — the asset surface: materializing the IR's assets as files
  (`materialize_assets`, `is_inline`), dropping them (`drop_assets`), and the
  closed delivery set (`AssetMode`: `inline` / `files` / `none`). It also owns
  the `images-not-extracted` diagnostic code, which the backends re-export.
- `__init__.py` — curated re-exports (keep `__all__` sorted, `RUF022`).

## Local Contracts

- Markdown is a projection, never a source of truth — do not add parsing of
  rendered output back into IR types.
- `StructuredChunk.rows` is **consumer data, not projection input**:
  `to_markdown` always renders from `content`, rows or not (same content ⇒
  byte-identical Markdown, pinned by `test_markdown_projection_ignores_rows_entirely`).
  Rows validate only on `kind == table`. Producers that generate both derive
  rows and content from one source and pin their agreement in tests.
- No silent data loss: `to_markdown` must emit every block of every page,
  **including nested `children`** (pinned by
  `test_no_silent_drops_every_content_appears` and
  `test_no_silent_drops_nested_children`).
- Value objects (`BBox`, `SourceSpan`, `PageRange`, `PassFailure`, …) are
  frozen and validate in their `model_validator`s; failures raise
  `ValidationError` — never soft-return.
- `PassFailure` is a typed record, never a string (ADR-0001 §7);
  `TraceEntry` couples `status=failed` ↔ `failure` bijectively.
- `DocumentResult` enforces unique ascending pages, `page_count` consistency,
  and globally unique chunk ids (including nested children).
- `DocumentResult.diagnostics` holds the document-level observations (the ones
  belonging to no single page); page-level diagnostics live on the page. The
  Markdown projection carries neither — the CLI echoes the ones a reader needs
  on stderr.
- `PageResult.backend` names the backend whose output the page carries (the
  winning pass of its page group, pc-5nn) — a per-page provenance fact the
  trace cannot carry once multi-pass routing serves different pages from
  different backends. It is `None` when no pass produced the page.
- Projection must stay deterministic and dependency-free: same
  `DocumentResult` → byte-identical Markdown.
- **A bbox carries its FRAME, and the frame is stated here**: points
  (1/72 inch) with a TOP-LEFT origin — the raster frame every backend
  converts into (`docling` flips its BOTTOMLEFT provenance into it,
  `liteparse`'s viewport rect and `mineru`'s page points already are it).
  A backend with no geometry emits no bbox: the OCR family rasterizes and
  reads, and the office backends read a document's structure, not its page.
- **`DetectedRegion` is RESERVED**: the layout signal a backend that
  DETECTS regions would carry. No shipped backend emits one — every
  backend maps what it detects straight onto typed chunks — so the field is
  empty in every result today, and a consumer that finds it empty is not
  broken by it.
- **A signal is built by ONE of two builders** (`ir.signals`), so a reader
  does not have to know which analyzer produced a number to know what it
  says: `measured_signal` for an analyzer that HAS the page's text
  (`text_chars` = its characters), `proxy_signal` for one that cannot count
  the text cheaply — a container format — and reports the source's byte
  length instead. The proxy OVER-estimates (UTF-8 bytes >= characters),
  which is the safe direction: it keeps a text-bearing document on the
  native route instead of escalating it to OCR. It cannot escalate anything
  either, because no OCR backend claims the formats whose analyzers use it.
- **A LIST chunk is ONE list item, and it says what it is in its metadata.**
  The convention every backend follows: `list_type` (`bullet` or `ordered`),
  `item_index` (the item's ordinal within its list) and `level` (the nesting
  depth, 0 = top). The projection renders the marker from them — a dash for a
  bullet, the ordinal for an ordered item, indented by the level — so the
  list's structure survives the projection. A LIST chunk WITHOUT
  `list_type` renders as its own content: a backend that cannot tell a bullet
  from a numbered list must not invent one (`docling` and `mineru` cannot;
  `word`, `native-markdown` and `native-html` can). One chunk is one item
  everywhere (pc-3vo): a backend that merges the items into one blob loses
  the item boundaries a consumer cannot recover.
- **A figure renders as an image link when its asset is a FILE, and as its
  own text when the asset is INLINED.** A `data:` URI is not inlined into
  the Markdown — megabytes of base64 help nobody — so the figure shows its
  alt text; an asset written to disk (`ir.assets.materialize_assets`, the
  CLI's `--assets-dir`) renders `![alt](path)`, which is the only way the
  picture itself reaches a Markdown reader. The rule reads the page's
  assets, so it needs no extra argument from the caller.
- **Writing files is not the projection's job.** `materialize_assets`
  returns a NEW document whose assets point at the files; the projection
  then renders from that document like any other. The projection never
  touches the filesystem, so it stays deterministic and dependency-free.
- **Dropping the assets takes their FIGURES with them.** `drop_assets`
  removes the assets AND the figure chunks that named them (a figure chunk
  whose `asset_id` points at nothing would DANGLE, which is worse than no
  figure), and the pages that held pictures carry the
  `images-not-extracted` warning. It is the SAFETY NET under the shared
  `extract_images` knob: a backend that honours it never produces the
  assets, and one that does not still cannot leak them into the result.

## Verification

`mise test` — `tests/ir/test_ir.py`, `tests/ir/test_markdown_projection.py`,
`tests/ir/test_assets.py`, `tests/ir/test_signals.py`,
`tests/typing_consumer.py` (ty-checked).
