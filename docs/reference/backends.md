---
title: Backend catalog
---

A backend turns one source format into IR pages. Each tool stays isolated behind
a `DocumentBackend`, and ParseCraft translates its result into the typed IR — the
protocol and registry are described in [Backends](../architecture/backends.md).

This page catalogs every registered backend. The **Backend (extra)** column names
the optional install that carries it — a backend with no extra either ships in
the base install or is a bring-your-own dependency. Each third-party tool keeps
its own licence.

!!! warning "Copyleft extras are opt-in"
    `pymupdf` extraction needs PyMuPDF
    (**AGPL-3.0-or-commercial**, `pdf` extra), and `pandoc` needs the Pandoc
    binary (**GPL-2.0-or-later**). These are never core or dev dependencies.
    The extra is named `pdf` but now also carries the DOCX/PPTX office
    importers — one library, one licence decision.
    OCR PDF input does **not** need PyMuPDF — the base install rasterizes
    through the permissive `pypdfium2`, so no copyleft sits on the
    default OCR path.
    Installing one is your own licence decision.

!!! note "MinerU went native (2026-10-26)"
    `parsecraft[mineru]` no longer installs the `mineru` package. parsecraft
    runs the MinerU2.5 checkpoint itself through stock `transformers`:
    Apache-2.0 weights, MIT code, no conditional licence terms and no
    undeclared-licence artifacts. Background and the former licence surface:
    ADR-0007 (amended 2026-10-26).

## All backends

Formats are written extension-first with the declared MIME type in parentheses,
because that is the vocabulary the code speaks — `supported_formats` is MIME,
and the extension is the suffix the host layer joins onto it.

| Backend (extra) | Formats | Upstream / licence | Strengths | Weaknesses |
| --------------- | ------- | ------------------ | --------- | ---------- |
| `native-text` — base install | `.txt` (`text/plain`) — plus every other suffix the MIME table maps to `text/plain` (`.py`, `.rst`, `.toml`, `.log`, `.tex`, …) | in-package — MIT | Zero dependencies, fully offline, deterministic | Paragraphs only; no headings, tables, or layout |
| `native-markdown` — base install | `.md`, `.markdown` (`text/markdown`) | [`markdown-it-py`](https://github.com/executablebooks/markdown-it-py) — MIT | CommonMark token structure: headings, lists, tables, code, quotes | CommonMark only; no non-CommonMark dialects |
| `native-html` — base install | `.html`, `.htm` (`text/html`) | in-package (stdlib `html.parser`) — MIT | Zero dependencies; headings, lists, tables, code, quotes | Simplistic parser; scripts and styles skipped; not a full HTML5 engine |
| `native-csv` — base install | `.csv` (`text/csv`), `.tsv` (`text/tab-separated-values`) | in-package (stdlib `csv`) — MIT | Zero dependencies; one typed `TABLE` chunk per file carrying the parsed cell grid as `rows` (header stays row 0, never lifted into metadata), Markdown rendered from the same grid; `.tsv` forces tab, `.csv` sniffs the delimiter by RFC4180 consistency; quoted fields, embedded newlines, CRLF and BOMs (incl. UTF-16) survive; undetectable input falls back to comma, empty input emits no chunk — both as INFO diagnostics, never an error | Single-column grid when the sniff finds no delimiter; ragged rows kept verbatim |
| `pymupdf` — `pypdf` (core, analysis) + `parsecraft[pymupdf]` (extraction) | `.pdf` (`application/pdf`), `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`), `.pptx` (`application/vnd.openxmlformats-officedocument.presentationml.presentation`) | [`pypdf`](https://pypi.org/project/pypdf/) — BSD-3-Clause; [`pymupdf`](https://pypi.org/project/PyMuPDF/) — **AGPL-3.0-or-commercial** | Fast native text and layout extraction for PDF and office alike: monospace runs become fenced `code` chunks with recovered relative indentation and joined wrapped lines, and DOCX/PPTX need no second dependency. Analysis of every declared format works without the AGPL extra | Extraction of every declared format requires the AGPL `pymupdf` extra; scanned PDFs still need OCR; `.xlsx` is deliberately **not** declared — pymupdf keeps only numeric cells and drops strings; the `openpyxl` backend carries spreadsheets |
| `openpyxl` — base install | `.xlsx` (`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`) | [`openpyxl`](https://openpyxl.readthedocs.io/) — MIT (`et_xmlfile`, MIT) | The spreadsheet backend, and a **base install**: one typed `TABLE` chunk per worksheet carrying the real cell grid as `rows`, the sheet name in `metadata["sheet"]`, trailing blanks trimmed; no extra, no copyleft, no weights, no GPU, no second dependency | A workbook is one logical page, so `supports_page_ranges`/`supports_multi_page` are off; `.xls`/`.xlsm` are not declared; cells are read as stored (`data_only`), so a formula yields its cached value |
| `pandoc` — base install, engine-gated | `.html`, `.htm` (`text/html`), `.epub` (`application/epub+zip`), `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`, **last resort**) | [pandoc.org](https://pandoc.org/) — **GPL-2.0-or-later** binary, MIT wrapper | **The HTML→Markdown converter**: real pipe tables, nested lists, code blocks, and footnotes out of an HTML page; the image payloads pandoc names are extracted by default — each becomes an `ExtractedAsset` plus a `FIGURE` chunk linking it (the shape every other backend emits), so the payload lives in the asset and the projection never points at a file that does not exist | Needs the external **Pandoc binary**; the office formats it could also read belong to `liteparse` now — pandoc's own office output is a lossy HTML projection (a DOCX table with merged cells comes out as a raw `<table>` block), so `.docx` is a **declared last-resort claim** (`capabilities.last_resort_formats`): pandoc never leads while another candidate covers the format, it serves where nothing else can (a host with neither LibreOffice nor the extras), where the caller names it (`--backend pandoc`), and where the native readers failed; `.epub` has no other claimant; a reference pandoc cannot extract (a remote image, or a local file it cannot resolve) is reported as an `images-not-extracted` warning, never as silence; copyleft gate |
| `liteparse` — base install | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`), `.tif`, `.tiff` (`image/tiff`), `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`), `.odt` (`application/vnd.oasis.opendocument.text`), `.pptx` (`application/vnd.openxmlformats-officedocument.presentationml.presentation`), `.xlsx` (`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`), `.rtf` (`application/rtf`) | [`run-llama/liteparse`](https://github.com/run-llama/liteparse) — Apache-2.0 | Broad and permissive; no copyleft gate; the **office path of a base install**: an office document is rendered to PDF with LibreOffice and parsed from there, so a `.docx` converts on a stock install | The office formats need a system **LibreOffice** — they are rendered before they are parsed, so routing drops this backend for them on a host without it while its PDF and image paths stay eligible (the need is declared **per format**); `.html` is not supported; larger extra dependency surface; **constructor options are honoured** (`--backend-option`): `extract_images` turns on the figure surface — one `ExtractedAsset` per embedded raster (payload as a `data:` URI, sha256 of the decoded bytes, bbox in the viewport frame: top-left origin, 72 DPI) plus one typed `FIGURE` chunk linked by `metadata["asset_id"]`, the same shape `mineru` and `docling` emit (pc-usi, live-verified 2026-11-04); it is **on by default** (pc-a14), and switching it off is reported as an `images-not-extracted` warning instead of a silent gap; liteparse supplies no caption, so the figure chunk's content is empty — the chunk still exists, because a consumer attaches the image by id; the engine itself skips an image whose drawn extent is below ~32 points and deduplicates byte-identical images |
| `word` — `parsecraft[word]` (`undoc>=0.29`) | `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`), `.doc` (`application/msword`), `.xlsx` (`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`), `.xls` (`application/vnd.ms-excel`), `.pptx` (`application/vnd.openxmlformats-officedocument.presentationml.presentation`), `.ppt` (`application/vnd.ms-powerpoint`) | [`undoc`](https://github.com/iyulab/undoc) — MIT | **The light office-native path**: the bytes are read in process — no LibreOffice, no JVM, no model weights, no GPU — so a headless container converts an office document; the whole office family, the legacy binary forms included (Word 97-2003 and the Word 6/95 era), which the OOXML-only readers cannot open at all; typed structure rather than a flat text dump: headings, lists, tables with their merge spans (the grid in `rows`, the spans in `metadata["spans"]`), footnotes, and the document's images as real assets — **in reading order**: a figure stands where the paragraph that holds it stands (a picture-only paragraph yields the figure and no text chunk), so the IR reads in the document's own order; **the preferred reader for these formats while the extra is installed** | A Word document is not paginated (the engine's sections are layout divisions), so it is usually one page — a slide is a page, a worksheet is a page; the page breaks inside a section are counted and reported (`word-page-breaks-not-paginated`) rather than turned into pages; the engine reports no caption, so the figure chunk carries the image's alt text and the caption stays the paragraph that follows it; a content item of a type the adapter does not model is reported (`word-unmodelled-content`), with its text kept, never a failed document; the wheel bundles native libraries for x86-64 Linux, macOS and Windows, so another architecture (Linux aarch64) cannot load the engine — the backend refuses with a typed `UnsupportedHostError` there, not a crash; no OCR — a scanned office document is not read; a slide that carries only a picture yields no text |
| `docling` — `parsecraft[docling]` (`docling-rs>=2.86.14`) | `.pdf` (`application/pdf`), `.html` (`text/html`), `.doc` (`application/msword`), `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`), `.ppt` (`application/vnd.ms-powerpoint`), `.xls` (`application/vnd.ms-excel`) | [`docling-rs`](https://pypi.org/project/docling-rs/) — MIT (Python bindings labeled experimental upstream) | Layout, tables, and reading order from the Rust engine; **no PyTorch** — PDF layout models (~1.4 GB measured, one-time) are fetched explicitly with `python -c "import docling_rs; docling_rs.download_models()"` into the docling.rs model cache (`docling_rs.cache_dir()`, XDG-driven), never auto-downloaded; Office/HTML need no models | PDF conversion without downloaded models fails with a typed `BACKEND_ERROR` naming the missing models (no silent fallback) — **layout models only**: a cache missing just the OCR models does not raise; scanned pages then come back empty carrying a typed `docling-ocr-unavailable` `WARNING` diagnostic naming `docling_rs.download_models()` (pc-04u) — on an engine that reports the condition itself (the extra's floor is 2.86.14, so every engine it can install does) the diagnostic carries the engine's own load error, and an engine status the adapter does not recognise produces `docling-ocr-status-unknown` rather than silence (pc-b4w), while text PDFs through the same cache are unaffected; **constructor options are honoured** (`--backend-option`): `extract_images=false` — the shared figure-surface knob every backend with a figure surface accepts — keeps the cropped pictures out and the page says so; `do_ocr=false` is the memory lever — the OCR pass runs even on text PDFs, so turning it off costs nothing there and saves ~2.2 GB commit on an 8-page spec (6136 → 3913 MB measured); `do_table_structure=false` costs ~6 % of the characters, so prefer turning OCR off; a page the option emptied carries `docling-ocr-disabled` rather than coming back silent (pc-fwn); cropped pictures become figure surface — one `ExtractedAsset` (crop `data:` URI, provenance page + bbox flipped to the raster frame, sha256 of the decoded payload) plus one typed `FIGURE` chunk linked by `asset_id`, the same shape `mineru` emits (pc-sc9, live-verified 2026-11-03); pictures without crops (`keep_picture_images=false`) are skipped, documents without figures are unchanged, and a figure-bearing page does not trigger the empty-page diagnostics since it visibly did not come back empty; the Word-path numbers below are Python-engine history (DOCX conversion-verified 2026-10-17 on a real 9-page implementer's guide: 11 headings, 11 239 chars) pending re-proof under docling.rs; `.md`/`.txt` deliberately **not** declared (route those to `native-markdown`/`native-text`); legacy Word 97-2003 binary (`.doc`) is declared on the same evidence (2026-11-06: two real OLE2 Word files read natively by docling.rs 2.65.1 — an English Word 95 document and a Chinese-language one with a heading, a numbered list and a table — landing as one page with 4 and 8 typed blocks through this backend, no LibreOffice and no models); the legacy binary trio's other two members (`.ppt`/`.xls`) are declared on the same evidence (2026-12-01, docling.rs 2.89.1, real legacy files: a deck lands as one page with a heading and a paragraph, two spreadsheets as one page each with a table — measured through the backend's own CLI path, under CPU emulation, since this host has no AVX2); the remaining office/image formats are registered upstream but undeclared pending conversion verification |
| `trafilatura` — `parsecraft[web]` (`httpx`, `trafilatura>=2.3.1`) | `.html` (`text/html`) | [`adbar/trafilatura`](https://github.com/adbar/trafilatura) — Apache-2.0 | Readability-class main-content extraction: starts at the article H1, keeps tables as Markdown tables, drops link/image/formula syntax; **asset-free** — no weights, so no download notice and no offline carve-out | Under-extracts very long single-page specs (RFC-class counter-case below); a single-row table without `<thead>`, and a single-line `<pre><code>`, do not survive as typed blocks |
| `pdf-inspector` — base install | `.pdf` (`application/pdf`) | [`firecrawl/pdf-inspector`](https://github.com/firecrawl/pdf-inspector) — MIT | Fastest verified text-PDF path: Rust/PyO3 extraction straight to Markdown, no ML models and no OCR runtime loaded; classifies text-based vs scanned PDFs before extraction | PDF only (no docx/pptx/xlsx path exists upstream); no OCR, so scanned pages need an OCR backend; ships as a prebuilt Rust extension wheel only for `cp38-abi3` — Linux x86_64/aarch64, macOS Intel/ARM, Windows x64 (other platforms build from source and need a Rust toolchain); `abi3` wheels do not load on a free-threaded build, so `3.14t` needs a source build too; measured 2026-10-31 on 2-page fixtures, 0.02–0.25 s per document and the fastest backend on two of the three (on the ETSI fixture `liteparse` beat it by 0.015 s) |
| `marker` — none; `marker-pdf` 2.0.0 is a **bring-your-own dependency** | `.pdf` (`application/pdf`) | [`datalab-to/marker`](https://github.com/datalab-to/marker) — Apache-2.0; model weights under OpenRAIL-M (restricted use) | High-fidelity PDF→Markdown: figures, tables, math, reading order; page-aware pagination | PDF only — DOCX/XLSX/PPTX/HTML/EPUB route through weasyprint, which needs GTK/Pango system libraries and is unverified on Windows; model weights are fetched at converter creation (network I/O); no extra is declared, so the consumer's own dependency graph installs `marker-pdf` |
| `mineru` — `parsecraft[mineru]` **plus `PARSECRAFT_MINERU=1`** (native; `torch>=2.5`, `transformers>=5.17,<6`, `accelerate`, `torchvision`) | `.pdf` (`application/pdf`) | [`opendatalab/MinerU2.5-Pro-2605-1.2B`](https://huggingface.co/opendatalab/MinerU2.5-Pro-2605-1.2B) — Apache-2.0; protocol reimplemented from Apache-2.0 `mineru-vl-utils`; code MIT | Native two-step VLM parsing: layout detection then per-block recognition; tables as HTML, equations bracketed, figure crops as assets (`extract_images=false` — the shared figure-surface knob — keeps the crops out and the page says so); **text PDFs run weight-free** at flash effort (the VLM loads only for textless pages; a fact about the code — the conversion itself is not yet measured, see the backend's DOX); page ranges honored natively | ~2.3 GiB checkpoint; slower than docling on CPU (minutes per dense page); medium+ effort loads the checkpoint eagerly |
| `ocr-ovis` — `parsecraft[ocr]` | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`) | [`ATH-MaaS/OvisOCR2`](https://huggingface.co/ATH-MaaS/OvisOCR2) — Apache-2.0 | ~0.9 B; formulas and tables; vLLM wrapper (optional `vllm` extra) | GPU required (~1 GB VRAM); **OOMs at the shipped 300 dpi raster on an 8 GB card** — measured 2026-10-31, one `Tried to allocate 52.66 GiB`, zero pages on all three fixtures; such a page is now refused up front with a typed `gpu_insufficient` failure (pc-da0) |
| `ocr-tele` — `parsecraft[ocr]` | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`) | [`StarDoc-AI/TeleOCR`](https://huggingface.co/StarDoc-AI/TeleOCR) — Apache-2.0 ([code](https://github.com/caipeng328/TeleOCR)) | Geometry-aware; camera captures | GPU required (~1.2 GiB declared); **OOMs at 300 dpi on an 8 GB card** (measured 2026-10-31: 118.03 GiB requested); works at 100–150 dpi, measured 351 s and 408 s for the two fixtures pages; a 300 dpi page on such a card is now refused up front with a typed `gpu_insufficient` failure (pc-da0) |
| `ocr-unlimited` — `parsecraft[ocr]` | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`) | [`baidu/Unlimited-OCR`](https://huggingface.co/baidu/Unlimited-OCR) — MIT | Long-horizon multi-page documents | 3 B; quantization required under an 8 GB budget; measured 2026-10-31 it returns one page and then fails (`infer_multi returned 0 page segments`, `Cannot copy out of meta tensor`) at 300 dpi under an 8 GB budget |
| `ocr-qianfan` — `parsecraft[ocr]` | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`) | [`baidu/Qianfan-OCR`](https://huggingface.co/baidu/Qianfan-OCR) — Apache-2.0 (`Layout-as-Thought`) | Strong element, box, and reading-order control | 4 B; the only OCR model that completed every fixture at 300 dpi on an 8 GB card (measured 2026-10-31: 2 pages each, 689–939 s per 2-page document, model load included); 150 dpi took 3.34× less wall clock for 0.7 % more characters, so the shipped 300 dpi default buys little here (pc-da0, pc-tv1) |
| `ocr-surya` — `parsecraft[surya]` | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`) | [`datalab-to/surya-ocr-2.5`](https://huggingface.co/datalab-to/surya-ocr-2.5) — code Apache-2.0, weights under **OpenRAIL-M** (restricted use: free for research, personal use, and startups under a funding/revenue cap — check before commercial deployment) | ~0.7 B multimodal OCR; HTML block segmentation with layout bboxes | GPU required (~1 GB VRAM); weight install requires `--accept-license`; measured 2026-10-31 it OOMs at the shipped 300 dpi raster on an 8 GB card (52.66 GiB requested, zero pages) and completes at 150 dpi; such a page is now refused up front with a typed `gpu_insufficient` failure (pc-da0) |
| `ocr-tesseract` — base install | `.pdf` (`application/pdf`), `.jpg`, `.jpeg` (`image/jpeg`), `.png` (`image/png`), `.tif`, `.tiff` (`image/tiff`) | [`tesseract-ocr/tessdata_fast`](https://github.com/tesseract-ocr/tessdata_fast) — Apache-2.0 | No extra, no GPU, no model weights; runs anywhere the OS engine is installed | Needs the `tesseract` OS binary (parsecraft never installs it); weaker layout and formula handling than the VLM backends |

## Native (in-package)

The native backends are registered through
`[project.entry-points."parsecraft.backends"]` and appear in
`parsecraft backends`.

### What the `native-` prefix means — and a proposal to retire it

`native-` began as "no third-party runtime dependency". That is no longer what
the word communicates, and it stopped being true the moment `native-pdf`
spent its life carrying PyMuPDF: the family now holds exactly
`native-text`, `native-markdown`, `native-html`, and `native-csv`, all four of which are
**first-party** — the parsing rules are parsecraft's own code (in-package, or
stdlib `html.parser`), with no upstream parser delegated to. A reader sees
the word and reasonably asks which native platform, or which native code.

A more precise name for the category is **builtin**:

| Candidate | Reads as | Problem |
| --------- | -------- | ------- |
| `native-` (current) | platform- or language-native | ambiguous; users ask "native to what?" |
| `builtin-` | ships inside parsecraft | none found |
| `first-party-` | our own code, our licence | accurate but long for a CLI token |
| `internal-` | private implementation detail | implies not-for-use, which is wrong |

`builtin-text`, `builtin-markdown`, `builtin-html`, `builtin-csv` state the property that the
remaining four actually share, and match the "base install" promise the docs
already make elsewhere. `ocr-tesseract` is **base install** but not builtin
(it drives an OS binary), which is the distinction the word should carry.

The rename is deliberately **not** done in this document's current tree: it is
a name change with its own cost (entry points, tests, every doc, and operator
muscle memory), and it deserves its own change rather than riding along with a
docs update. The proposal is recorded here so the decision is either taken or
declined on its merits.

### What each backend actually extracts

Typed structure in the IR is narrower than "the document had a table in it".
A capability is only marked **typed** when the converter emits a structured
chunk with machine-readable content — `TABLE` chunks carrying `rows`
(tuples of cell texts, separator row excluded), `FIGURE` chunks carrying image
metadata, and so on. Content that survives only as prose or as Markdown text is
marked **text**, and an empty cell means the backend drops it during
conversion. This distinction matters for the router: only typed `rows` can be
counted, filtered or projected without re-parsing text.

| Backend | Tables | Figures / images | Equations |
| ------- | ------ | ---------------- | --------- |
| `native-text` | — | — | — |
| `native-markdown` | typed | — | — |
| `native-html` | typed | — | — |
| `native-csv` | typed | — | — |
| `pymupdf` | — | — | — |
| `openpyxl` | typed (per sheet) | — | — |
| `pandoc` | text | text | text |
| `liteparse` | unverified | unverified | unverified |
| `docling` | typed | typed | unverified |
| `trafilatura` | typed | — (image syntax dropped) | — (formula syntax dropped) |
| `pdf-inspector` | unverified | — | — |
| `marker` | text | text | text |
| `mineru` | typed | unverified | unverified |
| `ocr-ovis` … `ocr-surya` | — | — | — |
| `ocr-tesseract` | — | — | — |

**No backend extracts equations as typed chunks.** There is no `EQUATION`
chunk kind in the IR, so equation markup reaching any backend survives only as
text inside a paragraph. If typed equations matter to a downstream consumer,
that is a missing IR feature, not a backend choice — see
`src/parsecraft/ir/models.py` for the chunk vocabulary.

`native-markdown`/`native-html`/`trafilatura` tables are typed through the
shared Markdown projection, which is also where their one shared limit lives:
a table row whose cells are present but whose separator row is missing does
not become a `TABLE` chunk (see the trafilatura quirks below).

`mineru`'s native path emits `TABLE` chunks with structured `rows` built from
the recognized OTSL/markdown table (a test pins the cell grid against the
flattened content). `docling` is the other typed-table case under the Python engine — historical until re-proven under docling.rs (pc-wl3.3): rows are built
from the vendor's own cell grid and a test pins cell agreement with the
Markdown content. `native-csv` is the third: rows are the parsed cell grid
itself — header as row 0, ragged rows kept — and tests pin the grid against
the Markdown rendered from it.

`pandoc` and `marker` pass their structure through as Markdown, so tables,
figures and equations all survive **as text** in that projection — visible in
the output, but not typed in the IR. `pandoc` is the HTML converter: its
output is one Markdown blob per source, with the images it names extracted
into assets (and one `FIGURE` chunk each, linking them).

**Unverified is not a claim.** Those cells are the honest state of the test
suite, not a measurement of the upstream library: `liteparse`,
`pdf-inspector`, `marker` and `docling` all handle more structure than their
cells show, but no test pins a typed chunk for it. Closing an unverified cell
means adding a test that asserts the typed chunk, not asserting a datasheet.

### Two distinct optional-dependency shapes

`marker` and `mineru` are the two **different** ways an optional dependency can
be offered, and the difference is the point:

- **marker — backend + entry point, no extra.** The consumer owns the
  dependency; parsecraft's lock never resolves it.
- **mineru — an extra of first-party runtimes.** Since 2026-10-26 there is no
  third-party `mineru` dependency at all: `parsecraft[mineru]` installs the
  torch/transformers runtime stack and parsecraft's own code drives the
  Apache-2.0 checkpoint. The extra remains the unit of consent — for the
  ~2.3 GiB download and the GPU-class runtime, not for licence terms.

The two must not read identically: a no-extra shape hides the dependency from
the installer, while an extra shape makes what it pulls a condition of
installing.

### The `mineru` extra also has to be declared

Installing `parsecraft[mineru]` is necessary but **not sufficient**: the
backend stays ineligible until the host declares the extra with
`PARSECRAFT_MINERU=1` (any of `1`, `true`, `yes`). Without it, pinning the
backend reports `no eligible backend: pinned backend 'mineru' is not eligible
for this source`.

This is deliberate, and it is the price of the native rework. `parsecraft[mineru]`
installs `torch`, `transformers`, `accelerate` and `torchvision` — *exactly* the
`surya` requirements and a subset of `ocr`'s — so no import can tell them apart.
Probing a shared module would report `mineru` installed on every host that
installed an OCR extra, and a false positive routes pages into a pass that can
only fail. The declaration is the only honest signal left (ADR-0010).

A **bundle gates nothing**: `parsecraft[pdf-full]` (PyMuPDF plus the native VLM
stack) does not make `mineru` eligible either, because no backend names it as
its dependency group. Install the bundle, then declare the members you want
enabled.

The same shape governs the tesseract engine: `parsecraft` never installs the
binary, and `PARSECRAFT_TESSERACT` declares a location outside `PATH`
(ADR-0008 decision 2). Both variables are listed in
[the environment-variable table](cli.md#environment-variables).

## External converters

The mineru backend's checkpoint is pinned file-by-file and downloaded by
parsecraft into a revision directory of the managed model cache
(`<cache>/models/<slug>/<revision>`), which makes the weights visible to
`parsecraft models list` and reclaimable by `models clean`/`remove`. Nothing
accumulates unseen in a vendor directory.

!!! note "Readability-class under-extraction, and two shape quirks"
    `trafilatura` trades completeness for cleanliness, and the counter-case is
    measured: on a 1.2 MB single-page specification it kept **5,592 of 503,420
    characters**, having classified the page as a summary/landing page and
    dropped the body (`favor_recall=True` does not recover it). There is no v1
    mitigation — reach for `native-html` when completeness matters more than
    chrome removal.

```text
Two shape quirks, both verified against 2.3.1, are stated here rather than
papered over with heuristics: a single-row `<table>` with no `<thead>` is
emitted without a `|---|` separator, so it is not a CommonMark table and
yields no `table` chunk; and a single-line `<pre><code>` comes back as an
inline code span, yielding a `paragraph` chunk rather than `code`.
Multi-line code yields a fenced block and does project to `code`.

A third quirk, same voice: trafilatura sometimes passes raw HTML straight
through (an `<img …>` survives next to a code fence), and the shared Markdown
projection has no block for that — it lands as `unknown`. Measured: exactly
one such block across the four verified fixtures (the MDN page).
```

## The office path: three ways to read a Word document

An office document reaches ParseCraft through one of three readers, and they
are not interchangeable:

| Reader | What it needs | What it costs | What it reads |
| ------ | ------------- | ------------- | ------------- |
| `liteparse` | the system **LibreOffice** | the document is rendered to PDF first, then parsed from there | every format LibreOffice renders, including ODF and RTF |
| `word` (`parsecraft[word]`) | nothing but the extra | the bytes are read in process — milliseconds, no binary, no models | the OOXML office family and its legacy binary twins (`.doc`, `.xls`, `.ppt`) |
| `docling` (`parsecraft[docling]`) | an AVX2 CPU, ~1.4 GB of layout models for PDF | the layout models are a one-time explicit download | the office family plus PDF and HTML, with layout analysis |

While `parsecraft[word]` is installed, the office formats are routed to it: it
is the format's **preferred reader**
([the routing rule](../architecture/routing.md#a-format-may-have-a-preferred-reader)),
because it is the reader that needs nothing from the host. The rule is a
ranking, not a lock: `--backend docling` still gets you `docling`, and a host
without the extra falls back to the sibling that is there.

Two formats have no LibreOffice-free reader left unclaimed by this: `.odt` and
`.rtf` still belong to `liteparse`, and `.epub` to `pandoc`.

## OCR / document-VLM (GPU)

Model pins and licences are recorded once in
`src/parsecraft/backends/ocr/_models.py`.

All five ran with weights in one environment on 2026-10-31 (RTX 2070 8 GB, three
2-page fixtures, one `transformers>=5.17,<6` window). **The result is a raster
limit, not a ranking:** at the shipped 300 dpi only `ocr-qianfan` completed a
page, and the other four recorded typed out-of-memory failures. Full output,
caveats, and the measured dpi bracket are in
[the benchmark report](../benchmarks/index.md#results-2026-10-31-9cbb645); the
raster default is tracked as pc-da0 with the accuracy gate in pc-tv1, so treat
these latency numbers as a floor rather than a comparison.

**What the run changed (pc-da0): the admission is per page, and it is
measured.** A backend that declares a raster envelope — the pages it converted
and the pages it died on — is refused a page that does not fit the host's VRAM
budget, with a typed `gpu_insufficient` failure that names the page's raster
area, the area the backend can convert, and the budget it was refused against.
The planner routes that page to a backend that can finish it, and the shipped
300 dpi raster is never traded away silently. A backend that declares no
envelope keeps today's behaviour.

All five models run the same `transformers` window (`>=5.17,<6`), but
they do not share one extra. The four permissively-licensed models share
**one** extra — `parsecraft[ocr]` (`torch>=2.5`, `torchvision`, `accelerate`
and the small model-code helpers, declared once in `pyproject.toml`, the
authoritative source) — while `ocr-surya` ships its own `parsecraft[surya]`
extra (same window) so the `ocr` extra stays Apache-only. The model
*weights* are downloaded assets, not packages. The per-model card pins
(`transformers==4.57.1` and similar) are advisory
origin only: the project range supersedes them, and the TeleOCR/Unlimited models
ship as local vendored modeling code so they load on the unified major.
Surya 2.5's card pins `transformers==5.12.1`; the same rule applies, and the
Qwen3.5 family needs no vendored code.

Surya weights are **OpenRAIL-M**: `models install ocr-surya` needs `--yes`
*and* `--accept-license`, and the acceptance is recorded in the asset cache
before the first download. See [Languages](#languages) for why the backend
declares no language tags despite the multilingual card.

The OCR extras are **not** mutually exclusive: every extra installs alongside
the others.

GPU `torch` needs no manual install step: a checkout sync resolves the CUDA
builds on Windows/Linux automatically. See [GPU
torch](../getting-started/installation.md#gpu-torch) for the platform matrix and
the driver caveat.

The optional `vllm` extra is **Linux/WSL2-only**: its marker
(`vllm>=0.11 ; sys_platform != 'win32'`) keeps Windows installs resolvable, but
the vLLM runtime does not run there, so those backends use the default
`transformers` runtime on Windows.

A host whose installed `transformers` falls outside the shared window gets a
typed `UnsupportedDependencyVersionError` before any model load — the detail
names the package, the actual version, and the required range; it is never a
crash inside weight loading, and it is distinct from a missing extra.

### The routing seams are base-install

The judge providers (`typesafe-sdk`) and the `pdfinspector/detect_pdf`
classifier (`pdf-inspector`) are **core dependencies**, so the whole
auto-routing flag story — `--auto`, `--judge`, `--classifier` — works on a
plain `pip install parsecraft` with no extra to add. The `auto` meta-extra that
once bundled them was removed by [ADR-0009](../adr/0009-feature-oriented-extras.md);
the base install still carries no PDF or OCR backend, so routing flags and heavy
extraction remain separate install decisions.

Judge credentials come from the environment (`TYPESAFE_API_KEY`,
`OPENCODE_API_KEY`; the local Ollama endpoint needs none) — see
`parsecraft judges`.

All OCR backends accept `application/pdf`, `image/jpeg`, and `image/png`, and
**PDF input needs no extra**: the base install carries the permissive
[`pypdfium2`](https://pypi.org/project/pypdfium2/) raster engine (BSD-3-Clause +
Apache-2.0) with Pillow as its image bridge, so OCR on a scanned PDF stays off
the AGPL path. PyMuPDF remains available behind
`parsecraft[pymupdf]` for `pymupdf` extraction.

Every backend declares `supported_formats` as **MIME types** — one
vocabulary shared with `RoutingConstraints.formats`, which is built from the
source's media type. The OCR backends declare `application/pdf`,
`image/png`, and `image/jpeg` (the payloads their page-access layer accepts).

A parser that reads scans is not automatically one of them. `docling`, `mineru`
and `marker` OCR text-free pages inside their own conversion and also extract
native text, so they declare `ocr_capable` instead of joining the `ocr-*`
backend family (the names are `ocr-ovis`, `ocr-tele` and siblings; the
dependency groups behind them are `ocr` and `surya`): an OCR-intent page can
route to them, while `--no-ocr` keeps them
eligible and their extraction tier stays 1 (ADR-0010).

Model licences apply to the weights; the ParseCraft adapter code is MIT.

### `ocr-tesseract` — the base-install OCR path

It is in the default install because its dependency is an **OS package**, not a
wheel: install `tesseract` with your platform's package manager and the backend
appears. ParseCraft **never downloads the engine** — no upstream publishes a
portable, hash-published release to verify against (the official project ships a
Windows *installer*), so a pull path would be unauditable. A missing engine is a
typed `dependency_missing` failure naming the package for your platform
(`apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu`,
`brew install tesseract`, or choco/winget on Windows).

Tesseract reads page images, so a PDF is rasterized at 300 dpi first.
Language data
(`eng`, `deu`) comes from your system tessdata when it is present and complete,
and otherwise from a pinned, checksum-verified download into the managed cache.

**Formula handling is the known limitation.** The `equ` model ships with the
pushed set so it is available, but v1 never selects it automatically: page-type
dependent engine selection would be a new routing primitive for a bounded gain,
and `equ` recognition is weak enough that promising it would overstate what this
backend does. For formula-critical documents use the heavyweight `ocr` /
`surya` backend family, whose extraction is geometry-aware.

## Interpreter and platform availability

Some extras cannot resolve on every interpreter and platform combination, and
the failure reaches you rather than a build: PEP 508 has no free-threaded
marker, so such a dependency cannot be gated out of a bulk `--all-extras`
install.

| Extra | Availability |
| ----- | ------------ |
| `word` | **Every interpreter, every gate cell** — `undoc` ships a `py3-none-any` wheel with the native library bundled (linux-x64, linux-musl-x64, osx-x64, osx-arm64, win-x64) and loads it through `ctypes`, so there is nothing to compile and nothing to gate: it installs and runs on free-threaded CPython too (verified on 3.14t). **No Linux aarch64 build** — the loader has no native library for that architecture and refuses to load, so the backend reports a typed error there instead of pretending to read the document |
| `docling` | **No macOS Intel wheel, no free-threaded wheel** — `docling-rs` publishes `cp39-abi3` wheels for macOS ARM64, manylinux aarch64/s390x/x86_64 and Windows x64 only; the sdist builds from source and needs a Rust toolchain. Installs and runs on every CI gate cell. **Needs an AVX2 CPU**: on a pre-AVX2 x86-64 host the engine's import dies with SIGILL — an uncatchable crash. The backend now runs that import in a child process and refuses with a typed error naming the requirement, so the run fails with a diagnosis instead of taking the process down (measured 2026-11-06 on a Celeron J6413; the typed path re-verified on the same host 2026-11-20). |
| any extra pulling `onnxruntime` | **Free-threaded Linux only** — onnxruntime 1.31.0 publishes `cp314t` wheels for **manylinux only**; no free-threaded macOS/Windows wheel and no sdist, so `uv sync --all-extras` fails there. |
| `vllm` | Linux/WSL2 only — gated by a `sys_platform != 'win32'` marker. |

Base-install dependencies follow the same pattern and are not declared extras, so
nothing can gate them out of an `--all-extras` install: `pdf-inspector` ships
`cp38-abi3` wheels for Linux x86_64/aarch64, macOS Intel/ARM and Windows x64
(elsewhere it builds from a Rust toolchain), while `pypdfium2` ships `py3-none-*`
wheels for every platform above and needs no toolchain.

**Honest scope:** the gating CI cells resolve extras on CPython 3.13 (Linux and
Windows) only; the free-threaded availability job is reporting-only, because PEP
508 has no free-threaded marker, so an extra missing a `cp314t` wheel cannot be
gated and still passes. Check the interpreter you will use against this table
before relying on a free-threaded host.

A matrix-blocked engine that must stay installable uses a **bring-your-own
dependency group** instead of a declared extra — no
`[project.optional-dependencies]` entry, so `--all-extras` never sees it. See
[Two distinct optional-dependency shapes](#two-distinct-optional-dependency-shapes).

## Languages

Backends declare BCP-47 tags in `capabilities.languages`; an empty tuple means
no claim. A `RoutingConstraints.language` request only narrows a declaration —
it never excludes a language-agnostic backend (see
[Language](../architecture/routing.md#language-optional)).

| Backend | Declared languages |
| ------- | ------------------ |
| `native-text`, `native-markdown`, `native-html`, `native-csv`, `pymupdf` | agnostic (no claim) |
| `liteparse` | agnostic (no claim) |
| `ocr-tele` | `zh`, `en` |
| `ocr-ovis`, `ocr-unlimited`, `ocr-qianfan` | agnostic (multilingual) |
| `ocr-tesseract` | `eng`, `deu` |
| `pandoc`, `docling`, `word`, `pdf-inspector`, `trafilatura`, `mineru`, `ocr-surya` | agnostic (no claim) |
| `mineru` | agnostic (no claim) |

## Hosts: suffixes

A host that fronts ParseCraft asks "which suffixes can this backend ingest?"
instead of re-deriving the extension→MIME join. That projection is public:

```python
from parsecraft.backends import BackendDescriptor, default_registry

default_registry.suffixes()                        # every ingestible suffix, installed backends only
default_registry.suffixes(installed_only=False)    # ignore which extras are installed
default_registry.suffixes_for(descriptor)          # one backend's suffixes
default_registry.suffixes_for(descriptor, installed_only=False)
```

The result is a **projection**, never a second table: it is
`pipeline.MEDIA_TYPES` joined with each descriptor's declared
`supported_formats`, so a suffix exists only where the MIME table has it and a
backend claims that MIME. `parsecraft backends --json` carries the same
`suffixes` array per descriptor.

The projection is the *declared* answer. GPU/VRAM/`--no-ocr` eligibility remains
`routing.rules.is_hard_eligible`'s job — it needs a probed host — so a host that
wants full eligibility joins this projection with that funnel rather than
re-implementing it.

## External benchmarks

parsecraft ships its own benchmark runner (`parsecraft benchmark`) over its own
fixture corpus, which measures **this** codebase but cannot answer "are we
competitive?". These are the public benchmarks a reader can check independently
— and, because each of them publishes a dataset and a scoring script, the ones
most likely to feed a decision model later.

| Benchmark | Publisher | What it measures | Notes for a parsecraft reader |
| --------- | --------- | ---------------- | ----------------------------- |
| [olmOCR-Bench](https://github.com/allenai/olmocr/tree/main/olmocr/bench) | AllenAI | ~7,000 machine-checkable test cases over 1,400 documents across 7 categories (ArXiv, old scans, math, tables, headers/footers, multi-column, long tiny text) | Unit-test-style assertions rather than edit distance, so a reordered-but-correct parse is not penalised; the authors explicitly reject soft metrics. Results are reproduced in-house except those marked `*`, which are reported by the model's own authors. |
| [OmniDocBench](https://github.com/opendatalab/OmniDocBench) | OpenDataLab (CVPR 2025) | Fine-grained document parsing across 9 page sources and 19 layout categories | The benchmark MinerU's own numbers are usually reported against, so it is the natural comparison for the `mineru` row. |
| [Docling benchmarks](https://docling.ai/benchmarks) | Docling project | Layout, tables and reading order over an 89-PDF / 4,008-page dataset with 1,842 tables and 4,676 pictures | Worth reading for its **reproducibility policy** even if the numbers age: dataset, release, configuration, hardware, metric, throughput, baselines, limitations, and a script that regenerates the table. That is the shape parsecraft's own benchmark output should eventually match. |
| [parser-bench](https://github.com/SeanLikesData/parser-bench) | Third-party | Extraction **quality** across 11 real-world documents: content accuracy, reading order, table fidelity, column handling, watermark separation, numeric precision | Compares PyMuPDF, pdfplumber, pypdf and liteparse — the same "cheap deterministic parser" family parsecraft's `pymupdf` backend sits in. |
| **opendataloader-bench** · **ParseBench** | OpenDataLab · third-party | Two further public scores for model-free PDF→Markdown pipelines | Names retained without links: the only reference located for these two was liteparse's own release announcement, which is not an independent source. Treat any number quoted against them as vendor-reported until the dataset is located at a first-party URL. |

**How to read any of these before trusting them.** A benchmark is only as
strong as the boundary between what it measured and what it claims:

1. **Who ran the numbers.** A vendor reporting its own score (`*` above) is
   weaker evidence than an in-house reproduction.
2. **Which version.** Marker 1.10.1's olmOCR-bench score is not marker's
   current score; the library moves.
3. **Metric family.** Machine-checkable assertions survive a correct reordering;
   edit distance penalises it. They answer different questions.
4. **Hardware and effort.** CPU vs GPU, and whether OCR was enabled, changes
   throughput by an order of magnitude — parsecraft's own measurements record
   `fast`/`balanced` effort for the same reason.

Nothing in this table is a parsecraft result. It is where a reader goes to
check one.

## Choosing a backend

| Document trait | Route | Why |
| -------------- | ----- | --- |
| Digital text PDF | `pymupdf` | Fast native text extraction, no GPU |
| Digital text PDF, throughput first | `pdf-inspector` | Rust extraction with no OCR runtime; falls back to `pymupdf` when the extra is absent |
| Scanned pages or camera photos | `ocr-tele`, `ocr-ovis`, `ocr-surya` | No native text; geometry-aware, formula-capable |
| Multi-page dense tables | `ocr-unlimited` | Long-horizon multi-page handling |
| Formulas and equations | `ocr-ovis` | Formula-aware extraction |
| Office formats (docx, odt, pptx, rtf) on a stock install | `liteparse` | Rendered to PDF with LibreOffice and parsed from there — a base install, no extra, no copyleft; needs the system LibreOffice |
| Office formats in a headless container (no LibreOffice) | `word` | Read in process by the `word` extra: no system binary, no models, no GPU — and the preferred reader for these formats while it is installed |
| Office formats, nothing else installed | `pandoc` | The declared last resort: its office output is a lossy HTML projection, so it never leads — it serves only where no native reader can (no LibreOffice, no extras), where it is named explicitly, and where the native readers failed |
| Office formats, layout and tables matter | `docling` | Reads the office format natively in Rust, with no LibreOffice and no model download |
| HTML → Markdown | `pandoc` | The reference HTML converter: pipe tables, nested lists, code blocks; needs the external Pandoc binary |
| Legacy Word 97-2003 binary (`.doc`) | `word`, `docling` | Both read it natively in Rust, with no LibreOffice and no model download; `word` is the lighter of the two and the preferred reader, `docling` stays available and is chosen when it is named |
| Legacy spreadsheet and deck (`.xls`, `.ppt`) | `word` | The only route: the legacy binary formats are read natively, one page per worksheet or slide |
| Delimited data (`.csv`, `.tsv`) | `native-csv` | One typed `TABLE` chunk per file — header stays row 0 in `rows`, Markdown rendered from the same grid; zero dependencies, no copyleft, no GPU |
| Spreadsheet (`.xlsx`) | `openpyxl` | Typed per-sheet tables — the grid a consumer can count and filter; no copyleft, no GPU |
| Layout-heavy, reading order matters | `docling` | Layout, tables, and reading order |
| Layout-heavy PDF, VLM reading order | `mineru` | VLM layout/tables/equations; text PDFs run weight-free at flash effort |
| HTML article page, chrome removal matters | `trafilatura` | Readability-class main-content extraction; use `native-html` when completeness matters more |

Native extraction runs before OCR. OCR is selective and expensive: it is used
per page range, under a time budget, only where analysis shows native text is
missing or unusable.

## Auto mode

A descriptor is a candidate, never a decision: `auto` mode picks the backend per
page, and what each backend declares here — formats, GPU need, extra group,
model asset, languages — is exactly what the eligibility funnel reads. See
[Routing and auto mode](../architecture/routing.md) for the funnel and the judge
seam, and [Auto routing](../architecture/auto-routing.md) for the host inputs.
