"""Generic, layered, provenance-tracking configuration engine.

This package is self-contained: it imports nothing from the rest of ParseCraft,
so it can be split into its own distribution or vendored by a consumer. The
merge and provenance core comes from the shared ``config-hierarchy`` backend;
this module keeps the policy half — the schema, the layer model, ``${VAR}``
secret references and declaring-file-relative path resolution.

Layer precedence, lowest first:

    default -> global -> project -> env -> cli

Values from later layers override earlier ones. The ``global`` and ``project``
layers are file-backed; ``read_files`` may feed SEVERAL files into one file
layer (a consumer's vault file ahead of the cwd project file), in which case a
later file wins per key and every leaf still records the exact file that
supplied it. Every effective leaf key keeps a ``ConfigSource`` record, so
``source_of("section.key")`` answers where a value came from. ``${VAR}``
placeholders resolve from the environment and never hold literal secrets in
files.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import cast

import platformdirs
from config_hierarchy import ConfigFile
from pydantic import BaseModel, ValidationError

from parsecraft.config.backend import (
    cli_layer_file,
    env_layer_file,
    leaf_settings,
    merge_layers,
    read_toml,
)
from parsecraft.config.errors import (
    ConfigError,
    ConfigLayerError,
    ConfigSecretError,
    ConfigValidationError,
)
from parsecraft.config.models import (
    ConfigCheckReport,
    ConfigLayer,
    ConfigSchema,
    ConfigShowEntry,
    ConfigSource,
    ConfigWarning,
)

_SECRET_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULT_ENV_DELIMITER = "__"
_GLOBAL_CONFIG_FILENAME = "config.toml"
_DEFAULT_ORIGIN = "<defaults>"

#: Layers whose origin is a file on disk, so relative paths resolve next to it.
_FILE_LAYERS: tuple[ConfigLayer, ...] = (ConfigLayer.GLOBAL, ConfigLayer.PROJECT)

#: The labels the non-file layers report, decided here rather than by the backend.
_SYNTHETIC_ORIGINS: dict[ConfigLayer, str] = {
    ConfigLayer.ENV: "<environment>",
    ConfigLayer.CLI: "<command line>",
}


class ConfigEngine[SchemaT: ConfigSchema]:
    """Load and validate a :class:`ConfigSchema` from ordered layers.

    The engine never reads the process environment implicitly through the
    schema: ``read_env()`` records the env layer explicitly, which is what
    preserves per-key provenance and keeps CLI overrides on top.
    """

    def __init__(
        self,
        schema: type[SchemaT],
        *,
        app_name: str,
        path_keys: Iterable[str] = (),
        secret_keys: Iterable[str] = (),
        environ: Mapping[str, str] | None = None,
        global_config_dir: Path | None = None,
    ) -> None:
        """Create an engine for ``schema`` under ``app_name``.

        ``path_keys`` are dotted keys resolved relative to their declaring file;
        ``secret_keys`` are redacted by :meth:`show`; ``global_config_dir``
        overrides the platform-appropriate global config directory (the app
        layer passes its own home-relative directory).
        """
        self._schema = schema
        self._app_name = app_name
        self._path_keys = frozenset(path_keys)
        self._secret_keys = frozenset(secret_keys)
        self._environ = environ
        self._global_config_dir = global_config_dir
        self._defaults: dict[str, object] = _plain_mapping(_schema_defaults(schema))
        #: One entry per registered layer, in ascending priority within the layer.
        self._files: dict[ConfigLayer, list[ConfigFile]] = {}
        self._warnings: list[ConfigWarning] = []

    # ── Recording layers ──────────────────────────────────────────────────

    def set_defaults(self, values: Mapping[str, object]) -> None:
        """Merge values into the ``default`` layer (lowest priority)."""
        _deep_update(self._defaults, _plain_mapping(values))

    def read_file(self, layer: ConfigLayer, path: str | Path) -> None:
        """Read a TOML file into ``global`` or ``project``.

        Reading into a layer REPLACES whatever that layer held before (the
        accumulated form is :meth:`read_files`).
        """
        if layer not in _FILE_LAYERS:
            allowed = ", ".join(item.value for item in _FILE_LAYERS)
            raise ConfigLayerError(layer.value, allowed)
        file_path = Path(path)
        self._files[layer] = [ConfigFile(path=file_path, data=_read_toml(file_path))]

    def read_files(self, layer: ConfigLayer, paths: Sequence[str | Path]) -> None:
        """Read several TOML files into one file layer; a later file wins per key.

        Priority within the layer follows the given order: the backend keeps
        the first of its reversed list, and every effective leaf keeps the
        exact file that last supplied it as its provenance (``config show``
        reports ``project:<path>`` per key, and ``path_keys`` resolve against
        the declaring file). An empty ``paths`` sequence leaves the layer
        empty.
        """
        if layer not in _FILE_LAYERS:
            allowed = ", ".join(item.value for item in _FILE_LAYERS)
            raise ConfigLayerError(layer.value, allowed)
        parsed: list[ConfigFile] = []
        for path in paths:
            file_path = Path(path)
            parsed.append(ConfigFile(path=file_path, data=_read_toml(file_path)))
        self._files[layer] = parsed

    def read_env(self) -> None:
        """Record the ``env`` layer from the configured environment mapping."""
        environ = self._environment()
        prefix = str(self._schema.model_config.get("env_prefix") or f"{self._app_name.upper()}_")
        delimiter = str(self._schema.model_config.get("env_nested_delimiter") or _DEFAULT_ENV_DELIMITER)
        layer = env_layer_file(prefix, delimiter, environ)
        if layer is None:
            self._files.pop(ConfigLayer.ENV, None)
        else:
            self._files[ConfigLayer.ENV] = [layer]

    def set_cli(self, values: Mapping[str, object]) -> None:
        """Record the ``cli`` layer (highest priority); keys may be dotted."""
        plain = {key: _plain(value) for key, value in values.items()}
        layer = cli_layer_file(plain)
        if layer is None:
            self._files.pop(ConfigLayer.CLI, None)
        else:
            self._files[ConfigLayer.CLI] = [layer]

    # ── Derived outputs ───────────────────────────────────────────────────

    @property
    def warnings(self) -> tuple[ConfigWarning, ...]:
        """Non-fatal findings recorded so far, in load order."""
        return tuple(self._warnings)

    def source_of(self, key: str) -> ConfigSource | None:
        """Provenance for one dotted key, or ``None`` when the key is unset."""
        _, provenance = self._effective()
        return provenance.get(key)

    def load(self) -> SchemaT:
        """Merge, resolve secrets and paths, then validate the schema."""
        values, _ = self._resolved_values()
        try:
            return self._schema.model_validate(values)
        except ValidationError as exc:
            raise ConfigValidationError(_format_validation_error(exc)) from exc

    def snapshot(self) -> dict[str, object]:
        """Deterministic, key-sorted effective configuration."""
        values, _ = self._resolved_values()
        return _sorted_mapping(values)

    def check(self) -> ConfigCheckReport:
        """Validate and return a report instead of raising."""
        warnings = tuple(self._warnings)
        try:
            settings = self.load()
        except ConfigError as exc:
            return ConfigCheckReport(valid=False, errors=(str(exc),), warnings=warnings)
        snapshot = _sorted_mapping(cast("dict[str, object]", settings.model_dump(mode="json")))
        return ConfigCheckReport(valid=True, warnings=warnings, snapshot=snapshot)

    def show(self) -> list[ConfigShowEntry]:
        """Every effective leaf key with value and provenance, sorted by key."""
        values, provenance = self._resolved_values()
        entries = [
            ConfigShowEntry(
                key=key,
                value="***" if key in self._secret_keys else value,
                source=provenance.get(key),
            )
            for key, value in _flatten(values)
        ]
        return sorted(entries, key=lambda entry: entry.key)

    def global_config_path(self) -> Path:
        """Global config path: the caller's directory, else the platform one.

        The default is platform-appropriate (never a hard-coded XDG path); an
        engine built with ``global_config_dir`` resolves there instead.
        """
        base = self._global_config_dir
        if base is None:
            base = Path(platformdirs.user_config_dir(self._app_name))
        return base / _GLOBAL_CONFIG_FILENAME

    # ── Internals ─────────────────────────────────────────────────────────

    def _environment(self) -> Mapping[str, str]:
        return self._environ if self._environ is not None else os.environ

    def _effective(self) -> tuple[dict[str, object], dict[str, ConfigSource]]:
        """Merge every registered layer and map each winning value back to its source."""
        layers: list[ConfigFile] = [ConfigFile(path=Path(_DEFAULT_ORIGIN), data=self._defaults)]
        sources: dict[str, ConfigSource] = {_DEFAULT_ORIGIN: ConfigSource(layer=ConfigLayer.DEFAULT, origin=_DEFAULT_ORIGIN)}
        for layer in _FILE_LAYERS + (ConfigLayer.ENV, ConfigLayer.CLI):
            for config in self._files.get(layer, ()):
                layers.append(config)
                origin = _SYNTHETIC_ORIGINS.get(layer, str(config.path))
                sources[str(config.path)] = ConfigSource(layer=layer, origin=origin)
        overlay = merge_layers(layers)
        values = _plain_mapping(cast("Mapping[str, object]", overlay.data))
        provenance = {setting.key: sources[str(setting.path)] for setting in leaf_settings(overlay)}
        return values, provenance

    def _resolved_values(self) -> tuple[dict[str, object], dict[str, ConfigSource]]:
        merged, provenance = self._effective()
        expanded = _expand_secrets(merged, self._environment())
        values = cast("dict[str, object]", expanded)
        self._resolve_paths(values, provenance)
        return values, provenance

    def _resolve_paths(self, values: dict[str, object], provenance: dict[str, ConfigSource]) -> None:
        for key, current in _flatten(values):
            if key not in self._path_keys:
                continue
            source = provenance.get(key)
            if source is None or source.layer not in _FILE_LAYERS:
                continue
            if type(current) is not str:
                continue
            candidate = Path(current)
            if candidate.is_absolute():
                continue
            _dotted_set(values, key, str(Path(source.origin).parent / candidate))


def _read_toml(path: Path) -> dict[str, object]:
    """Parse a TOML file into plain nested mappings (raises ConfigFileError)."""
    return _plain_mapping(read_toml(path))


def _schema_defaults(schema: type[ConfigSchema]) -> dict[str, object]:
    defaults: dict[str, object] = {}
    for name, field in schema.model_fields.items():
        if field.is_required():
            continue
        value = field.get_default(call_default_factory=True)
        defaults[name] = value.model_dump() if isinstance(value, BaseModel) else value
    return defaults


def _deep_update(target: dict[str, object], values: Mapping[str, object]) -> dict[str, object]:
    for key, value in values.items():
        current = target.get(key)
        if type(value) is dict and type(current) is dict:
            _deep_update(cast("dict[str, object]", current), cast("Mapping[str, object]", value))
            continue
        target[key] = value
    return target


def _expand_secrets(value: object, environ: Mapping[str, str]) -> object:
    if type(value) is dict:
        mapping = cast("Mapping[str, object]", value)
        return {key: _expand_secrets(item, environ) for key, item in mapping.items()}
    if type(value) is list:
        return [_expand_secrets(item, environ) for item in cast("list[object]", value)]
    if type(value) is str:
        return _SECRET_PATTERN.sub(lambda match: _lookup_secret(match.group(1), environ), value)
    return value


def _lookup_secret(name: str, environ: Mapping[str, str]) -> str:
    try:
        return environ[name]
    except KeyError as exc:
        raise ConfigSecretError(name) from exc


def _dotted_set(values: dict[str, object], key: str, value: object) -> None:
    parts = key.split(".")
    current = values
    for part in parts[:-1]:
        current = cast("dict[str, object]", current.setdefault(part, {}))
    current[parts[-1]] = value


def _sorted_mapping(values: Mapping[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key in sorted(values):
        value = values[key]
        if type(value) is dict:
            result[key] = _sorted_mapping(cast("Mapping[str, object]", value))
        elif type(value) is list:
            result[key] = [_sorted_mapping(cast("Mapping[str, object]", item)) if type(item) is dict else item for item in cast("list[object]", value)]
        else:
            result[key] = value
    return result


def _flatten(values: Mapping[str, object], prefix: str = "") -> list[tuple[str, object]]:
    items: list[tuple[str, object]] = []
    for key in sorted(values):
        value = values[key]
        dotted = f"{prefix}{key}"
        if type(value) is dict:
            items.extend(_flatten(cast("Mapping[str, object]", value), f"{dotted}."))
        else:
            items.append((dotted, value))
    return items


def _format_validation_error(error: ValidationError) -> str:
    lines = ["configuration failed validation:"]
    for detail in error.errors():
        location = ".".join(str(part) for part in detail["loc"]) or "<root>"
        lines.append(f"  {location}: {detail['msg']}")
    return "\n".join(lines)


def _plain(value: object) -> object:
    if type(value) is dict:
        return _plain_mapping(cast("Mapping[str, object]", value))
    if type(value) is list:
        return [_plain(item) for item in cast("list[object]", value)]
    return value


def _plain_mapping(values: Mapping[str, object]) -> dict[str, object]:
    return {str(key): _plain(item) for key, item in values.items()}
