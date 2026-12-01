---
title: Intermediate representation
---

## Shape

```mermaid
erDiagram
    DocumentResult ||--|| DocumentMetadata : describes
    DocumentResult ||--o{ PageResult : contains
    DocumentResult ||--o{ CrossPageRelation : relates
    DocumentResult ||--o{ TraceEntry : records
    DocumentResult ||--o{ QualitySignal : scores
    PageResult ||--o{ StructuredChunk : blocks
    PageResult ||--o{ DetectedRegion : regions
    PageResult ||--o{ ExtractedAsset : assets
    PageResult ||--o{ Diagnostic : diagnostics
    StructuredChunk ||--o{ StructuredChunk : children
    StructuredChunk ||--o{ ChunkRelation : relations
    TraceEntry ||--o| PassFailure : failure
```

`SCHEMA_VERSION` lives in `parsecraft.ir.models` and is `"1"`. Bump it on
breaking schema changes.

## Core types

| Type | Role |
| ---- | ---- |
| `DocumentResult` | Root of the IR: metadata, pages, relations, trace, quality, document-level diagnostics |
| `DocumentMetadata` | Source URI, `sha256` source hash, format, page count, versions, timestamp |
| `PageResult` | One page: blocks in reading order, detected regions, assets, diagnostics, and the `backend` whose output it carries |
| `StructuredChunk` | One typed content unit: `kind`, `content`, `page_number`, `reading_order`, `metadata` |
| `DetectedRegion` | A layout region (text, table, formula, figure, header, footer) — **reserved**: no shipped backend emits one yet |
| `ExtractedAsset` | An extracted image, LaTeX source, CSV, or other asset with optional `sha256`. Its `bbox` is in the IR's frame: **points (1/72 inch), top-left origin** |
| `Diagnostic` | A recorded, non-fatal observation with a `level` and `code` |
| `PassFailure` | Typed failure record: code, pass kind, page range, backend, budget, elapsed, detail |
| `TraceEntry` | One recorded pass: kind, backend, status, page range, elapsed, settings, failure |

`DocumentResult.diagnostics` holds the document-level observations — the ones
that belong to no single page, such as a candidate the plan dropped for a
missing extra. Page-level diagnostics live on the page.

`PageResult.backend` names the backend whose output the page carries — the
winning pass of its page group. It answers a per-page question the trace
cannot: with multi-pass routing, different pages of one document can come from
different backends, so the trace alone does not say which one produced a given
page. It is `null` when no pass produced the page (every candidate failed) or
when the page was built outside the pipeline.

## Value objects

`BBox`, `SourceSpan`, `QualitySignal`, `ChunkRelation`, `PageRange`, and
`PassFailure` are frozen pydantic models. Each validates in a `model_validator`
and raises `ValidationError` on violation — none soft-returns or clamps.

## Enums

| Enum | Values |
| ---- | ------ |
| `ChunkKind` | `heading`, `paragraph`, `list`, `table`, `formula`, `code`, `figure`, `caption`, `header`, `footer`, `quote`, `unknown` |
| `PassKind` | `native`, `visual`, `repair`, `verify` |
| `PassStatus` | `ok`, `failed`, `skipped`, `cancelled` |
| `FailureCode` | `timeout`, `budget_exceeded`, `dependency_missing`, `gpu_insufficient`, `model_unavailable`, `cancelled`, `backend_error`, `invalid_input` |
| `RegionKind` | `text`, `table`, `formula`, `figure`, `header`, `footer` |
| `RelationKind` | `continuation`, `caption_of`, `cross_reference` |
| `DiagnosticLevel` | `info`, `warning`, `error` |
| `AssetKind` | `image`, `latex`, `csv`, `other` |

## Invariants

The model validators enforce these on construction:

| Type | Invariant |
| ---- | --------- |
| `BBox` | `x1 >= x0` and `y1 >= y0` |
| `SourceSpan` | `end >= start` |
| `PageRange` | `end >= start`, both `>= 1` |
| `PageResult` | Blocks are in ascending `reading_order`; every block's `page_number` matches the page |
| `TraceEntry` | `status == failed` if and only if `failure` is set |
| `DocumentResult` | Pages are unique and ascending; `metadata.page_count == len(pages)`; chunk ids are globally unique across nested children |

## Markdown projection

`parsecraft.ir.markdown` is in-house and dependency-free. Its byte output is the
contract consumers diff against, so the renderer stays in-package.

| `ChunkKind` | Projection |
| ----------- | ---------- |
| `heading` | `#` repeated by `metadata["heading_level"]` (default `2`, valid `1`–`6`) |
| `code` | Fenced block using `metadata["language"]` |
| `formula` | `$$` block |
| `quote` | Each line prefixed with `>` |
| `list` | One list item, marked from its metadata: a dash for `list_type: bullet`, the ordinal for `list_type: ordered`, indented by `level`. A chunk without `list_type` renders as its own content |
| `header` | `<!-- header: ... -->` comment |
| `footer` | `<!-- footer: ... -->` comment |
| all others | Content verbatim |

Projection rules:

- `render_page` emits a `<!-- page N -->` marker, then every block joined by a
  blank line; a page with no blocks renders the marker only.
- `to_markdown` joins pages with a blank line and appends a trailing newline.
  An empty document renders the empty string.
- No silent drops: every block of every page appears in the output. This is
  pinned by `test_no_silent_drops_every_content_appears`.
- A `list` chunk renders as a **Markdown list item**: the marker comes from
  the chunk's metadata (`list_type`, `item_index`, `level`), so the list's
  structure survives the projection. Consecutive items of ONE list are joined
  by a single newline — a blank line between them would make the list a
  "loose" one, which every renderer wraps its items in paragraphs. Two lists
  of DIFFERENT kinds are kept apart by a blank line: an ordered list that
  does not start at 1 cannot interrupt the paragraph before it.
- A `figure` chunk renders as an **image link** when the page's asset for it
  points at a FILE (`![alt](path)`), and as the chunk's own text when the
  asset is INLINED (a `data:` URI — inlining megabytes of base64 into a
  document helps nobody). Writing the files is a separate step
  (`ir.assets.materialize_assets`, the CLI's `--assets-dir`), so the
  projection itself never touches the filesystem.
- Same input, byte-identical output. `test_projection_is_deterministic_across_calls`
  pins it.
