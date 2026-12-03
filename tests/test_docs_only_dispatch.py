"""The documentation site can be published without cutting a release.

The site is the project's second published surface, and the README is its
landing page. The release workflow owns the Pages deployment, so a
documentation change could only reach the site by cutting a version — and a
version is a milestone, which a documentation change is not.

So the workflow that owns the release also owns a **docs-only dispatch**: it
builds the site and deploys it, and it does NOT tag, does NOT create a GitHub
release and does NOT publish to PyPI.

These tests pin that separation. Re-coupling the docs deploy to the release
job would put the site back behind a version bump, and the coupling is
invisible until a reader meets a stale landing page.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_RELEASE = _ROOT / ".github" / "workflows" / "release.yml"


def test_the_dispatch_offers_a_docs_only_input() -> None:
    """The switch exists, and it is a boolean that defaults to off."""
    release = _RELEASE.read_text(encoding="utf-8")
    dispatch = re.search(r"^  workflow_dispatch:\n(.*?)(?=^\S)", release, re.S | re.M)
    assert dispatch is not None
    body = dispatch.group(1)
    assert "docs_only" in body
    assert "type: boolean" in body
    assert "default: false" in body


def test_a_docs_only_dispatch_skips_the_release_job() -> None:
    """The docs path releases nothing: no tag, no release, no publish."""
    release = _RELEASE.read_text(encoding="utf-8")
    assert "!inputs.docs_only" in _condition(release, "release")


def test_the_docs_deploy_runs_without_the_release_job() -> None:
    """The deploy needs nothing from the release job, so it can run alone."""
    release = _RELEASE.read_text(encoding="utf-8")
    condition = _condition(release, "deploy-docs")
    assert "!cancelled()" in condition
    assert "inputs.docs_only" in condition
    assert "needs.release.result == 'success'" in condition


def test_the_publish_still_needs_the_release_job() -> None:
    """PyPI is published by the release, never by the docs path."""
    release = _RELEASE.read_text(encoding="utf-8")
    assert _needs(release, "publish-pypi") == ["release"]


def test_the_docs_deploy_waits_for_its_artifact() -> None:
    """The Pages artifact is CREATED and READ BACK through the API: the deploy waits.

    The upload and the deploy are not atomic — the upload reported success
    and the deploy found ZERO artifacts 21 ms later, so it refused to
    publish (measured 2026-12-03, run 47106672512; a run that waited 324 ms
    found it). The listing is eventually consistent, so the deploy waits for
    the artifact to appear: a publish that fails and asks for a re-run is a
    publish that failed. The wait reads the artifacts API, so the job needs
    `actions: read` — and it must come BEFORE the deploy, not after it.
    """
    release = _RELEASE.read_text(encoding="utf-8")
    block = _job_block(release, "deploy-docs")
    assert "actions: read" in block
    assert "actions/runs/${GITHUB_RUN_ID}/artifacts" in block
    wait = block.index("github-pages")
    deploy = block.index("actions/deploy-pages")
    assert wait < deploy


def _condition(text: str, job: str) -> str:
    """The job's `if:` expression, folded back into one string."""
    block = _job_block(text, job)
    match = re.search(r"^    if: >-\n((?:^ {6,}.*\n)+)", block, re.M)
    assert match is not None, job
    return " ".join(line.strip() for line in match.group(1).splitlines())


def _needs(text: str, job: str) -> list[str]:
    """The jobs this one needs."""
    block = _job_block(text, job)
    match = re.search(r"^    needs:\n((?:^    - .*\n)+)", block, re.M)
    if match is None:
        return []
    return [line.strip().removeprefix("- ").strip() for line in match.group(1).splitlines()]


def _job_block(text: str, job: str) -> str:
    """The YAML block of one job."""
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  [a-zA-Z_-]+:\n|\Z)", text, re.S | re.M)
    assert match is not None, job
    return match.group(1)
