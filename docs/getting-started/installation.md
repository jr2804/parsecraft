---
title: Installation
---

## Requirements

| Requirement | Version | Notes |
| ----------- | ------- | ----- |
| Python | 3.13 or 3.14+ | `requires-python = ">=3.13"` — see Supported runtimes |
| [uv](https://docs.astral.sh/uv/) | current | Dependency and environment manager |
| [mise](https://mise.jdx.dev/) | current | Runs the project tasks and tool versions |
| CPU (only for `parsecraft[docling]`) | AVX2 | The `docling-rs` wheels carry AVX2 instructions. On an older x86-64 CPU the engine's import used to die with SIGILL — an uncatchable crash that took the whole process down. The backend now refuses with a typed error naming the requirement instead, so the run fails with a diagnosis instead of vanishing. |

## Supported runtimes

| Runtime | Support |
| ------- | ------- |
| CPython 3.13 | GIL-enabled build only; the free-threaded `3.13t` build is not supported |
| CPython 3.14 | Supported, including the free-threaded `3.14t` build (Ubuntu, macOS, Windows) |
| CPython 3.15-dev | Best-effort |

Core installs and runs on all of the above. Individual **extras** can be narrower:
some publish wheels for one interpreter family only (a Rust `abi3` extension does
not load on a free-threaded build; `onnxruntime` has no free-threaded macOS or
Windows wheel at all). See [Interpreter and platform availability](../reference/backends.md#interpreter-and-platform-availability)
before choosing a free-threaded host for a workflow that needs a specific engine.

## GPU torch

OCR backends need `torch`, and the PyPI Windows/Linux wheels are **CPU builds**
— so an OCR backend on a CUDA host would silently run on the CPU. When `torch`
or `torchvision` is resolved from this project (a checkout, or a downstream
project that copies the index block from `pyproject.toml`), uv therefore pulls
them from the **PyTorch cu128 index** automatically:

| Platform | `torch` source | Device |
| -------- | -------------- | ------ |
| Windows, Linux | `download.pytorch.org/whl/cu128` | CUDA (cu128; older GPUs may need a different CUDA — override the index in your own `pyproject.toml`) |
| macOS | PyPI (index excluded by marker) | CPU + MPS |

On a GPU host the CUDA driver still has to match the wheel — the index selects
the CUDA build, not the driver.

The project's `torch` version *ranges* are unchanged by this — the index only
provides the CUDA variant. `uv tool install`/`uvx` installs of the CLI carry no
torch at all (torch arrives with the OCR extras), so plain CLI installs are
unaffected.

## From PyPI

Add the dependency with uv:

```bash
uv add parsecraft
uv run parsecraft backends
```

Or with pip:

```bash
pip install parsecraft
parsecraft backends
```

Current version on [PyPI](https://pypi.org/project/parsecraft/).

### Extras

The base install is self-sufficient for the routing pipeline: the System One
judge client, the OCR-need classifier, the fast `liteparse` parser,
`openpyxl` for spreadsheets, and the `pypandoc` wrapper all ship in the core.
Extras add the heavyweight or licence-isolated engines:

- `parsecraft[word]` — the light office-native path: Word, spreadsheet and
  deck (OOXML and the legacy binary forms) read in process, with no system
  binary, no models and no GPU — the preferred reader for those formats while
  it is installed.
- `parsecraft[docling]` — layout-aware parsing (**needs an AVX2 CPU** — see
  [Requirements](#requirements)).
- `parsecraft[pymupdf]` — PyMuPDF extraction for PDF and office documents
  (**AGPL-3.0-or-commercial**).
- `parsecraft[mineru]` — the native MinerU2.5 VLM backend (Apache-2.0
  checkpoint, no `mineru` package).
- `parsecraft[pdf-full]` — the full PDF stack in one name: PyMuPDF **and**
  the native VLM backend.
- `parsecraft[ocr]` — the GPU OCR/VLM backends (torch, transformers).
- `parsecraft[vllm]` — the vLLM accelerator (Linux/WSL2 only).
- `parsecraft[web]` — the `trafilatura` HTML backend.

`pandoc` conversions need no extra but do need the **pandoc binary** on the
host (install it with your package manager); the backend is eligible only
where the engine exists. Judge credentials come from the environment
(`TYPESAFE_API_KEY`, `OPENCODE_API_KEY`) — see
[Backends](../reference/backends.md) for the per-backend extras table and
[Steer the auto-backend selector](../guides/auto-backend-selector.md) for the
flags themselves.

No base install converts an office document. Word (`.docx`) has four separate
routes: `parsecraft[word]` — the light path, read in process with nothing but
the extra — `parsecraft[docling]` (headings, tables, and reading order,
conversion-verified 2026-10-17), `parsecraft[pymupdf]` (**AGPL**), or the
`pandoc` binary above. The same split applies to `.pptx` and to the legacy
binary `.ppt`; `.xlsx` needs no extra (`openpyxl` is core). Legacy Word
97-2003 binary (`.doc`) is read natively by `parsecraft[word]` and by
`parsecraft[docling]`, with no LibreOffice and no model download — the Word
6/95 era included.

### Conditional-licence extras

One extra carries licence terms you are consenting to by installing it — it
is neither a core nor a dev dependency and is opt-in:

- `parsecraft[pymupdf]` — PyMuPDF, **AGPL-3.0-or-commercial**.

Read the full statement on the [Backends](../reference/backends.md) page before
installing.

The `mineru` extra was in this category until 2026-10-26: parsecraft now runs
the MinerU2.5 checkpoint itself (Apache-2.0 weights, MIT code), and the
`mineru` package with its conditional code licence — and its
`onnxruntime`-carrying GIL-builds-only install constraint — is no longer a
dependency. See ADR-0007's amendment.

## Where files live

ParseCraft writes to two directories under your home folder, on every platform:

- `~/.cache/parsecraft` — model downloads, the conversion cache, and runtime
  scratch space. Disposable: deleting it costs a re-download.
- `~/.config/parsecraft` — the global configuration file and the recorded
  licence acceptances. Durable.

The OS application-data directory (`%LOCALAPPDATA%`) is not used, so the files
stay where you can see them. See the [CLI reference](../reference/cli.md#files-on-disk)
for the full table.

## Upgrading

Releases are CalVer (`YYYY.M.N`); pin an exact version when you depend on
anything beyond the CLI. The table lists the changes that need work on your
side — if you do not touch the named surface, a plain upgrade is safe. Every
row names the release the change entered, and a row marked **unreleased** is
in the current branch and in no release yet.

| If you use | Changed in | What to do |
| ---------- | ---------- | ---------- |
| a library consumer of `ConfigEngine.migrate()`, `env_aliases` or `deprecated_aliases` | unreleased | Rename the key in the file. The merge backend is `config-hierarchy` now (ADR-0011), and those three APIs are removed: nothing in production called the migration writer, and the alias parameters only served tests. The CLI never exposed them, so this only bites an embedding caller; the engine otherwise keeps its merge-facing surface, layer order and provenance. The `ConfigWarning` model, the engine's `warnings` property and the report's `warnings` field are gone too — nothing produced a warning, so the `config check --json` payload loses that always-empty key. |
| a project that keeps config under `.config/parsecraft/` | unreleased | Nothing, unless you relied on it being ignored. Discovery now reads `parsecraft.local.toml` (and dotfile forms) above `parsecraft.toml`, then `.config/parsecraft/config.toml` and its `conf.d/*.toml` fragments below it; the user scope gains `~/.config/parsecraft/config.local.toml` and `conf.d/*.toml` the same way. `parsecraft.toml` still outranks the fragments, no parent directory is searched, and an explicit `--config-file PATH` replaces the discovered project scope as before. |
| `"docling" in installed_extras` | 2026.10.15 only | Pin `parsecraft==2026.10.14`, or upgrade to `>=2026.10.16`. That single release installed `docling-rs` while probing for the old `docling` distribution, so `parsecraft[docling]` reported the extra as absent and the docling backend was ineligible for every source. In auto mode that is silent — the candidate is dropped before planning and no surface names it — while a `--backend docling` pin fails loudly with `pinned backend 'docling' is not eligible for this source`. A drop is reported from the next release on; see *a backend the plan drops* below. |
| `parsecraft.backends.docling.libreoffice` (`LIBREOFFICE_ENV`, `find_libreoffice_cmd`, `resolve_libreoffice_cmd`, `configure_libreoffice_env`, `LibreOfficeUnavailableError`) | 2026.10.16 | Copy the helpers you need, or pin `parsecraft==2026.10.15`. The module is gone, not renamed; the backend stopped calling it in 2026.10.15 and no declared format needs LibreOffice. |
| `DOCLING_LIBREOFFICE_CMD` | 2026.10.15 | Nothing — the backend stopped reading it. Office formats are already parsed natively by `docling-rs` and the variable has no effect. |
| `--backend-option` with a key the docling backend does not declare | 2026.11.2 | Fix the option name, or stop passing it. The docling adapter now honours `--backend-option` — until now it accepted the flag and discarded it — so a key it does not know is rejected with the accepted list named: exit `1` in 2026.11.2, where the adapter refused it mid-conversion and a usage error was dressed as a document failure, and exit `2` from the next release on, where the CLI rejects the key before it reads the document. This only bites a script that already pinned `--backend docling` and passed a key nothing read: the flag requires `--backend`, so auto-mode callers cannot reach it. |
| `--backend-option` with a key the backend does not declare | 2026.12.1 | Fix the option name, or stop passing it. Every other built-in backend now declares the keys it accepts and rejects the rest the same way — as a usage error with exit `2`, before the document is read, where the key used to be ignored in silence. The keys a backend does declare keep working exactly as before, so a valid key is unaffected. A backend that declares no option surface at all — a third-party one that has not declared its keys — stays permissive and keeps ignoring what it does not know. |
| a cached conversion | 2026.12.1 | Expect one re-conversion. The stored conversion envelope moved to version 4, so an entry written by an earlier version is a miss rather than a document that claims no backend and no dropped candidate. Nothing is lost — the cache is disposable — but the first run after the upgrade converts again. |
| a backend the plan drops | 2026.12.1 | Read the new stderr line. A backend the hard constraints remove is now reported with the reason it was removed: `parsecraft inspect` lists every dropped candidate, `convert` echoes the actionable ones on stderr (the `routing-backend-excluded` diagnostic), and a pinned backend that is ineligible now says why instead of only the verdict. Nothing to do — but a drop that used to be silent is now visible, so a run that suddenly prints a warning is telling you the truth about the host. |
| the JSON of a conversion | 2026.12.1 | Nothing — additive. Every page now names the backend whose output it carries (`backend`), and the document carries its own diagnostics (`diagnostics`) — the dropped candidates, with their reasons. If you read the JSON, two fields are added; if you validate it against a fixed schema, allow them. The Markdown projection is unchanged. |
| a benchmark report | 2026.12.1 | Nothing — additive. The report now states the commit the run imported (`imported_commit`) beside the install-time label (`package_version`), with `imported_commit_reason` saying how it was determined or why it could not be. If you read the benchmark JSON, two fields are added; if you validate it against a fixed schema, allow them. |
| an office source (`.doc`, `.docx`, `.xls`, `.xlsx`, `.ppt`, `.pptx`) | 2026.12.1 | Expect a different reader, and a different page shape. The office family has a native in-process reader now — the new `word` extra (`parsecraft[word]`) reads the bytes in process, with no LibreOffice, no JVM and no model weights — and it LEADS for those formats while the extra is installed: one page per document section (a slide, a worksheet, a Word layout section), a figure standing where its paragraph stands, a list carrying its bullet or its number. Without the extra, a host with LibreOffice serves those documents through LiteParse (rendered to PDF and parsed from there), and pandoc is the last resort — its own office output is a lossy HTML projection. Name the reader you want and you get it: `--backend <name>` still wins over the preference. |
| a document LiteParse served, with images | 2026.12.1 | The images are there now. LiteParse's figure surface is on by default (the engine's own default was off), so a document with pictures carries them as assets and `figure` blocks instead of dropping them without a word. Switching the surface off — `--backend-option extract_images=false` — is now reported on the page as an `images-not-extracted` warning that names how many images were counted and left out. |
| a document pandoc served | 2026.12.1 | Read the images as assets, not as text. Pandoc's images are extracted now: each one becomes an asset and a `figure` block that links it, and the paragraph text no longer carries the inline `data:` URI — the payload used to be in the text AND in the asset, twice over. The Markdown projection renders a figure as `![alt](path)` when the assets were written to files (`--assets-dir`) and as the alt text otherwise. |
| a list in the document | 2026.12.1 | Count the items, not the list. A `list` block is ONE item, and it says what it is: `list_type` (bullet or ordered), `item_index` (its ordinal) and `level` (its nesting depth). The Markdown projection renders the marker from those, so a bulleted list comes out as a list instead of unpunctuated paragraphs. A backend whose model cannot tell a bullet from a number leaves the keys out rather than inventing a marker. |
| a document LiteParse served, with a running header | 2026.12.1 | The header is a block now. A repeated line in the top or bottom margin band used to be dropped; it is typed as a `header` (or `footer`) block instead, so it leaves the body flow without vanishing from the document. |
| `parsecraft[docling]` and a pinned `docling-rs` | 2026.12.1 | Let the extra bring the engine, or raise your own pin. The extra now requires `docling-rs>=2.86.14` — the first published engine that states the OCR-availability fact on its conversion result — so the adapter no longer matches the engine's warning text for it, and a pin below 2.86.14 no longer resolves together with the extra. Nothing else changes: the same formats are read, and the warning the engine prints is still replayed to your stderr. |
| a file with an unknown suffix | 2026.10.14 | Nothing, unless you relied on the refusal. A source whose suffix is unknown — or which has none — is sniffed now: text is converted as `text/plain`, and binary still exits `2`. Before this, any unknown suffix was rejected as an unsupported source. A script that fed a text file with an odd extension and expected it to fail now gets a conversion; a file whose bytes are not text still fails the same way. Non-UTF-8 text is decoded heuristically and always warns (`text-encoding`). |
| OCR being implicitly off | 2026.11.1 | Nothing, unless you relied on it. OCR permission is now derived from `EnvironmentInfo.ocr_backends` — the registered OCR-family backends whose dependency group is installed or whose engine is usable — instead of an `ocr-` extra-name prefix that no extra ever carried. So installing `parsecraft[ocr]` or `parsecraft[surya]` now permits OCR where it previously never did, and on a host with no OCR harness an image-only page is planned onto an installed OCR-capable parser (`docling`, `marker`, `mineru`) with `intent=ocr` rather than degrading to native. Permission is not capability: whether a permitted backend runs is still decided by the existing GPU and VRAM gate, so installing `[ocr]` on a host without a usable GPU changes nothing. Pass `--no-ocr` to keep the old behaviour. |
| the degradation reason on a blank page | 2026.11.1 | Nothing, unless you match on the text. A page that was simply empty no longer reports a cause it cannot have: the reason reads `page 1: blank page: no text or images to lose; first pass native-text` where it used to open with `OCR unavailable (…)`, so a consumer that keyed on that phrase no longer sees it — and no longer mistakes "the host cannot OCR" for "there was nothing to read". The code does not move — `degraded-blank-page`, score `0.0` — so anything keyed on the code is unaffected; only the sentence changed. |
| the model or conversion cache | 2026.11.8 | Move it yourself, or let it re-download. The cache root moved from the platform user-cache directory (`%LOCALAPPDATA%\parsecraft` on Windows) to `~/.cache/parsecraft` on every platform. Nothing is lost — the cache is disposable — but a script that pins a path, or a `PARSECRAFT_CACHE_DIR` override, still points at the old location until you change it. |
| the global config file | 2026.11.8 | Copy it. The global file moved from the platform config directory (`%LOCALAPPDATA%\parsecraft\config.toml` on Windows) to `~/.config/parsecraft/config.toml` on every platform; parsecraft reads only the new location, so an unmigrated file is ignored rather than half-read. |
| recorded licence acceptances | 2026.11.8 | Nothing, once. An acceptance recorded by an older version (the store lived inside the model cache) is still read — from the old platform location when the paths differ, which is the case on Windows and macOS — so a conditional-licence backend stays accepted. Re-accept once to have the record written to `~/.config/parsecraft/license-acceptances.json`. |
| `convert` stderr on OCR pages | 2026.11.1 | Nothing — additive. A `degraded-empty-output` quality signal, and a matching stderr line, now appears when an OCR-capable parser returns no blocks for a page that needed OCR and reported no diagnosis of its own; the constant `DEGRADED_EMPTY_OUTPUT_CODE` is exported from `parsecraft.pipeline`. Exit codes are unchanged: a document where every pass failed still exits 1 on the distinct `pipeline-all-passes-failed`, and an adapter that explained itself (for example docling with OCR models missing) reports through its own page diagnostic instead. |
| `[routing] engines` in your configuration | unreleased | Read it as a DECLARATION, not as the engine set. The names listed are engines to count as AVAILABLE, and they are added to the host's probed engine set instead of replacing it — so a host with LibreOffice keeps it, and a declaration can add an engine the probe cannot see. The accepted names are the registry's own vocabulary at both levels, so a format-scoped engine (`libreoffice`) is now a valid name; an unknown name still fails `config check`. A library consumer that used this key to RESTRICT the engine set now widens it instead: pass the exact set you want as the new `installed_engines` argument of `RoutingSettings.routing_constraints(...)`, which carries the host's facts. |
| a dropped backend's reason | unreleased | Match on the code, not on the sentence. A run that never probed the host (a configuration-driven routing without host facts) now says "the X engine is not provisioned for this run" where it used to say "the X engine is not installed on this host" — the second sentence was a claim about a host the run never looked at. The reason code (`engine-missing`) is unchanged, and a run that DID probe the host keeps the old sentence. |
| `RoutingConstraints` | unreleased | Nothing — additive. The model gained `engines_probed` (whether the engine set is the host's probed answer or a configuration's declaration) and the class attribute `REPORTING_ONLY`. The field shapes the exclusion message only: it changes no eligibility and no output, and it stays out of the conversion-cache key, so no cached artifact is invalidated. |

Per-release behaviour changes are in the GitHub release body. The body is written
by an opt-in AI step; when that step is not configured it carries only the
compare link, which still lists every commit and its message.

## From source

Use a checkout when contributing or testing unreleased changes. Clone and sync:

```bash
git clone https://github.com/jr2804/parsecraft.git
cd parsecraft
uv sync --dev
uv run parsecraft backends
```

Or use mise, which also installs the pinned tool versions:

```bash
git clone https://github.com/jr2804/parsecraft.git
cd parsecraft
mise dev
uv run parsecraft backends
```

`mise dev` writes the virtual environment created by uv. Activate it with
`source .venv/bin/activate` (POSIX) or `.venv\Scripts\activate` (Windows) if
you prefer `parsecraft` over `uv run parsecraft`.

## Verify the install

```bash
uv run parsecraft --version
uv run parsecraft backends
```

`parsecraft backends` prints `No backends registered.` on a fresh checkout —
no third-party backend is installed by default. Install the example backend to
see discovery working:

```bash
uv pip install examples/third_party_backend
uv run parsecraft backends
# example-echo             cpu              text
```
