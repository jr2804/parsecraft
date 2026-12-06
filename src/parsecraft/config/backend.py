"""Adapter over the shared ``config-hierarchy`` backend.

The backend owns the merge and per-leaf provenance core; this module is the
seam. It hands the backend files in **ascending** priority order (the engine's
model) and reverses them, because the backend is first-wins: the closest file
has the highest precedence. Environment and CLI layers are built by the
backend too, as synthetic files with reserved origin paths.

Nothing here decides policy: the schema, secret references, declaring-file
path resolution and the layer names stay with :mod:`parsecraft.config.engine`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from config_hierarchy import (
    ConfigFile,
    HierarchyError,
    MergedConfig,
    Overlay,
    Setting,
    cli_layer,
    env_layer,
    load,
)

from parsecraft.config.errors import ConfigFileError


def read_toml(path: Path) -> Mapping[str, object]:
    """Parse one TOML file through the backend.

    Raises :class:`ConfigFileError` with the backend error as its cause, so the
    engine keeps the error type and attributes its callers already handle.
    """
    try:
        merged = load([path])
    except HierarchyError as exc:
        raise ConfigFileError(str(path), exc) from exc
    return cast("Mapping[str, object]", merged.files[0].data)


def merge_layers(layers: Sequence[ConfigFile]) -> Overlay:
    """Merge layers given lowest-priority first; the backend prefers the first file."""
    return MergedConfig(files=tuple(reversed(layers))).overlay()


def leaf_settings(overlay: Overlay) -> tuple[Setting, ...]:
    """The settings that name a leaf; table-level entries are not provenance leaves.

    An array of tables stays a leaf (the backend keeps it as a list), while a
    table entry exists only where two files disagree about a key's shape.
    """
    return tuple(setting for setting in overlay.settings if type(setting.value) is not dict)


def env_layer_file(prefix: str, delimiter: str, environ: Mapping[str, str]) -> ConfigFile | None:
    """The environment layer as a synthetic file, or ``None`` when no variable matches."""
    files = env_layer(prefix, delimiter=delimiter, env=environ)
    if not files:
        return None
    return files[0]


def cli_layer_file(values: Mapping[str, object]) -> ConfigFile | None:
    """The CLI layer as a synthetic file, or ``None`` when it holds no values."""
    files = cli_layer("command-line", values)
    if not files:
        return None
    return files[0]
