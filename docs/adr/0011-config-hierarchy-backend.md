# ADR-0011: The configuration merge is a library, not in-house code

Date: 2026-12-06
Status: Accepted (amends ADR-0001 §5; the `ConfigEngine` surface and the
application's layer order are unchanged apart from the removed migration and
warning APIs)

## Context

ADR-0001 §5 chose Route A — `pydantic-settings` for validation,
`platformdirs` for the default directory, `tomlkit` for reads and writes — and
wrote the layered merge, provenance and discovery in-house. Its stated premise
was that no off-the-shelf library satisfied the contract: per-key provenance,
strict schema validation, declaring-file-relative paths, `${VAR}` secrets, and
whole-file layers.

The in-house merge accumulated the machinery that premise implied:
`_values`/`_origins`/`_leaf_sources`, a layer walk, a shape-change rule that
prunes the other side's provenance prefix, an alias rewriter, and a
style-preserving migration writer. The migration path had no production
caller and no CLI command; the alias parameters existed only for tests. The
discovery side had grown a single hard-coded pair — the global file and
`./parsecraft.toml` — with no notion of the `conf.d` fragment layout the other
tools in the workspace use.

`config-hierarchy` 2026.12.4 now meets the merge half of that contract:

- TOML files merge first-wins with per-leaf `Setting`/`Overridden` provenance,
  including the winning path for every effective leaf;
- arrays of tables stay a leaf, and a table/scalar shape disagreement is
  reported rather than silently rewritten;
- `env_layer` and `cli_layer` produce synthetic layers that participate in the
  same merge and report a stable origin;
- `Hierarchy` discovers a project/local/user layout with `conf.d` fragments,
  and `load` accepts already-parsed `ConfigFile`s, so an adapter never has to
  re-implement the merge;
- it ships `cp313-abi3` plus `cp314-cp314t` and `cp315-cp315t` wheels on every
  platform ParseCraft publishes for, so the free-threaded gate (pc-clt) closes
  by adoption rather than by an exclusion.

## Decision

**1. Keep the merge-facing surface; replace the backend.** `ConfigEngine`, the
`ConfigLayer` order (`default → global → project → env → cli`), the
`ConfigSource`/`ConfigShowEntry` models, strict `ConfigSchema` validation,
`${VAR}` secrets and declaring-file-relative `path_keys` stay as documented.
`engine.py` delegates merging to `config-hierarchy` through one adapter module,
`backend.py`, which is the **only** place the last-wins → first-wins reversal
lives.

**2. Env and CLI are layers, not special cases.** `read_env()` and `set_cli()`
build synthetic `ConfigFile`s (`<environment>`, `<command line>`) and merge
them in the same walk as the file layers. The env layer lowercases the whole
remainder after `PARSECRAFT_CONFIG_`, leaves included, which is the behaviour
pydantic-settings had.

**3. Drop the migration machinery.** `migrate()`, `env_aliases`,
`deprecated_aliases`, the alias warnings and the `tomlkit` dependency are
removed. Nothing in production called them, and keeping a second writer for a
file the engine otherwise only reads was a maintenance surface with no user.
`ConfigWarning` went with them: nothing emitted one, so the
report no longer carries a warning channel.

**4. Discovery is the application's policy, not the library's default.**
`build_engine(None)` asks for `Hierarchy.for_app(APP_NAME, search_parents=False,
system_root=None, use_xdg=False)` and replaces `user_dirs` with the absolute
`~/.config/parsecraft` (`paths.config_root()`), so:

- project candidates come from the working directory only; a parent directory
  is never searched, and nothing is read from `/etc`;
- the project scope reads, highest first, `.parsecraft.local.toml`,
  `parsecraft.local.toml`, `.parsecraft.toml`, `parsecraft.toml`, the
  `.config/parsecraft/` variants (`.config.local.toml`, `config.local.toml`,
  `.config.toml`, `config.toml`), then `conf.d/*.toml` in reverse lexical
  order (`20-*` over `10-*`);
- the user scope reads `~/.config/parsecraft/config.local.toml`,
  `config.toml`, then `conf.d/*.toml`, in the same order;
- only existing files participate, so a missing file is not an error.

An explicit `--config-file PATH` (or a library `config_files` sequence)
replaces the **project scope** with exactly those files, preserving the
documented later-file-wins rule; the user scope is still read first. A
consumer-supplied vault file remains explicit and is never discovered.

**5. A floor, not a pin.** `pyproject.toml` declares
`config-hierarchy>=2026.12.4`; the 2026.12.4 release is the first with the
free-threaded wheels and the `ConfigFile` constructor the adapter uses.

## Consequences

- One merge implementation, one provenance model, one discovery layout. A
  behaviour change in merging or provenance arrives as a dependency update with
  an upstream changelog, not as a local rewrite.
- `parsecraft.toml` outranks `.config/parsecraft/config.toml` and `conf.d`
  because the library treats explicit project files as more specific than the
  project directory. The layout is therefore "project file first, fragments
  below it", not the other way around; the docs and the example state it.
- `--config-file` no longer means "swap one path for `./parsecraft.toml`"; it
  means "replace the discovered project scope". The global file still loads.
- The package keeps a small dependency the wheel resolution must satisfy on
  every extra. The 2026.12.4 wheels cover the 3.13 abi3 and 3.14t/3.15t cells;
  a future release that drops one is a `KNOWN_GAPS` decision, not a silent
  break.
- A consumer that called `ConfigEngine.migrate()`, passed `env_aliases` or
  `deprecated_aliases`, loses those APIs. No CLI command exposed them; the
  Upgrading row names the replacement (rename the key in the file).

## Verification

- `tests/config/merge_contract.json` replays 19 fixtures (scalars, tables,
  lists, arrays of tables, shape disagreements, unicode) through the new
  backend and asserts both the merged snapshot and per-leaf provenance; the
  fixtures were generated from the pre-adoption engine.
- `tests/config/test_layer_order.py` pins later-file-wins, duplicate-path
  registration and the array-of-tables leaf rule.
- `tests/config/test_backend.py` pins env lowercasing, the `<command line>`
  sentinel, the table filter and the `ConfigFileError` wrapper.
- `tests/cli/test_config.py` pins the discovered layout, `conf.d` order, the
  absence of parent search, and the explicit-file replacement.
- `mise run all` (100% coverage, lint, typecheck, docs, spelling, actionlint,
  source guard) is the release gate.

## Related

- Beads: `pc-3oj` (epic), `pc-3oj.1` (merge/provenance), `pc-3oj.2`
  (env/CLI layers), `pc-3oj.5` (retirement and docs), `pc-3oj.6` (Upgrading
  rows), `pc-clt` (free-threaded availability).
- ADR-0001 §5 (Route A: the stack this decision amends).
- `src/parsecraft/config/AGENTS.md` (the local contract).
