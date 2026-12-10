# ParseCraft

> Document intelligence: align existing converters, parsers, and OCR/VLM models behind one workflow and one typed output format

<p align="center">
  <a href="#"><img alt="Python 3.13 | 3.14+" src="https://img.shields.io/badge/python-3.13%20%7C%203.14%2B-3776ab?logo=python"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-MIT-green.svg"></a>
  <a href="https://github.com/jr2804/parsecraft/actions"><img alt="CI" src="https://github.com/jr2804/parsecraft/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/parsecraft/"><img alt="PyPI" src="https://img.shields.io/pypi/v/parsecraft.svg"></a>
</p>

<!-- BANNER: 21:9 hero image, centered, width=100% -->

## What problem does this solve?

Several document readers rarely agree on a shape. A PDF extractor returns one
tree, an office reader another, an OCR or VLM model a third — and a pipeline
that ingests PDFs, office documents, HTML and scans ends up translating between
them.

ParseCraft gives all of them one output: **typed chunks** — headings,
paragraphs, lists, tables, figures — held in a single intermediate
representation, with Markdown as a deterministic projection of it. Every
converter, parser and OCR/VLM model stays isolated behind a backend, so the base
install stays offline-clean and each heavy engine is opt-in.

**Limits, up front:** the model-backed OCR/VLM extras need a GPU (the Tesseract
path is CPU-only), and some backends carry copyleft licences — PyMuPDF is
**AGPL-3.0-or-commercial**. The tables below state the cost of each route.

## Contents

- [What problem does this solve?](#what-problem-does-this-solve)
- [Quickstart](#quickstart)
- [Supported inputs](#supported-inputs)
- [Optional dependencies](#optional-dependencies)
- [OCR/VLM models](#ocrvlm-models)
- [Install](#install)
- [Convert a document](#convert-a-document)
- [CLI](#cli)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Documentation](#documentation)
- [License](#license)

## Quickstart

`pdf-inspector` is part of the base install, so a digital PDF needs no extra.

```bash
uv add parsecraft
```

```python
from pathlib import Path
from parsecraft.cli.convert import convert_source

doc = convert_source(Path("report.pdf"))
print([(block.kind.value, block.content) for block in doc.pages[0].blocks])
```

```text
[('heading', 'Release notes'), ('paragraph', 'ParseCraft reads a document and emits typed chunks.')]
```

`--json` on the CLI emits the same `DocumentResult`; `to_markdown(doc)` projects
it to Markdown.

## Supported inputs

Every format below has a reader in the registry. The **Backends** column lists
them in the order routing prefers them; the **What you need** column is what
each route costs.

| Input | Backends | What you need |
| ----- | -------- | ------------- |
| Plain text — `.txt`, `.py`, `.rst`, `.toml`, `.log`, `.tex`, … | `native-text` | nothing — the base install |
| Markdown — `.md`, `.markdown` | `native-markdown` | nothing — the base install |
| HTML — `.html`, `.htm` | `native-html`, `pandoc`, `trafilatura` | nothing for `native-html`; the **Pandoc binary** for `pandoc`; `parsecraft[web]` for `trafilatura` |
| Delimited data — `.csv`, `.tsv` | `native-csv` | nothing — the base install |
| PDF with digital text | `pdf-inspector`, `pymupdf`, `liteparse`, `docling`, `mineru`, `marker` | nothing for `pdf-inspector`; `parsecraft[pymupdf]` (**AGPL**); LibreOffice for `liteparse`; `parsecraft[docling]` and an AVX2 CPU; `parsecraft[mineru]` and `PARSECRAFT_MINERU=1`; your own `marker-pdf` for `marker` |
| Scanned pages and images — `.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, and scanned `.pdf` | `ocr-ovis`, `ocr-tele`, `ocr-unlimited`, `ocr-qianfan`, `ocr-surya` (PDF, JPEG, PNG), `ocr-tesseract` (adds TIFF) | `parsecraft[ocr]` or `parsecraft[surya]` and a GPU; the **tesseract binary** for the CPU-only path |
| Word — `.docx` | `word`, `liteparse`, `docling`, `pymupdf`, `pandoc` (last resort) | `parsecraft[word]` (preferred — nothing else needed); LibreOffice; `parsecraft[docling]`; `parsecraft[pymupdf]` (**AGPL**); the **Pandoc binary** |
| Legacy Word — `.doc` | `word`, `docling` | `parsecraft[word]` (preferred) or `parsecraft[docling]` |
| Spreadsheet — `.xlsx` | `word`, `openpyxl`, `liteparse` | `parsecraft[word]` (preferred); nothing for `openpyxl`; LibreOffice for `liteparse` |
| Legacy spreadsheet — `.xls` | `word`, `docling` | `parsecraft[word]` (preferred) or `parsecraft[docling]` |
| Deck — `.pptx` | `word`, `liteparse`, `pymupdf` | `parsecraft[word]` (preferred); LibreOffice; `parsecraft[pymupdf]` (**AGPL**) |
| Legacy deck — `.ppt` | `word`, `docling` | `parsecraft[word]` (preferred) or `parsecraft[docling]` |
| OpenDocument — `.odt` | `liteparse` | the **LibreOffice** system binary |
| RTF — `.rtf` | `liteparse` | the **LibreOffice** system binary |
| EPUB — `.epub` | `pandoc` | the **Pandoc binary** |

The **backend catalog** — licences, per-format limits, and what each engine does and does not extract — is in the [reference](https://jr2804.github.io/parsecraft/reference/backends/).

## Optional dependencies

The base install is self-sufficient for the routing pipeline; the extras carry
the heavy engines. Every extra installs alongside the others — none of them
excludes another.

| Extra | Adds | Costs |
| ----- | ---- | ----- |
| `parsecraft[word]` | the in-process office reader — the whole office family, legacy binary forms included | one pip wheel; no system binary, no models, no GPU |
| `parsecraft[docling]` | layout-, table- and reading-order-aware parsing (PDF, HTML, DOC, DOCX, PPT, XLS) | `docling-rs` (MIT), an **AVX2 CPU**, and ~1.4 GB of layout models for PDF |
| `parsecraft[pymupdf]` | fast native extraction for PDF, DOCX and PPTX | PyMuPDF — **AGPL-3.0-or-commercial** |
| `parsecraft[mineru]` | the native MinerU2.5 VLM (PDF) | torch + transformers, a ~2.3 GiB checkpoint, and `PARSECRAFT_MINERU=1` |
| `parsecraft[ocr]` | the four GPU OCR/VLM backends (PDF, JPEG, PNG) | torch + transformers, and a GPU |
| `parsecraft[surya]` | the Surya OCR/VLM backend | torch + transformers, a GPU, and `--accept-license` for the weights |
| `parsecraft[web]` | `trafilatura` readability extraction for HTML | httpx + trafilatura |
| `parsecraft[pdf-full]` | PyMuPDF **and** the MinerU VLM in one name | AGPL + torch |
| `parsecraft[vllm]` | the vLLM accelerator for the OCR backends | Linux/WSL2 only |

Two backends want a **system binary** instead of a wheel: `pandoc` (the Pandoc
binary) and `liteparse` (LibreOffice — only its office formats need it; its PDF
and image paths do not). One is bring-your-own: `marker` declares no extra, so
your own dependency graph installs `marker-pdf`.

## OCR/VLM models

Every model runs behind its backend inside the `ocr`, `surya`, or `mineru`
extra — no model weights load at import time. Weights download into the managed
asset cache on first use (`parsecraft models list` shows them). Surya weights
are OpenRAIL-M (restricted use: research, personal, and capped startups) and
need `--accept-license` on install — check before commercial deployment.

| Backend | Model | Weights licence | Extra | VRAM |
| ------- | ----- | --------------- | ----- | ---- |
| `ocr-ovis` | OvisOCR2 (`ATH-MaaS/OvisOCR2`) | Apache-2.0 | `ocr` | 1.0 GB |
| `ocr-tele` | TeleOCR (`StarDoc-AI/TeleOCR`, zh + en) | Apache-2.0 | `ocr` | 1.2 GB |
| `ocr-unlimited` | Unlimited-OCR (`baidu/Unlimited-OCR`) | MIT | `ocr` | 3.0 GB |
| `ocr-qianfan` | Qianfan-OCR (`baidu/Qianfan-OCR`) | Apache-2.0 | `ocr` | 4.0 GB |
| `ocr-surya` | Surya-OCR 2.5 (`datalab-to/surya-ocr-2.5`) | OpenRAIL-M (weights; code Apache-2.0) | `surya` | 1.0 GB |
| `ocr-tesseract` | Tesseract engine (OS binary, `eng` + `deu`) | Apache-2.0 (tessdata) | base install | CPU only |
| `mineru` | MinerU2.5-Pro (`opendatalab/MinerU2.5-Pro-2605-1.2B`) | Apache-2.0 | `mineru` | 4.0 GB (GPU optional) |

## Install

```bash
uv add parsecraft      # or: pip install parsecraft
uv run parsecraft backends
```

Python 3.13 (GIL build) or 3.14+. The core is supported on the free-threaded
`3.14t` build too, but individual extras publish no free-threaded wheel for
macOS or Windows — check the availability table before choosing a free-threaded
host.

Building from a source checkout, running the test suite, and working on the codebase are covered in the [development setup](https://jr2804.github.io/parsecraft/development/setup/).

## Convert a document

```bash
uv run parsecraft convert REPORT.pdf --output report.md
```

The Markdown projection of the typed IR — the same chunks, projected deterministically:

```markdown
<!-- page 1 -->

# Release notes

ParseCraft reads a document and emits typed chunks.

- one workflow
- one output format
```

`--json` emits the IR itself, `--assets-dir` writes the document's figures to
files, and `--backend <name>` leads with that backend instead of letting the
router choose.

## CLI

| Command | Description |
| ------- | ----------- |
| `parsecraft convert SOURCE` | Convert a document through the auto-mode pipeline |
| `parsecraft inspect SOURCE` | Analyze a source and preview the routing decision |
| `parsecraft backends` | List registered backends; load warnings go to stderr |
| `parsecraft backends --json` | Emit backend descriptors as JSON |
| `parsecraft judges` | List the built-in judge providers and their model tokens |
| `parsecraft models list` | Inspect the pinned model-asset cache |
| `parsecraft benchmark` | Benchmark eligible backends over local documents (offline) |
| `parsecraft cache` | Inspect or clear the content-addressed conversion cache |
| `parsecraft config check` | Validate the effective configuration |
| `parsecraft config show` | Show the resolved configuration with provenance |
| `parsecraft --version` (`-v`) | Print the package version |

See the [CLI reference](https://jr2804.github.io/parsecraft/reference/cli/) for
every command, flag, exit code, and environment variable.

## Configuration

Settings live in a layered TOML config: `./parsecraft.toml` (project) over
`~/.config/parsecraft/config.toml` (global), with `PARSECRAFT_CONFIG_*`
environment variables and CLI flags on top. Secrets are references, never
literals — write `api_key = "${MY_KEY}"`.

```toml
[routing]
preference = "quality"          # speed | balanced | quality
preferred_backend = "docling"   # preference, not a permission
max_passes = 2                  # fallback-pass budget

[routing.backend_options.docling]
do_ocr = false                  # forwarded verbatim to the backend
```

`parsecraft config check` validates the effective configuration (unknown
backend or engine names fail loudly); `parsecraft config show` prints every
effective key with the file or layer it came from. See the
[configuration reference](https://jr2804.github.io/parsecraft/reference/cli/#parsecraft-config)
for every key.

## How it works

```text
source document → backend (analyze / convert) → typed IR → Markdown projection
```

- **Backends are the extension point.** A third party ships a `BackendFactory`
  under the `parsecraft.backends` entry-point group; the core package does not
  change to add one.
- **One typed IR.** `DocumentResult`, `PageResult`, and `StructuredChunk` move
  between layers, and Markdown is a deterministic, dependency-free projection.
- **Heavy runtimes stay optional.** Model weights, CUDA, and OCR/VLM stacks load
  only inside a backend factory, so importing ParseCraft stays offline-clean.
- **Failures are typed.** A failed pass records a `PassFailure` rather than
  silently dropping a page.

Continue with the [architecture overview](https://jr2804.github.io/parsecraft/architecture/overview/),
the [IR model](https://jr2804.github.io/parsecraft/architecture/ir/), the
[backend catalog](https://jr2804.github.io/parsecraft/reference/backends/), and the
[backend authoring guide](https://jr2804.github.io/parsecraft/guides/backend-authoring/).

## Documentation

- [Installation](https://jr2804.github.io/parsecraft/getting-started/installation/)
- [Quickstart](https://jr2804.github.io/parsecraft/getting-started/quickstart/)
- [Architecture](https://jr2804.github.io/parsecraft/architecture/overview/)
- [Backends](https://jr2804.github.io/parsecraft/architecture/backends/)
- [Write a backend](https://jr2804.github.io/parsecraft/guides/backend-authoring/)
- [Backend catalog](https://jr2804.github.io/parsecraft/reference/backends/)
- [CLI reference](https://jr2804.github.io/parsecraft/reference/cli/)
- [API reference](https://jr2804.github.io/parsecraft/reference/api/)
- [Development setup](https://jr2804.github.io/parsecraft/development/setup/)

## License

MIT — see [LICENSE](LICENSE) for details.
