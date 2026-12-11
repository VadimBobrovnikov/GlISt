"""Общие имена сцен/дат для карты «До/После» (этап 4)."""

from __future__ import annotations

from glist.api import previews as previews_module


def test_role_scenes_accepts_scenario_aliases() -> None:
    diagnostics = {
        "scenes": {
            "baseline": [{"sceneId": "base"}],
            "event": [{"sceneId": "flood"}],
        }
    }
    assert previews_module._role_scenes(diagnostics, "start")[0]["sceneId"] == "base"
    assert previews_module._role_scenes(diagnostics, "end")[0]["sceneId"] == "flood"


def test_actual_dates_fall_back_to_scenario_keys() -> None:
    diagnostics = {"dates": {"baseline": ["2020-04-01"], "event": ["2021-04-01"]}}
    assert previews_module._actual_dates(diagnostics, "start") == ["2020-04-01"]
    assert previews_module._actual_dates(diagnostics, "end") == ["2021-04-01"]


def test_actual_dates_prefers_common_field() -> None:
    diagnostics = {
        "actualDates": {"start": ["2020-07-01"], "end": ["2025-07-01"]},
        "dates": {"start": ["2000-01-01"]},
    }
    assert previews_module._actual_dates(diagnostics, "start") == ["2020-07-01"]
    assert previews_module._actual_dates(diagnostics, "end") == ["2025-07-01"]
