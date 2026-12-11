"""Диагностика покрытия Sentinel-2 по этапам (этап 1).

Скрипт не меняет приложение: он повторяет поиск сцен Analyst для заданной
территории и измеряет, сколько валидных пикселей даёт каждая сцена и их
объединение. Нужен, чтобы отделить «мало сцен» от «снег/облака в SCL» и от
ошибок объединения тайлов.

Запуск:
    uv run --project backend python evaluation/diagnose_coverage.py
    uv run --project backend python evaluation/diagnose_coverage.py \
        --bbox 37.35 55.55 37.85 55.92 --start 2021-12-12 --end 2026-12-12
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import date, timedelta
from typing import Any

import numpy as np

from glist.agents.analyst import (
    EXPANDED_WINDOW_DAYS,
    MAX_CLOUD_COVER,
    _actual_dates,
    _band_scaling,
    _read_band_window,
    _search_center,
)
from glist.tools.raster_ops import mask_scl
from glist.tools.stac_search import search_sentinel2_scenes

PROBE_SHAPE = (160, 160)


async def _scene_scl(
    scene: dict[str, Any],
    bbox: list[float],
) -> dict[str, Any] | None:
    """Читает SCL сцены в уменьшенном виде и считает доли классов."""
    scl_url = scene.get("scl_url")
    if not scl_url:
        return None
    try:
        scale, offset, _ = _band_scaling(scene, "scl", 1.0)
        scl, _ = await asyncio.to_thread(
            _read_band_window,
            scl_url,
            (bbox[0], bbox[1], bbox[2], bbox[3]),
            scale,
            PROBE_SHAPE,
            offset,
        )
    except Exception as exc:  # noqa: BLE001 — диагностика не должна падать
        return {"sceneId": scene.get("id"), "error": str(exc)}
    if scl.size == 0:
        return {"sceneId": scene.get("id"), "error": "empty"}
    scl_int = np.rint(scl).astype("int16")
    invalid = mask_scl(scl_int)
    return {
        "sceneId": scene.get("id"),
        "datetime": scene.get("datetime"),
        "cloudCover": scene.get("cloud_cover"),
        "projEpsg": scene.get("proj_epsg"),
        "validShare": float((~invalid).mean()),
        "snowShare": float((scl_int == 11).mean()),
        "cloudShare": float(np.isin(scl_int, (8, 9, 10)).mean()),
        "shadowShare": float((scl_int == 3).mean()),
        "nodataShare": float((scl_int == 0).mean()),
        "validPixels": int((~invalid).sum()),
        "totalPixels": int(invalid.size),
    }


def _print_scene(row: dict[str, Any]) -> None:
    if row.get("error"):
        print(f"  {row.get('sceneId')}: ERROR {row['error']}")
        return
    print(
        "  {id} {dt} cloud={cloud:>5} epsg={epsg} "
        "valid={valid:6.1%} snow={snow:6.1%} cloud_px={cpx:6.1%} "
        "shadow={shadow:6.1%} nodata={nodata:6.1%}".format(
            id=str(row.get("sceneId"))[:34],
            dt=str(row.get("datetime"))[:10],
            cloud=row.get("cloudCover"),
            epsg=row.get("projEpsg"),
            valid=float(row.get("validShare") or 0),
            snow=float(row.get("snowShare") or 0),
            cpx=float(row.get("cloudShare") or 0),
            shadow=float(row.get("shadowShare") or 0),
            nodata=float(row.get("nodataShare") or 0),
        )
    )


async def _diagnose(
    bbox: list[float],
    start: date,
    end: date,
) -> dict[str, Any]:
    print(f"bbox={bbox} start={start} end={end}")
    print("Поиск сцен текущей логикой Analyst (_search_center, ±60 дней):")
    start_scenes = await _search_center(bbox, start, "start_period")
    end_scenes = await _search_center(bbox, end, "end_period")
    print(
        f"  start: {len(start_scenes)} сцен, даты={_actual_dates(start_scenes)}"
    )
    print(f"  end:   {len(end_scenes)} сцен, даты={_actual_dates(end_scenes)}")

    # Отдельно: что вообще есть в широком окне ±60 дней (без limit=5).
    for label, center in (("start", start), ("end", end)):
        window_start = center - timedelta(days=EXPANDED_WINDOW_DAYS)
        window_end = center + timedelta(days=EXPANDED_WINDOW_DAYS)
        all_scenes = await search_sentinel2_scenes(
            bbox,
            window_start.isoformat(),
            window_end.isoformat(),
            max_cloud_cover=MAX_CLOUD_COVER,
            limit=20,
        )
        print(
            f"  {label}: в окне ±60 дней {len(all_scenes)} сцен "
            f"(limit=20, cloud<={MAX_CLOUD_COVER})"
        )
        for scene in all_scenes:
            print(
                f"    {str(scene.get('id'))[:40]} "
                f"{str(scene.get('datetime'))[:10]} "
                f"cloud={scene.get('cloud_cover')} epsg={scene.get('proj_epsg')}"
            )

    result: dict[str, Any] = {
        "bbox": bbox,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "startScenes": [s.get("id") for s in start_scenes],
        "endScenes": [s.get("id") for s in end_scenes],
        "startDates": _actual_dates(start_scenes),
        "endDates": _actual_dates(end_scenes),
    }
    for label, scenes in (("start", start_scenes), ("end", end_scenes)):
        print(f"SCL-проба сцен {label}:")
        rows = [
            row
            for row in await asyncio.gather(
                *(_scene_scl(scene, bbox) for scene in scenes)
            )
            if row is not None
        ]
        for row in rows:
            _print_scene(row)
        valid = [float(row.get("validShare") or 0) for row in rows]
        if valid:
            print(
                f"  max valid={max(valid):.1%} mean valid={sum(valid)/len(valid):.1%}"
            )
        result[f"{label}Probe"] = rows
    print(
        "Вывод: если в окне есть только заснеженные/облачные сцены — виноват "
        "выбор сезонного окна, а не объединение тайлов. Если у сцен высокий "
        "valid, но итоговое покрытие низкое — виновато объединение/маска AOI."
    )

    from glist.agents.analyst import _search_comparable_periods

    print("Итоговый выбор сезонного окна (_search_comparable_periods):")
    chosen_start, chosen_end, selection = await _search_comparable_periods(
        bbox, start, end
    )
    print(
        "  method={method} seasonAdjusted={adj} centers={centers}".format(
            method=selection.get("method"),
            adj=selection.get("seasonAdjusted"),
            centers=selection.get("usedCenters"),
        )
    )
    print(
        "  requested coverage={req} min={minv}".format(
            req=selection.get("requestedCoverage"),
            minv=selection.get("requestedMinValidCoverage"),
        )
    )
    print(
        "  used coverage={used}".format(used=selection.get("usedCoverage"))
    )
    print(f"  start dates={_actual_dates(chosen_start)}")
    print(f"  end dates={_actual_dates(chosen_end)}")
    for label, scenes in (("chosen_start", chosen_start), ("chosen_end", chosen_end)):
        rows = [
            row
            for row in await asyncio.gather(
                *(_scene_scl(scene, bbox) for scene in scenes)
            )
            if row is not None
        ]
        valid = [float(row.get("validShare") or 0) for row in rows]
        if valid:
            print(
                f"  {label}: max valid={max(valid):.1%} "
                f"mean valid={sum(valid)/len(valid):.1%}"
            )
    result["selection"] = selection
    result["chosenStartDates"] = _actual_dates(chosen_start)
    result["chosenEndDates"] = _actual_dates(chosen_end)
    return result


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=[37.35, 55.55, 37.85, 55.92],
        metavar=("W", "S", "E", "N"),
    )
    parser.add_argument("--start", type=date.fromisoformat, default=date(2021, 12, 12))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--json", action="store_true", help="печать JSON в конце")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    result = asyncio.run(_diagnose(args.bbox, args.start, args.end))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
