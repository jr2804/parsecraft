"""The README names every backend and every extra.

The README is the landing page: it carries the table a reader picks a backend
and an install from. A backend that ships but is never named there is a fact
the page does not carry, and a landing page that is wrong is worse than one
that is thin.

The names come from the project's OWN manifest, not from the registry: a
third-party backend installed in the same environment must not fail the test.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PYPROJECT = _ROOT / "pyproject.toml"
_README = _ROOT / "README.md"
_ENTRY_POINT_GROUP = "parsecraft.backends"


def test_the_readme_names_every_built_in_backend() -> None:
    """Every backend the project ships is findable from the landing page."""
    readme = _README.read_text(encoding="utf-8")
    missing = [name for name in _backend_names() if f"`{name}`" not in readme]
    assert not missing, f"the README does not name the backend(s): {', '.join(missing)}"


def test_the_readme_names_every_extra() -> None:
    """Every optional dependency is reachable from the landing page too."""
    readme = _README.read_text(encoding="utf-8")
    missing = [name for name in _extra_names() if f"parsecraft[{name}]" not in readme]
    assert not missing, f"the README does not name the extra(s): {', '.join(missing)}"


def _backend_names() -> tuple[str, ...]:
    """The project's own backend entry points, read from the manifest."""
    raw = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    return tuple(raw["project"]["entry-points"][_ENTRY_POINT_GROUP])


def _extra_names() -> tuple[str, ...]:
    """The project's own optional dependencies, read from the manifest."""
    raw = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    return tuple(raw["project"]["optional-dependencies"])
