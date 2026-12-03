"""Where the measured code came from: the install label and the imported tree.

``package_version`` is the label the installed distribution carries - the
commit the package was BUILT from. It is not the tree a run imported: an
editable install imports the working tree, which may be ahead of the label.
One published run was misread because of exactly that (pc-95c), so a report
carries the imported commit beside the label.

The read is cheap and bounded:

1. ``importlib.metadata.distribution("parsecraft").read_text("direct_url.json")``
   - the PEP 610 record. An editable install names the tree directory; a
   wheel install names a registry URL and has no directory at all.
2. one bounded ``git rev-parse`` in that directory.

Every path that cannot answer returns a REASON instead of raising: a report
is a measurement record, and a missing provenance fact must not lose the
measurement.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from importlib.metadata import Distribution, PackageNotFoundError, distribution
from importlib.metadata import version as _dist_version
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from parsecraft.benchmark.models import ImportedCommitReason

#: The distribution whose install record names the imported tree.
_DISTRIBUTION = "parsecraft"

#: A git call is a local read; a hung one must not hang a benchmark.
_GIT_TIMEOUT_S = 5


@dataclass(frozen=True, slots=True)
class ImportedTree:
    """The tree a run imported: its commit, and how that was determined."""

    commit: str | None
    reason: ImportedCommitReason


def package_version() -> str:
    """The installed distribution's version label, or ``0.0.0`` when absent."""
    try:
        return _dist_version(_DISTRIBUTION)
    except PackageNotFoundError:
        return "0.0.0"


def resolve_imported_tree() -> ImportedTree:
    """The commit of the tree this process imported, when it can be determined.

    Never raises and never guesses: a tree it cannot read is reported as a
    reason, so an artifact says what it knows instead of implying more.
    """
    try:
        dist = distribution(_DISTRIBUTION)
    except PackageNotFoundError:
        return ImportedTree(None, ImportedCommitReason.PACKAGE_NOT_FOUND)
    payload = _direct_url(dist)
    if payload is None:
        return ImportedTree(None, ImportedCommitReason.NO_DIRECT_URL)
    directory = _editable_directory(payload)
    if directory is None:
        return ImportedTree(None, ImportedCommitReason.NOT_EDITABLE_INSTALL)
    return _commit_in(directory)


def _direct_url(dist: Distribution) -> dict[str, object] | None:
    """The PEP 610 record of where the distribution was installed from."""
    raw = dist.read_text("direct_url.json")
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _editable_directory(payload: dict[str, object]) -> Path | None:
    """The tree directory of an editable install; None for any other install."""
    dir_info = payload.get("dir_info")
    if not isinstance(dir_info, dict) or not dir_info.get("editable"):
        return None
    url = payload.get("url")
    if not isinstance(url, str):
        return None
    parsed = urlparse(url)
    if parsed.scheme != "file":
        return None
    return Path(url2pathname(parsed.path))


def _commit_in(directory: Path) -> ImportedTree:
    """The commit of the tree at ``directory``, with the reason it is unknown."""
    git = shutil.which("git")
    if git is None:
        return ImportedTree(None, ImportedCommitReason.GIT_UNAVAILABLE)
    if _git(git, directory, "rev-parse", "--is-inside-work-tree") is None:
        return ImportedTree(None, ImportedCommitReason.NOT_A_REPOSITORY)
    commit = _git(git, directory, "rev-parse", "--short", "HEAD")
    if commit is None:
        return ImportedTree(None, ImportedCommitReason.GIT_FAILED)
    # A status call that FAILS proves nothing about cleanliness, so it counts
    # as dirty: the artifact must never claim a clean tree it could not check.
    reason = ImportedCommitReason.RESOLVED if _git(git, directory, "status", "--porcelain") == "" else ImportedCommitReason.RESOLVED_DIRTY
    return ImportedTree(commit, reason)


def _git(git: str, directory: Path, *args: str) -> str | None:
    """One bounded git call in ``directory``; None when it produced no output."""
    try:
        result = subprocess.run(  # noqa: S603 - resolved absolute path, fixed argv, no shell
            [git, "-C", str(directory), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()
