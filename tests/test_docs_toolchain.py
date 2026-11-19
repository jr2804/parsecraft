"""The docs toolchain must find its icons through the Zensical theme (pc-wl3.1).

The site formats Markdown through ``markdown_exec``, and that module reads
its tree icons at import time — so a wrong icons path kills the build before
a single page is rendered. Since Zensical 0.0.74 the templates live in the
``zensical-ui`` package, and the resolution goes through the Zensical theme
API; an older ``markdown-exec`` looked for ``zensical/templates`` and needed
a material package installed beside it. That fallback is gone, so the
resolution is pinned here instead.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
from pathlib import Path

import pytest

_MARKDOWN_EXEC_FLOOR = (1, 12, 6)

tree = pytest.importorskip("markdown_exec._internal.formatters.tree")


def test_the_docs_toolchain_imports_and_reads_its_icons() -> None:
    icons = Path(tree._icons_path)
    assert icons.is_dir()
    assert (icons / "simple" / "cplusplus.svg").is_file()


def test_the_icons_come_from_the_zensical_ui_package() -> None:
    assert "zensical_ui" in Path(tree._icons_path).parts


def test_no_material_fallback_is_installed() -> None:
    """The material package was a workaround for the old icons path."""
    assert importlib.util.find_spec("material") is None


def test_the_installed_markdown_exec_carries_the_theme_api() -> None:
    version = importlib.metadata.version("markdown-exec")
    assert _version_tuple(version) >= _MARKDOWN_EXEC_FLOOR


def _version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in raw.split("."):
        digits = "".join(char for char in chunk if char.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)
