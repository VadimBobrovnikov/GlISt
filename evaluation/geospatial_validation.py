"""Геопространственная валидация результатов GlISt по независимым эталонам.

Источники (только пространственно/временно/семантически сопоставимые данные):
* Global Forest Watch / Hansen GFC-2023 v1.11 — год потери древесного покрова
  (30 м) для класса «растительность исчезла»;
* GHSL GHS_BUILT_S R2023A — эпохи 2015/2020/2025 (3 arcsec ≈ 100 м) для класса
  «появилась застройка»;
* JRC Global Surface Water 2021 — occurrence (30 м, 1984–2021) для класса
  «постоянная вода» (только события 2019–2021);
* Copernicus EMS Rapid Mapping — событийный вектор недоступен без кода
  активации, поэтому событийное затопление помечается N/A, а не имитируется.

Метрики считаются на общей сетке (UTM, 30 м или 100 м) после приведения
эталона к сетке анализа. Если эталон недоступен или несопоставим — N/A с
причиной; метрики не фабрикуются.
"""

from __future__ import annotations

import argparse
import json
import math
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent
CASES_FILE = EVAL_DIR / "test_cases.json"
RAW_FILE = EVAL_DIR / "raw_results.jsonl"
ZONES_DIR = EVAL_DIR / "zones"
CACHE_DIR = EVAL_DIR / "cache"
OUT_FILE = EVAL_DIR / "geospatial_validation.json"

GFW_BASE = "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2023-v1.11"
GHSL_BASE = (
    "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/GHSL/"
    "GHS_BUILT_S_GLOBE_R2023A"
)
GSW_BASE = "https://storage.googleapis.com/global-surface-water/downloads2021/occurrence"
TARGET_CASES = {
    "vegetation_change": 8,
    "built_up_change": 8,
    "flood_extent": 6,
}
_READ_ERRORS: list[str] = []


def _records(path: Path | None = None) -> dict[str, dict[str, Any]]:
    source = path or RAW_FILE
    latest: dict[str, dict[str, Any]] = {}
    if not source.exists():
        return latest
    for line in source.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        case_id = str(record.get("case_id") or "")
        if not case_id:
            continue
        if record.get("terminal") or case_id not in latest:
            latest[case_id] = record
    return latest


def _zones(record: dict[str, Any]) -> list[dict[str, Any]]:
    zones = record.get("zones")
    if not isinstance(zones, dict) or not zones.get("path"):
        return []
    path = EVAL_DIR / str(zones["path"])
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    features = payload.get("features")
    return [item for item in features if isinstance(item, dict)] if isinstance(features, list) else []


def _aoi_geometry(record: dict[str, Any]) -> dict[str, Any] | None:
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    territories = result.get("territories") if isinstance(result.get("territories"), list) else []
    for territory in territories:
        if isinstance(territory, dict) and isinstance(territory.get("boundary"), dict):
            boundary = territory["boundary"]
            if boundary.get("type") in ("Polygon", "MultiPolygon") and boundary.get("coordinates"):
                return boundary
    resolve = record.get("resolve") if isinstance(record.get("resolve"), dict) else {}
    selected = resolve.get("selected") if isinstance(resolve.get("selected"), dict) else {}
    geometry = selected.get("geometry")
    if isinstance(geometry, dict) and geometry.get("type") in ("Polygon", "MultiPolygon"):
        return geometry
    return None


def _utm_epsg(lon: float, lat: float) -> str:
    zone = int((lon + 180) / 6) + 1
    return f"EPSG:{32600 + zone if lat >= 0 else 32700 + zone}"


def _safe_pixel_area(resolution: float) -> float:
    return resolution * resolution


def _grid(geometry: dict[str, Any], resolution: float) -> dict[str, Any]:
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import transform as shapely_transform

    geom = shape(geometry)
    lon, lat = geom.centroid.x, geom.centroid.y
    epsg = _utm_epsg(lon, lat)
    transformer = Transformer.from_crs("EPSG:4326", epsg, always_xy=True)
    geom_utm = shapely_transform(transformer.transform, geom)
    minx, miny, maxx, maxy = geom_utm.bounds
    left = math.floor(minx / resolution) * resolution
    bottom = math.floor(miny / resolution) * resolution
    right = math.ceil(maxx / resolution) * resolution
    top = math.ceil(maxy / resolution) * resolution
    width = max(1, round((right - left) / resolution))
    height = max(1, round((top - bottom) / resolution))
    if width * height > 30_000_000:
        raise ValueError(f"слишком большая сетка {width}x{height}")
    from rasterio.transform import from_origin

    return {
        "crs": epsg,
        "transform": from_origin(left, top, resolution, resolution),
        "shape": (height, width),
        "resolution": resolution,
        "geom": geom_utm,
        "bounds4326": geom.bounds,
        "pixel_area_m2": _safe_pixel_area(resolution),
    }


def _aoi_mask(grid: dict[str, Any]) -> np.ndarray:
    from rasterio.features import rasterize

    array = rasterize(
        [(grid["geom"], 1)],
        out_shape=grid["shape"],
        transform=grid["transform"],
        fill=0,
        dtype="uint8",
        all_touched=False,
    )
    return array.astype(bool)


def _zones_mask(
    zones: list[dict[str, Any]],
    change_class: str,
    grid: dict[str, Any],
) -> np.ndarray:
    from pyproj import Transformer
    from rasterio.features import rasterize
    from shapely.geometry import shape
    from shapely.ops import transform as shapely_transform

    transformer = Transformer.from_crs("EPSG:4326", grid["crs"], always_xy=True)
    shapes = []
    for feature in zones:
        properties = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
        if str(properties.get("change_class")) != change_class:
            continue
        geometry = feature.get("geometry")
        if not isinstance(geometry, dict) or not geometry.get("coordinates"):
            continue
        try:
            geom = shapely_transform(transformer.transform, shape(geometry))
        except Exception:  # noqa: BLE001, S112 — некорректная геометрия пропускается
            continue
        if not geom.is_empty:
            shapes.append((geom, 1))
    if not shapes:
        return np.zeros(grid["shape"], dtype=bool)
    array = rasterize(
        shapes,
        out_shape=grid["shape"],
        transform=grid["transform"],
        fill=0,
        dtype="uint8",
        all_touched=False,
    )
    return array.astype(bool)


def _read_reference(
    urls: list[str],
    grid: dict[str, Any],
    *,
    nodata: object = None,
    resampling: str = "nearest",
    scale: float = 1.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Читает один или несколько растров и приводит их к сетке анализа.

    Возвращает значения (с учётом ``scale``), маску ненулевых значений и маску
    покрытия: ячейки, для которых эталон реально прочитан (включая нули).
    """
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject, transform_bounds
    from rasterio.windows import Window, from_bounds

    dst = np.zeros(grid["shape"], dtype="float32")
    filled = np.zeros(grid["shape"], dtype=bool)
    covered = np.zeros(grid["shape"], dtype=bool)
    left, bottom, right, top = transform_bounds(
        grid["crs"],
        "EPSG:4326",
        *rasterio.transform.array_bounds(*grid["shape"], grid["transform"]),
        densify_pts=21,
    )
    sampling = Resampling.nearest if resampling == "nearest" else Resampling.bilinear
    for url in urls:
        try:
            path = _local_reference(url)
            with rasterio.Env(  # noqa: SIM117 — Env и open объединены логически
                GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.TIF",
                GDAL_HTTP_TIMEOUT="120",
                CPL_VSIL_CURL_USE_HEAD="NO",
            ):
                with rasterio.open(path) as source:
                    window = from_bounds(
                        left, bottom, right, top, source.transform
                    ).round_offsets().round_lengths()
                    window = window.intersection(Window(0, 0, source.width, source.height))
                    if window.width < 1 or window.height < 1:
                        continue
                    data = source.read(1, window=window, boundless=True, fill_value=0)
                    src_transform = source.window_transform(window)
                    src_crs = source.crs
                    if src_crs is None:
                        continue
                    temp = np.zeros(grid["shape"], dtype="float32")
                    reproject(
                        source=data.astype("float32") * scale,
                        destination=temp,
                        src_transform=src_transform,
                        src_crs=src_crs,
                        dst_transform=grid["transform"],
                        dst_crs=grid["crs"],
                        resampling=sampling,
                        src_nodata=nodata,
                        dst_nodata=0,
                    )
                    cover = np.zeros(grid["shape"], dtype="float32")
                    reproject(
                        source=np.ones(data.shape, dtype="float32"),
                        destination=cover,
                        src_transform=src_transform,
                        src_crs=src_crs,
                        dst_transform=grid["transform"],
                        dst_crs=grid["crs"],
                        resampling=Resampling.nearest,
                        dst_nodata=0,
                    )
                    covered |= cover > 0
                    newly = temp != 0
                    dst[newly & ~filled] = temp[newly & ~filled]
                    filled |= newly
        except Exception as exc:  # noqa: BLE001, S112 — недоступный тайл не должен ломать кейс
            _READ_ERRORS.append(f"{type(exc).__name__}: {exc}"[:300])
            continue
    return dst, filled, covered


def _download(url: str, path: Path) -> None:
    import httpx

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 0:
        return
    temp_path = path.with_suffix(path.suffix + ".part")
    with httpx.stream("GET", url, timeout=300.0, follow_redirects=True) as response:
        response.raise_for_status()
        with temp_path.open("wb") as handle:
            for chunk in response.iter_bytes(1024 * 1024):
                handle.write(chunk)
    temp_path.replace(path)


def _local_reference(url: str) -> str:
    """Скачивает удалённый тайл в кэш: GDAL на Windows не читает HTTP с cp1251-локалью."""
    if url.startswith("/vsizip/") or not url.startswith("http"):
        return url if url.startswith("/vsizip/") else str(Path(url))
    path = CACHE_DIR / "refs" / url.rsplit("/", 1)[-1]
    _download(url, path)
    return str(path)


def _ghsl_vsizip(epoch: int, row: int, col: int) -> str | None:
    """Возвращает путь ``/vsizip/...`` к тайлу GHSL, скачивая ZIP при необходимости.

    Распаковка 576 МБ TIFF на диск не выполняется: GDAL читает нужное окно
    прямо из ZIP (LZW, тайлы 256×256), что проверено на реальном тайле.
    """
    filename = f"GHS_BUILT_S_E{epoch}_GLOBE_R2023A_4326_3ss_V1_0_R{row}_C{col}.zip"
    directory = f"GHS_BUILT_S_E{epoch}_GLOBE_R2023A_4326_3ss/V1-0/tiles"
    url = f"{GHSL_BASE}/{directory}/{filename}"
    zip_path = CACHE_DIR / "ghsl" / f"{epoch}_R{row}_C{col}.zip"
    try:
        _download(url, zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            member = next(name for name in archive.namelist() if name.lower().endswith(".tif"))
    except Exception:  # noqa: BLE001 — недоступный тайл фиксируется как отсутствие данных
        return None
    return f"/vsizip/{zip_path.as_posix()}/{member}"


def _ghsl_row_col(lat: float, lon: float) -> tuple[int, int]:
    """Индекс тайла 10°×10°: R1 — 90…80°N, C1 — 180…170°W."""
    row = math.floor((90.0 - lat) / 10.0) + 1
    col = math.floor((lon + 180.0) / 10.0) + 1
    return min(max(row, 1), 18), min(max(col, 1), 36)


def _ghsl_nominal_bounds(row: int, col: int) -> tuple[float, float, float, float]:
    north = 100.0 - 10.0 * row
    south = north - 10.0
    west = -180.0 + 10.0 * (col - 1)
    east = west + 10.0
    return west, south, east, north


def _ghsl_urls(epoch: int, bounds: tuple[float, float, float, float]) -> list[str]:
    """Тайлы GHSL, номинально пересекающиеся с AOI (с запасом 1° на смещение сетки)."""
    west, south, east, north = bounds
    pairs: set[tuple[int, int]] = set()
    for lat in (south - 1.0, south, north, north + 1.0):
        for lon in (west - 1.0, west, east, east + 1.0):
            row, col = _ghsl_row_col(lat, lon)
            tile = _ghsl_nominal_bounds(row, col)
            if tile[2] < west - 1.0 or tile[0] > east + 1.0:
                continue
            if tile[3] < south - 1.0 or tile[1] > north + 1.0:
                continue
            pairs.add((row, col))
    urls = []
    for row, col in sorted(pairs):
        path = _ghsl_vsizip(epoch, row, col)
        if path:
            urls.append(path)
    return urls


def _cell_area_m2(lat: float) -> float:
    """Площадь ячейки 3″ GHSL (м²) на широте ``lat``."""
    step = 3.0 / 3600.0
    dx = 111320.0 * math.cos(math.radians(lat)) * step
    dy = 110574.0 * step
    return max(1.0, dx * dy)


def _tile_bands(bounds: tuple[float, float, float, float], band: int = 10) -> tuple[list[int], list[int]]:
    west, south, east, north = bounds
    lats = sorted({int(math.ceil(north / band) * band), int(math.ceil(south / band) * band)})
    lons = sorted({int(math.floor(west / band) * band), int(math.floor(east / band) * band)})
    return lats, lons


def _hansen_urls(bounds: tuple[float, float, float, float]) -> list[str]:
    lats, lons = _tile_bands(bounds)
    urls = []
    for lat in lats:
        hemi = "N" if lat >= 0 else "S"
        for lon in lons:
            hemi_lon = "E" if lon >= 0 else "W"
            name = (
                f"Hansen_GFC-2023-v1.11_lossyear_{abs(lat):02d}{hemi}_"
                f"{abs(lon):03d}{hemi_lon}.tif"
            )
            urls.append(f"{GFW_BASE}/{name}")
    return urls


def _gsw_urls(bounds: tuple[float, float, float, float]) -> list[str]:
    lats, lons = _tile_bands(bounds)
    urls = []
    for lat in lats:
        hemi = "N" if lat >= 0 else "S"
        for lon in lons:
            hemi_lon = "E" if lon >= 0 else "W"
            name = f"occurrence_{abs(lon):02d}{hemi_lon}_{abs(lat):02d}{hemi}v1_4_2021.tif"
            urls.append(f"{GSW_BASE}/{name}")
    return urls


GHSL_EPOCHS = (2000, 2015, 2020, 2025)
GHSL_BUILT_FRACTION = 0.10
GSW_PERMANENT_OCCURRENCE = 75.0
SCENARIO_CLASS = {
    "vegetation_change": "lost",
    "built_up_change": "new",
    "flood_extent": "retained",
}
SCENARIO_RESOLUTION_M = {
    "vegetation_change": 30.0,
    "built_up_change": 100.0,
    "flood_extent": 30.0,
}
VALIDATION_LABEL = {
    "vegetation_change": "GFW Hansen lossyear",
    "built_up_change": "GHSL BUILT-S",
    "flood_extent": "JRC GSW occurrence",
}


def _year(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.strip()[:10]).year
    except ValueError:
        return None


def _period_years(record: dict[str, Any], case: dict[str, Any]) -> tuple[int | None, int | None, str]:
    """Фактический период анализа: даты использованных сцен, затем запрос, затем эталон."""
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
    actual = diagnostics.get("actualDates") if isinstance(diagnostics.get("actualDates"), dict) else {}
    years = [
        year
        for key in ("start", "end")
        for value in (actual.get(key) or [])
        if (year := _year(value)) is not None
    ]
    if years:
        return min(years), max(years), "actual_scene_dates"

    requested = diagnostics.get("requestedPeriod") if isinstance(diagnostics.get("requestedPeriod"), dict) else {}
    years = [year for key in ("start", "end") if (year := _year(requested.get(key))) is not None]
    if years:
        return min(years), max(years), "requested_period"

    period = case.get("period") if isinstance(case.get("period"), dict) else {}
    if period.get("event_date"):
        year = _year(period.get("event_date"))
        return year, year, "case_event_date"
    years = [year for key in ("start", "end") if (year := _year(period.get(key))) is not None]
    if years:
        return min(years), max(years), "case_period"
    return None, None, "unknown"


def _na(reason: str, label: str, **details: Any) -> dict[str, Any]:
    return {"status": "na", "label": label, "reason": reason, "mask": None, "details": details}


def _vegetation_reference(
    record: dict[str, Any], case: dict[str, Any], grid: dict[str, Any], bounds: tuple[float, float, float, float]
) -> dict[str, Any]:
    """Эталон класса «растительность исчезла»: год потери древесного покрова GFW."""
    start_year, end_year, source = _period_years(record, case)
    label = VALIDATION_LABEL["vegetation_change"]
    if start_year is None or end_year is None:
        return _na("не удалось определить период анализа", label, period_source=source)
    if start_year < 2001:
        return _na(
            f"Hansen GFC-2023 покрывает потери с 2001 года, период начинается в {start_year}",
            label,
            period_source=source,
        )
    data, _filled, covered = _read_reference(_hansen_urls(bounds), grid, nodata=0, resampling="nearest")
    years = np.rint(data).astype("int32")
    mask = (years >= start_year - 2000) & (years <= end_year - 2000)
    return {
        "status": "ok",
        "label": label,
        "reason": None,
        "mask": mask,
        "details": {
            "reference": "Global Forest Watch, Hansen GFC-2023 v1.11 lossyear (30 м)",
            "period_start_year": start_year,
            "period_end_year": end_year,
            "period_source": source,
            "covered_fraction": round(float(covered.mean()), 4) if covered.size else 0.0,
        },
    }


def _built_up_reference(
    record: dict[str, Any], case: dict[str, Any], grid: dict[str, Any], bounds: tuple[float, float, float, float]
) -> dict[str, Any]:
    """Эталон класса «появилась застройка»: прирост GHSL BUILT-S между эпохами."""
    start_year, end_year, source = _period_years(record, case)
    label = VALIDATION_LABEL["built_up_change"]
    if start_year is None or end_year is None:
        return _na("не удалось определить период анализа", label, period_source=source)
    start_epoch = max((epoch for epoch in GHSL_EPOCHS if epoch <= start_year), default=None)
    end_epoch = min((epoch for epoch in GHSL_EPOCHS if epoch >= end_year), default=None)
    if start_epoch is None or end_epoch is None or start_epoch == end_epoch:
        return _na(
            f"эпохи GHSL {GHSL_EPOCHS} не дают пары для периода {start_year}–{end_year}",
            label,
            period_source=source,
        )
    scale = 1.0 / _cell_area_m2((bounds[1] + bounds[3]) / 2.0)
    start_frac, _filled, start_cover = _read_reference(
        _ghsl_urls(start_epoch, bounds), grid, nodata=0, resampling="bilinear", scale=scale
    )
    end_frac, _filled, end_cover = _read_reference(
        _ghsl_urls(end_epoch, bounds), grid, nodata=0, resampling="bilinear", scale=scale
    )
    covered = start_cover & end_cover
    if not covered.any():
        return _na("тайлы GHSL недоступны для AOI", label, period_source=source)
    mask = (end_frac >= GHSL_BUILT_FRACTION) & (start_frac < GHSL_BUILT_FRACTION)
    return {
        "status": "ok",
        "label": label,
        "reason": None,
        "mask": mask & covered,
        "details": {
            "reference": "GHSL GHS_BUILT_S R2023A, 3″ (~100 м), доля застройки в ячейке",
            "period_start_year": start_year,
            "period_end_year": end_year,
            "period_source": source,
            "start_epoch": start_epoch,
            "end_epoch": end_epoch,
            "built_fraction_threshold": GHSL_BUILT_FRACTION,
            "covered_fraction": round(float(covered.mean()), 4),
        },
    }


def _flood_reference(
    record: dict[str, Any], case: dict[str, Any], grid: dict[str, Any], bounds: tuple[float, float, float, float]
) -> dict[str, Any]:
    """Эталон класса «постоянная вода»: JRC GSW occurrence ≥ 75 %."""
    _start_year, end_year, source = _period_years(record, case)
    label = VALIDATION_LABEL["flood_extent"]
    if end_year is None:
        return _na("не удалось определить дату события", label, period_source=source)
    if end_year > 2021:
        return _na(
            f"JRC Global Surface Water 2021 не покрывает событие {end_year} года; "
            "событийный эталон CEMS недоступен без кода активации",
            label,
            period_source=source,
        )
    data, _filled, covered = _read_reference(_gsw_urls(bounds), grid, nodata=None, resampling="nearest")
    if not covered.any():
        return _na("тайлы JRC GSW недоступны для AOI", label, period_source=source)
    mask = (data >= GSW_PERMANENT_OCCURRENCE) & covered
    return {
        "status": "ok",
        "label": label,
        "reason": None,
        "mask": mask,
        "details": {
            "reference": "JRC Global Surface Water 2021, occurrence (30 м), порог 75 %",
            "event_year": end_year,
            "period_source": source,
            "occurrence_threshold": GSW_PERMANENT_OCCURRENCE,
            "covered_fraction": round(float(covered.mean()), 4),
            "class_note": "сравнивается только класс «постоянная вода» (retained)",
        },
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _compare(pred: np.ndarray, ref: np.ndarray, aoi: np.ndarray, pixel_area_m2: float) -> dict[str, Any]:
    """Попиксельное сравнение масок на общей сетке внутри AOI."""
    pred_aoi = pred & aoi
    ref_aoi = ref & aoi
    tp = int(np.count_nonzero(pred_aoi & ref_aoi))
    fp = int(np.count_nonzero(pred_aoi & ~ref_aoi))
    fn = int(np.count_nonzero(~pred_aoi & ref_aoi))
    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = None
    if precision is not None and recall is not None and precision + recall > 0:
        f1 = round(2 * precision * recall / (precision + recall), 4)
    pred_km2 = round((tp + fp) * pixel_area_m2 / 1_000_000.0, 4)
    ref_km2 = round((tp + fn) * pixel_area_m2 / 1_000_000.0, 4)
    return {
        "pixels": {"tp": tp, "fp": fp, "fn": fn, "aoi": int(np.count_nonzero(aoi))},
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "iou": _ratio(tp, tp + fp + fn),
        "pred_area_km2": pred_km2,
        "ref_area_km2": ref_km2,
        "area_error_km2": round(pred_km2 - ref_km2, 4),
        "area_error_rel": round((pred_km2 - ref_km2) / ref_km2, 4) if ref_km2 > 0 else None,
        "no_change_both": tp == 0 and fp == 0 and fn == 0,
    }


REFERENCE_BUILDERS = {
    "vegetation_change": _vegetation_reference,
    "built_up_change": _built_up_reference,
    "flood_extent": _flood_reference,
}


def _validate_case(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    _READ_ERRORS.clear()
    case_id = str(case.get("id"))
    scenario = str(case.get("scenario") or "")
    label = VALIDATION_LABEL.get(scenario, "n/a")
    change_class = SCENARIO_CLASS.get(scenario)
    entry: dict[str, Any] = {
        "case_id": case_id,
        "scenario": scenario,
        "change_class": change_class,
        "validation": label,
        "status": "na",
        "reason": None,
        "precision": None,
        "recall": None,
        "f1": None,
        "iou": None,
        "pred_area_km2": None,
        "ref_area_km2": None,
        "area_error_km2": None,
        "area_error_rel": None,
        "system_reported_area_km2": None,
        "details": {},
    }
    if change_class is None:
        entry["reason"] = "сценарий не относится к трём поддерживаемым"
        return entry
    zones = _zones(record)
    geometry = _aoi_geometry(record)
    if not isinstance(geometry, dict):
        entry["reason"] = "в результате нет границы территории"
        return entry
    entry["system_reported_area_km2"] = round(
        sum(
            float((feature.get("properties") or {}).get("area_km2") or 0.0)
            for feature in zones
            if str((feature.get("properties") or {}).get("change_class")) == change_class
        ),
        4,
    )
    try:
        grid = _grid(geometry, SCENARIO_RESOLUTION_M[scenario])
    except Exception as exc:  # noqa: BLE001 — слишком большой AOI фиксируется как N/A
        entry["reason"] = f"не удалось построить сетку сравнения: {type(exc).__name__}: {exc}"
        return entry
    bounds = grid["bounds4326"]
    aoi = _aoi_mask(grid)
    pred = _zones_mask(zones, change_class, grid)
    reference = REFERENCE_BUILDERS[scenario](record, case, grid, bounds)
    entry["details"] = {
        "comparison_crs": grid["crs"],
        "comparison_resolution_m": grid["resolution"],
        "grid_shape": list(grid["shape"]),
        "zones_features": len(zones),
        **reference["details"],
    }
    if _READ_ERRORS:
        entry["details"]["reference_read_errors"] = list(dict.fromkeys(_READ_ERRORS))[:5]
    if reference["status"] != "ok" or reference["mask"] is None:
        entry["reason"] = reference["reason"] or "эталон недоступен"
        return entry
    result = _compare(pred, reference["mask"], aoi, grid["pixel_area_m2"])
    entry.update(result)
    if result["no_change_both"]:
        entry["reason"] = "ни в системе, ни в эталоне изменений не обнаружено (согласие)"
    entry["status"] = "computed"
    return entry


def _select_cases(
    cases_list: list[dict[str, Any]],
    records: dict[str, dict[str, Any]],
    targets: dict[str, int],
    ids: set[str],
) -> list[dict[str, Any]]:
    """Детерминированный отбор: первые N завершённых кейсов сценария с зонами."""
    selected: list[dict[str, Any]] = []
    for scenario, target in targets.items():
        picked = 0
        for case in cases_list:
            if case.get("scenario") != scenario:
                continue
            if ids and case["id"] not in ids:
                continue
            record = records.get(str(case["id"]))
            if not record or record.get("run_status") != "завершён":
                continue
            if not _zones(record):
                continue
            selected.append(case)
            picked += 1
            if picked >= target:
                break
    return selected


def _metric_block(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    from statistics import mean, median

    values = [float(row[key]) for row in rows if row.get(key) is not None]
    return {
        "n": len(values),
        "mean": round(mean(values), 4) if values else None,
        "median": round(median(values), 4) if values else None,
        "min": round(min(values), 4) if values else None,
        "max": round(max(values), 4) if values else None,
    }


def _summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    from statistics import mean, median

    summary: dict[str, Any] = {}
    for scenario in TARGET_CASES:
        rows = [entry for entry in entries if entry.get("scenario") == scenario]
        computed = [row for row in rows if row.get("status") == "computed"]
        areas = [
            float(row["area_error_km2"])
            for row in computed
            if row.get("area_error_km2") is not None
        ]
        rel = [
            float(row["area_error_rel"])
            for row in computed
            if row.get("area_error_rel") is not None
        ]
        summary[scenario] = {
            "selected": len(rows),
            "computed": len(computed),
            "na": len(rows) - len(computed),
            "no_change_both": sum(1 for row in computed if row.get("no_change_both")),
            "precision": _metric_block(computed, "precision"),
            "recall": _metric_block(computed, "recall"),
            "f1": _metric_block(computed, "f1"),
            "iou": _metric_block(computed, "iou"),
            "area_error_km2": {
                "n": len(areas),
                "mean": round(mean(areas), 4) if areas else None,
                "median": round(median(areas), 4) if areas else None,
            },
            "area_error_rel": {
                "n": len(rel),
                "mean": round(mean(rel), 4) if rel else None,
                "median": round(median(rel), 4) if rel else None,
            },
        }
    return summary


REFERENCES = {
    "vegetation_change": {
        "name": "Global Forest Watch / Hansen GFC-2023 v1.11 (lossyear)",
        "url": GFW_BASE,
        "resolution_m": 30,
        "temporal": "2001–2023",
        "class": "растительность исчезла (lost)",
        "semantics": "год потери древесного покрова; спектральный NDVI-переход не тождественен потере покрова",
    },
    "built_up_change": {
        "name": "GHSL GHS_BUILT_S R2023A, 4326 3″",
        "url": GHSL_BASE,
        "resolution_m": 100,
        "temporal": "эпохи 2000, 2015, 2020, 2025",
        "class": "появилась застройка (new)",
        "semantics": (
            "прирост доли застройки в ячейке ≥ 10 % между эпохами, охватывающими период; "
            "эпохи GHSL грубее периода запроса"
        ),
    },
    "flood_extent": {
        "name": "JRC Global Surface Water 2021 (occurrence)",
        "url": GSW_BASE,
        "resolution_m": 30,
        "temporal": "1984–2021",
        "class": "постоянная вода (retained)",
        "semantics": "occurrence ≥ 75 %; событийное затопление (new/lost) не валидируется — CEMS недоступен",
    },
}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Геопространственная валидация GlISt")
    parser.add_argument("--raw", type=str, default=str(RAW_FILE), help="исходные результаты эксперимента")
    parser.add_argument("--out", type=str, default=str(OUT_FILE), help="файл геопространственной валидации")
    parser.add_argument("--ids", type=str, default="", help="ограничить список кейсов (через запятую)")
    parser.add_argument(
        "--per-scenario", type=int, default=0, help="переопределить число кейсов на сценарий"
    )
    parser.add_argument("--resume", action="store_true", help="переиспользовать уже рассчитанные кейсы")
    return parser.parse_args()


def _load_existing(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    rows = payload.get("cases") if isinstance(payload.get("cases"), list) else []
    return {
        str(row.get("case_id")): row
        for row in rows
        if isinstance(row, dict) and row.get("case_id")
    }


def main() -> int:
    args = _parse_args()
    raw_path = Path(args.raw)
    out_path = Path(args.out)
    if not raw_path.exists():
        print(f"Нет файла {raw_path}; сначала запустите run_evaluation.py", flush=True)
        return 2
    cases_list = list(json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"])
    records = _records(raw_path)
    targets = {scenario: args.per_scenario or count for scenario, count in TARGET_CASES.items()}
    ids = {item.strip() for item in args.ids.split(",") if item.strip()}
    selected = _select_cases(cases_list, records, targets, ids)
    if not selected:
        print("Нет подходящих завершённых кейсов для валидации", flush=True)
        return 2
    existing = _load_existing(out_path) if args.resume else {}
    entries: list[dict[str, Any]] = []
    print(f"validate: cases={len(selected)} targets={targets} raw={raw_path.name}", flush=True)
    for index, case in enumerate(selected, start=1):
        case_id = str(case["id"])
        cached = existing.get(case_id)
        if cached and cached.get("status") == "computed":
            entries.append(cached)
            print(f"{index}/{len(selected)} {case_id} cached", flush=True)
            continue
        started = time.perf_counter()
        try:
            entry = _validate_case(case, records[case_id])
        except Exception as exc:  # noqa: BLE001 — единичный кейс не должен останавливать прогон
            scenario = str(case.get("scenario") or "")
            entry = {
                "case_id": case_id,
                "scenario": scenario,
                "change_class": SCENARIO_CLASS.get(scenario),
                "validation": VALIDATION_LABEL.get(scenario, "n/a"),
                "status": "na",
                "reason": f"{type(exc).__name__}: {exc}",
                "precision": None,
                "recall": None,
                "f1": None,
                "iou": None,
                "details": {},
            }
        entry["elapsed_s"] = round(time.perf_counter() - started, 2)
        entries.append(entry)
        print(
            f"{index}/{len(selected)} {case_id} {entry.get('status')} "
            f"P={entry.get('precision')} R={entry.get('recall')} F1={entry.get('f1')} "
            f"({entry['elapsed_s']}s)",
            flush=True,
        )
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "raw_file": raw_path.name,
        "targets": targets,
        "method": (
            "Попиксельное сравнение бинарных масок зон GlISt с независимыми эталонами "
            "на общей сетке UTM внутри AOI; площади в км² по площади ячейки сетки. "
            "N/A фиксируется с причиной, метрики не фабрикуются."
        ),
        "references": REFERENCES,
        "cases": entries,
        "summary": _summary(entries),
        "limitations": [
            "GHSL BUILT-S доступен эпохами 2000/2015/2020/2025 — период запроса может быть уже эпох.",
            "Hansen lossyear отражает потерю древесного покрова, а не любое снижение NDVI.",
            "JRC GSW 2021 покрывает только 1984–2021; событийное затопление вне окна — N/A.",
            "Copernicus EMS требует кода активации события, поэтому событийный эталон затоплений не использован.",
            "Зоны GlISt получены из /runs/{id}/zones с лимитом 5000 объектов — крупные AOI могут быть усечены.",
        ],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("summary=" + json.dumps(payload["summary"], ensure_ascii=False), flush=True)
    print(f"written {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




