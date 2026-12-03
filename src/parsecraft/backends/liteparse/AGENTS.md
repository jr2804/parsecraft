# LiteParse Backend

Document conversion via the LiteParse library — cheap text-layer analyse and
per-page paged convert. Pure-Python extras (no AGPL/GPL, no GPU).

**The office path of a base install.** LiteParse renders a non-PDF office
document to PDF with LibreOffice and parses the PDF, so `.docx`, `.odt`,
`.pptx`, `.xlsx` and `.rtf` convert on a stock install. That path needs the
system LibreOffice, and the need is declared **per format**
(`LITEPARSE_FORMAT_ENGINES`): the same library reads a PDF in-process, so the
PDF and image paths must stay eligible on a host without LibreOffice.

## Local Contracts

- **Format options flow through `BackendConfig.options`.** The CLI maps
  `--backend-option KEY=VALUE` into the constraints' `backend_options` map;
  the constructor accepts `extract_text_metadata`, `extract_vector_graphics`,
  `extract_blocks`, `extract_images`, `image_mode`, `keep_headers_footers`,
  `preserve_small_text` (forwarded to the LiteParse constructor; everything
  else is not ours to expose).
  **One of them is the project's vocabulary and the rest are the engine's**
  (pc-0xl): `extract_images` is the shared figure-surface knob every backend
  with a figure surface accepts, and it is the ONLY switch that decides
  whether the images exist. The other six answer different questions —
  `image_mode` controls the Markdown presentation of the images (the engine
  states it is independent of the extraction), `extract_vector_graphics`
  exposes the vector shapes and the merged rules the TABLE reconstruction
  reads — so a caller cannot contradict the shared knob.
- **The office formats need LibreOffice, and only they.** The engine is
  declared per format (`capabilities.format_engines`), so routing drops this
  backend for an office document on a host without LibreOffice and keeps it
  for a PDF. The engine name is generic (`libreoffice`), and the host lookup
  mirrors LiteParse's own — PATH first (`soffice`), then the macOS
  application bundle and the Windows install root — so the gate and the
  backend cannot disagree about what "installed" means.
- **The option table is the DECLARATION** (pc-23b):
  `LITEPARSE_OPTION_KEYS` lives in the LIGHT module (`liteparse.py`) and is
  both the accepted set the registry checks against and the list the adapter
  forwards — one owner, no drift. An unknown key raises instead of being
  dropped silently.
- **Item-level mapping is the default IR granularity for PDFs.** When
  `page.text_items` is present the adapter emits one chunk per logical unit
  (line → paragraph, font-derived heading level, running-header filter,
  dot-leader TOC suppression). A line repeated from an earlier page inside
  the margin band leaves the body flow and is TYPED as the `HEADER` (top
  band) or `FOOTER` (bottom band) chunk it is — it is not dropped (pc-aje):
  the office and layout backends type their running header the same way, and
  a header that vanishes is a gap in the document. When items are absent (older lit version, a
  format without items) the blob mapping is the fallback: one paragraph
  per page. The consumer's recorded 10-page ITU-T P.863 dump reproduces
  the prototype counts exactly (26 headings / 61 elements unfiltered;
  24 / 59 with the running-header filter, pinned in
  `tests/backends/test_liteparse_items.py`).
- **Figure surface (pc-usi, live-verified 2026-11-04).** The engine returns
  the document's images on the PARSE RESULT (`result.images`), not on the
  page, and only when the caller sets `extract_images`. Each image becomes
  one `ExtractedAsset` (payload as a `data:` URI, sha256 of the decoded
  bytes, the viewport rect as the bbox) plus one `FIGURE` chunk linked by
  `metadata["asset_id"]` — the shape `docling` and `mineru` emit. It is ON by
  default (pc-a14): a document whose images are dropped without saying so
  reads complete and is not. A caller who switches it off gets the page's
  `images-not-extracted` `WARNING` diagnostic — the images the engine
  counted but did not deliver are named, never dropped silently.
- **Frames.** LiteParse reports the viewport frame: top-left origin, 72 DPI —
  which IS the IR's raster top-left frame, so the bbox is the rect as-is (no
  flip, unlike `docling`'s BOTTOMLEFT provenance). A figure's place in the
  reading order is its top edge against the text baselines (same frame).
- **No caption.** LiteParse supplies none for an extracted image, so the
  `FIGURE` chunk's content is empty; the chunk still exists, because a
  consumer attaches the image by id.
- **The office path's FIRST conversion is slow, and the engine's error says
  the wrong thing** (reported 2026-12-03, upstream issue #11; Windows 11,
  LibreOffice 26.8.3.1). LiteParse creates a FRESH LibreOffice profile per
  conversion, and the first `soffice` run against a cold profile took
  **552 s** against 6.5 s with the profile already initialised. LiteParse
  gives up long before that and reports `conversion error: LibreOffice
  conversion succeeded but output PDF not found` — the conversion did NOT
  succeed and no PDF existed yet: the sentence is the ENGINE's and it names
  the wrong cause. What a consumer may conclude: this failure means "the
  conversion did not finish (or produced no output)", never "a successful
  conversion lost its output". The remedy is a REUSABLE profile (the engine's
  own business: it makes the office path ~6 s instead of ~552 s); until then
  the office path wants a REASONABLE DEADLINE (`--timeout-s`), and the
  router prefers the in-process office reader anyway — `word` is the office
  family's preferred backend (`PREFERRED_BACKENDS_BY_FORMAT`), and this
  backend is the heavier alternative, not the intended lead.
