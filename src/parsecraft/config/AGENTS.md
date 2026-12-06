# AGENTS.md — src/parsecraft/config/

Generic layered configuration engine (ADR-0001 §5, ADR-0011).

## Purpose

Provide a self-contained, vendorable config engine: ordered layers, per-key
provenance, secret placeholders, and strict schema validation. It carries no
document, format, model, or pipeline concepts.

## Ownership

- `models.py` — `ConfigLayer`, `LAYER_ORDER`, `ConfigSource`,
  `ConfigCheckReport`, `ConfigShowEntry`, `ConfigSchema`.
- `engine.py` — `ConfigEngine`: registration, validation, secrets, paths,
  reports. It does not implement the merge.
- `backend.py` — the adapter over `config-hierarchy`: TOML reads, layer
  merging, and the leaf/provenance walk. The upstream library is the one merge
  implementation (ADR-0011).
- `errors.py` — `ConfigError` hierarchy.
- `__init__.py` — curated re-exports (keep `__all__` sorted).

## Local Contracts

- **Self-contained.** Zero imports from `parsecraft.ir`, `parsecraft.backends`,
  `parsecraft.cli`, or any other ParseCraft package. The module must stay
  splittable or vendorable (ADR-0001 §5).
- **One reversal point.** `config-hierarchy` merges first-wins; our documented
  layers are later-wins. `backend.merge_layers` reverses the ascending layer
  sequence exactly once. Never pre-reverse at a call site, and never sort or
  re-reverse inside `ConfigEngine`.
- **Layer precedence is fixed:** `default → global → project → env → cli`
  (`LAYER_ORDER`). Later layers override earlier ones; every effective leaf
  records a `ConfigSource`.
- **A file layer can hold several files.** `read_files(layer, paths)` merges
  them in registration order: a later file wins per key, and every effective
  leaf keeps the `ConfigSource` of the exact file that set it (so `config
  show` reports `project:<path>` per key) while `path_keys` resolve against
  that declaring file. `read_file` replaces the whole layer, and an empty
  `paths` sequence leaves the layer empty.
- **Env and CLI are synthetic layers**, not a post-merge patch:
  `read_env()` / `set_cli()` build a `ConfigFile` (`<environment>` /
  `<command line>`) that joins the same merge walk. The env layer lowercases
  the whole remainder after `PARSECRAFT_CONFIG_`, leaf included. Setting an
  empty env/CLI layer removes it.
- **Leaf means non-table.** Provenance covers settings whose value is not a
  table. A TOML array of tables is a list and stays a leaf; a table itself is
  pruned by `backend.leaf_settings`.
- **Env is read explicitly** by `read_env()`; `ConfigSchema` disables native
  pydantic-settings sources so nothing bypasses provenance.
- **Paths resolve against the declaring file**, never CWD (ADR-0001 §5). Keys
  listed in `path_keys` resolve relative to the source file's directory.
- **Secrets are references, never literals.** `${VAR}` placeholders resolve from
  the environment; a missing variable raises `ConfigSecretError`.
- **No migration writer, alias rewriting, or warning channel.** `migrate()`,
  `env_aliases`, `deprecated_aliases` and `ConfigWarning` were removed with
  ADR-0011: they had no production caller or producer, and the engine only
  reads files. Rename a key in the file instead.
- **Global directory comes from platformdirs** (`global_config_path`), never a
  hard-coded XDG or `~/.cache` path. The engine stays vendorable and
  platform-appropriate; an explicit `global_config_dir` argument overrides the
  default, and ParseCraft passes its own home-relative config root
  (`~/.config/parsecraft`) so the application does not use the OS
  application-data directory (pc-3f5).
- **Snapshots are deterministic:** `snapshot()` sorts keys recursively.

## Work Guidance

- **Discovery is the caller's policy.** `ConfigEngine` takes registered file
  layers; it never discovers paths itself. `cli/config.py` owns the mise-style
  layout (`Hierarchy.for_app`, no parent search, no system scope, absolute user
  dir) and the explicit-`--config-file` replacement; see ADR-0011 §4.
- **Keep `parsecraft.toml.example` in sync.** Any change here — and any change
  to the schema this engine loads (`ParsecraftConfig` in `cli/config.py`) —
  must be checked against `parsecraft.toml.example` in the project root and
  updated when keys, defaults, locations, or semantics shift. The guard test
  `test_example_config_matches_the_schema` (tests/cli/test_config.py) fails
  when a schema key is missing from the example; comment and semantic drift
  stay on the editor.
- Adding a layer or source means updating `LAYER_ORDER`, `_effective`, and the
  provenance tests together.
- Keep helpers pure and module-level; `ConfigEngine` methods record state only.
- **The merge contract is pinned, not rewritten.** `tests/config/test_merge_contract.py`
  replays the 19 fixtures in `merge_contract.json` (generated from the
  pre-adoption engine) whenever the adapter or the upstream version moves; a
  snapshot diff is a behaviour change that needs an ADR-0011 review, not a
  fixture edit.
- Strictness lives in the schema (`extra="forbid"`); surface failures as
  `ConfigValidationError` with the dotted location.

## Verification

`mise test` — `tests/config/` (engine, backend, layer order, merge contract)
and `tests/cli/test_config.py` (discovery and command output). 100% coverage is
enforced; new branches need tests. `mise lint` and `mise typecheck` must stay
clean.

## Child DOX Index

None.
