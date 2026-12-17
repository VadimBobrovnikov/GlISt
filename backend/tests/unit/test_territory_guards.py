"""Защита AOI: район не подменяется городом, огромный bbox не анализируется.

Регрессия эксперимента v2: при неразрешённой территории запуск мог уйти в
анализ AOI в 96 участкови висеть 18 минут в статусе «в обработке».
"""

from __future__ import annotations

from typing import Any

import pytest

from glist.agents import analyst


@pytest.mark.asyncio
async def test_district_is_not_replaced_by_city(monkeypatch: pytest.MonkeyPatch) -> None:
    """Если вместо района найден город — терминальный отказ, а не анализ города."""

    async def fake_geocode(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "name": "Москва",
            "kind": "city",
            "bbox": [37.2, 55.5, 37.9, 56.0],
            "geometry": None,
            "displayName": "Москва, Россия",
        }

    monkeypatch.setattr(analyst, "geocode_territory", fake_geocode)
    aoi = await analyst._resolve_territory_aoi(
        {"name": "Хамовники", "type": "district"},
        "Хамовники",
    )
    assert aoi["bbox"] is None
    assert aoi["stage"] == "territory_selection"
    assert "город" in str(aoi["error"])


@pytest.mark.asyncio
async def test_confirmed_huge_bbox_is_rejected() -> None:
    """Подтверждённая территория тоже проверяется по максимальному размеру."""
    aoi = await analyst._resolve_territory_aoi(
        {
            "name": "Область",
            "type": "district",
            "parent": "Москва",
            "bbox": [30.0, 50.0, 35.0, 55.0],
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[30, 50], [35, 50], [35, 55], [30, 55], [30, 50]]],
            },
            "source": "user",
        },
        "Область",
    )
    assert aoi["bbox"] is None
    assert aoi["stage"] == "aoi_size"
    assert "лимит" in str(aoi["error"])


def test_chunk_cap_detects_huge_aoi() -> None:
    """Число участков для 3°30′×2°24′ превышает защитный лимит."""
    chunks = analyst._chunk_bboxes([30.0, 50.0, 33.5, 52.4], analyst.ANALYSIS_CHUNK_SPAN_DEG)
    assert len(chunks) > analyst.MAX_ANALYSIS_CHUNKS
