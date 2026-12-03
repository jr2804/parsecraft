# AGENTS.md — src/parsecraft/

Primary package source (src layout).

## Purpose

Document intelligence: convert any document into typed structured chunks, with
Markdown as a deterministic projection.

## Ownership

- `ir/` — canonical intermediate representation + Markdown projection
  (see `ir/AGENTS.md`).
- `backends/` — backend protocol + registry (see `backends/AGENTS.md`).
- `config/` — self-contained configuration engine, Route A (see
  `config/AGENTS.md`); zero imports from the rest of the package.
- `assets/` — model-asset manager: downloads, cache, license records (see
  `assets/AGENTS.md`).
- `adapters/` — input adapters and opt-in IR attribution (see
  `adapters/AGENTS.md`).
- `routing/` — deterministic auto-mode planner: analysis signals → intent →
  eligible backend candidates, with injectable judge and OCR-need classifier
  seams (see `routing/AGENTS.md`).
- `pipeline/` — routing executor: plan → per-range dispatch → fallback passes →
  aggregate (see `pipeline/AGENTS.md`).
- `environment/` — host probe (installed extras, GPU/VRAM) → `RoutingConstraints`
  bridge (see `environment/AGENTS.md`).
- `providers/` — optional judge and OCR-need classifier provider
  implementations, resolved from a `provider/model` string and imported lazily
  (see `providers/AGENTS.md`).
- `benchmark/` — reproducible backend benchmarks over real documents (see
  `benchmark/AGENTS.md`).
- `cli/` — Typer CLI; commands are plain functions in `commands.py`,
  registered in `app.py` (never decorators in `commands.py`, never import
  `app` there — circular import breaks pyreorder). `config.py` owns
  `ParsecraftConfig` and its `[routing]` section:
  `RoutingSettings.routing_constraints()` is the one
  config→`RoutingConstraints` construction path (library consumers must not
  re-derive the mapping), and backend/engine name validation lives there
  because `config/` cannot import the registry. The engine names it accepts
  are the registry's own vocabulary at BOTH levels (`required_engine` and
  every `format_engines` value — `backends.declared_engines`), and the
  method carries the HOST's engine facts (`installed_engines`, the
  counterpart of `installed_extras`): the configured names are DECLARATIONS
  that count as available and are added to the host's set, never a
  replacement of it (upstream issue #11 — the key could not name a
  format-scoped engine at all, and the set it produced replaced the host's
  facts instead of extending them). Schema changes to
  `ParsecraftConfig` must keep `parsecraft.toml.example` in the project root
  in sync (rule owned by `config/AGENTS.md`; guard test in
  `tests/cli/test_config.py`). `config.py` also owns the run-scoped
  effective configuration (`config_scope()` / `effective_settings()`): the
  judge spec, the judge endpoint, the text-classifier spec and the request
  timeout read it, so they cannot disagree with the routing constraints the
  caller derived from the same settings (pc-8e6). `output.py` owns the CLI's
  output channels: the one output-encoding policy (`app._callback` forces UTF-8
  on stdout/stderr before every command, because a document's glyphs (U+25AA in
  a projection) crashed a redirected cp1252 stdout and lost the conversion;
  file writes pass `encoding="utf-8"` explicitly at their own call sites) and
  the `parsecraft.assets` info channel — first-use download notices routed to
  the current stderr, never stdout.
- `paths.py` — the storage-location policy, the one owner of every runtime
  directory: `cache_root()` (`~/.cache/parsecraft`) for models, conversions
  and scratch space, `config_root()` (`~/.config/parsecraft`) for the global
  config file and licence acceptances. Home-relative on every platform - the
  OS application-data directory (`%LOCALAPPDATA%` on Windows) is not used,
  because it buries the files deep in the user profile. Every package
  resolves its directories here; no module may pick a location of its own
  (two named exceptions: the config engine, which keeps platformdirs as its
  vendorable default and takes an explicit `global_config_dir` instead, and
  `paths.legacy_models_cache_dir()`, a migration probe that names the
  pre-2026.11 platform location so a licence store written there is still
  read).
- `__about__.py` — package metadata; `__version__` re-exported from
  `parsecraft.__init__` (distribution metadata, fallback `0.0.0`).
- `py.typed` — PEP 561 marker; must stay in the wheel
  (`tests/test_packaging.py`).

## Local Contracts

- Dependency policy: `pyproject.toml` `[project] dependencies` = core only
  (offline-clean); everything heavy lives in extras. New dependencies need
  explicit instruction (`.agents/POLICIES.md`).

## Verification

`mise test` (100% coverage gate) · `mise lint` · `mise typecheck`

## Child DOX Index

- `ir/AGENTS.md` — IR schema + projection rules
- `backends/AGENTS.md` — backend protocol + registry rules
- `config/AGENTS.md` — configuration engine rules
- `assets/AGENTS.md` — asset-manager rules
- `adapters/AGENTS.md` — input-adapter rules
- `routing/AGENTS.md` — routing/auto-mode rules
- `pipeline/AGENTS.md` — executor rules
- `environment/AGENTS.md` — environment-probe rules
- `providers/AGENTS.md` — routing-judge provider rules
- `benchmark/AGENTS.md` — benchmark-harness rules
