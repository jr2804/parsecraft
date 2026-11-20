"""Typed benchmark records: one metrics row per (document, backend)."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, model_validator

from parsecraft.ir.models import FailureCode


class ImportedCommitReason(StrEnum):
    """How the imported commit was determined — or why it could not be.

    A closed set, so two artifacts can be compared: the reason is a fact
    about the run, never a free-text excuse. ``RESOLVED`` and
    ``RESOLVED_DIRTY`` carry a commit; every other member means the commit
    is unknown (pc-95c).
    """

    RESOLVED = "resolved"
    RESOLVED_DIRTY = "resolved-dirty"
    NOT_EDITABLE_INSTALL = "not-editable-install"
    NO_DIRECT_URL = "no-direct-url"
    NOT_A_REPOSITORY = "not-a-repository"
    GIT_UNAVAILABLE = "git-unavailable"
    GIT_FAILED = "git-failed"
    PACKAGE_NOT_FOUND = "package-not-found"
    NOT_RECORDED = "not-recorded"


class BenchmarkFailure(BaseModel):
    """One typed failure observed during a benchmarked conversion."""

    code: FailureCode
    detail: str


class BenchmarkMetrics(BaseModel):
    """Metrics for one (document, backend) cell of the benchmark matrix."""

    document: str = Field(min_length=1)
    backend: str = Field(min_length=1)
    elapsed_s: float = Field(ge=0)
    pages: int = Field(ge=0)
    pages_per_second: float | None = Field(default=None, ge=0)
    chunk_counts: dict[str, int] = Field(default_factory=dict)
    emitted_chars: int = Field(ge=0)
    analyzer_text_chars: int = Field(ge=0)
    text_coverage: float | None = Field(default=None, ge=0)
    failures: list[BenchmarkFailure] = Field(default_factory=list)
    peak_memory_bytes: int = Field(ge=0)
    selected: bool | None = None


class BenchmarkSkip(BaseModel):
    """A document that was not benchmarked, with a stable reason."""

    document: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class BenchmarkReport(BaseModel):
    """Full report. No timestamps — reports must diff cleanly between runs.

    ``package_version`` is the INSTALL-TIME label: the commit the package
    was built from. ``imported_commit`` is the TREE THE RUN IMPORTED, which
    is what a reproduction needs - on an editable install the working tree
    may be ahead of the label, and one published run was misread because of
    exactly that (pc-95c). The two may legitimately disagree; neither is
    derived from the other.
    """

    package_version: str = Field(min_length=1)
    imported_commit: str | None = None
    imported_commit_reason: ImportedCommitReason
    results: list[BenchmarkMetrics] = Field(default_factory=list)
    skips: list[BenchmarkSkip] = Field(default_factory=list)

    @model_validator(mode="after")
    def _imported_commit_matches_its_reason(self) -> BenchmarkReport:
        """A commit beside a reason that contradicts it would make the artifact a liar."""
        resolved = self.imported_commit_reason in (ImportedCommitReason.RESOLVED, ImportedCommitReason.RESOLVED_DIRTY)
        if resolved is not (self.imported_commit is not None):
            msg = f"imported_commit {self.imported_commit!r} disagrees with imported_commit_reason {self.imported_commit_reason.value!r}"
            raise ValueError(msg)
        return self
