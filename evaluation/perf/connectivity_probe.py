"""Проверка валидности полигонов rasterio при connectivity=4 и 8.

Создаёт маску с диагональными касаниями и дырами, полигонализует её обоими
режимами и проверяет валидность геометрий средствами PostGIS.
"""

from __future__ import annotations

import asyncio
import json

import numpy as np
import rasterio.features
from glist.config import Settings
from glist.db.session import create_engine
from rasterio.transform import from_origin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _mask(seed: int, shape: int = 120) -> np.ndarray:
    rng = np.random.default_rng(seed)
    mask = rng.random((shape, shape)) > 0.55
    # Диагональные касания и «пинчи»: сдвиг блоков создаёт точки самокасания.
    for step in range(3, shape - 3, 6):
        mask[step, step] = True
        mask[step + 1, step + 1] = True
        mask[step + 2, step + 2] = False
    return mask


def _polygons(mask: np.ndarray, connectivity: int) -> list[dict[str, object]]:
    transform = from_origin(37.0, 56.0, 0.0001, 0.0001)
    return [
        geometry
        for geometry, value in rasterio.features.shapes(
            mask.astype(np.uint8),
            mask=mask,
            transform=transform,
            connectivity=connectivity,
        )
        if int(value) == 1
    ]


async def main() -> None:
    env = Settings(_env_file=".env")  # type: ignore[call-arg]
    engine = create_engine(env)
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        for connectivity in (4, 8):
            polygons = _polygons(_mask(7), connectivity)
            invalid = 0
            for geometry in polygons:
                is_valid = (
                    await session.execute(
                        text(
                            "SELECT ST_IsValid(ST_SetSRID("
                            "ST_GeomFromGeoJSON(:geom), 4326))"
                        ),
                        {"geom": json.dumps(geometry)},
                    )
                ).scalar()
                if not is_valid:
                    invalid += 1
            await session.execute(
                text(
                    "CREATE TEMP TABLE probe (geom geometry(Geometry, 4326)) "
                    "ON COMMIT DROP"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO probe (geom) SELECT ST_SetSRID("
                    "ST_GeomFromGeoJSON(item->'geometry'), 4326) "
                    "FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item"
                ),
                {
                    "payload": json.dumps(
                        [{"geometry": geometry} for geometry in polygons]
                    )
                },
            )
            sums = (
                await session.execute(
                    text(
                        "SELECT count(*), sum(ST_Area(geom::geography)), "
                        "ST_Area(ST_Union(geom)::geography) FROM probe"
                    )
                )
            ).one()
            print(
                f"connectivity={connectivity}: polygons={len(polygons)}, "
                f"invalid={invalid}, sum_m2={float(sums[1]):.1f}, "
                f"union_m2={float(sums[2]):.1f}"
            )
            await session.execute(text("DROP TABLE probe"))
            await conn.commit()
        await session.close()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
