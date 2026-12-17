"""Тесты сохранения зон изменений (PostGIS, без ST_Union на весь набор).

Проверяют оптимизированный путь сохранения: пакетная загрузка JSON →
``ST_Multi(ST_Collect)`` по участкам и классу, однократный расчёт площади и
витринной (упрощённой) геометрии. Топологический ``ST_Union`` по десяткам
тысяч полигонов из сохранения убран: он занимал минуты на крупных
территориях и не менял покрытие (компоненты одной маски не имеют общих рёбер).
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from glist.db.models import (
    AnalysisResult,
    AnalysisRun,
    AreaOfInterest,
    Query,
    ResultTerritory,
    SettingsProfile,
    User,
)
from glist.jobs.analyze_run import _insert_zones_bulk, _save_territories

_PERIOD_START = date(2022, 6, 8)
_PERIOD_END = date(2026, 7, 19)
_AOI_GEOMETRY = {
    "type": "Polygon",
    "coordinates": [
        [
            [37.5, 55.7],
            [37.6, 55.7],
            [37.6, 55.8],
            [37.5, 55.8],
            [37.5, 55.7],
        ]
    ],
}


def _square(lon: float, lat: float, size: float = 0.001) -> dict[str, Any]:
    """Полигон-квадрат в EPSG:4326 (аналог компоненты растра)."""
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [lon, lat],
                [lon + size, lat],
                [lon + size, lat + size],
                [lon, lat + size],
                [lon, lat],
            ]
        ],
    }


def _zone(
    change_class: str,
    chunk_index: int,
    lon: float,
    lat: float,
    size: float = 0.001,
) -> dict[str, Any]:
    """Зона изменений в форме, которую возвращает Analyst."""
    return {
        "territory_name": "Тест",
        "change_class": change_class,
        "chunk_index": chunk_index,
        "geometry": _square(lon, lat, size),
        "cleaned": True,
    }


async def _create_run_chain(
    session: AsyncSession,
) -> tuple[AnalysisRun, AnalysisResult]:
    """Создаёт минимальную цепочку записей для FK-зависимостей change_zone."""
    user = User(display_name="Тест")
    session.add(user)
    await session.flush()
    profile = SettingsProfile(
        settings_hash=f"hash-{uuid.uuid4().hex}",
        name="Тест",
        values={"ndvi_threshold": 0.3},
    )
    session.add(profile)
    await session.flush()
    query = Query(
        user_id=user.id,
        text="Тестовый запрос анализа",
        language="ru",
        query_kind="primary",
        status="в обработке",
    )
    session.add(query)
    await session.flush()
    run = AnalysisRun(
        query_id=query.id,
        status="в обработке",
        trace_id=f"trace-{uuid.uuid4().hex}",
        settings_hash=profile.settings_hash,
        params_hash=f"params-{uuid.uuid4().hex}",
        seed=42,
        rag_index_version="v1",
        model_versions={},
    )
    session.add(run)
    await session.flush()
    result = AnalysisResult(
        run_id=run.id,
        params_hash=f"result-{uuid.uuid4().hex}",
        mode="single",
        territories_count=1,
        has_overlap=False,
        summary_text="сводка",
        explanation_text="пояснение",
        citations={},
        sources_summary={},
        validation_outcome="passed",
    )
    session.add(result)
    await session.flush()
    return run, result


async def _create_territory(
    session: AsyncSession,
    result: AnalysisResult,
    run: AnalysisRun,
) -> ResultTerritory:
    """Создаёт AOI и территорию результата с заданной границей."""
    aoi = AreaOfInterest(
        name="Тест",
        name_source="generated",
        aoi_type="admin",
        boundary=(
            "SRID=4326;POLYGON((37.5 55.7, 37.6 55.7, 37.6 55.8, 37.5 55.8, "
            "37.5 55.7))"
        ),
        validity_fixed=True,
        area_km2=Decimal("0"),
    )
    session.add(aoi)
    await session.flush()
    territory = ResultTerritory(
        result_id=result.id,
        aoi_id=aoi.id,
        position=1,
        territory_name="Тест",
        retained_area_km2=Decimal("0"),
        lost_area_km2=Decimal("0"),
        new_area_km2=Decimal("0"),
        source_run_id=run.id,
    )
    session.add(territory)
    await session.flush()
    return territory


@pytest.mark.asyncio
async def test_insert_zones_bulk_saves_all_components_without_union(
    db_session: AsyncSession,
) -> None:
    """Компоненты сохраняются по (участок, класс) без ST_Union."""
    run, result = await _create_run_chain(db_session)
    territory = await _create_territory(db_session, result, run)
    zones = [
        _zone("retained", 1, 37.500, 55.700),
        _zone("retained", 1, 37.510, 55.700),
        _zone("retained", 2, 37.550, 55.750),
        _zone("lost", 1, 37.520, 55.720),
        _zone("new", 2, 37.560, 55.760),
    ]

    inserted = await _insert_zones_bulk(
        db_session,
        territory_id=territory.id,
        zones=zones,
        period_start=_PERIOD_START,
        period_end=_PERIOD_END,
    )

    rows = (
        await db_session.execute(
            text(
                """
                SELECT change_class,
                       ST_IsValid(geom) AS is_valid,
                       ST_NumGeometries(geom) AS components,
                       (display_geom IS NOT NULL) AS has_display,
                       ST_IsValid(display_geom) AS display_valid,
                       ST_NPoints(display_geom) <= ST_NPoints(geom) AS display_simpler,
                       area_m2
                FROM change_zone
                WHERE result_territory_id = :territory_id
                ORDER BY change_class
                """
            ),
            {"territory_id": territory.id},
        )
    ).all()

    # Каждая зона Analyst сохраняется отдельной строкой (без растворения).
    assert len(rows) == len(zones)
    assert all(bool(row.is_valid) for row in rows)
    assert all(bool(row.has_display) for row in rows)
    assert all(bool(row.display_simpler) for row in rows)
    assert sum(int(row.components) for row in rows) == len(zones)
    assert int(inserted["components"]) == len(zones)

    stored_areas: dict[str, Decimal] = {}
    for row in rows:
        change_class = str(row.change_class)
        stored_areas[change_class] = stored_areas.get(
            change_class, Decimal("0")
        ) + Decimal(str(row.area_m2))
    for change_class, area_m2 in stored_areas.items():
        union_area = (
            await db_session.execute(
                text(
                    "SELECT ST_Area(ST_Multi(ST_Collect(geom))::geography) "
                    "FROM change_zone WHERE result_territory_id = :territory_id "
                    "AND change_class = :change_class"
                ),
                {
                    "territory_id": territory.id,
                    "change_class": change_class,
                },
            )
        ).scalar()
        assert abs(area_m2 - Decimal(str(union_area))) <= Decimal("0.5")


@pytest.mark.asyncio
async def test_insert_zones_bulk_skips_zones_without_geometry(
    db_session: AsyncSession,
) -> None:
    """Зоны без геометрии и с неизвестным классом не сохраняются."""
    run, result = await _create_run_chain(db_session)
    territory = await _create_territory(db_session, result, run)
    zones = [
        {"change_class": "retained", "chunk_index": 1},
        {"change_class": "unknown", "chunk_index": 1, "geometry": _square(37.5, 55.7)},
    ]

    inserted = await _insert_zones_bulk(
        db_session,
        territory_id=territory.id,
        zones=zones,
        period_start=_PERIOD_START,
        period_end=_PERIOD_END,
    )

    total = (
        await db_session.execute(
            text("SELECT count(*) FROM change_zone WHERE result_territory_id = :tid"),
            {"tid": territory.id},
        )
    ).scalar()
    assert inserted == {"components": 0, "area_m2": {}}
    assert int(total or 0) == 0


@pytest.mark.asyncio
async def test_save_territories_uses_single_area_pass(
    db_session: AsyncSession,
) -> None:
    """Статистика территории считается из сохранённых площадей (без union)."""
    run, result = await _create_run_chain(db_session)
    zones = [
        _zone("retained", 1, 37.500, 55.700),
        _zone("retained", 1, 37.510, 55.700),
        _zone("lost", 1, 37.520, 55.720),
        _zone("new", 2, 37.560, 55.760),
    ]
    graph_result: dict[str, Any] = {
        "context": {
            "change_zones": zones,
            "aoi_geometry": _AOI_GEOMETRY,
            "period": {"start": "2022-06-08", "end": "2026-07-19"},
        }
    }

    await _save_territories(db_session, result, run, graph_result)
    await db_session.flush()

    territory_row = (
        await db_session.execute(
            text(
                """
                SELECT id, retained_area_km2, lost_area_km2, new_area_km2
                FROM result_territory WHERE result_id = :result_id
                """
            ),
            {"result_id": result.id},
        )
    ).one()

    stored = (
        await db_session.execute(
            text(
                """
                SELECT change_class, sum(area_m2) AS area_m2,
                       sum(ST_NumGeometries(geom)) AS components
                FROM change_zone
                WHERE result_territory_id = :territory_id
                GROUP BY change_class
                """
            ),
            {"territory_id": territory_row.id},
        )
    ).all()
    by_class = {str(row.change_class): row for row in stored}

    for change_class, field in (
        ("retained", territory_row.retained_area_km2),
        ("lost", territory_row.lost_area_km2),
        ("new", territory_row.new_area_km2),
    ):
        expected = Decimal(str(by_class[change_class].area_m2)) / Decimal(1000000)
        assert abs(Decimal(field) - expected) <= Decimal("0.0001")

    assert result.total_area_km2 is not None
    assert int(result.total_area_km2["zones"]) == len(zones)
    assert result.territories_count == 1



@pytest.mark.asyncio
async def test_save_territories_deduplicates_chunk_overlap(
    db_session: AsyncSession,
) -> None:
    """Площадь класса дедуплицируется в полосе перекрытия охватов участков."""
    run, result = await _create_run_chain(db_session)
    # Одна и та же зона приходит из двух участков; охваты перекрываются в
    # полосе 37.49…37.51, которая полностью накрывает зону.
    zones = [
        _zone("retained", 1, 37.500, 55.700),
        _zone("retained", 2, 37.500, 55.700),
    ]
    graph_result: dict[str, Any] = {
        "context": {
            "change_zones": zones,
            "aoi_geometry": _AOI_GEOMETRY,
            "period": {"start": "2022-06-08", "end": "2026-07-19"},
            "bbox": [37.4, 55.6, 37.6, 55.8],
            "chunk_extents": [
                [37.400, 55.600, 37.510, 55.800],
                [37.490, 55.600, 37.600, 55.800],
            ],
        }
    }

    await _save_territories(db_session, result, run, graph_result)
    await db_session.flush()

    territory_row = (
        await db_session.execute(
            text(
                "SELECT id, retained_area_km2 FROM result_territory "
                "WHERE result_id = :result_id"
            ),
            {"result_id": result.id},
        )
    ).one()
    rows = (
        await db_session.execute(
            text(
                "SELECT area_m2 FROM change_zone "
                "WHERE result_territory_id = :territory_id"
            ),
            {"territory_id": territory_row.id},
        )
    ).all()
    single_area = (
        await db_session.execute(
            text(
                "SELECT ST_Area(ST_SetSRID(ST_GeomFromGeoJSON(:geom), 4326)"
                "::geography)"
            ),
            {"geom": json.dumps(_square(37.500, 55.700))},
        )
    ).scalar()

    # Обе зоны сохранены (малые зоны не удаляются), но площадь учтена один раз.
    assert len(rows) == 2
    assert abs(
        Decimal(territory_row.retained_area_km2)
        - Decimal(str(single_area)) / Decimal(1000000)
    ) <= Decimal("0.0001")
    assert result.total_area_km2 is not None
    assert int(result.total_area_km2["zones"]) == 2
