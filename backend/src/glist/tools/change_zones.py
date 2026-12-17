"""Формирование зон изменений из растровых масок (задача T053).

Полигонализация — ``rasterio.features.shapes``; очистка и фильтр минимальной
площади — ``rasterio.features.sieve``; перепроецирование в EPSG:4326 —
``rasterio.warp.transform_geom``. Площади в Python не считаются: это делает
PostGIS при записи в ``change_zone`` (Принцип IV).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import rasterio.features
import rasterio.warp
from rasterio.transform import Affine

TARGET_CRS = "EPSG:4326"
DEFAULT_MIN_AREA_M2 = 1000.0
CHANGE_CLASSES = ("retained", "lost", "new")
# 4-связность: диагонально касающиеся пиксели остаются отдельными полигонами.
# При 8-связности GDAL строит самокасающиеся кольца: на московском прогоне так
# получалось ~22% невалидных геометрий (проверка ST_IsValid), а ST_MakeValid по
# большим MultiPolygon растягивал сохранение на минуты. Площади совпадают:
# диагональное касание не имеет площади (проверено на синтетической маске).
POLYGON_CONNECTIVITY = 4
# Очистка мелких областей: 8-связность склеивает диагональные пиксели маски.
SIEVE_CONNECTIVITY = 8


def pixel_area_m2(transform: Affine) -> float:
    """Возвращает площадь пикселя растра в квадратных метрах."""
    determinant = abs(
        float(transform.a) * float(transform.e)
        - float(transform.b) * float(transform.d)
    )
    return determinant


def _cleaned_mask(
    mask: np.ndarray,
    transform: Affine,
    min_area_m2: float,
) -> np.ndarray | None:
    """Очищает маску класса от мелких областей (sieve), как при полигонализации."""
    binary = mask.astype(bool).astype(np.uint8)
    if not binary.any():
        return None
    area_per_pixel = pixel_area_m2(transform)
    if area_per_pixel <= 0:
        return None
    sieve_size = max(1, int(math.ceil(min_area_m2 / area_per_pixel)))
    cleaned: np.ndarray = rasterio.features.sieve(
        binary, size=sieve_size, connectivity=SIEVE_CONNECTIVITY
    )
    return cleaned


def mask_to_zones(
    mask: np.ndarray,
    transform: Affine,
    crs: Any,
    change_class: str,
    territory_name: str,
    min_area_m2: float = DEFAULT_MIN_AREA_M2,
    combine_components: bool = False,
) -> list[dict[str, Any]]:
    """Полигонализует бинарную маску класса изменений.

    Args:
        mask: Бинарная маска (True = пиксель принадлежит классу).
        transform: Affine-трансформ окна.
        crs: CRS исходного растра (например, ``EPSG:32637``).
        change_class: ``retained`` / ``lost`` / ``new``.
        territory_name: Имя территории для атрибутов.
        min_area_m2: Минимальная площадь зоны (по умолчанию 1000 м²).
        combine_components: Для крупных территорий собрать все компоненты
            класса в один MultiPolygon (площадь и геометрия сохраняются,
            но вместо десятков тысяч строк пишется одна на участок).

    Returns:
        Список зон с GeoJSON-геометрией в EPSG:4326. Площадь не считается.
    """
    if change_class not in CHANGE_CLASSES:
        raise ValueError(f"Недопустимый change_class: {change_class!r}")

    cleaned = _cleaned_mask(mask, transform, min_area_m2)
    if cleaned is None:
        return []

    zones: list[dict[str, Any]] = []
    for geometry, value in rasterio.features.shapes(
        cleaned,
        mask=cleaned.astype(bool),
        transform=transform,
        connectivity=POLYGON_CONNECTIVITY,
    ):
        if int(value) != 1:
            continue
        geometry_wgs84 = rasterio.warp.transform_geom(
            crs,
            TARGET_CRS,
            geometry,
            precision=6,
        )
        zones.append(
            {
                "territory_name": territory_name,
                "change_class": change_class,
                "geometry": geometry_wgs84,
                "cleaned": True,
            }
        )
    if combine_components and len(zones) > 1:
        polygons: list[Any] = []
        for zone in zones:
            geometry = zone["geometry"]
            if geometry.get("type") == "Polygon":
                polygons.append(geometry["coordinates"])
            elif geometry.get("type") == "MultiPolygon":
                polygons.extend(geometry["coordinates"])
        if polygons:
            return [
                {
                    "territory_name": territory_name,
                    "change_class": change_class,
                    "geometry": {"type": "MultiPolygon", "coordinates": polygons},
                    "cleaned": True,
                }
            ]
    return zones


def build_change_zones(
    masks: dict[str, np.ndarray],
    transform: Affine,
    crs: Any,
    territory_name: str,
    min_area_m2: float = DEFAULT_MIN_AREA_M2,
    combine_components: bool = False,
) -> list[dict[str, Any]]:
    """Полигонализует маски всех трёх классов изменений."""
    zones: list[dict[str, Any]] = []
    for change_class in CHANGE_CLASSES:
        mask = masks.get(change_class)
        if mask is None:
            continue
        zones.extend(
            mask_to_zones(
                mask,
                transform,
                crs,
                change_class,
                territory_name,
                min_area_m2,
                combine_components=combine_components,
            )
        )
    return zones