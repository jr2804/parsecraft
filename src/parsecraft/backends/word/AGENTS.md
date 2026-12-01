# AGENTS.md — src/parsecraft/backends/word/

## Purpose

Read the whole office family **natively, in process**: Word, spreadsheet and
presentation, in the OOXML form and in the legacy binary form — with no
system binary, no JVM, no model weights and no network.

This is the **light office path**. The base install's office path renders the
document through LibreOffice first (`liteparse`), which needs a system package
and a container image that carries it; the heavy path (`docling`) needs a Rust
engine that wants an AVX2 CPU and ~1.4 GB of layout models. The `word` extra
(`parsecraft[word]`) is the third path: a 10 MB wheel with the native library
bundled, MIT, and it reads the bytes itself.

It also opens formats nothing else declares: the legacy binary `.doc` (Word
97-2003 and the Word 6/95 era), `.xls` and `.ppt`.

## Ownership

- `word.py` — light factory, `WORD_FORMATS`, `WORD_OPTION_KEYS`, `DESCRIPTOR`;
  entry point `parsecraft.backends.word.word:factory`.
- `_impl.py` — heavy implementation (`undoc` imported at module top level;
  loaded via `importlib` only at instantiation) and the mapping onto the IR.

## Local Contracts

- **Declared formats are verified, not guessed** (pc-f7f): every MIME in
  `WORD_FORMATS` was converted through this backend's own path on a REAL file
  (2026-12-01, undoc 0.29.0) — a 2.6 MB Word document (paragraphs, two tables,
  eleven images), seven real legacy `.doc` files including a Word 95 file with
  cp1251 Cyrillic, a generated `.xlsx` (two sheets) and `.pptx` (two slides, a
  bullet, a speaker note), real legacy `.xls` and `.ppt` files, and two long
  public specifications (a 3GPP TS in the legacy `.doc` form — 562 paragraphs,
  93 tables, 58 figures, a footnote and 14 page breaks — and the same series in
  `.docx`: 3342 paragraphs, 27 tables, 60 figures). Extend the list only after
  the same measurement.
- **One page per document section.** A section is a slide, a worksheet, or a
  Word layout section — the engine reports them, and the IR page number is the
  section's ordinal in the document. The page range is honored against those
  sections: a range that selects nothing yields no page, never a wrong one.
  Word documents are NOT paginated by the engine (its sections are layout
  divisions), so a Word document is usually one page.
- **The engine's JSON model is typed here** (root rule 1): the model is parsed
  into pydantic models carrying the fields this adapter reads; every other
  field is ignored. A model whose shape the adapter does not know is a typed
  `BACKEND_ERROR`, never a crash.
- **The ENGINE's item vocabulary is open; this adapter's is closed.** The
  engine reports a content item's own type name (`Paragraph`, `Table`,
  `PageBreak`, `Note`, and whatever it meets next), and the adapter maps it
  into `_ItemType`. A type the adapter does not model is NOT a failed
  document: the item is counted, the page reports it
  (`word-unmodelled-content`), and whatever text the item carries still
  reaches the IR as a paragraph. A closed enum validated against the engine's
  own names would fail every document the engine grows a type for — the
  `PageBreak`/`Note` items of a real legacy `.doc` failed the whole conversion
  before this rule (pc-7g5).
- **A note is content.** A footnote or an endnote is real text (a
  specification's footnote carries a condition the reader needs): it is kept
  in place, as paragraphs marked `role="note"` with the marker the engine
  reports (`label`).
- **A page break is counted, not rendered.** The IR models one page per
  section, so a break inside a section cannot become a page of its own; the
  page reports how many it holds (`word-page-breaks-not-paginated`) instead
  of dropping them silently.
- **A figure stands where its paragraph stands.** The figure chunk is emitted
  at the position of the paragraph that references the image — not collected
  at the end of the page — so a consumer reading the IR in reading order sees
  the picture between the text that introduces it and the text that follows.
  A picture-only paragraph (the common shape in a specification) yields the
  figure chunk and no text chunk: the picture IS that paragraph's content.
  Pictures in the running header, in a table's cells and in a note are
  figures too, in the same order.
- **Tables carry their merge spans.** The grid in `rows` is rectangular: a
  merged cell occupies its span, the text sits in the first position of the
  span, and the spans themselves travel in `metadata["spans"]` as
  `[row, column, col_span, row_span]` records — the merge structure survives
  the projection, which renders from the grid.
- **The image surface is ON by default** (pc-a14): every referenced image
  becomes one `ExtractedAsset` (payload as a `data:` URI, sha256 of the bytes)
  plus one `FIGURE` chunk linked by `metadata["asset_id"]` — the shape
  `liteparse`, `docling` and `mineru` emit. The same image referenced twice on
  a page is ONE asset with two figures. A resource that is another rendition of
  the same image (the vector twin of a raster picture) resolves to the image it
  stands for. The figure chunk's content is the image's alt text — the engine
  reports no caption (the caption is the next paragraph, and it stays a
  paragraph: a caption style is a template convention, not a fact). An image
  the engine holds no payload for — and a document whose extraction the caller
  switched off — is reported as an `images-not-extracted` `WARNING` diagnostic,
  never as silence. The engine delivers vector pictures (EMF/WMF) as their own
  bytes, so a specification's equations arrive as real assets.
- **`analyze()` is a size proxy** (the `pandoc`/`native` precedent): one page,
  the byte length as the text length. The engine is not run twice, and the
  analysis never needs the extra's engine to be importable.
- **Failures are typed records, never raises**: an unreadable document, an
  unsupported media type, a cancellation, a deadline and an exceeded output
  budget each produce a `PassFailure` with its own code.
- **No system binary, no models, no GPU**: the descriptor declares no engine,
  no model asset and no GPU requirement, so the backend is eligible on every
  host that installed the extra.
- **A host the engine cannot run on is typed, not a crash**: the engine loads
  its native library at IMPORT time, so a platform the wheel bundles no build
  for (Linux aarch64) fails while the factory resolves the heavy module. That
  is an `UnsupportedHostError` — the extra IS installed, and the message must
  not send the operator to install what they already have. A missing extra
  stays a `DependencyUnavailableError`.

## Verification

`mise test` — `tests/backends/test_word.py` (the engine stubbed through
`sys.modules`, plus one live test on a real Word file this test writes
itself), 100% coverage gate.
