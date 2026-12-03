# AGENTS.md — POLICIES

Always applicable. Boundaries, priorities, verification, checklist.

## Priorities

1. Correctness
2. Evidence
3. Safety
4. Minimal changes
5. Consistency
6. Performance

## Boundaries

- NEVER fabricate paths, commits, APIs, config keys, env vars, test results,
  or benchmark numbers. If you don't know, say so.
- NEVER guess at command names, flags, or paths. Read source or run `--help`.
- NEVER add secrets, API keys, or tokens to files. Use env vars.
- NEVER run destructive commands (`rm -rf`, `git reset --hard`,
  `git push --force`) without explicit confirmation.
- NEVER delete or move files without explicit instruction.
- NEVER create temp files in project root. Use the gitignored `.tmp/`
  (one subdirectory per task or bead, e.g. `.tmp/pc04u/`). Never use
  `C:\Windows\Temp` or any path outside the repository: the user has banned it
  explicitly, and an off-repo scratch dir outlives the task that made it.

## Change constraints

- Minimal, surgical edits. Preserve existing style.
- **Run Python through `uv`, never a bare `python3`** (user directive
  2026-11-04): `uv run python ...` for a project script,
  `uv run --no-project python ...` for a standalone one. The project's tooling
  is `uv run` throughout, so a bare `python3` runs against whichever
  interpreter happens to be on PATH.
- **Progressive, never pinned** (user directive 2026-10-09): mise tools and
  dependencies track `latest`. When an update breaks the gate, fix the code or
  the dependency — never pin the tool back to the version that used to pass.
- No new dependencies without explicit instruction.
- No unrelated refactoring while fixing a bug.
- Optional extras / joint-resolution scope — see rule 10 in root `AGENTS.md`.

## Code quality

Universal defaults. Project-specific standards live in child AGENTS.md.

- **SRP** — one reason to change per module/function.
- **DRY** — check before adding. Extract on third occurrence (Rule of Three).
- **Redundant code** — remove dead branches, unreachable conditions, unused
  params/imports before finishing.
- **Decoded subprocess output names UTF-8** (`encoding="utf-8"`,
  `errors="replace"`), never the host locale: our children write UTF-8 (the
  CLI forces it), and a cp1252 host must not fail on a document's glyphs.
- **Duplication vs. abstraction** — prefer duplication over wrong premature
  abstraction.
- **No forward-referenced default arguments** — `pyreorder` stepdown reorders
  functions, so a default value must never name a function defined later; use
  `= None` and resolve in the body (call-time lookup is order-safe).
- **Imports must survive `pyreorder`** — `hoist_inline_imports` promotes a
  function-local import to module scope, so an inline import must be SAFE to
  hoist; cycle-avoidance, heavy and optional imports use call-time
  `importlib.import_module(...)` typed with a local `Protocol`, never a
  function-local import (examples/casualties: memories #1474/#1477,
  `backends/registry.py`, `tests/backends/test_marker.py`; gate:
  `test_offline_import.py`). `remove_type_checking` ALSO deletes an
  `if TYPE_CHECKING:` guard and hoists what it contained, so a
  `TYPE_CHECKING`-only import cannot express a one-directional layering edge
  either — either the edge is safe to make static (make it static) or it must
  go through `import_module` with no import statement for the sorter to move.
- No new code-quality tooling by default — opt in per project.

## Completion checklist

- Change solves the stated problem
- Relevant validation ran (or gaps stated)
- No unintended side effects or secrets exposed

## DOX authoring (keep AGENTS.md lean)

AGENTS.md and `.agents/` files share limited context. Bloat and duplication
are the failure mode.

### Where a rule lives

A rule goes in the **highest (most general) tier that fully applies**:

- Applies to **all code in the project** → `.agents/POLICIES.md` (default).
- Meaningful **only inside one subtree** → that subtree's `AGENTS.md`.
- Just helps navigation → the parent's Child DOX Index, nothing else.

### Reference, don't restate

A rule appears in **exactly one file**. Other files use a **pointer line**:
`<topic> — see <file>`. Never copy the rule, rationale, or example.

### Rule first, rationale second, never third

A DOX line is the rule. If a rationale is costly to rediscover, add one
short clause. No multi-paragraph explanations or code pairs — those belong
in a skill or `docs/`, linked once.

### Content rules

- **No tree views.** Generate on demand with `rg --files | tree-cli --fromfile`.
- **No history in AGENTS.md files.** Git log has routine history. Record only
  decisions costly to rediscover — in `.agents/HISTORY.md` (or
  `.agents/history/` for overflow archives). See **Implementation Plans**
  below for archiving completed plans.
- **No TODO lists.** Use issue trackers or beads.

### Bead shape

- **One epic per family**, the pieces as children (`bd update <child> --parent
  <epic>`). A parentless open bead is a family that was never named.
- **A closed parent may not keep an open child.**
- **Parking takes both**: `-s deferred` AND `--parent <parked-epic>` — either
  alone fails (deferred hides the reason, parent stays in `bd ready`).
- **Never block a child on its own epic** — the epic closes when its children
  close, making every close need `--force`.
- **Reparenting over an existing edge fails**: `bd dep remove` first.
- **`bd show` renders Markdown** — forward-slash paths in bead bodies.
- **Closed is closed**: file a follow-up, never rewrite a close reason.

## Implementation Plans

- Plans, refactoring plans, and design docs go in `.agents/plans/<feature>/`
  — NOT under version control (gitignored).
- Name descriptively with phase-number prefixes so file order matches
  implementation order, e.g. `01-sub-feature.md`, `02-next-sub-feature.md`.
- NEVER commit plans to git. They are mutable working artifacts.
- Shipped docs (user-facing guides, API references) go in `docs/` and
  ARE committed.

## Documentation

- When `.agents/HISTORY.md` grows too large, archive older entries to
  `.agents/history/`. Reference them from `.agents/HISTORY.md`.
- Completed plans (`.agents/plans/<feature>/`) may be archived to
  `.agents/history/<feature>/` for long-term reference.
- `.agents/history/` IS version-controlled (durable decision records).

## Size budget

- `.agents/` files: ≤ **120 lines** (always-injected context).
- Subtree `AGENTS.md`: ≤ **250 lines** (loaded cumulatively with parents).

Exceeding the budget signals restating instead of pointing, or hoarding
rationale. Cut first; split the subtree only as a last resort.

## Verification

```bash
mise all          # format-check + lint-check + test + typecheck + spell + docs + smoke + actionlint
mise test         # pytest with coverage gate (100%)
mise lint-check   # ruff only, never rewrites — the lint arm of `mise all`
mise lint         # ruff --fix — the explicit fixer
mise typecheck    # ty
mise spell        # codespell
mise actionlint   # GitHub Actions workflows — semantics (strategy/matrix keys), not YAML syntax
mise format       # ruff format + isort + pyreorder
mise format-md    # rumdl over docs/, .agents/, ./ (Markdown only)
mise format-check # verify the tree is formatter-canonical (CI runs this alone)
```

Land only on a green **repo-wide** `mise all`: per-file checks and `mise test`
alone are not evidence (they do not run lint/typecheck/format-check, and both
2026-10-09 red main tips came in that way). The formatters rewrite files, so
`format-check` — not the formatters — is what proves a committed tree is
canonical. The same split applies to lint: `lint-check` gates, `lint` fixes.
**No task inside `mise all` may write to the tree it validates** — a fixer in
the gate silently makes the validated tree not the caller's tree, and the gate
then greens a tree nobody wrote.

Pre-commit hooks (`.pre-commit-config.yaml`) run a subset of the above on every
commit, chained through the bead hook — see **Git hooks** in `.agents/TOOLS.md`.
Run `pre-commit run --all-files` to check the whole tree.

**Boundary code gets real-object tests, always.** A seam that talks to an outside
engine (a backend adapter's handoff, a judge wire call, a storage format) must be
exercised against the real object at least once — a stub proves the wiring, not
the interface. The liteparse vector-graphics crash of 2026.10.7 shipped with
100 % coverage on top of an untested seam: the suite built the parsed structure
*after* the handoff, so the function that reads liteparse's real
`VectorGraphics` dataclass never executed. Coverage counts lines; it says nothing
about whether the lines match reality.

Three rules that follow, all binding:

1. **Never take a fixture's shape as the library's shape.** Recorded CLI JSON
   dumps, published examples and stubs are *not* the object in memory — a JSON
   dump and a dataclass are different interfaces. Construct the record with the
   library's own types (guarded by `importorskip`) so an upstream change fails
   in the suite, not in a consumer's conversion.
2. **A new opt-in CLI path gets a real run before it ships.** `mise smoke`
   converts a real document through every opt-in path with the real engines
   (offline, base deps only, seconds). It is part of `mise all`, so a new path
   that crashes against reality cannot reach a release.
3. **Run it once yourself.** A hand-built `_ParsedPage`-style test object plus a
   monkeypatched parse function is not evidence the path works — it is evidence
   the code after it works.

**A flag that cannot reach what it claims is worse than no flag.** Verify a new
CLI flag end to end — flag → parse → execute → the object the backend receives —
before shipping it. `--text-classifier` shipped, parsed, was documented, and
changed nothing but the cache key because the executor dropped it before building
the `ConversionRequest` (pc-9p6.5, pc-c54); the proof was two runs whose output
files hashed identically with and without the flag.

**Never `git add -A` or `git add .` here.** Stage explicit paths. Worker
worktrees and the main checkout both carry `.tmp*` scratch files by convention
(commit messages, bead bodies, probe scripts), and a blanket add commits them —
it happened once and had to be amended out of history. Canonical scratch home is
`.tmp/` (see the temp-file rule above); `.tmp*` covers older names still in
circulation.

**The release marker is a property of the HEAD commit message, not of a push.**
`release.yml` tags, publishes and deploys unless the pushed head commit's full
message contains `[skip release]` — it cannot see the individual commits behind a
merge. Every merge commit and every non-merge commit intended for the tip must
carry it. `mise run release-check` reads the same field the workflow reads and
exits non-zero when a push of `main` would release; use
`mise run release-check-intent` to declare a milestone. On 2026-10-30 eight merge
commits and one fix commit reached `main` without the marker — nothing failed and
nothing warned, so a user push at that moment would have released a half-finished
tree. A green `mise all` says nothing about this: it stays passable on a
deliberate release commit, which correctly omits the marker.

## Response format

Concise and specific. No filler, intros, or restated requirements.
Answer direct questions directly.

For review/debugging/analysis: findings with references, conclusion,
approach. Mention caveats.
