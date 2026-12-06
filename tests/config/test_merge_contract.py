"""The merge contract: the shared backend reproduces the reference engine.

The fixtures were generated from the hand-rolled engine before it was
replaced (``.agents/plans/config-hierarchy/golden.json``): merged data and the
basename of the file that supplied each leaf. They stay valid now that the
implementation is the shared backend, and they pin the *reversal* — the
backend is first-wins, the engine is last-wins.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from pydantic_settings import SettingsConfigDict

from parsecraft.config import ConfigEngine, ConfigLayer, ConfigSchema

_FIXTURES = Path(__file__).with_name("merge_contract.json")
_CASES = cast("list[dict[str, object]]", json.loads(_FIXTURES.read_text(encoding="utf-8")))


class Demo(ConfigSchema):
    """Permissive schema: the fixtures are about merging, not about fields."""

    model_config = SettingsConfigDict(extra="allow")


@pytest.mark.parametrize("case", _CASES, ids=[str(case["name"]) for case in _CASES])
def test_merged_data_and_provenance_match_the_reference_engine(case: dict[str, object], tmp_path: Path) -> None:
    low = tmp_path / "low.toml"
    high = tmp_path / "high.toml"
    low.write_text(cast("str", case["low"]), encoding="utf-8")
    high.write_text(cast("str", case["high"]), encoding="utf-8")
    engine = ConfigEngine(Demo, app_name="parsecraft")
    engine.read_files(ConfigLayer.PROJECT, [low, high])
    assert engine.snapshot() == case["merged"]
    provenance = {entry.key: Path(entry.source.origin).name for entry in engine.show() if entry.source is not None}
    assert provenance == case["provenance"]
