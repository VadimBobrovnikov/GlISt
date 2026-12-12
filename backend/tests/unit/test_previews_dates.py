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


def test_preview_headers_include_bbox_dates_and_scenes() -> None:
    diagnostics = {
        "bbox": [37.5, 55.7, 37.6, 55.8],
        "actualDates": {"start": ["2020-07-01"], "end": ["2025-07-01"]},
        "scenes": {
            "start": [{"sceneId": "S2-START"}],
            "end": [{"sceneId": "S2-END"}],
        },
    }
    headers = previews_module._preview_headers(
        diagnostics,
        "start",
        [{"sceneId": "S2-START"}, {"sceneId": "S2-START-2"}],
    )
    assert headers["X-Data-Dates"] == "2020-07-01"
    assert headers["X-Data-Bbox"] == "37.500000,55.700000,37.600000,55.800000"
    assert headers["X-Data-Crs"] == "EPSG:4326"
    assert headers["X-Data-Scene-Ids"] == "S2-START,S2-START-2"
    assert headers["X-Data-Scenes"] == "2"
    assert "x" in headers["X-Preview-Shape"]


def test_actual_dates_prefers_common_field() -> None:
    diagnostics = {
        "actualDates": {"start": ["2020-07-01"], "end": ["2025-07-01"]},
        "dates": {"start": ["2000-01-01"]},
    }
    assert previews_module._actual_dates(diagnostics, "start") == ["2020-07-01"]
    assert previews_module._actual_dates(diagnostics, "end") == ["2025-07-01"]
