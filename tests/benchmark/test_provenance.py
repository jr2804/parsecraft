"""The imported commit: what a benchmark run actually imported (pc-95c).

`package_version` is the install-time label; the imported commit is the tree
the run imported. These tests pin the four shapes the resolver has to answer
- an editable install with git, an editable install without a usable git, a
wheel install, and a missing distribution - and the rule that neither fact
may be derived from the other.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from parsecraft.benchmark.models import BenchmarkReport, ImportedCommitReason
from parsecraft.benchmark.provenance import package_version, resolve_imported_tree

_GIT = shutil.which("git")


class _FakeDistribution:
    """A stand-in for the installed distribution's metadata."""

    def __init__(self, direct_url: str | None) -> None:
        self._direct_url = direct_url

    def read_text(self, filename: str) -> str | None:
        if filename != "direct_url.json":
            return None
        return self._direct_url


def test_an_editable_install_resolves_the_tree_commit(monkeypatch: pytest.MonkeyPatch, repository: Path) -> None:
    """The one shape that carries a commit: an editable install in a work tree."""
    _install(monkeypatch, _editable_url(repository))
    tree = resolve_imported_tree()
    assert tree.commit == _git(repository, "rev-parse", "--short", "HEAD")
    assert tree.reason is ImportedCommitReason.RESOLVED


def test_a_dirty_tree_says_so(monkeypatch: pytest.MonkeyPatch, repository: Path) -> None:
    """A commit alone would let the reader assume the code was exactly it."""
    (repository / "uncommitted.txt").write_text("changed\n", encoding="utf-8")
    _install(monkeypatch, _editable_url(repository))
    tree = resolve_imported_tree()
    assert tree.commit is not None
    assert tree.reason is ImportedCommitReason.RESOLVED_DIRTY


def test_a_wheel_install_has_no_tree_to_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-editable install records a registry URL, not a directory."""
    _install(monkeypatch, json.dumps({"url": "https://pypi.org/simple/parsecraft/", "archive_info": {}}))
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NOT_EDITABLE_INSTALL


def test_an_install_without_a_direct_url_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """No PEP 610 record at all is its own reason, not a silent failure."""
    _install(monkeypatch, None)
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NO_DIRECT_URL


def test_a_missing_distribution_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """No installed package means no tree - and the label falls back."""
    _missing_install(monkeypatch)
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.PACKAGE_NOT_FOUND


def _missing_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the resolver find no installed distribution at all."""

    def fake_distribution(name: str) -> _FakeDistribution:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("parsecraft.benchmark.provenance.distribution", fake_distribution)


def test_the_label_falls_back_to_zero_when_the_distribution_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The label keeps its own fallback: a missing package is not an error."""

    def raise_missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("parsecraft.benchmark.provenance._dist_version", raise_missing)
    assert package_version() == "0.0.0"


def test_a_directory_outside_a_repository_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An editable install of a non-repository has no commit to read."""
    _install(monkeypatch, _editable_url(tmp_path))
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason in (ImportedCommitReason.NOT_A_REPOSITORY, ImportedCommitReason.GIT_FAILED)


def test_a_repository_without_a_commit_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A work tree with no HEAD is a different failure from no repository."""
    if _GIT is None:
        pytest.skip("git is needed to build the fixture repository")
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _install(monkeypatch, _editable_url(repo))
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.GIT_FAILED


def test_a_host_without_git_says_so(monkeypatch: pytest.MonkeyPatch, repository: Path) -> None:
    """No git executable is a stated reason, never a crash."""
    _install(monkeypatch, _editable_url(repository))
    monkeypatch.setattr("parsecraft.benchmark.provenance.shutil.which", lambda name: None)
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.GIT_UNAVAILABLE


def test_a_git_that_cannot_start_says_so(monkeypatch: pytest.MonkeyPatch, repository: Path) -> None:
    """A git that cannot even launch is a stated reason, never a crash."""

    class _BrokenGit:
        SubprocessError = subprocess.SubprocessError

        @staticmethod
        def run(*args: object, **kwargs: object) -> None:
            raise OSError("git cannot be launched here")

    _install(monkeypatch, _editable_url(repository))
    monkeypatch.setattr("parsecraft.benchmark.provenance.subprocess", _BrokenGit)
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NOT_A_REPOSITORY


def test_an_unreadable_install_record_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed PEP 610 record is no more readable than a missing one."""
    _install(monkeypatch, "{not json")
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NO_DIRECT_URL


def test_an_install_record_that_is_not_an_object_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record that is not a mapping carries no editable-install fact."""
    _install(monkeypatch, '["file:///tmp/tree"]')
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NO_DIRECT_URL


def test_an_editable_record_without_a_url_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """An editable install with no directory names no tree."""
    _install(monkeypatch, json.dumps({"dir_info": {"editable": True}}))
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NOT_EDITABLE_INSTALL


def test_an_editable_record_that_is_not_a_local_path_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a local directory can be a tree; a remote URL cannot."""
    _install(monkeypatch, json.dumps({"url": "https://example.invalid/tree.git", "dir_info": {"editable": True}}))
    tree = resolve_imported_tree()
    assert tree.commit is None
    assert tree.reason is ImportedCommitReason.NOT_EDITABLE_INSTALL


def test_the_commit_is_the_tree_and_not_the_label(monkeypatch: pytest.MonkeyPatch, repository: Path) -> None:
    """The two facts are independent: neither may be derived from the other.

    An editable install can be behind the tree it imports - the misreading
    this bead exists to prevent. The resolver reads the tree; the label
    stays the label.
    """
    label = "2026.10.16.post8.dev0+9cbb645"
    _install(monkeypatch, _editable_url(repository))
    tree = resolve_imported_tree()
    assert tree.commit == _git(repository, "rev-parse", "--short", "HEAD")
    assert tree.commit not in label
    report = BenchmarkReport(
        package_version=label,
        imported_commit=tree.commit,
        imported_commit_reason=tree.reason,
        results=[],
        skips=[],
    )
    assert report.package_version == label
    assert report.imported_commit == tree.commit


def _editable_url(directory: Path) -> str:
    """The PEP 610 record of an editable install of ``directory``."""
    return json.dumps({"url": directory.resolve().as_uri(), "dir_info": {"editable": True}})


def _install(monkeypatch: pytest.MonkeyPatch, direct_url: str | None) -> None:
    """Make the resolver read ``direct_url`` as the installed record."""

    def fake_distribution(name: str) -> _FakeDistribution:
        return _FakeDistribution(direct_url)

    monkeypatch.setattr("parsecraft.benchmark.provenance.distribution", fake_distribution)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A git repository with one commit, and the short sha of that commit."""
    if _GIT is None:
        pytest.skip("git is needed to build the fixture repository")
    repo = tmp_path / "tree"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.email", "bench@example.invalid")
    _git(repo, "config", "user.name", "Benchmark Fixture")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "fixture")
    return repo


def _git(repo: Path, *args: str) -> str:
    """Run one git command in ``repo`` and return its output."""
    assert _GIT is not None, "git is needed to build the fixture repository"
    result = subprocess.run(  # noqa: S603 - resolved absolute path, fixed argv, no shell
        [_GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return result.stdout.strip()


def test_a_commit_beside_a_reason_that_contradicts_it_is_rejected() -> None:
    """An artifact must not claim a commit it cannot explain, or none it can."""
    with pytest.raises(ValueError, match="disagrees"):
        BenchmarkReport(
            package_version="0.0.0",
            imported_commit="abc1234",
            imported_commit_reason=ImportedCommitReason.NOT_RECORDED,
            results=[],
            skips=[],
        )
    with pytest.raises(ValueError, match="disagrees"):
        BenchmarkReport(
            package_version="0.0.0",
            imported_commit=None,
            imported_commit_reason=ImportedCommitReason.RESOLVED,
            results=[],
            skips=[],
        )
