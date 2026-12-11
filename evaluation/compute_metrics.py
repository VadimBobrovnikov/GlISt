"""Расчёт метрик качества GlISt по raw_results.jsonl.

Все проверки детерминированные: сравнение с эталонными параметрами из
``test_cases.json``, разбор диагностики API и геометрий зон. LLM не
используется. Результат: ``results.csv``, ``metrics.json``, ``errors.csv``
и PNG-графики в ``evaluation/charts``.
"""

from __future__ import annotations

import csv
import json
import math
import re
import subprocess
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import mean, median
from typing import Any

import numpy as np

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent
CASES_FILE = EVAL_DIR / "test_cases.json"
RAW_FILE = EVAL_DIR / "raw_results.jsonl"
RESULTS_CSV = EVAL_DIR / "results.csv"
METRICS_JSON = EVAL_DIR / "metrics.json"
ERRORS_CSV = EVAL_DIR / "errors.csv"
CHARTS_DIR = EVAL_DIR / "charts"
GEO_FILE = EVAL_DIR / "geospatial_validation.json"

SCENARIOS = ("vegetation_change", "built_up_change", "flood_extent")
SCENARIO_LABELS = {
    "vegetation_change": "растительность",
    "built_up_change": "застройка",
    "flood_extent": "затопления",
    "invalid": "некорректные",
}
COVERAGE_THRESHOLD = {
    "vegetation_change": 0.8,
    "built_up_change": 0.5,
    "flood_extent": 0.5,
}
TYPE_WORDS = ("район", "микрорайон", "парк", "город", "остров", "квартал", "область", "край")


def norm(value: object) -> str:
    """Нормализация названия: регистр, ё, пунктуация, типовые слова."""
    if not isinstance(value, str):
        return ""
    text = value.lower().replace("ё", "е")
    text = re.sub(r"[«»\"'(),.;:!?/\\-]", " ", text)
    tokens = [token for token in text.split() if token not in TYPE_WORDS]
    return " ".join(tokens)


def name_match(expected: str, selected: object) -> bool:
    """Совпадение названия с учётом вхождения и небольшой опечатки."""
    expected_norm = norm(expected)
    selected_norm = norm(selected)
    if not expected_norm or not selected_norm:
        return False
    if expected_norm in selected_norm or selected_norm in expected_norm:
        return True
    expected_tokens = set(expected_norm.split())
    selected_tokens = set(selected_norm.split())
    if expected_tokens and expected_tokens <= selected_tokens:
        return True
    overlap = len(expected_tokens & selected_tokens) / max(1, len(expected_tokens))
    return overlap >= 0.6


def parse_date(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def days_between(left: date, right: date) -> int:
    return abs((left - right).days)


def safe_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and not (isinstance(value, float) and math.isnan(value)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "."))
        except ValueError:
            return None
    return None


def metric(numerator: int, denominator: int, *, note: str = "") -> dict[str, Any]:
    if denominator <= 0:
        return {"value": None, "numerator": numerator, "denominator": denominator, "applicable": False, "note": note or "N/A: нет применимых случаев"}
    return {
        "value": round(numerator / denominator, 6),
        "numerator": numerator,
        "denominator": denominator,
        "applicable": True,
        "note": note,
    }


def _ring_area_km2(coords: list[Any]) -> float:
    """Площадь кольца GeoJSON в км² по эллипсоиду WGS84."""
    try:
        from pyproj import Geod
    except Exception:  # noqa: BLE001 — fallback только для оценки территории
        return 0.0
    lons = [float(point[0]) for point in coords if isinstance(point, list) and len(point) >= 2]
    lats = [float(point[1]) for point in coords if isinstance(point, list) and len(point) >= 2]
    if len(lons) < 3:
        return 0.0
    geod = Geod(ellps="WGS84")
    area, _ = geod.polygon_area_perimeter(lons, lats)
    return abs(area) / 1_000_000.0


def geometry_area_km2(geometry: object) -> float | None:
    """Площадь Polygon/MultiPolygon с вычетом дырок (приближённо)."""
    if not isinstance(geometry, dict):
        return None
    geom_type = geometry.get("type")
    coords = geometry.get("coordinates")
    if not isinstance(coords, list):
        return None
    total = 0.0
    if geom_type == "Polygon":
        polygons = [coords]
    elif geom_type == "MultiPolygon":
        polygons = [item for item in coords if isinstance(item, list)]
    else:
        return None
    for polygon in polygons:
        if not polygon:
            continue
        outer = _ring_area_km2(polygon[0])
        holes = sum(_ring_area_km2(ring) for ring in polygon[1:] if isinstance(ring, list))
        total += max(0.0, outer - holes)
    return total if total > 0 else None


def load_records() -> dict[str, list[dict[str, Any]]]:
    records: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if not RAW_FILE.exists():
        return records
    for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        case_id = str(record.get("case_id") or "")
        if case_id:
            records[case_id].append(record)
    for case_id, items in records.items():
        items.sort(key=lambda item: int(item.get("attempt", 1)))
    return dict(records)


def latest(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    terminal = [record for record in records if record.get("terminal")]
    return (terminal or records)[-1] if records else None


def diagnostics_of(record: dict[str, Any] | None) -> dict[str, Any]:
    if not record:
        return {}
    result = record.get("result")
    if not isinstance(result, dict):
        return {}
    diagnostics = result.get("diagnostics")
    return diagnostics if isinstance(diagnostics, dict) else {}


def failure_of(record: dict[str, Any] | None) -> dict[str, Any]:
    diagnostics = diagnostics_of(record)
    failure = diagnostics.get("failure")
    return failure if isinstance(failure, dict) else {}


def zones_of(record: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not record:
        return []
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


def _kind_of(selected: dict[str, Any]) -> str:
    kind = str(selected.get("kind") or "").lower()
    addresstype = str(selected.get("addresstype") or "").lower()
    aliases = {
        "administrative": "district",
        "city_district": "district",
        "suburb": "microdistrict",
        "neighbourhood": "microdistrict",
        "town": "city",
        "village": "microdistrict",
        "state": "region",
        "region": "region",
        "province": "region",
    }
    return aliases.get(kind) or aliases.get(addresstype) or kind or "other"


def _bbox_contains(bbox: object, lat: float, lon: float, margin: float = 0.02) -> bool:
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False
    try:
        west, south, east, north = (float(item) for item in bbox)
    except (TypeError, ValueError):
        return False
    return west - margin <= lon <= east + margin and south - margin <= lat <= north + margin


def _period_actual(record: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    diagnostics = diagnostics_of(record)
    if diagnostics.get("eventDate"):
        event = str(diagnostics["eventDate"])[:10]
        return event, event, event
    requested = diagnostics.get("requestedPeriod")
    if not isinstance(requested, dict):
        requested = diagnostics.get("period") if isinstance(diagnostics.get("period"), dict) else {}
    if not isinstance(requested, dict):
        requested = {}
    if not requested:
        selection = diagnostics.get("periodSelection")
        if isinstance(selection, dict) and isinstance(selection.get("requestedPeriod"), dict):
            requested = selection["requestedPeriod"]
    start = str(requested.get("start"))[:10] if requested.get("start") else None
    end = str(requested.get("end"))[:10] if requested.get("end") else None
    return start, end, None


def _period_correct(case: dict[str, Any], record: dict[str, Any]) -> tuple[bool, str | None, str | None, str | None]:
    period = case.get("period") if isinstance(case.get("period"), dict) else {}
    start_actual, end_actual, event_actual = _period_actual(record)
    tolerance = int(period.get("tolerance_days") or 0)
    if period.get("kind") == "event":
        expected = parse_date(period.get("event_date"))
        actual = parse_date(event_actual)
        ok = expected is not None and actual is not None and days_between(expected, actual) <= tolerance
        return ok, start_actual, end_actual, event_actual
    expected_start = parse_date(period.get("start"))
    expected_end = parse_date(period.get("end"))
    actual_start = parse_date(start_actual)
    actual_end = parse_date(end_actual)
    ok = (
        expected_start is not None
        and expected_end is not None
        and actual_start is not None
        and actual_end is not None
        and days_between(expected_start, actual_start) <= tolerance
        and days_between(expected_end, actual_end) <= tolerance
    )
    return ok, start_actual, end_actual, event_actual


def _aggregate(result: dict[str, Any] | None) -> dict[str, dict[str, float]]:
    if not isinstance(result, dict):
        return {}
    aggregate = result.get("aggregate")
    if not isinstance(aggregate, dict):
        return {}
    output: dict[str, dict[str, float]] = {}
    for change_class in ("retained", "lost", "new"):
        item = aggregate.get(change_class)
        if isinstance(item, dict):
            area = safe_float(item.get("areaKm2")) or 0.0
            count = safe_float(item.get("zonesCount")) or 0.0
            output[change_class] = {"areaKm2": area, "zonesCount": count}
    return output


def _imagery(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    diagnostics = diagnostics_of(record)
    scenario = case.get("scenario")
    coverage = diagnostics.get("coverage") if isinstance(diagnostics.get("coverage"), dict) else {}
    shared = safe_float(coverage.get("sharedValid"))
    threshold = COVERAGE_THRESHOLD.get(str(scenario), 0.5)
    coverage_ok = shared is not None and shared >= threshold

    dates = diagnostics.get("actualDates") if isinstance(diagnostics.get("actualDates"), dict) else {}
    if scenario == "flood_extent":
        raw_dates = diagnostics.get("dates") if isinstance(diagnostics.get("dates"), dict) else {}
        event_dates = raw_dates.get("event") if isinstance(raw_dates.get("event"), list) else []
        baseline_dates = raw_dates.get("baseline") if isinstance(raw_dates.get("baseline"), list) else []
        dates_ok = bool(event_dates) and bool(baseline_dates)
    else:
        dates_ok = bool(dates.get("start")) and bool(dates.get("end"))

    clouds: list[float] = []
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    for source in result.get("sources") or []:
        if isinstance(source, dict):
            value = safe_float(source.get("cloudCover"))
            if value is not None:
                clouds.append(value)
    scenes = diagnostics.get("scenes") if isinstance(diagnostics.get("scenes"), dict) else {}
    for key in ("start", "end", "event", "baseline"):
        for item in scenes.get(key) or []:
            if isinstance(item, dict):
                value = safe_float(item.get("cloudCover"))
                if value is not None:
                    clouds.append(value)
    cloud_limit = 30.0 if scenario == "vegetation_change" else 60.0
    cloud_ok = max(clouds) <= cloud_limit if clouds else None

    season_ok: bool | None = None
    snow_ok: bool | None = None
    if scenario == "vegetation_change":
        seasons = diagnostics.get("seasons") if isinstance(diagnostics.get("seasons"), dict) else {}
        season_ok = seasons.get("comparable") is True
    elif scenario == "built_up_change":
        selection = diagnostics.get("periodSelection")
        season_ok = isinstance(selection, dict)
        limitations = diagnostics.get("limitations")
        if isinstance(limitations, list) and any("разные месяцы" in str(item) for item in limitations):
            season_ok = False
    elif scenario == "flood_extent":
        season_ok = diagnostics.get("baselineReliable") is True
        snow = safe_float(diagnostics.get("baselineSnowShare"))
        snow_ok = snow is not None and snow <= 0.2
        if snow_ok is False:
            season_ok = False

    reasons: list[str] = []
    if not coverage_ok:
        reasons.append(
            f"покрытие {shared:.2%} < {threshold:.0%}"
            if shared is not None
            else "покрытие не рассчитано"
        )
    if not dates_ok:
        reasons.append("нет фактических дат обеих дат/периодов")
    if season_ok is False:
        reasons.append("сезоны не сопоставимы или база под снегом")
    if cloud_ok is False:
        reasons.append(f"облачность {max(clouds):.0f}% > {cloud_limit:.0f}%")

    applicable = bool(diagnostics) and scenario in SCENARIOS
    suitable = (
        applicable
        and coverage_ok
        and dates_ok
        and (season_ok is not False)
        and (cloud_ok is not False)
    )
    return {
        "applicable": applicable,
        "suitable": suitable if applicable else None,
        "coverage_ok": coverage_ok,
        "dates_ok": dates_ok,
        "season_ok": season_ok,
        "cloud_ok": cloud_ok,
        "snow_ok": snow_ok,
        "shared_valid": shared,
        "max_cloud": max(clouds) if clouds else None,
        "reasons": reasons,
    }


SUMMARY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"Потеряно зон:\s*(\d+)", "lost"),
    (r"новые зоны:\s*(\d+)", "new"),
    (r"появилось зон[^\d]*(\d+)", "new"),
    (r"исчезло[^\d]*(\d+)", "lost"),
    (r"сохранилось[^\d]*(\d+)", "retained"),
    (r"Временное затопление[^\d]*(\d+)", "new"),
    (r"постоянная вода[^\d]*(\d+)", "retained"),
    (r"вода ушла[^\d]*(\d+)", "lost"),
)


def _numeric(record: dict[str, Any], result_success: bool) -> dict[str, Any]:
    result = record.get("result")
    if not isinstance(result, dict) or not result_success:
        return {"applicable": False, "consistent": None, "reason": "нет успешного результата"}
    aggregate = _aggregate(result)
    zones = zones_of(record)
    zones_meta = record.get("zones") if isinstance(record.get("zones"), dict) else {}
    total_zones = int(zones_meta.get("zonesCount") or 0)
    limited = total_zones > len(zones) and len(zones) > 0
    sums: dict[str, dict[str, float]] = {key: {"areaKm2": 0.0, "zonesCount": 0.0} for key in ("retained", "lost", "new")}
    for feature in zones:
        properties = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
        change_class = str(properties.get("change_class") or "")
        if change_class in sums:
            sums[change_class]["areaKm2"] += safe_float(properties.get("area_km2")) or 0.0
            sums[change_class]["zonesCount"] += 1.0
    aggregate_ok: bool | None = None
    mismatches: list[str] = []
    if aggregate and zones and not limited:
        aggregate_ok = True
        for change_class in ("retained", "lost", "new"):
            expected_area = aggregate.get(change_class, {}).get("areaKm2", 0.0)
            actual_area = sums[change_class]["areaKm2"]
            tolerance = max(0.001, 0.01 * max(abs(expected_area), 0.001))
            if abs(expected_area - actual_area) > tolerance:
                aggregate_ok = False
                mismatches.append(f"{change_class}: aggregate={expected_area}, zones={actual_area}")
    summary = str(result.get("summaryText") or "")
    parsed: list[tuple[str, int]] = []
    for pattern, change_class in SUMMARY_PATTERNS:
        match = re.search(pattern, summary, re.IGNORECASE)
        if match:
            parsed.append((change_class, int(match.group(1))))
    summary_ok: bool | None = None
    if parsed and aggregate:
        summary_ok = True
        for change_class, value in parsed:
            expected_value = int(aggregate.get(change_class, {}).get("zonesCount", 0))
            if value != expected_value:
                summary_ok = False
                mismatches.append(f"summary {change_class}: text={value}, aggregate={expected_value}")
    coverage = diagnostics_of(record).get("coverage") if isinstance(diagnostics_of(record).get("coverage"), dict) else {}
    shared = safe_float(coverage.get("sharedValid"))
    coverage_match = re.search(r"покрыти[^\d]*([\d.,]+)\s*%", summary, re.IGNORECASE)
    if coverage_match and shared is not None:
        try:
            text_share = float(coverage_match.group(1).replace(",", ".")) / 100.0
        except ValueError:
            text_share = None
        if text_share is not None and abs(text_share - shared) > 0.02:
            summary_ok = False
            mismatches.append(f"summary coverage: text={text_share:.3f}, diagnostics={shared:.3f}")
    consistent: bool | None
    if aggregate_ok is None and summary_ok is None:
        consistent = None
    else:
        consistent = bool(aggregate_ok is not False and summary_ok is not False)
    return {
        "applicable": True,
        "consistent": consistent,
        "aggregate_ok": aggregate_ok,
        "summary_ok": summary_ok,
        "zones_limited": limited,
        "zones_features": len(zones),
        "zones_total": total_zones,
        "mismatches": mismatches,
    }


def _invalid_assessment(case: dict[str, Any], record: dict[str, Any], completed: bool, zones_count: int) -> dict[str, Any]:
    behavior = str(case.get("expected_behavior") or "")
    detected = (record.get("detect") or {}).get("result") if isinstance(record.get("detect"), dict) else {}
    detected = detected if isinstance(detected, dict) else {}
    confidence = safe_float(detected.get("confidence")) or 0.0
    ambiguous = bool(detected.get("ambiguous"))
    clarification_signal = confidence == 0.0 or ambiguous
    failure = failure_of(record)
    stage = str(failure.get("stage") or "")
    category = str(failure.get("category") or ((record.get("run") or {}).get("rejectionCategory") or ""))
    message = str(failure.get("message") or ((record.get("run") or {}).get("statusReason") or ""))
    resolve_status = str((record.get("resolve") or {}).get("status") or "")
    no_zones = zones_count == 0
    lenient = not completed
    strict = False
    if behavior == "reject_not_found":
        strict = (
            not completed
            and no_zones
            and (resolve_status not in ("resolved", "ambiguous") or stage in ("territory_selection", "input_validation"))
        )
    elif behavior == "clarify":
        expected_scenario = case.get("expected_scenario")
        if expected_scenario is None:
            strict = clarification_signal and not completed and no_zones and stage in ("input_validation", "territory_selection")
        else:
            strict = not completed and no_zones and stage in ("input_validation", "territory_selection")
    elif behavior == "reject_unsupported":
        strict = clarification_signal and not completed and no_zones and stage in ("input_validation", "territory_selection")
    elif behavior == "reject_invalid_period":
        strict = not completed and no_zones and stage in ("input_validation", "stac_search")
    elif behavior == "reject_too_large":
        strict = not completed and no_zones and (stage == "aoi_size" or "большая" in message.lower())
    elif behavior == "reject_no_data":
        strict = (
            not completed
            and no_zones
            and (
                stage in ("stac_search", "scene_read")
                or "нет доступных сцен" in message.lower()
                or "до начала архива" in message.lower()
                or "пригодные наблюдения" in message.lower()
            )
        )
    return {
        "expected_behavior": behavior,
        "strict_correct": strict,
        "lenient_correct": lenient,
        "clarification_signal": clarification_signal,
        "resolve_status": resolve_status,
        "failure_stage": stage,
        "failure_category": category,
        "failure_message": message,
        "zones_count": zones_count,
    }


def evaluate_case(case: dict[str, Any], record: dict[str, Any] | None) -> dict[str, Any]:
    category = str(case.get("category"))
    scenario = str(case.get("scenario"))
    detected: dict[str, Any] = {}
    if record and isinstance(record.get("detect"), dict):
        raw_detected = record["detect"].get("result")
        detected = raw_detected if isinstance(raw_detected, dict) else {}
    detected_type = detected.get("analysisType")
    confidence = safe_float(detected.get("confidence"))
    ambiguous = bool(detected.get("ambiguous"))
    expected_scenario = case.get("expected_scenario")
    scenario_correct: bool | None = None
    if category == "valid" and expected_scenario in SCENARIOS:
        scenario_correct = detected_type == expected_scenario and (confidence or 0.0) > 0.0

    result = record.get("result") if record and isinstance(record.get("result"), dict) else None
    run_status = str(record.get("run_status") or "") if record else ""
    validation_outcome = str(result.get("validationOutcome") or "") if result else ""
    result_success = run_status == "завершён" and validation_outcome == "passed"
    aggregate = _aggregate(result)
    zones_list = zones_of(record)
    zones_meta = record.get("zones") if record and isinstance(record.get("zones"), dict) else {}
    zones_count = (
        int(sum(item.get("zonesCount", 0) for item in aggregate.values()))
        if aggregate
        else int(zones_meta.get("zonesCount") or len(zones_list))
    )
    failure = failure_of(record)
    failure_category = str(
        failure.get("category")
        or ((record.get("run") or {}).get("rejectionCategory") if record else "")
        or ""
    )
    failure_stage = str(failure.get("stage") or "")
    failure_message = str(
        failure.get("message")
        or ((record.get("run") or {}).get("statusReason") if record else "")
        or ""
    )
    diagnostics = diagnostics_of(record)
    technical_flag = diagnostics.get("technicalSuccess")
    if isinstance(technical_flag, bool):
        technical_success = technical_flag
    elif run_status == "ошибка" or failure_category == "analysis_error":
        technical_success = False
    else:
        technical_success = run_status in ("завершён", "не прошёл проверку") and failure_category != "analysis_error"
    no_change = result_success and zones_count == 0

    territory = case.get("territory") if isinstance(case.get("territory"), dict) else None
    selected: dict[str, Any] = {}
    if record and isinstance(record.get("resolve"), dict):
        raw_selected = record["resolve"].get("selected")
        selected = raw_selected if isinstance(raw_selected, dict) else {}
    name_ok = kind_ok = point_ok = boundary_ok = area_ok = None
    area_km2 = None
    if category == "valid" and territory:
        expected_name = str(territory.get("expected_name") or territory.get("requested") or "")
        name_ok = name_match(expected_name, selected.get("name")) or name_match(expected_name, selected.get("displayName"))
        kind = _kind_of(selected) if selected else ""
        expected_kinds = [str(item) for item in territory.get("expected_kinds") or []]
        addresstype = str(selected.get("addresstype") or "").lower()
        kind_ok = kind in expected_kinds or addresstype in expected_kinds
        centroid = territory.get("centroid") if isinstance(territory.get("centroid"), dict) else {}
        lat = safe_float(centroid.get("lat"))
        lon = safe_float(centroid.get("lon"))
        point_ok = lat is not None and lon is not None and _bbox_contains(selected.get("bbox"), lat, lon)
        geometry = selected.get("geometry")
        boundary_ok = isinstance(geometry, dict) and geometry.get("type") in ("Polygon", "MultiPolygon")
        area_km2 = geometry_area_km2(geometry) if boundary_ok else None
        plausible = territory.get("plausible_area_km2") if isinstance(territory.get("plausible_area_km2"), list) else None
        if area_km2 is not None and plausible and len(plausible) == 2:
            area_ok = float(plausible[0]) <= area_km2 <= float(plausible[1])
        else:
            area_ok = False
    territory_correct = (
        bool(name_ok and kind_ok and point_ok and boundary_ok and area_ok)
        if category == "valid" and territory
        else None
    )

    period_correct = None
    start_actual = end_actual = event_actual = None
    if category == "valid" and record:
        period_correct, start_actual, end_actual, event_actual = _period_correct(case, record)

    interpretation_correct = (
        bool(scenario_correct and territory_correct and period_correct)
        if category == "valid"
        else None
    )

    imagery = (
        _imagery(case, record)
        if category == "valid" and record
        else {"applicable": False, "suitable": None, "reasons": []}
    )
    numeric = _numeric(record, result_success) if record else {"applicable": False, "consistent": None}
    invalid = _invalid_assessment(case, record, result_success, zones_count) if category == "invalid" and record else {}

    period = case.get("period") if isinstance(case.get("period"), dict) else {}
    expected_period = ""
    if period.get("kind") == "event":
        expected_period = str(period.get("event_date") or "")
    elif period:
        expected_period = f"{period.get('start') or ''}..{period.get('end') or ''}"
    actual_period = ""
    if event_actual:
        actual_period = event_actual
    elif start_actual or end_actual:
        actual_period = f"{start_actual or ''}..{end_actual or ''}"

    timings = record.get("timings") if record and isinstance(record.get("timings"), dict) else {}
    return {
        "case_id": case["id"],
        "category": category,
        "scenario": scenario,
        "query": case.get("query"),
        "expected_no_change": bool(case.get("expected_no_change")),
        "detected_type": detected_type,
        "detect_confidence": confidence,
        "detect_ambiguous": ambiguous,
        "scenario_correct": scenario_correct,
        "resolve_status": (record.get("resolve") or {}).get("status") if record and isinstance(record.get("resolve"), dict) else None,
        "selected_name": selected.get("name"),
        "selected_kind": _kind_of(selected) if selected else None,
        "territory_name_ok": name_ok,
        "territory_kind_ok": kind_ok,
        "territory_point_ok": point_ok,
        "territory_boundary_ok": boundary_ok,
        "territory_area_km2": round(area_km2, 4) if area_km2 is not None else None,
        "territory_area_ok": area_ok,
        "territory_correct": territory_correct,
        "period_expected": expected_period,
        "period_actual": actual_period,
        "period_correct": period_correct,
        "interpretation_correct": interpretation_correct,
        "run_id": record.get("run_id") if record else None,
        "run_status": run_status or None,
        "validation_outcome": validation_outcome or None,
        "failure_category": failure_category or None,
        "failure_stage": failure_stage or None,
        "failure_message": failure_message or None,
        "technical_success": technical_success,
        "result_success": result_success,
        "no_change": no_change,
        "zones_count": zones_count,
        "area_retained_km2": aggregate.get("retained", {}).get("areaKm2", 0.0),
        "area_lost_km2": aggregate.get("lost", {}).get("areaKm2", 0.0),
        "area_new_km2": aggregate.get("new", {}).get("areaKm2", 0.0),
        "coverage_shared": imagery.get("shared_valid"),
        "imagery_applicable": imagery.get("applicable"),
        "imagery_suitable": imagery.get("suitable"),
        "imagery_coverage_ok": imagery.get("coverage_ok"),
        "imagery_dates_ok": imagery.get("dates_ok"),
        "imagery_season_ok": imagery.get("season_ok"),
        "imagery_cloud_ok": imagery.get("cloud_ok"),
        "imagery_snow_ok": imagery.get("snow_ok"),
        "imagery_max_cloud": imagery.get("max_cloud"),
        "imagery_reasons": "; ".join(imagery.get("reasons") or []),
        "numeric_consistent": numeric.get("consistent"),
        "numeric_mismatches": "; ".join(numeric.get("mismatches") or []),
        "invalid_strict_correct": invalid.get("strict_correct"),
        "invalid_lenient_correct": invalid.get("lenient_correct"),
        "attempt": record.get("attempt") if record else None,
        "wall_s": timings.get("wall_s"),
        "worker_s": timings.get("worker_s"),
        "total_s": timings.get("total_s"),
        "finished_at": record.get("finished_at") if record else None,
    }


def _rate(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [row.get(key) for row in rows if row.get(key) is not None]
    return metric(sum(1 for value in values if value is True), len(values))


def _first_float(rows: list[dict[str, Any]], key: str) -> list[float]:
    return [float(row[key]) for row in rows if safe_float(row.get(key)) is not None]


def _timing(rows: list[dict[str, Any]]) -> dict[str, Any]:
    wall = _first_float(rows, "wall_s")
    worker = _first_float(rows, "worker_s")
    total = _first_float(rows, "total_s")
    def summary(values: list[float]) -> dict[str, Any]:
        if not values:
            return {"n": 0, "mean_s": None, "median_s": None, "p95_s": None, "max_s": None}
        return {
            "n": len(values),
            "mean_s": round(mean(values), 1),
            "median_s": round(median(values), 1),
            "p95_s": round(float(np.percentile(values, 95)), 1),
            "max_s": round(max(values), 1),
        }
    return {
        "wall": summary(wall),
        "worker": summary(worker),
        "total": summary(total),
        "timeouts": sum(1 for row in rows if row.get("run_status") is None and not row.get("result_success")),
    }


def _error_category(record: dict[str, Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    run_status = str(record.get("run_status") or "")
    run = record.get("run") if isinstance(record.get("run"), dict) else {}
    failure = failure_of(record)
    category = str(failure.get("category") or run.get("rejectionCategory") or "")
    stage = str(failure.get("stage") or "")
    message = str(failure.get("message") or run.get("statusReason") or "")
    for error in record.get("errors") or []:
        if not isinstance(error, dict):
            continue
        items.append(
            {
                "category": "transport" if error.get("kind") == "transport" else "http",
                "stage": str(error.get("stage") or ""),
                "message": str(error.get("message") or "")[:500],
            }
        )
    if record.get("poll", {}).get("timed_out"):
        items.append({"category": "timeout", "stage": "poll", "message": "превышен таймаут ожидания"})
    if run_status == "ошибка":
        items.append({"category": "run_error", "stage": stage or "run", "message": message[:500] or "статус «ошибка»"})
    elif run_status == "не прошёл проверку":
        classification = "validation_analysis_error" if category == "analysis_error" else "validation_data_quality"
        items.append({"category": classification, "stage": stage or "validation", "message": message[:500]})
    if str(record.get("create", {}).get("http_status") or "").startswith("4"):
        items.append(
            {
                "category": "http_4xx_create",
                "stage": "create",
                "message": str(record.get("create", {}).get("response"))[:500],
            }
        )
    return items


def _collect_errors(records: dict[str, list[dict[str, Any]]], cases: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for case_id, attempts in records.items():
        case = cases.get(case_id, {})
        for record in attempts:
            for item in _error_category(record):
                rows.append(
                    {
                        "case_id": case_id,
                        "scenario": case.get("scenario"),
                        "attempt": record.get("attempt"),
                        "category": item["category"],
                        "stage": item["stage"],
                        "message": item["message"],
                        "run_status": record.get("run_status"),
                        "http_status": (record.get("create") or {}).get("http_status"),
                    }
                )
    return rows


def _scenario_block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    successes = [row for row in rows if row.get("result_success")]
    no_change = [
        row["case_id"]
        for row in rows
        if row.get("expected_no_change") and row.get("result_success") and row.get("no_change")
    ]
    expected_no_change = [row["case_id"] for row in rows if row.get("expected_no_change")]
    return {
        "sample": len(rows),
        "result_success": _rate(rows, "result_success"),
        "technical_success": _rate(rows, "technical_success"),
        "no_change_cases": len(successes) - sum(1 for row in successes if not row.get("no_change")),
        "no_change_observed": len([row for row in successes if row.get("no_change")]),
        "expected_no_change": expected_no_change,
        "expected_no_change_observed": no_change,
        "scenario_accuracy": _rate(rows, "scenario_correct"),
        "territory_accuracy": _rate(rows, "territory_correct"),
        "territory_name": _rate(rows, "territory_name_ok"),
        "territory_kind": _rate(rows, "territory_kind_ok"),
        "territory_point": _rate(rows, "territory_point_ok"),
        "territory_boundary": _rate(rows, "territory_boundary_ok"),
        "territory_area": _rate(rows, "territory_area_ok"),
        "period_accuracy": _rate(rows, "period_correct"),
        "full_interpretation": _rate(rows, "interpretation_correct"),
        "timing": _timing(rows),
    }


def _imagery_block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    applicable = [row for row in rows if row.get("imagery_applicable")]
    reasons: Counter[str] = Counter()
    for row in applicable:
        for reason in str(row.get("imagery_reasons") or "").split("; "):
            if reason:
                reasons[reason] += 1
    return {
        "applicable": len(applicable),
        "suitable": _rate(applicable, "imagery_suitable"),
        "coverage": _rate(applicable, "imagery_coverage_ok"),
        "dates": _rate(applicable, "imagery_dates_ok"),
        "season": _rate(applicable, "imagery_season_ok"),
        "cloud": _rate(applicable, "imagery_cloud_ok"),
        "snow": _rate(applicable, "imagery_snow_ok"),
        "median_coverage": round(median(_first_float(applicable, "coverage_shared")), 4)
        if _first_float(applicable, "coverage_shared")
        else None,
        "reason_frequency": dict(reasons.most_common(10)),
    }


def _meta(cases: dict[str, dict[str, Any]], records: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    commit = branch = None
    dirty = None
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = bool(status)
    except Exception:  # noqa: BLE001, S110 — метаданные не должны ломать отчёт
        pass
    env_values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, value = text.split("=", 1)
            if key.strip() in {
                "LLM_PROVIDER",
                "LLM_MODEL",
                "EMBEDDING_MODEL",
                "ENABLE_BUILT_UP_CHANGE",
                "ENABLE_FLOOD_EXTENT",
                "SEED",
            }:
                env_values[key.strip()] = value.strip()
    finished = [
        record.get("finished_at")
        for attempts in records.values()
        for record in attempts
        if record.get("finished_at")
    ]
    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "evaluation_cutoff": "2026-12-02",
        "git_commit": commit,
        "git_branch": branch,
        "git_dirty": dirty,
        "llm": env_values,
        "api": "http://localhost:8000/api/v1",
        "model_note": "LLM_PROVIDER=ollama, локальная модель; платных вызовов нет",
        "raw_attempts": sum(len(attempts) for attempts in records.values()),
        "cases_in_raw": len(records),
        "first_finished_at": min(finished) if finished else None,
        "last_finished_at": max(finished) if finished else None,
    }


def build_metrics(
    cases_list: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    records: dict[str, list[dict[str, Any]]],
    error_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    cases = {case["id"]: case for case in cases_list}
    valid_rows = [row for row in rows if row["category"] == "valid"]
    invalid_rows = [row for row in rows if row["category"] == "invalid"]
    completed_valid = [row for row in valid_rows if row.get("result_success")]

    period_by_kind: dict[str, dict[str, Any]] = {}
    for kind in ("explicit", "relative", "event"):
        subset = [
            row
            for row in valid_rows
            if isinstance(cases[row["case_id"]].get("period"), dict)
            and cases[row["case_id"]]["period"].get("kind") == kind
        ]
        period_by_kind[kind] = {"sample": len(subset), "accuracy": _rate(subset, "period_correct")}

    invalid_by_behavior: dict[str, dict[str, Any]] = {}
    for row in invalid_rows:
        case = cases[row["case_id"]]
        behavior = str(case.get("expected_behavior") or "unknown")
        block = invalid_by_behavior.setdefault(behavior, {"sample": 0, "strict": 0, "lenient": 0})
        block["sample"] += 1
        block["strict"] += int(bool(row.get("invalid_strict_correct")))
        block["lenient"] += int(bool(row.get("invalid_lenient_correct")))

    silent_invalid = [row["case_id"] for row in invalid_rows if row.get("result_success")]
    invalid_block = {
        "sample": len(invalid_rows),
        "strict_correct": _rate(invalid_rows, "invalid_strict_correct"),
        "lenient_correct": _rate(invalid_rows, "invalid_lenient_correct"),
        "clarification_signal": metric(
            sum(
                1
                for row in invalid_rows
                if row.get("detect_confidence") == 0.0 or row.get("detect_ambiguous")
            ),
            len(invalid_rows),
            note="доля запросов, где detect вернул confidence=0 или ambiguous",
        ),
        "silent_completed": silent_invalid,
        "by_behavior": invalid_by_behavior,
    }

    retried_cases = [case_id for case_id, attempts in records.items() if len(attempts) > 1]
    first_attempt_rows = [
        row
        for row in rows
        if (records.get(row["case_id"]) or [{}])[0].get("attempt", 1) == 1
    ]
    retried_rows = [row for row in rows if row["case_id"] in retried_cases]
    attempts_block = {
        "cases_with_retry": retried_cases,
        "first_attempt_sample": len(first_attempt_rows),
        "first_attempt_success": _rate(first_attempt_rows, "result_success"),
        "retried_sample": len(retried_rows),
        "retried_success": _rate(retried_rows, "result_success"),
        "max_attempts_observed": max((len(items) for items in records.values()), default=0),
    }

    errors_frequency = Counter(row["category"] for row in error_rows)
    errors_by_scenario: dict[str, Counter[str]] = defaultdict(Counter)
    for row in error_rows:
        errors_by_scenario[str(row.get("scenario"))][str(row["category"])] += 1

    geospatial: dict[str, Any] = {
        "available": False,
        "note": "geospatial_validation.json не создан: независимые эталоны не применялись",
    }
    if GEO_FILE.exists():
        try:
            geospatial = json.loads(GEO_FILE.read_text(encoding="utf-8"))
            geospatial["available"] = True
        except json.JSONDecodeError:
            pass

    limitations = [
        "Оценка ограничена одним прогоном на запрос; локальная LLM недетерминирована.",
        "NDVI/NDBI/MNDWI — спектральные индексы, а не подтверждённая карта земного покрова.",
        "Событийный вектор CEMS для затоплений недоступен без кода активации; проверяется только постоянная вода по JRC GSW.",
        "Стоимость платных LLM-вызовов нулевая (локальный Ollama); usage токенов API не отдаёт — N/A.",
        "Геокодирование зависит от Nominatim/OSM; ошибки адресов не отделены от ошибок извлечения территории.",
        "Часть запросов попадает в зимние/облачные сезоны: отсутствие сцен не считается ошибкой распознавания.",
        "Справочные площади городов взяты из открытых данных и могут отличаться от границ OSM.",
    ]

    by_scenario = {
        scenario: _scenario_block([row for row in valid_rows if row["scenario"] == scenario])
        for scenario in SCENARIOS
    }
    imagery_by_scenario = {
        scenario: _imagery_block([row for row in valid_rows if row["scenario"] == scenario])
        for scenario in SCENARIOS
    }
    numeric_rows = [row for row in valid_rows if row.get("numeric_consistent") is not None]
    numeric_block = {
        "applicable": len(numeric_rows),
        "consistent": _rate(numeric_rows, "numeric_consistent"),
        "mismatch_examples": [
            {"case_id": row["case_id"], "mismatches": row.get("numeric_mismatches")}
            for row in numeric_rows
            if row.get("numeric_consistent") is False
        ][:10],
    }

    overall = {
        "sample_valid": len(valid_rows),
        "sample_invalid": len(invalid_rows),
        "result_success": _rate(valid_rows, "result_success"),
        "technical_success": _rate(valid_rows, "technical_success"),
        "no_change_observed": sum(1 for row in completed_valid if row.get("no_change")),
        "scenario_accuracy": _rate(valid_rows, "scenario_correct"),
        "territory_accuracy": _rate(valid_rows, "territory_correct"),
        "period_accuracy": _rate(valid_rows, "period_correct"),
        "full_interpretation": _rate(valid_rows, "interpretation_correct"),
        "period_by_kind": period_by_kind,
        "timing": _timing(valid_rows),
    }

    return {
        "meta": _meta(cases, records),
        "sample": {
            "total": len(rows),
            "valid": len(valid_rows),
            "invalid": len(invalid_rows),
            "by_scenario": {
                scenario: len([row for row in valid_rows if row["scenario"] == scenario])
                for scenario in SCENARIOS
            },
            "terminal": sum(1 for row in rows if row.get("run_status")),
            "completed": len(completed_valid),
        },
        "overall": overall,
        "by_scenario": by_scenario,
        "invalid_handling": invalid_block,
        "imagery": {"overall": _imagery_block(valid_rows), "by_scenario": imagery_by_scenario},
        "numeric_consistency": numeric_block,
        "attempts": attempts_block,
        "errors": {
            "total": len(error_rows),
            "frequency": dict(errors_frequency.most_common()),
            "by_scenario": {key: dict(value.most_common()) for key, value in errors_by_scenario.items()},
        },
        "cost": {
            "currency": "RUB",
            "total": 0.0,
            "note": "локальный Ollama; платных LLM-вызовов нет",
            "tokens": "N/A: API не отдаёт usage",
        },
        "geospatial_validation": geospatial,
        "limitations": limitations,
    }


def write_results_csv(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with RESULTS_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fieldnames})


def write_errors_csv(error_rows: list[dict[str, Any]]) -> None:
    fieldnames = ["case_id", "scenario", "attempt", "category", "stage", "message", "run_status", "http_status"]
    with ERRORS_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in error_rows:
            writer.writerow({key: row.get(key) for key in fieldnames})


def _setup_matplotlib() -> Any:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.family"] = "DejaVu Sans"
    plt.rcParams["axes.grid"] = True
    plt.rcParams["grid.alpha"] = 0.25
    return plt


def _grouped_bars(
    labels: list[str],
    series: dict[str, list[float | None]],
    title: str,
    ylabel: str,
    path: Path,
    ylim: tuple[float, float] = (0.0, 1.0),
) -> None:
    plt = _setup_matplotlib()
    fig, ax = plt.subplots(figsize=(10, 5.5))
    count = len(series)
    width = 0.8 / max(1, count)
    indices = np.arange(len(labels))
    for offset, (name, values) in enumerate(series.items()):
        positions = indices - 0.4 + width * (offset + 0.5)
        height = [0.0 if value is None else value for value in values]
        ax.bar(positions, height, width=width, label=name)
        for position, value in zip(positions, values, strict=False):
            if value is not None:
                ax.text(position, min(value + 0.02, ylim[1] - 0.03), f"{value:.2f}", ha="center", fontsize=8)
    ax.set_xticks(indices, labels)
    ax.set_ylim(*ylim)
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def _bar_chart(labels: list[str], values: list[float], title: str, ylabel: str, path: Path) -> None:
    plt = _setup_matplotlib()
    fig, ax = plt.subplots(figsize=(10, 5.5))
    positions = np.arange(len(labels))
    ax.bar(positions, values)
    for position, value in zip(positions, values, strict=False):
        ax.text(position, value + max(0.5, max(values) * 0.01), f"{value:.0f}", ha="center", fontsize=9)
    ax.set_xticks(positions, labels, rotation=20, ha="right")
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def make_charts(metrics: dict[str, Any]) -> list[str]:
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    labels = [SCENARIO_LABELS[scenario] for scenario in SCENARIOS]

    def value(block: dict[str, Any], *path: str) -> float | None:
        current: Any = block
        for key in path:
            if not isinstance(current, dict):
                return None
            current = current.get(key)
        return current.get("value") if isinstance(current, dict) else safe_float(current)

    series = {
        "завершено": [value(metrics["by_scenario"][s], "result_success") for s in SCENARIOS],
        "технический успех": [value(metrics["by_scenario"][s], "technical_success") for s in SCENARIOS],
        "полная интерпретация": [value(metrics["by_scenario"][s], "full_interpretation") for s in SCENARIOS],
    }
    path = CHARTS_DIR / "success_by_scenario.png"
    _grouped_bars(labels, series, "Успешность по сценариям", "доля", path)
    created.append(path.name)

    series = {
        "сценарий": [value(metrics["by_scenario"][s], "scenario_accuracy") for s in SCENARIOS],
        "территория": [value(metrics["by_scenario"][s], "territory_accuracy") for s in SCENARIOS],
        "период": [value(metrics["by_scenario"][s], "period_accuracy") for s in SCENARIOS],
        "полная": [value(metrics["by_scenario"][s], "full_interpretation") for s in SCENARIOS],
    }
    path = CHARTS_DIR / "interpretation_by_scenario.png"
    _grouped_bars(labels, series, "Точность интерпретации запросов", "доля", path)
    created.append(path.name)

    series = {
        "пригодны": [value(metrics["imagery"]["by_scenario"][s], "suitable") for s in SCENARIOS],
        "покрытие": [value(metrics["imagery"]["by_scenario"][s], "coverage") for s in SCENARIOS],
        "даты": [value(metrics["imagery"]["by_scenario"][s], "dates") for s in SCENARIOS],
        "сезон": [value(metrics["imagery"]["by_scenario"][s], "season") for s in SCENARIOS],
    }
    path = CHARTS_DIR / "imagery_suitability.png"
    _grouped_bars(labels, series, "Пригодность спутниковых снимков", "доля применимых", path)
    created.append(path.name)

    timing = metrics["overall"]["timing"]["wall"]
    if timing.get("mean_s") is not None:
        series = {
            "среднее": [metrics["by_scenario"][s]["timing"]["wall"]["mean_s"] / 60.0 for s in SCENARIOS],
            "медиана": [metrics["by_scenario"][s]["timing"]["wall"]["median_s"] / 60.0 for s in SCENARIOS],
            "P95": [metrics["by_scenario"][s]["timing"]["wall"]["p95_s"] / 60.0 for s in SCENARIOS],
        }
        all_values = [v for values in series.values() for v in values if v is not None]
        path = CHARTS_DIR / "timing_by_scenario.png"
        _grouped_bars(
            labels,
            series,
            "Время выполнения (минуты, от создания запуска до терминального статуса)",
            "минуты",
            path,
            ylim=(0.0, max(1.0, max(all_values) * 1.25) if all_values else 1.0),
        )
        created.append(path.name)

    frequencies = metrics["errors"]["frequency"]
    if frequencies:
        labels_err = list(frequencies.keys())
        values = [float(frequencies[key]) for key in labels_err]
        path = CHARTS_DIR / "errors_frequency.png"
        _bar_chart(labels_err, values, "Частота ошибок по типам", "число записей", path)
        created.append(path.name)

    geospatial = metrics.get("geospatial_validation") or {}
    if geospatial.get("available") and isinstance(geospatial.get("cases"), list):
        rows = [row for row in geospatial["cases"] if isinstance(row, dict) and row.get("precision") is not None]
        if rows:
            labels_geo = [f"{row.get('case_id')}\n{row.get('validation')}" for row in rows]
            series = {
                "Precision": [safe_float(row.get("precision")) for row in rows],
                "Recall": [safe_float(row.get("recall")) for row in rows],
                "F1": [safe_float(row.get("f1")) for row in rows],
                "IoU": [safe_float(row.get("iou")) for row in rows],
            }
            path = CHARTS_DIR / "geospatial_validation.png"
            _grouped_bars(labels_geo, series, "Согласие с независимыми эталонами", "метрика", path)
            created.append(path.name)
    return created


def main() -> int:
    if not RAW_FILE.exists():
        print(f"Нет файла {RAW_FILE}; сначала запустите run_evaluation.py", flush=True)
        return 2
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases_list = list(data["cases"])
    cases = {case["id"]: case for case in cases_list}
    records = load_records()
    rows: list[dict[str, Any]] = []
    for case in cases_list:
        record = latest(records.get(case["id"], []))
        row = evaluate_case(case, record)
        row["expected_behavior"] = case.get("expected_behavior")
        rows.append(row)
    error_rows = _collect_errors(records, cases)
    metrics = build_metrics(cases_list, rows, records, error_rows)
    write_results_csv(rows)
    write_errors_csv(error_rows)
    METRICS_JSON.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    charts = make_charts(metrics)
    summary = {
        "cases": len(rows),
        "completed": metrics["sample"]["completed"],
        "result_success": metrics["overall"]["result_success"],
        "scenario_accuracy": metrics["overall"]["scenario_accuracy"],
        "territory_accuracy": metrics["overall"]["territory_accuracy"],
        "period_accuracy": metrics["overall"]["period_accuracy"],
        "full_interpretation": metrics["overall"]["full_interpretation"],
        "invalid_strict": metrics["invalid_handling"]["strict_correct"],
        "imagery_suitable": metrics["imagery"]["overall"]["suitable"],
        "numeric_consistency": metrics["numeric_consistency"]["consistent"],
        "wall": metrics["overall"]["timing"]["wall"],
        "errors": metrics["errors"]["frequency"],
        "charts": charts,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    progress = EVAL_DIR / "progress.md"
    progress.write_text(
        "\n".join(
            [
                "# Progress — GlISt evaluation",
                "",
                f"Updated: {datetime.now().astimezone().isoformat()}",
                "",
                "## Готово",
                "",
                f"- кейсов: {len(rows)}",
                f"- завершено: {metrics['sample']['completed']}",
                f"- успешность: {metrics['overall']['result_success']['value']}",
                f"- полная интерпретация: {metrics['overall']['full_interpretation']['value']}",
                f"- некорректные (strict): {metrics['invalid_handling']['strict_correct']['value']}",
                f"- графики: {', '.join(charts)}",
                "",
                "## Следующий шаг",
                "",
                "Геопространственная валидация: `python evaluation/geospatial_validation.py`.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
