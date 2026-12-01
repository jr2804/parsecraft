# AGENTS.md — src/parsecraft/backends/pandoc/

## Purpose

HTML→Markdown conversion through the system pandoc binary. **No extra gates
it** — `pypandoc` is core and the descriptor declares no optional dependency
group; the binary is an engine prerequisite and the GPL-2.0-or-later licence
decision is the user's (ADR-0005).

**Pandoc's role is HTML.** It is the reference HTML→Markdown converter, and
the office formats it could also read are not its role any more: `liteparse`
reads them natively (rendered through LibreOffice), `docling` and `openpyxl`
read the ones they specialise in, and pandoc's own office output is a lossy
HTML projection — a DOCX table with merged cells comes out as a raw
`<table>` block, which is what a reader sees as garbage.

## Ownership

- `pandoc.py` — light factory, `PANDOC_FORMATS`, `PANDOC_READERS`
  (MIME → pandoc reader), `PANDOC_LAST_RESORT_FORMATS` (the DOCX fallback
  claim), `DESCRIPTOR`; entry point
  `parsecraft.backends.pandoc.pandoc:factory`.
- `_impl.py` — heavy implementation (`pypandoc` top-level import; loaded via
  `importlib` only at instantiation).

## Local Contracts

- **Declared formats are verified, not guessed:** `html` was verified against
  a real pandoc 3.14 binary (2026-12-01) through this backend's own path;
  `docx`/`epub` round-trips were checked against pandoc 3.11 (2026-09-28).
  `ods`/`odp` are unsupported by pandoc and deliberately absent.
  Re-verify against the binary before extending `PANDOC_FORMATS`.
- **`.docx` is a LAST-RESORT claim, not a role** (pc-8be). It stays
  declared so a host with neither LibreOffice nor the extras can still convert
  a DOCX here, so a caller who names this backend gets it, and so a document
  whose native readers all failed is still served — and only then: the claim
  (`capabilities.last_resort_formats`) keeps pandoc behind every candidate
  that covers the format, and the fallback chain reaches it only after those
  candidates failed (see `routing/AGENTS.md`). `.epub` stays because no other
  backend claims it.
- **The media pandoc names is extracted (pc-5ps).** Pandoc writes an image
  reference into its output and the payload only when `--extract-media` is
  given — without it the output points at files that do not exist.
  Extraction is therefore ON by default, and each extracted image becomes an
  `ExtractedAsset` (the JSON surface indexes it, payload and all) plus one
  `FIGURE` chunk linking it by `metadata["asset_id"]` and carrying the
  image's alt text — the shape every other backend emits (pc-8xz). The
  REFERENCE leaves the text: the payload lives in the asset and nowhere
  else, so a result does not carry every image twice (once inline, once as
  an asset), and the projection never points at a file that does not exist.
  A reference that carries no payload — a remote URL, or a local file the
  engine could not resolve — is reported as an `images-not-extracted`
  `WARNING` diagnostic on the page, never as silence (pc-a14).
  Pandoc's own output is one blob of Markdown, so the figure chunks follow
  the text rather than sitting inside it.
- **The source is handed to pandoc as the file it is.** A `file://` source is
  passed by path and its directory is pandoc's `--resource-path`, so a
  relative `<img src="logo.png">` resolves ("next to the document"); an
  in-memory source is written to a scratch file, whose references cannot
  resolve — and are reported as missing.
- **Single logical page:** `supports_page_ranges`/`supports_multi_page` are
  off; a `page_range` starting beyond page 1 is a typed `INVALID_INPUT`
  record. Cancellation/deadline are checked before the blocking conversion,
  the output budget after it; a failed conversion is a typed
  `BACKEND_ERROR`, never a raise.
- **Missing extra vs missing binary** both surface as
  `DependencyUnavailableError` at `registry.create` (extra names
  `pypandoc`/`pandoc`; the binary is a system install, e.g.
  `mise use pandoc@3`).
- **`rows` stays `None`** (pc-4u7.40): pandoc's path is text export — no
  cheap grid structure, so table chunks carry Markdown `content` only.

## Verification

`mise test` — `tests/backends/test_pandoc.py` (offline, `pypandoc` stubbed;
one real docx round-trip test skips unless the extra is installed), 100%
coverage gate.
