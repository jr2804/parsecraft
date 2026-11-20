# AGENTS.md — ONBOARDING

Read this when starting a new session. After first read, only revisit when
project structure or tooling changes significantly.

## Project

Document intelligence: convert any document into typed structured chunks, with Markdown as a deterministic projection Full docs at `README.md` or `docs/`.

## Quick start

```bash
mise dev        # install dependencies (uv sync --dev)
mise test       # run pytest with coverage
mise lint       # ruff + ty + codespell
mise format     # ruff format + isort + pyreorder
mise all        # test + lint + format in one pass
```

## Entry points (read these first)

| File / Section | Why |
| -------------- | --- |
| `AGENTS.md` | Root rail — rules + `.agents/` index |
| `.agents/POLICIES.md` | Boundaries, priorities, verification |
| `.agents/FILES.md` | Source-of-truth locations for this package |
| `pyproject.toml` | Dependencies, pytest config, build backend |
| `.copier-answers.yml` | Template answers (regenerated on `copier update`) |

## Layout

- **`src/parsecraft/`** — primary package source (src layout)
- **`tests/`** — pytest suite (100% coverage gate)
- **`src/parsecraft/cli/`** — Typer CLI
- **`docs/`** — Zensical / MkDocs Material documentation
- **`.config/mise/`** — task runner config (`config.toml` + `conf.d/` fragments)

## Where to dig deeper

- `docs/` — user-facing documentation
- `.agents/HISTORY.md` — past decisions and rationale
- Source-tree AGENTS.md files — local contracts for each area

## Tooling

Dev-time tool inventory (MCP servers, skills, CLIs, gate commands) lives in
`.agents/TOOLS.md` — read it when you need a tool, not a rule.

Install/manage MCP servers and skills via `mise run add-mcp-servers <agent>`
and `mise run add-skills` (manifests + installer documented in TOOLS.md). The
agent token is `add-mcp`'s own name (`claude-code`, `opencode`, `pi`, ...); an
unrecognised one fails every registration in the run.

## Beads

The issue tracker lives in `.beads/` and syncs to `refs/dolt/data` on the
git origin. A clone has no local database — `bd init --non-interactive
--init-if-missing` materialises one from the remote's ref. That same command
rewrites the root `AGENTS.md`; see **Git hooks** in `.agents/TOOLS.md`.

**Publishing the board goes through the rule 9 guard**: `mise run
board-publish`. `.beads/config.yaml` sets `no-push: true`, so a bare `bd
dolt push` or `bd sync` skips the push — the board is a published artifact,
and a name written into a bead body ships with it (root `AGENTS.md` rule 9).
The guard greps the board (current state and full history) and refuses to
publish a forbidden name.

**The shipped surface is gated the same way**: `mise run source-guard` scans
the tracked files the wheel, the sdist and the docs site are built from, and
prints file and line — never the forbidden name. The residue it once reported
is closed (`pc-agt`), so it exits zero on a clean tree — and `board-publish`
now refuses to push while it would not.
