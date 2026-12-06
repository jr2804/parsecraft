# AGENTS.md — FILES

Single source of truth for paths, config keys, and naming conventions.
Kept compact — agents hallucinate less when they know where definitions live.

## Pattern

- One file owns each class of definition (paths, config defaults, enums).
- Import from that file. Never hard-code values in other modules.
- Variables that address files get `_file` suffix; directories get `_dir`.

## Project-specific sources of truth

| What                   | Where                                                           | Key names                                       |
| ---------------------- | --------------------------------------------------------------- | ----------------------------------------------- |
| Package source root    | `src/parsecraft/`  | `__init__.py`, `__about__.py` (version)         |
| Runtime storage dirs   | `src/parsecraft/paths.py`                        | `cache_root()`, `config_root()`, `models_cache_dir()`, `conversions_cache_dir()`, `temp_dir()`, `global_config_file()` |
| Configuration engine   | `src/parsecraft/config/engine.py` + `backend.py` | `ConfigEngine` (public surface), `merge_layers` (the only first-wins reversal), `read_toml`, `leaf_settings`; discovery lives in `src/parsecraft/cli/config.py` |
| CLI entry points       | `src/parsecraft/cli/`            | `app.py` (Typer app), `args.py`, `commands.py`  |
| Test suite             | `tests/`                                                        | `test_*.py`, `conftest.py`                      |
| Issue tracker (beads)  | `.beads/`                                                       | `bd` CLI, issue prefix `pc`                     |
| Board publish guard    | `scripts/rule9_guard.py` + `scripts/rule9_denylist.sha256`     | `mise run board-guard` / `board-publish` / `source-guard` |
| OCR raster-quality gate | `scripts/ocr_cer.py` + `tests/fixtures/truth/`              | `mise run ocr-cer`; hand-authored truth, one file per fixture |
| OCR raster admission (measured envelope) | `src/parsecraft/backends/ocr/_models.py`           | `MEASURED_VRAM_GB`, `*_ENVELOPE`; the pages a backend converted and the pages it died on |
| Git hooks              | `.beads/hooks/`                                                | `core.hooksPath`; mode 755 or git ignores them |
| Project metadata       | `pyproject.toml`                                                | `[project]`, `[tool.pytest.ini_options]`        |
| Linter/formatter       | `ruff.toml`                                                     | Ruff rule selection, line length                |
| Type checker           | `ty.toml`                                                       | ty strictness                                   |
| Markdown linter        | `.config/rumdl.toml`                                            | `line-length`, `flavor`, disabled rules         |
| mise tasks             | `.config/mise/config.toml` + `.config/mise/conf.d/*.toml`       | `[tasks.dev]`, `[tasks.test]`, ...              |
| Copier answers         | `.copier-answers.yml`                                           | Template version + answers (regenerated)        |
| Pre-commit config      | `.pre-commit-config.yaml`                                       | Hook list                                       |
| MCP server config      | `.config/mise/conf.d/mcp.toml`                                  | `[tasks.add-mcp-servers]`; manifest is `.config/mise/data/dev-features.csv` |
| Skills install task    | `.config/mise/conf.d/skills.toml`                               | `[tasks.add-skills]`; manifests are `.config/mise/data/dev-features.csv`, `.config/mise/data/skills.csv` |
| Agent scratch space    | `.tmp/` (gitignored; see the temp-file rule in `POLICIES.md`)   | One subdirectory per task or bead, e.g. `.tmp/pc04u/` |

## Naming conventions

- **Repository name** (`project_slug`): kebab-case (`my-project`)
- **Python package** (`package_slug`): snake_case (`my_project`)
- **Layout**: `src/parsecraft/`
- **Test files**: `test_<module>.py`
- **Template files** (in source template): `filename.ext.jinja` — the `.jinja`
  suffix is stripped on generation
