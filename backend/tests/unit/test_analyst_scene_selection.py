"""Регрессии выбора сцен и сезонных окон (этап 1).

Причина низкого покрытия: сцены выбирались только по облачности, поэтому
набор мог состоять из одного MGRS-тайла (82–91% bbox — NoData), а зимний
сезон считался сопоставимым без проверки снега/валидных пикселей.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import patch

import pytest

from glist.agents import analyst as analyst_module

_BBOX = [37.35, 55.55, 37.85, 55.92]
# Один MGRS-тайл покрывает лишь часть Москвы; четыре тайла — весь bbox.
_TILE_V = [37.35, 55.55, 37.75, 55.92]
_TILE_U = [37.55, 55.55, 37.85, 55.92]


def _scene(
    scene_id: str,
    dt: str,
    bbox: list[float],
    cloud: float = 0.1,
    month: int | None = None,
) -> dict[str, Any]:
    return {
        "id": scene_id,
        "datetime": dt,
        "bbox": bbox,
        "cloud_cover": cloud,
        "scl_url": f"{scene_id}-scl",
        "red_url": f"{scene_id}-red",
        "nir_url": f"{scene_id}-nir",
        "proj_epsg": 32637,
        "_month": month,
    }


def test_footprint_union_requires_all_tiles() -> None:
    """Два тайла одного ряда не покрывают bbox; четыре — покрывают."""
    two_tiles = analyst_module._bbox_coverage_fraction(
        _BBOX, [_TILE_V]
    )
    assert two_tiles < 0.9
    four_tiles = analyst_module._bbox_coverage_fraction(
        _BBOX,
        [
            _TILE_V,
            [_TILE_V[0], 55.75, _TILE_V[2], _TILE_V[3]],
            _TILE_U,
            [_TILE_U[0], 55.75, _TILE_U[2], _TILE_U[3]],
        ],
    )
    assert four_tiles > 0.99


def test_selection_prefers_full_coverage_over_single_tile() -> None:
    """Более облачный полный набор тайлов важнее ясной сцены одного тайла."""
    single = _scene("single", "2026-12-01", _TILE_V, cloud=0.0)
    full = [
        _scene("full-a", "2026-12-02", _TILE_V, cloud=5.0),
        _scene("full-b", "2026-12-02", [_TILE_V[0], 55.75, _TILE_V[2], 55.92], cloud=5.0),
        _scene("full-c", "2026-12-02", _TILE_U, cloud=5.0),
        _scene("full-d", "2026-12-02", [_TILE_U[0], 55.75, _TILE_U[2], 55.92], cloud=5.0),
    ]
    selected = analyst_module._select_covering_scenes(
        _BBOX, [single, *full], date(2026, 12, 12)
    )
    ids = {scene["id"] for scene in selected}
    assert {"full-a", "full-b", "full-c", "full-d"} <= ids


def test_season_candidates_include_next_year_for_december_start() -> None:
    """Для периода с декабря летние окна берутся в следующем году."""
    candidates = analyst_module._season_candidates(
        date(2021, 12, 12), date(2026, 12, 12)
    )
    starts = {start.isoformat() for start, _end, _m, _d in candidates}
    assert "2022-04-15" in starts
    assert "2022-07-15" in starts
    for candidate_start, candidate_end, _month, _day in candidates:
        assert date(2021, 12, 12) <= candidate_start < candidate_end <= date(
            2026, 12, 12
        )


@pytest.mark.asyncio
async def test_low_winter_coverage_switches_to_comparable_season() -> None:
    """Если зима заснежена, выбирается измеренно лучшее сопоставимое окно."""
    winter = [_scene("winter", "2022-01-10", _TILE_V)]
    summer = [_scene("summer", "2022-07-10", _TILE_V)]

    async def fake_search(
        bbox: list[float],
        center: date,
        role: str,
        bounds: tuple[date, date] | None = None,
    ) -> list[dict[str, Any]]:
        return winter if center.month in (12, 1, 2) else summer

    async def fake_probe(
        bbox: list[float], scenes: list[dict[str, Any]]
    ) -> dict[str, Any]:
        is_winter = scenes is winter
        return {
            "validShare": 0.08 if is_winter else 0.97,
            "snowShare": 0.42 if is_winter else 0.0,
            "cloudShare": 0.01,
            "sceneCount": len(scenes),
        }

    with (
        patch.object(analyst_module, "_search_center", fake_search),
        patch.object(analyst_module, "_probe_period_coverage", fake_probe),
    ):
        start_scenes, end_scenes, info = (
            await analyst_module._search_comparable_periods(
                _BBOX, date(2021, 12, 12), date(2026, 12, 12)
            )
        )

    assert info["method"] == "same_season"
    assert info["seasonAdjusted"] is True
    assert info["requestedMinValidCoverage"] == pytest.approx(0.08)
    assert info["usedCoverage"]["start"]["validShare"] == pytest.approx(0.97)
    assert start_scenes[0]["id"] == "summer"
    assert end_scenes[0]["id"] == "summer"
    assert info["usedCenters"]["start"] != "2021-12-12"


@pytest.mark.asyncio
async def test_requested_window_kept_when_coverage_is_good() -> None:
    """Хорошее покрытие запрошенных дат не подменяется другим сезоном."""
    scenes = [_scene("clear", "2024-06-10", _TILE_V)]

    async def fake_search(
        bbox: list[float],
        center: date,
        role: str,
        bounds: tuple[date, date] | None = None,
    ) -> list[dict[str, Any]]:
        return scenes

    async def fake_probe(
        bbox: list[float], items: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "validShare": 0.95,
            "snowShare": 0.0,
            "cloudShare": 0.0,
            "sceneCount": 1,
        }

    with (
        patch.object(analyst_module, "_search_center", fake_search),
        patch.object(analyst_module, "_probe_period_coverage", fake_probe),
    ):
        _start, _end, info = await analyst_module._search_comparable_periods(
            _BBOX, date(2024, 6, 1), date(2026, 6, 1)
        )
    assert info["method"] == "requested"
    assert info["seasonAdjusted"] is False
    assert info["usedCenters"] == {
        "start": "2024-06-01",
        "end": "2026-06-01",
    }


@pytest.mark.asyncio
async def test_period_composite_uses_union_extent_of_scenes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Композит не обрезается до min(rows)/min(cols) при сдвиге окон."""
    import numpy as np
    from rasterio.transform import Affine

    first = {
        "id": "A",
        "red_url": "a-red",
        "nir_url": "a-nir",
        "scl_url": "a-scl",
        "proj_epsg": 32637,
        "datetime": "2022-07-10",
    }
    second = {
        **first,
        "id": "B",
        "red_url": "b-red",
        "nir_url": "b-nir",
        "scl_url": "b-scl",
    }
    shape = (4, 4)
    transform_a = Affine(10, 0, 500000, 0, -10, 6200000)
    transform_b = Affine(10, 0, 500012, 0, -10, 6200004)

    def fake_read(
        url: str,
        bbox: tuple[float, float, float, float],
        band_number: int = 1,
        scale: float = 1.0,
        out_shape: tuple[int, int] | None = None,
        **kwargs: Any,
    ) -> tuple[np.ndarray, Affine]:
        transform = transform_a if url.startswith("a-") else transform_b
        if url.endswith("scl"):
            return np.full(shape, 4, dtype=np.uint8), transform
        if url.endswith("red"):
            return np.full(shape, 0.2, dtype=np.float32), transform
        return np.full(shape, 0.6, dtype=np.float32), transform

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(analyst_module, "read_cog_window", fake_read)
        composite, grid, accepted, rejected = await analyst_module._period_composite(
            [first, second], _BBOX
        )

    assert composite is not None
    assert grid is not None
    assert accepted is not None and len(accepted) == 2
    assert rejected == []
    assert grid["alignment"]["mode"] == "union_extent"
    assert grid["shape"][1] > shape[1] or grid["shape"][0] > shape[0]
    assert not np.isnan(composite).all()
