"""Adapter edges: leaf filtering, sentinel origins, env/CLI construction."""

from __future__ import annotations

from pathlib import Path

import pytest
from config_hierarchy import ConfigFile
from pydantic_settings import SettingsConfigDict

from parsecraft.config import ConfigEngine, ConfigFileError, ConfigLayer, ConfigSchema, ConfigSource
from parsecraft.config.backend import cli_layer_file, env_layer_file, leaf_settings, merge_layers, read_toml


class Open(ConfigSchema):
    """A permissive schema: provider sections arrive as unknown nested tables."""

    model_config = SettingsConfigDict(env_prefix="PARSECRAFT_", env_nested_delimiter="__", extra="allow")


def test_env_layer_lowercases_the_whole_remainder() -> None:
    layer = env_layer_file("PARSECRAFT_", "__", {"PARSECRAFT_PROVIDERS__TYPESAFE__API_KEY": "secret"})
    assert layer is not None
    assert layer.data == {"providers": {"typesafe": {"api_key": "secret"}}}
    engine = ConfigEngine(Open, app_name="parsecraft", environ={"PARSECRAFT_PROVIDERS__TYPESAFE__API_KEY": "secret"})
    engine.read_env()
    assert engine.source_of("providers.typesafe.api_key") == ConfigSource(layer=ConfigLayer.ENV, origin="<environment>")


def test_cli_layer_accepts_dotted_keys_and_reports_its_sentinel() -> None:
    layer = cli_layer_file({"log.level": "trace"})
    assert layer is not None
    assert layer.data == {"log": {"level": "trace"}}
    engine = ConfigEngine(Open, app_name="parsecraft")
    engine.set_cli({"log.level": "trace"})
    assert engine.source_of("log.level") == ConfigSource(layer=ConfigLayer.CLI, origin="<command line>")


def test_leaf_filter_keeps_lists_and_the_winning_scalar(tmp_path: Path) -> None:
    low = tmp_path / "low.toml"
    high = tmp_path / "high.toml"
    overlay = merge_layers(
        [
            ConfigFile(path=low, data={"t": {"x": 1}, "v": [{"n": 1}]}),
            ConfigFile(path=high, data={"t": 2}),
        ]
    )
    keys = {setting.key for setting in leaf_settings(overlay)}
    assert keys == {"t", "v"}


def test_read_toml_wraps_a_backend_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileError) as error:
        read_toml(tmp_path / "missing.toml")
    assert error.value.cause is not None
