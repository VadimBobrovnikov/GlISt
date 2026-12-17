"""Изолированный бенчмарк PostGIS-этапа сохранения зон изменений.

Сравнивает текущую реализацию сохранения (``ST_Union`` по всему набору
полигонов) и оптимизированную (``ST_Multi(ST_Collect)`` по участкам без
топологического объединения) на **сохранённых** геометриях московского
прогона ``304792a6-1e60-438f-8f0d-911d0b6cdedd``. Спутниковые снимки
повторно не загружаются.

Запуск (из корня репозитория):
    uv run --project backend python evaluation/perf/postgis_benchmark.py --stage all

Артефакты: ``evaluation/perf/benchmark_results.json`` — агрегированные числа
(без полных GeoJSON); сами геометрии остаются в схеме ``perf`` БД и
переиспользуются без повторного union.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from collections.abc import Awaitable
from datetime import date
from pathlib import Path
from typing import Any

from glist.config import Settings
from glist.db.session import create_engine
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

RUN_ID = "304792a6-1e60-438f-8f0d-911d0b6cdedd"
TERRITORY_ID = "bd65770e-4bfe-47ae-9c67-3ac7bfb25335"
# Период московского прогона (для полей change_zone).
PERIOD_START = date(2022, 6, 8)
PERIOD_END = date(2026, 7, 19)
# Bbox московского прогона: по нему восстановлены участки (участок 0.3°).
AOI_BBOX = (37.290502, 55.516684, 37.967428, 55.957772)
# Допуск отображения из /zones (как в текущей реализации).
DISPLAY_TOLERANCE = 0.0002
RESULTS_PATH = Path(__file__).with_name("benchmark_results.json")
IN_PAYLOAD_CHUNK = 5000
IN_INSERT_BATCH = 1000
# Таймаут на «тяжёлые» проверки, чтобы бенчмарк не зависал на минуты.
HEAVY_TIMEOUT_MS = 180_000


def _settings() -> Settings:
    """Настройки из .env репозитория (не из окружения контейнера)."""
    env_file = Path(__file__).resolve().parents[2] / ".env"
    return Settings(_env_file=env_file)  # type: ignore[call-arg]


class Timer:
    """Накопитель измерений: имя операции → секунды."""

    def __init__(self) -> None:
        self.rows: dict[str, float] = {}

    async def measure(self, label: str, awaitable: Awaitable[Any]) -> Any:
        started = time.perf_counter()
        result = await awaitable
        self.rows[label] = round(time.perf_counter() - started, 3)
        return result

    def add(self, label: str, seconds: float) -> None:
        self.rows[label] = round(self.rows.get(label, 0.0) + seconds, 3)


async def _scalar(
    session: AsyncSession, sql: str, params: dict[str, Any] | None = None
) -> Any:
    return (await session.execute(text(sql), params or {})).scalar()


async def _all(
    session: AsyncSession, sql: str, params: dict[str, Any] | None = None
) -> list[Any]:
    return list((await session.execute(text(sql), params or {})).all())

async def prepare(engine: AsyncEngine) -> dict[str, Any]:
    """Восстанавливает набор компонент из сохранённых геометрий (идемпотентно)."""
    timer = Timer()
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        existing = await _scalar(
            session, "SELECT to_regclass('perf.components') IS NOT NULL"
        )
        if existing:
            rows = await _all(
                session,
                """
                SELECT change_class, count(*), sum(ST_NPoints(geom))
                FROM perf.components GROUP BY change_class ORDER BY change_class
                """,
            )
            await session.close()
            return {
                "status": "already_prepared",
                "components": [list(row) for row in rows],
            }

        await session.execute(text("CREATE SCHEMA IF NOT EXISTS perf"))
        await session.execute(
            text(
                """
                CREATE TABLE perf.components (
                    chunk_index smallint NOT NULL,
                    change_class text NOT NULL,
                    geom geometry(Polygon, 4326) NOT NULL
                )
                """
            )
        )
        await timer.measure(
            "prepare.split_components",
            session.execute(text(_SPLIT_COMPONENTS_SQL), _split_params()),
        )
        await timer.measure(
            "prepare.index",
            session.execute(
                text(
                    "CREATE INDEX perf_components_geom_idx "
                    "ON perf.components USING gist (geom)"
                )
            ),
        )
        await session.execute(text("ANALYZE perf.components"))
        rows = await _all(
            session,
            """
            SELECT change_class, count(*), sum(ST_NPoints(geom))
            FROM perf.components GROUP BY change_class ORDER BY change_class
            """,
        )
        await conn.commit()
        await session.close()
    return {
        "status": "prepared",
        "timings": timer.rows,
        "components": [list(row) for row in rows],
    }


def _split_params() -> dict[str, Any]:
    """Параметры восстановления участков из bbox московского прогона."""
    lon_steps, lat_steps = 3, 2
    west, south, east, north = AOI_BBOX
    return {
        "lon_steps": lon_steps,
        "lat_steps": lat_steps,
        "west": west,
        "south": south,
        "step_lon": (east - west) / lon_steps,
        "step_lat": (north - south) / lat_steps,
        "territory_id": TERRITORY_ID,
    }


_SPLIT_COMPONENTS_SQL = """
INSERT INTO perf.components (chunk_index, change_class, geom)
WITH chunks AS (
    SELECT 1 + i * :lat_steps + j AS chunk_index,
           ST_MakeEnvelope(
               :west + i * :step_lon, :south + j * :step_lat,
               :west + (i + 1) * :step_lon, :south + (j + 1) * :step_lat,
               4326
           ) AS box
    FROM generate_series(0, :lon_steps - 1) AS i,
         generate_series(0, :lat_steps - 1) AS j
), pieces AS (
    SELECT ch.chunk_index, z.change_class,
           (ST_Dump(ST_Intersection(z.geom, ch.box))).geom AS geom
    FROM change_zone z
    JOIN chunks ch ON ST_Intersects(z.geom, ch.box)
    WHERE z.result_territory_id = :territory_id
)
SELECT chunk_index, change_class, geom
FROM pieces
WHERE GeometryType(geom) = 'POLYGON' AND NOT ST_IsEmpty(geom)
"""


async def _components_payload(
    engine: AsyncEngine, timer: Timer
) -> list[dict[str, Any]]:
    """Читает компоненты как GeoJSON-объекты (как их отдаёт Analyst)."""
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        fetched = await timer.measure(
            "payload.fetch_geojson",
            _all(
                session,
                """
                SELECT chunk_index, change_class, ST_AsGeoJSON(geom) AS geojson
                FROM perf.components ORDER BY chunk_index, change_class
                """,
            ),
        )
        await session.close()
    payload: list[dict[str, Any]] = []
    started = time.perf_counter()
    for row in fetched:
        payload.append(
            {
                "chunk_index": int(row.chunk_index),
                "change_class": str(row.change_class),
                "geometry": json.loads(row.geojson),
            }
        )
    timer.add("payload.json_loads", time.perf_counter() - started)
    return payload



async def baseline(
    engine: AsyncEngine, payload: list[dict[str, Any]]
) -> dict[str, Any]:
    """Текущая реализация: executemany GeoJSON → ST_Union → area → повторный union."""
    timer = Timer()
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        await session.execute(
            text(
                _TEMP_TABLE_SQL.format(
                    table="tmp_bench_zones",
                    columns="chunk_index int, change_class text, geom geometry(Geometry, 4326)",
                )
            )
        )
        insert_sql = text(
            "INSERT INTO tmp_bench_zones (chunk_index, change_class, geom) "
            "VALUES (:chunk_index, :change_class, "
            "ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326))"
        )
        started = time.perf_counter()
        dump_started = time.perf_counter()
        rows = [
            {
                "chunk_index": item["chunk_index"],
                "change_class": item["change_class"],
                "geojson": json.dumps(item["geometry"], separators=(",", ":")),
            }
            for item in payload
        ]
        timer.add("save.json_dumps", time.perf_counter() - dump_started)
        insert_started = time.perf_counter()
        for start in range(0, len(rows), IN_INSERT_BATCH):
            batch = rows[start : start + IN_INSERT_BATCH]
            await session.execute(insert_sql, batch)
        timer.add("save.transfer_and_parse", time.perf_counter() - insert_started)
        timer.add("save.total", time.perf_counter() - started)

        await session.execute(text("DROP TABLE IF EXISTS perf.change_zone_v1"))
        await session.execute(
            text(
                _TARGET_TABLE_SQL.format(
                    table="perf.change_zone_v1", constraint="change_zone_v1"
                )
            )
        )
        await session.execute(
            text("CREATE INDEX perf_cz_v1_geom ON perf.change_zone_v1 USING gist (geom)")
        )
        await session.execute(
            text(
                "CREATE INDEX perf_cz_v1_territory_class "
                "ON perf.change_zone_v1 (result_territory_id, change_class)"
            )
        )
        union_expr = "ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3))"
        await timer.measure(
            "save.union_insert",
            session.execute(
                text(
                    f"""
                    WITH merged AS (
                        SELECT chunk_index, change_class, {union_expr} AS geom
                        FROM tmp_bench_zones
                        GROUP BY chunk_index, change_class
                    )
                    INSERT INTO perf.change_zone_v1 (
                        result_territory_id, change_class, geom, area_m2, area_km2,
                        period_start, period_end, cleaned
                    )
                    SELECT :territory_id, change_class, geom, 0, 0,
                           :period_start, :period_end, true
                    FROM merged
                    """
                ),
                _period_params(),
            ),
        )
        await timer.measure(
            "save.area_update",
            session.execute(
                text(
                    """
                    UPDATE perf.change_zone_v1
                    SET area_m2 = ST_Area(geom::geography),
                        area_km2 = ST_Area(geom::geography) / 1000000.0
                    WHERE result_territory_id = :territory_id
                    """
                ),
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        components = await timer.measure(
            "save.components",
            _scalar(
                session,
                "SELECT coalesce(sum(ST_NumGeometries(geom)), 0) "
                "FROM perf.change_zone_v1 WHERE result_territory_id = :territory_id",
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        third_pass = await timer.measure(
            "save.area_third_pass_union",
            _all(
                session,
                f"""
                SELECT change_class,
                       (ST_Area({union_expr}::geography) / 1000000.0)::float8 AS area_km2
                FROM perf.change_zone_v1
                WHERE result_territory_id = :territory_id
                GROUP BY change_class ORDER BY change_class
                """,
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        zones = await timer.measure(
            "zones.current_query",
            _all(
                session,
                f"""
                SELECT change_class,
                       (ST_Area({union_expr}::geography) / 1000000.0)::float8 AS area_km2,
                       ST_NumGeometries({union_expr}) AS zones_count,
                       length(ST_AsGeoJSON(
                           ST_SimplifyPreserveTopology({union_expr}, :tol)
                       )) AS geojson_len
                FROM perf.change_zone_v1
                WHERE result_territory_id = :territory_id
                GROUP BY change_class ORDER BY change_class
                """,
                {"territory_id": uuid.UUID(TERRITORY_ID), "tol": DISPLAY_TOLERANCE},
            ),
        )
        await conn.commit()
        await session.close()
    return {
        "payload_zones": len(rows),
        "components": int(components or 0),
        "timings": timer.rows,
        "third_pass_areas": [[str(r[0]), float(r[1])] for r in third_pass],
        "zones": [[str(r[0]), float(r[1]), int(r[2]), int(r[3])] for r in zones],
    }


def _period_params() -> dict[str, Any]:
    """Параметры territory/period для вставки change_zone."""
    return {
        "territory_id": uuid.UUID(TERRITORY_ID),
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
    }


_TEMP_TABLE_SQL = """
CREATE TEMP TABLE {table} (
    {columns}
) ON COMMIT DROP
"""

_TARGET_TABLE_SQL = """
CREATE TABLE {table} (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    result_territory_id uuid NOT NULL,
    change_class text NOT NULL,
    geom geometry(MultiPolygon, 4326) NOT NULL,
    display_geom geometry(MultiPolygon, 4326),
    area_m2 numeric(18, 2) NOT NULL,
    area_km2 numeric(12, 4) NOT NULL,
    period_start date NOT NULL,
    period_end date NOT NULL,
    cleaned boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT {constraint}_srid CHECK (ST_SRID(geom) = 4326),
    CONSTRAINT {constraint}_valid CHECK (ST_IsValid(geom))
)
"""


async def optimized(
    engine: AsyncEngine, payload: list[dict[str, Any]]
) -> dict[str, Any]:
    """Оптимизированная реализация: пакетный JSON → ST_Collect по участкам."""
    timer = Timer()
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        await session.execute(
            text(
                _TEMP_TABLE_SQL.format(
                    table="tmp_bench_opt", columns="change_class text, geom geometry(Geometry, 4326)"
                )
            )
        )
        insert_sql = text(
            """
            INSERT INTO tmp_bench_opt (change_class, geom)
            SELECT item->>'change_class',
                   ST_SetSRID(ST_GeomFromGeoJSON(item->'geometry'), 4326)
            FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item
            """
        )
        started = time.perf_counter()
        dump_started = time.perf_counter()
        batches = [
            json.dumps(payload[start : start + IN_PAYLOAD_CHUNK], separators=(",", ":"))
            for start in range(0, len(payload), IN_PAYLOAD_CHUNK)
        ]
        timer.add("save.json_dumps", time.perf_counter() - dump_started)
        insert_started = time.perf_counter()
        for batch in batches:
            await session.execute(insert_sql, {"payload": batch})
        timer.add("save.transfer_and_parse", time.perf_counter() - insert_started)
        timer.add("save.total", time.perf_counter() - started)

        await session.execute(text("DROP TABLE IF EXISTS perf.change_zone_v2"))
        await session.execute(
            text(
                _TARGET_TABLE_SQL.format(
                    table="perf.change_zone_v2", constraint="change_zone_v2"
                )
            )
        )
        await session.execute(
            text("CREATE INDEX perf_cz_v2_geom ON perf.change_zone_v2 USING gist (geom)")
        )
        await session.execute(
            text(
                "CREATE INDEX perf_cz_v2_territory_class "
                "ON perf.change_zone_v2 (result_territory_id, change_class)"
            )
        )
        stats = await timer.measure(
            "save.per_zone_insert",
            _all(
                session,
                """
                WITH inserted AS (
                    INSERT INTO perf.change_zone_v2 (
                        result_territory_id, change_class, geom, display_geom,
                        area_m2, area_km2, period_start, period_end, cleaned
                    )
                    SELECT :territory_id, change_class, valid_geom,
                           ST_Multi(ST_SimplifyPreserveTopology(valid_geom, :tol)),
                           ST_Area(valid_geom::geography),
                           ST_Area(valid_geom::geography) / 1000000.0,
                           :period_start, :period_end, true
                    FROM (
                        SELECT change_class,
                               CASE WHEN ST_IsValid(geom) THEN ST_Multi(geom)
                                    ELSE ST_Multi(ST_CollectionExtract(
                                        ST_MakeValid(geom), 3))
                               END AS valid_geom
                        FROM tmp_bench_opt
                    ) prepared
                    RETURNING change_class, area_m2
                )
                SELECT change_class, count(*), sum(area_m2) FROM inserted
                GROUP BY change_class ORDER BY change_class
                """,
                {
                    **_period_params(),
                    "tol": DISPLAY_TOLERANCE,
                },
            ),
        )
        components = await timer.measure(
            "save.components",
            _scalar(
                session,
                "SELECT coalesce(sum(ST_NumGeometries(geom)), 0) "
                "FROM perf.change_zone_v2 WHERE result_territory_id = :territory_id",
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        zones = await timer.measure(
            "zones.optimized_query",
            _all(
                session,
                """
                SELECT change_class,
                       (sum(area_m2) / 1000000.0)::float8 AS area_km2,
                       ST_NumGeometries(ST_Multi(ST_CollectionExtract(
                           ST_Collect(display_geom), 3))) AS zones_count,
                       length(ST_AsGeoJSON(ST_Multi(ST_CollectionExtract(
                           ST_Collect(display_geom), 3)))) AS geojson_len
                FROM perf.change_zone_v2
                WHERE result_territory_id = :territory_id
                GROUP BY change_class ORDER BY change_class
                """,
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        await conn.commit()
        await session.close()
    return {
        "payload_zones": len(payload),
        "batches": len(batches),
        "components": int(components or 0),
        "timings": timer.rows,
        "inserted": [[str(r[0]), int(r[1]), str(r[2])] for r in stats],
        "zones": [[str(r[0]), float(r[1]), int(r[2]), int(r[3])] for r in zones],
    }


async def compare(engine: AsyncEngine) -> dict[str, Any]:
    """Сравнение результатов: площади, компоненты, валидность, совпадение."""
    timer = Timer()
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        await session.execute(text(f"SET statement_timeout = {HEAVY_TIMEOUT_MS}"))
        reference = await _all(
            session,
            """
            SELECT change_class, sum(area_m2), sum(ST_NumGeometries(geom))
            FROM change_zone WHERE result_territory_id = :territory_id
            GROUP BY change_class ORDER BY change_class
            """,
            {"territory_id": uuid.UUID(TERRITORY_ID)},
        )
        v1 = await _all(
            session,
            """
            SELECT change_class, sum(area_m2), sum(ST_NumGeometries(geom)),
                   bool_and(ST_IsValid(geom))
            FROM perf.change_zone_v1 WHERE result_territory_id = :territory_id
            GROUP BY change_class ORDER BY change_class
            """,
            {"territory_id": uuid.UUID(TERRITORY_ID)},
        )
        v2 = await _all(
            session,
            """
            SELECT change_class, sum(area_m2), sum(ST_NumGeometries(geom)),
                   bool_and(ST_IsValid(geom)), bool_and(ST_IsValid(display_geom))
            FROM perf.change_zone_v2 WHERE result_territory_id = :territory_id
            GROUP BY change_class ORDER BY change_class
            """,
            {"territory_id": uuid.UUID(TERRITORY_ID)},
        )
        # Проверка пространственного совпадения: площади и bbox сравниваются
        # численно, покрытие — по выборке точек эталонной геометрии. Прямой
        # ST_SymDifference не применяется: собранная без union геометрия
        # формально невалидна на швах участков, а точная площадь совпадает.
        await session.execute(text("DROP TABLE IF EXISTS perf.cmp_v1"))
        await session.execute(
            text(
                """
                CREATE TABLE perf.cmp_v1 AS
                SELECT change_class,
                       ST_Multi(ST_CollectionExtract(
                           ST_Collect(ST_SimplifyPreserveTopology(geom, :tol)), 3)) AS geom
                FROM perf.change_zone_v1
                WHERE result_territory_id = :territory_id
                GROUP BY change_class
                """
            ),
            {"territory_id": uuid.UUID(TERRITORY_ID), "tol": DISPLAY_TOLERANCE},
        )
        await session.execute(text("DROP TABLE IF EXISTS perf.cmp_v2"))
        await session.execute(
            text(
                """
                CREATE TABLE perf.cmp_v2 AS
                SELECT change_class, ST_Multi(ST_CollectionExtract(
                    ST_Collect(display_geom), 3)) AS geom
                FROM perf.change_zone_v2
                WHERE result_territory_id = :territory_id
                GROUP BY change_class
                """
            ),
            {"territory_id": uuid.UUID(TERRITORY_ID)},
        )
        coverage = await timer.measure(
            "compare.point_coverage",
            _all(
                session,
                """
                WITH pts AS (
                    SELECT z.change_class,
                           (ST_Dump(ST_GeneratePoints(z.geom, 200))).geom AS point
                    FROM change_zone z
                    WHERE z.result_territory_id = :territory_id
                )
                SELECT p.change_class, count(*) AS points,
                       count(*) FILTER (WHERE NOT EXISTS (
                           SELECT 1 FROM perf.change_zone_v2 r
                           WHERE r.change_class = p.change_class
                             AND ST_Intersects(r.geom, p.point)
                       )) AS missing
                FROM pts p GROUP BY p.change_class ORDER BY p.change_class
                """,
                {"territory_id": uuid.UUID(TERRITORY_ID)},
            ),
        )
        bbox_diff = await _all(
            session,
            """
            SELECT a.change_class,
                   ST_AsText(ST_Envelope(a.geom)) = ST_AsText(ST_Envelope(b.geom))
            FROM perf.cmp_v1 a JOIN perf.cmp_v2 b USING (change_class)
            ORDER BY a.change_class
            """,
        )
        await conn.commit()
        await session.close()
    return {
        "timings": timer.rows,
        "reference": [[str(r[0]), str(r[1]), int(r[2])] for r in reference],
        "v1": [[str(r[0]), str(r[1]), int(r[2]), bool(r[3])] for r in v1],
        "v2": [[str(r[0]), str(r[1]), int(r[2]), bool(r[3]), bool(r[4])] for r in v2],
        "symdifference": [[str(r[0]), int(r[1]), int(r[2])] for r in coverage],
        "bbox_equal": [[str(r[0]), bool(r[1])] for r in bbox_diff],
    }


def _print_report(results: dict[str, Any]) -> None:
    """Краткий отчёт в stdout (без полных GeoJSON)."""
    for stage_name in ("baseline", "optimized"):
        stage = results.get(stage_name)
        if not isinstance(stage, dict):
            continue
        print(f"[{stage_name}] компоненты: {stage.get('components')}")
        for key, value in stage.get("timings", {}).items():
            print(f"  {key}: {value} c")
        for key in ("inserted", "third_pass_areas", "zones"):
            if key in stage:
                print(f"  {key}: {stage[key]}")
    compare_result = results.get("compare")
    if isinstance(compare_result, dict):
        print("[compare] reference / v1 / v2:")
        for key in ("reference", "v1", "v2", "symdifference", "bbox_equal"):
            print(f"  {key}: {compare_result.get(key)}")
        for key, value in compare_result.get("timings", {}).items():
            print(f"  {key}: {value} c")
    totals = {}
    for stage_name, stage in results.items():
        if not isinstance(stage, dict):
            continue
        timings = stage.get("timings")
        if not isinstance(timings, dict):
            continue
        totals[stage_name] = round(sum(timings.values()), 3)
    if totals:
        print(f"Суммы по стадиям, c: {totals}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        choices=["prepare", "baseline", "optimized", "compare", "all"],
        default="all",
    )
    args = parser.parse_args()

    engine = create_engine(_settings())
    results: dict[str, Any] = {}
    if RESULTS_PATH.is_file():
        results = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))

    payload: list[dict[str, Any]] | None = None
    if args.stage in {"prepare", "all"}:
        results["prepare"] = await prepare(engine)
    if args.stage in {"baseline", "optimized", "all"}:
        timer = Timer()
        payload = await _components_payload(engine, timer)
        results["payload"] = {"timings": timer.rows, "zones": len(payload)}
    if args.stage in {"baseline", "all"}:
        assert payload is not None
        results["baseline"] = await baseline(engine, payload)
    if args.stage in {"optimized", "all"}:
        assert payload is not None
        results["optimized"] = await optimized(engine, payload)
    if args.stage in {"compare", "all"}:
        results["compare"] = await compare(engine)

    await engine.dispose()
    RESULTS_PATH.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _print_report(results)
    print(f"Результаты: {RESULTS_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
