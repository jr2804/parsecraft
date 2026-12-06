"""The layer model over the shared backend: precedence and provenance labels."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import SettingsConfigDict

from parsecraft.config import ConfigEngine, ConfigLayer, ConfigSchema, ConfigSource
from parsecraft.config.backend import read_toml


class Demo(ConfigSchema):
    """A small schema with one scalar and one table."""

    model_config = SettingsConfigDict(env_prefix="PARSECRAFT_", env_nested_delimiter="__", extra="forbid")

    name: str = "demo"
    log_level: str = "info"


def test_higher_layers_win_and_name_their_file(tmp_path: Path) -> None:
    global_path = _write(tmp_path / "global.toml", 'name = "global"\n')
    project_path = _write(tmp_path / "project.toml", 'name = "project"\n')
    engine = ConfigEngine(Demo, app_name="parsecraft", environ={"PARSECRAFT_NAME": "env"})
    engine.set_defaults({"name": "default"})
    engine.read_file(ConfigLayer.GLOBAL, global_path)
    engine.read_file(ConfigLayer.PROJECT, project_path)
    engine.read_env()
    engine.set_cli({"name": "cli"})
    assert engine.load().name == "cli"
    assert engine.source_of("name") == ConfigSource(layer=ConfigLayer.CLI, origin="<command line>")


def test_a_later_file_wins_within_one_layer(tmp_path: Path) -> None:
    low = _write(tmp_path / "low.toml", 'name = "low"\n')
    high = _write(tmp_path / "high.toml", 'name = "high"\n')
    engine = ConfigEngine(Demo, app_name="parsecraft")
    engine.read_files(ConfigLayer.PROJECT, [low, high])
    assert engine.snapshot()["name"] == "high"
    assert engine.source_of("name") == ConfigSource(layer=ConfigLayer.PROJECT, origin=str(high))


def test_duplicate_path_keeps_the_last_registration(tmp_path: Path) -> None:
    path = _write(tmp_path / "shared.toml", 'name = "shared"\n')
    engine = ConfigEngine(Demo, app_name="parsecraft")
    engine.read_file(ConfigLayer.GLOBAL, path)
    engine.read_file(ConfigLayer.PROJECT, path)
    assert engine.source_of("name") == ConfigSource(layer=ConfigLayer.PROJECT, origin=str(path))


def test_arrays_of_tables_stay_leaves(tmp_path: Path) -> None:
    path = _write(tmp_path / "project.toml", "[[items]]\nn = 1\n")
    engine = ConfigEngine(Demo, app_name="parsecraft", path_keys=())
    engine.read_files(ConfigLayer.PROJECT, [path])
    assert engine.source_of("items") == ConfigSource(layer=ConfigLayer.PROJECT, origin=str(path))


def test_read_toml_returns_the_parsed_mapping(tmp_path: Path) -> None:
    path = _write(tmp_path / "project.toml", 'name = "x"\n[log]\nlevel = "debug"\n')
    assert read_toml(path) == {"name": "x", "log": {"level": "debug"}}


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path
