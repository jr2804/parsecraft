---
title: CI and CD
---

## Continuous integration

`.github/workflows/ci.yml` runs on pushes to `main` and on pull requests to
`main`. The `quality` job gates `tests` and `docs`; the two extras-resolution
jobs run in parallel:

| Job | Runner | Runs |
| --- | ------ | ---- |
| `extras` | ubuntu, windows | `uv sync -U --all-extras --all-groups --all-packages --dry-run` on 3.13 (root `AGENTS.md` rule 10) |
| `extras-availability` | ubuntu, windows | every extra resolves on 3.14 and 3.14t; a recorded upstream wheel gap passes, anything else fails |
| `quality` | ubuntu | `mise lint-check` + `mise typecheck` + `mise spell` + `mise format-check` + `mise actionlint` |
| `tests` | ubuntu, windows | `mise test` (100% coverage gate) |
| `docs` | ubuntu | `mise docs` |

The macOS legs are not in this workflow at all — they live in
`ci-macos.yml`, see [the macOS leg](#the-macos-leg-has-its-own-workflow-it-cannot-hold-up-a-release).

`extras` verifies rule 10 (every optional extra must resolve jointly) on
CPython 3.13 alone. `extras-availability` extends the same assertion to the
3.14 and 3.14t (free-threaded) cells on all three OSes, and it **gates**: the
step runs `scripts/extras_availability.py`, which classifies the resolver
failure instead of tolerating all of them.

A missing artefact whose package is recorded in `KNOWN_GAPS` (with a reason
and a re-entry condition) is a notice and the cell passes — today that is
`onnxruntime` (no free-threaded macOS/Windows wheel, no sdist, reached through
`pymupdf`), plus `vllm`, `nvidia-cudnn-frontend` and `pynvvideocodec` on macOS
and free-threaded Linux. Anything else — a missing wheel nobody has recorded,
an unsatisfiable graph, a build failure — **fails the cell**, so a real rule 10
violation can no longer hide behind a familiar name. Tolerance is declared in
one list, never assumed by `continue-on-error` (which made every cause look
identical and trained readers to ignore the check).

Adding a gap means adding a `KnownGap` with its re-entry condition; the test
suite rejects an entry without one. The job runs the script through
`uv run --no-project` so the cell's own project resolution cannot kill the
step before it reports.

The `quality` job's `format-check` is the CI half of the local `mise all`
gate: it verifies that the committed tree is already canonical (`pyreorder
check`, `rumdl check`, `ruff format --check`, import order) and never rewrites
anything. The formatters themselves run only locally — a gate that only
reformats cannot detect drift, it just leaves it in the working tree for the
next run to rewrite again.

**No CI step runs a fixer.** The same rule applies to the linter, which is why
the step is `mise lint-check` and not `mise lint`: `lint` is `ruff check --fix`,
so a finding was repaired on the runner and the step exited `0`. Measured
2026-11-01 — a tree with an unused import plus a canonical block passed the
quality job while the local `mise all` rejected it, because the local gate uses
`lint-check` (pc-9p6.2) and CI had kept the original `mise lint`. A gate that
repairs what it gates can only fail on findings it cannot fix, and it validates
a tree the contributor never had. `tests/test_ci_gate_tasks.py` enforces this
mechanically: it loads each `mise <task>` a workflow invokes, reads that task's
commands from `.config/mise/`, and fails if any of them rewrites files — so a
future task cannot reintroduce the inversion by name alone.

`mise typecheck` runs in the `quality` job, **reported and never gating**
(user ruling 2026-11-04): ty's verdict depends on which extras are installed, so
a type finding must not block a release. The verdict is printed on every run,
and `mise all` still type-checks locally as a hard gate. (`extras-availability`
is a different thing and does gate: its tolerance is declared per recorded gap
rather than assumed, so a new blocker fails the cell.)

The job pins the environment it types against, and says so: the canonical dev
env that `mise dev` produced above (`uv sync --dev --all-groups --extra web`,
no heavy extras), never an all-extras one. The same commit types clean in the
dev environment and dirty in an all-extras one — the
`# ty: ignore[unresolved-import]` markers on the heavy imports are load-bearing
there and invert to `unused-ignore-comment` once the extra is present. The task
itself pins `VIRTUAL_ENV` to the project's venv, so the check is hermetic.

The test matrix:

| Python | OS | Notes |
| ------ | -- | ----- |
| 3.13 | ubuntu, windows | GIL-enabled builds |
| 3.14 | ubuntu, windows | |
| 3.15-dev | ubuntu | `continue-on-error` — allowed to fail |

The macOS cells (3.13, 3.14) and the macOS `extras-availability` cells
(3.14, 3.14t) live in `ci-macos.yml` — see below.

Free-threaded (`3.14t`) cells are **suspended** (ADR-0001 amendment, 2026-10-09):
heavy runtimes such as `onnxruntime` ship no free-threaded macOS/Windows wheels
and no sdist, so an extra cannot resolve there. They return unchanged once those
wheels exist.

Workflow hardening (enforced by `mise actionlint`, config in
`.github/jactionlint.yaml`): every `uses:` is pinned to a full-length commit SHA
(bumped deliberately, never by hand-edited tag), every job carries a
`timeout-minutes` bound, workflow permissions are minimal (`contents: read` in
ci.yml, per-job elevation in release.yml only where a job publishes), and
checkouts set `persist-credentials: false` unless the job pushes via git.

The `tests` job sets `MISE_AUTO_INSTALL=0`. The dev toolset is not needed by that
job (only uv plus the selected interpreter, and some tools lack wheels on the
newest interpreters).
The free-threaded runtime floor and CI matrix are recorded in
[ADR-0001](../adr/0001-phase-0-decisions.md).

### The macOS leg has its own workflow: it cannot hold up a release

A hosted macOS runner can be unavailable for an entire run: GitHub never hands
the cell to a runner and cancels it. The cell's own annotation says it —
*"The job was not acquired by Runner of type hosted even after multiple
attempts"*, plus *"Due to capacity constraints, jobs targeting macOS arm64
runners may experience longer queue times"* — and the run turns red although
no macOS code ever ran. Observed 2026-11-04 on push `cd37a0a`: four macOS
cells queued for 15 minutes with no runner and were cancelled, while every cell
that actually ran was green. The same wall returned on a full re-run of the
workflow and on every single-cell re-run.

**A macOS cell that times out (or never gets a runner) must not block the
release** (user ruling 2026-11-04). That could not be fixed inside `ci.yml`:
a job that is still waiting for a runner keeps the RUN open, so the release —
which waits for the ci run to complete — would wait for the macOS leg either
way. Keeping it in the same workflow would also leave the run's conclusion at
the mercy of a cell that never ran.

So the macOS legs live in their own workflow, `.github/workflows/ci-macos.yml`:
the two test cells and the two free-threaded `extras-availability` cells. It
runs on a **nightly schedule** and on **manual `workflow_dispatch`**, never on
every push or pull request: a starved cell then costs one nightly signal
instead of an email per commit. The release is triggered by `ci` and never by
`ci-macos`, so nothing macOS can do reaches it — not a timeout, not a capacity
cancellation, and not a macOS regression. **A macOS regression does not block a
release either**: it is reported on the nightly run, and the release proceeds.
The macOS leg is a signal, not a gate.

The macOS leg is neither skipped nor hidden: it runs the same steps as the
gated job (`tests/test_ci_macos_leg.py` pins that), and a manual dispatch runs
it on any branch. Its jobs carry bounded timeouts, and the test matrix sets
`fail-fast: false` so one starved or failing cell cannot cancel its sibling.

### Capacity-cancelled cells of the gated workflow are retried

A hosted macOS runner can be unavailable for an entire run: GitHub never hands
the cell to a runner and cancels it. The cell's own annotation says it —
*"The job was not acquired by Runner of type hosted even after multiple
attempts"*, plus *"Due to capacity constraints, jobs targeting macOS arm64
runners may experience longer queue times"* — and the run turns red although
no macOS code ever executed. Observed 2026-11-04 on push `cd37a0a`: four
macOS cells queued for 15 minutes with no runner and were cancelled, while
every cell that actually ran was green.

`.github/workflows/ci-retry.yml` re-runs exactly those cells once the **`ci`**
run on `main` has completed. The retry was built for the per-push macOS leg;
now that the leg is nightly/manual, it covers the gated `ci` workflow only, so
a starved nightly cell stays visible on its own run instead of spending the
retry budget.

| Cell state | Retried | Why |
| ---------- | ------- | --- |
| cancelled, **no runner was ever acquired** | yes | GitHub's runner capacity — the code never ran |
| cancelled after a runner was acquired | no | a timeout, or a human's decision; re-running it would undo that decision |
| failed | no | the code failed for a reason — the failure is the information |
| succeeded | no | it ran |

The retry can never turn a real breakage green: the failing cell stays
failed, so the run stays red. It only replaces the cells that never ran.

Exactly **one** cell is re-run per firing. GitHub accepts a cell re-run only
while the run sits in a terminal state, and one re-run puts it back in
progress — a second re-run in the same firing is refused with *"The workflow
run containing this job is already running"* (measured 2026-11-04). The next
firing happens when the run completes again, and takes the next cell.

Three guards bound the retries. The trigger accepts only a **push**-triggered
`ci` run on `main` — a pull-request run (including one from a fork whose
branch is named `main`) never reaches the re-run API, the same fork-pwn vector
`release.yml` closes — and only a run that did **not succeed**. The automatic
budget is finite (six re-runs per push, counted both on the run's attempt
counter and on this workflow's own firings for the push), so the retry can
never fight GitHub's runner capacity forever.

A run a **human interrupted** is left alone, and the two are told apart by the
cells, not by the run's conclusion: the capacity case cancels only cells that
never got a runner, while an interruption cancels a cell that had one. The
script therefore skips a run in which any cancelled cell carries a runner.

The run's conclusion is not the discriminator, and the reason is worth
recording: the capacity case concludes **`cancelled`**, not `failure` (measured
2026-11-04 — three macOS cells cancelled without a runner, every other cell
green, the run concluded `cancelled`). A `failure`-only guard would therefore
never fire in the very case it was written for.

## Release

`.github/workflows/release.yml` runs on every push to `main` (and manually via
`workflow_dispatch`):

1. Compute the next CalVer version `YYYY.M.N` from existing tags; reuse the tag
   already pointing at `HEAD` when present.
2. Create and push the annotated tag.
3. Build the wheel and sdist (`uv build`) and create a GitHub release with
   generated notes.
4. Publish to PyPI with trusted publishing (`pypa/gh-action-pypi-publish`,
   OIDC — no stored API token), skipping files that already exist.
5. Build the docs site and deploy it to GitHub Pages.

### Publishing the docs without a release

The site is the project's second published surface, and the README is its
landing page. A documentation change reaches GitHub with the push, but the
SITE is deployed by the release workflow — so without a way around it, every
doc fix would have to cut a version, and a version is a milestone.

The release workflow therefore takes a `docs_only` input on its manual
dispatch:

```bash
gh workflow run release.yml -f docs_only=true --ref main
```

That run builds the site and deploys it, and it does nothing else: the
`release` job is skipped (no version, no tag, no GitHub release), and
`publish-pypi` is skipped with it, because it needs the release job. The docs
deploy needs nothing from that job — it checks out the tree, builds the site
and publishes it — so the `needs` is an ORDERING (the site describes the
released version), not a data dependency.

The two paths never overlap: the release path fires on a push whose head
commit carries no `[skip release]` marker, and the docs path is a manual
dispatch. Both publish through the same workflow and the same `github-pages`
environment, and the workflow's concurrency group serializes them, so the two
never deploy the site at the same time.

**A failed Pages deploy is recoverable, and it fails in two known ways.** The
site is published as an artifact that the upload step creates and the deploy
step reads back through the API, and the two are not atomic: the listing is
eventually consistent, so a deploy that starts too soon finds nothing.

| Symptom | Cause | Remedy |
| ------- | ----- | ------ |
| `Found 0 artifact(s)` … `No artifacts named "github-pages" were found` | The deploy read the artifact list before the upload became visible (measured 2026-12-03, run `47106672512`: the upload reported success and the deploy found nothing 21 ms later; a run that waited 324 ms found it) | The deploy job now WAITS for the artifact to appear before it deploys. On an older workflow file, delete the run's artifacts and re-run the job |
| `Multiple artifacts named "github-pages" were unexpectedly found` | A re-run of the deploy job uploads a SECOND artifact under the same name, and the deploy refuses to pick one of several | Delete the run's `github-pages` artifacts, then re-run the job — or dispatch a fresh run |

Both are the operator's to fix, not the code's: the site build itself is the
step that fails least (it is the two API round-trips around it that race).

Two things belong to the release commit itself, before the workflow runs: the
**unreleased** rows of the Upgrading table are stamped with the version being
released (`| unreleased |` → `| <version> |` in
`getting-started/installation.md`), and the release body is written from the
durable list of consumer-visible changes — the board's release-notes bead —
not from the commit subjects alone. A commit subject says what changed; the
list says what a consumer must do about it, and it is dated by the release
that contains the change. A row left `unreleased` in a tagged commit ships a
table that misreports its own release.

The AI-notes step reads those stamped rows as well: it extracts the rows whose
release is the one being cut and puts them in the prompt ahead of the commit
list, so the summary carries the consumer-visible lines and not only the
subjects. The extraction is best-effort — an empty result leaves the summary
as it was, and the step is `continue-on-error` either way.

Between steps 3 and 4 the release body is rewritten: an optional AI summary,
a collapsible full commit list, and the compare link. That step is **opt-in by
operator configuration and off by default** — there is deliberately no built-in
model, because an unset variable means "keep this off", not "pick a model for
me". Two knobs, both required:

| Knob     | Kind     | Meaning                                |
| -------- | -------- | -------------------------------------- |
| `OPENROUTER_MODEL` | repo variable | model id to call; unset skips the step |
| `OPENROUTER_API_KEY` | secret | credential; the step notices and exits 0 without it |

The step is `continue-on-error`, so a router failure never fails a release. Two
outcomes look similar from the outside and are easy to confuse:

- **Step fails (or the model is rejected):** the body stays exactly what
  `generate_release_notes` produced — usually just
  `**Full Changelog**: …/compare/<previous>...<next>` with no per-commit
  detail, because this repo's commits are grouped into releases rather than
  listed. The release itself is intact; check
  `gh run view <id> --log | Select-String "AI release notes"` for the reason.
- **Model answers but the summary is unusable** (under 200 characters, or no
  heading and no list item — a moderation verdict like `User Safety: safe`
  arrives as a well-formed HTTP 200): the step prints a warning, emits nothing,
  and the generated changelog again stands.

A model id can disappear from a router's free tier without notice (upstreams
retire `:free` slugs and keep the paid one), which is the failure this step
reports most often. The fix is an operator run —
`gh variable set OPENROUTER_MODEL -b "<vendor>/<model>"` against a slug from
`https://openrouter.ai/api/v1/models` — never a workflow edit.

**Being listed is not being callable.** Three failures arrive as a slug that
looks fine in `/api/v1/models` and still refuses this step's request, all
observed on 2026.11.1 while replacing a retired slug:

| response | meaning |
| -------- | ------- |
| `403` `… is only available on agentic harnesses` | the free endpoint is gated to OpenRouter's app integrations; a workflow call never qualifies |
| `429` `temporarily rate-limited upstream` | the provider's own limit, shared anonymously — free capacity, not a config error |
| `503` `no upstreams available` | the provider was absent at call time |

So probe a candidate before setting the variable, with the request shape this
step uses (a single user message, no system prompt, no tools) and the same
quality guard — at least 200 characters carrying a heading or a list item:

```powershell
# OPENROUTER_API_KEY in the environment; MODEL from /api/v1/models
$prompt = 'Write release notes in Markdown with a heading and a bullet list from: - fix a bug'
$body = @{ model = $env:MODEL; messages = @(@{ role = 'user'; content = $prompt }) } |
  ConvertTo-Json -Depth 5
Invoke-RestMethod -Uri https://openrouter.ai/api/v1/chat/completions -Method Post `
  -Headers @{ Authorization = "Bearer $env:OPENROUTER_API_KEY" } `
  -ContentType application/json -Body $body |
  ForEach-Object { $_.choices[0].message.content }
```

A slug that answers there answers in the workflow. `nvidia/nemotron-3-ultra-550b-a55b:free`
is the slug in use as of 2026.11.1 for exactly this reason: it was the first
candidate that returned usable notes for a plain call.

Packaging reads the version through `uv-dynamic-versioning`; `[tool.uv.dynamic-versioning]`
declares the bare CalVer tag pattern because the default expects a `v` prefix.
The distribution version and `parsecraft --version` both come from the installed
package metadata.

Release and distribution decisions are recorded in
[ADR-0002](../adr/0002-release-and-distribution.md).
