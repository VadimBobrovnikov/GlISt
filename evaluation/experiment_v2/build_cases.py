"""Формирование тестовой выборки эксперимента v2 (100 запросов).

Эталонные параметры берутся из ранее составленного вручную ``test_cases.json``
(сценарий, территория, тип объекта, период, ожидаемое поведение) — они не
зависят от ответов системы. Дополнительно добавляется один крупный кейс
растительности (Екатеринбург), чтобы получить распределение
24 небольшие / 4 средние / 2 крупные территории для сквозных анализов.

Запуск:
    uv run --project backend python evaluation/experiment_v2/build_cases.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "test_cases.json"
OUTPUT = HERE / "test_cases_v2.json"

SCENARIOS = ("vegetation_change", "built_up_change", "flood_extent")

INTERP_IDS: dict[str, list[str]] = {
    "vegetation_change": [
        "VEG-01", "VEG-02", "VEG-03", "VEG-04", "VEG-05", "VEG-06", "VEG-07",
        "VEG-08", "VEG-09", "VEG-10", "VEG-11", "VEG-12", "VEG-13", "VEG-14",
        "VEG-15", "VEG-16", "VEG-18", "VEG-19", "VEG-20", "VEG-30",
    ],
    "built_up_change": [f"BLD-{index:02d}" for index in range(1, 21)],
    "flood_extent": [f"FLD-{index:02d}" for index in range(1, 21)],
}

E2E_IDS: dict[str, list[str]] = {
    "vegetation_change": [
        "VEG-09", "VEG-12", "VEG-13", "VEG-15", "VEG-16", "VEG-18", "VEG-19",
        "VEG-21", "VEG-01", "VEG-L-01",
    ],
    "built_up_change": [
        "BLD-11", "BLD-12", "BLD-13", "BLD-14", "BLD-15", "BLD-16", "BLD-17",
        "BLD-18", "BLD-05", "BLD-01",
    ],
    "flood_extent": [
        "FLD-01", "FLD-07", "FLD-08", "FLD-09", "FLD-10", "FLD-20", "FLD-26",
        "FLD-30", "FLD-03", "FLD-14",
    ],
}

INVALID_IDS = [f"INV-{index:02d}" for index in range(1, 11)]

# Эталонные проверки обработки некорректных/неоднозначных запросов.
INVALID_CHECKS: dict[str, str] = {
    "INV-01": "resolve_not_found",
    "INV-02": "resolve_needs_territory",
    "INV-03": "detect_uncertain",
    "INV-04": "detect_uncertain",
    "INV-05": "detect_ambiguous",
    "INV-06": "not_verifiable_here",
    "INV-07": "not_verifiable_here",
    "INV-08": "clarify",
    "INV-09": "not_verifiable_here",
    "INV-10": "detect_uncertain",
}

SIZE_CLASS: dict[str, str] = {
    "VEG-09": "small", "VEG-12": "small", "VEG-13": "small", "VEG-15": "small",
    "VEG-16": "small", "VEG-18": "small", "VEG-19": "small", "VEG-21": "small",
    "VEG-01": "medium", "VEG-L-01": "large",
    "BLD-11": "small", "BLD-12": "small", "BLD-13": "small", "BLD-14": "small",
    "BLD-15": "small", "BLD-16": "small", "BLD-17": "small", "BLD-18": "small",
    "BLD-05": "medium", "BLD-01": "large",
    "FLD-01": "small", "FLD-07": "small", "FLD-08": "small", "FLD-09": "small",
    "FLD-10": "small", "FLD-20": "small", "FLD-26": "small", "FLD-30": "small",
    "FLD-03": "medium", "FLD-14": "medium",
}



EXTRA_CASES: list[dict[str, Any]] = [
    {
        "id": "VEG-L-01",
        "query": "Оцени изменение растительности в Екатеринбурге с 2020-06-01 по 2025-08-31",
        "category": "valid",
        "scenario": "vegetation_change",
        "expected_scenario": "vegetation_change",
        "territory": {
            "requested": "Екатеринбург",
            "object_type": "city",
            "parent": None,
            "expected_name": "Екатеринбург",
            "expected_kinds": ["city"],
            "reference_area_km2": 1147.0,
            "plausible_area_km2": [573.5, 1720.5],
        },
        "period": {"kind": "explicit", "start": "2020-06-01", "end": "2025-08-31", "event_date": None, "cutoff": None, "tolerance_days": 0},
        "expected_behavior": "analyze",
        "notes": "добавлен для распределения 24/4/2 (крупная территория)",
    }
]


def _interpretation(case: dict[str, Any]) -> dict[str, Any]:
    territory = case.get("territory") or {}
    return {
        "id": f"I-{case['id']}",
        "kind": "interpretation",
        "source_id": case["id"],
        "query": case["query"],
        "category": "valid",
        "scenario": case["scenario"],
        "expected_scenario": case.get("expected_scenario"),
        "expected_territory": {
            "name": territory.get("expected_name") or territory.get("requested"),
            "type": territory.get("object_type"),
            "parent": territory.get("parent"),
            "kinds": territory.get("expected_kinds") or [],
            "centroid": territory.get("centroid"),
            "plausible_area_km2": territory.get("plausible_area_km2"),
        },
        "expected_period": case.get("period") or {},
        "expected_behavior": case.get("expected_behavior"),
    }


def _e2e(case: dict[str, Any]) -> dict[str, Any]:
    item = dict(case)
    item["id"] = f"E-{case['id']}"
    item["kind"] = "e2e"
    item["source_id"] = case["id"]
    item["size_class"] = SIZE_CLASS[case["id"]]
    return item


def _invalid(case: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"X-{case['id']}",
        "kind": "invalid",
        "source_id": case["id"],
        "query": case["query"],
        "category": "invalid",
        "scenario": "invalid",
        "expected_scenario": None,
        "expected_behavior": case.get("expected_behavior"),
        "territory_reference": case.get("territory") or {},
        "period_reference": case.get("period") or {},
        "interp_check": INVALID_CHECKS[case["id"]],
    }


def main() -> None:
    data = json.loads(SOURCE.read_text(encoding="utf-8"))
    by_id = {case["id"]: case for case in data["cases"]}
    for extra in EXTRA_CASES:
        by_id[extra["id"]] = extra

    cases: list[dict[str, Any]] = []
    for scenario in SCENARIOS:
        for case_id in INTERP_IDS[scenario]:
            cases.append(_interpretation(by_id[case_id]))
    for scenario in SCENARIOS:
        for case_id in E2E_IDS[scenario]:
            cases.append(_e2e(by_id[case_id]))
    for case_id in INVALID_IDS:
        cases.append(_invalid(by_id[case_id]))

    counts = {
        "interpretation": sum(1 for case in cases if case["kind"] == "interpretation"),
        "e2e": sum(1 for case in cases if case["kind"] == "e2e"),
        "invalid": sum(1 for case in cases if case["kind"] == "invalid"),
        "e2e_small": sum(1 for case in cases if case["kind"] == "e2e" and case["size_class"] == "small"),
        "e2e_medium": sum(1 for case in cases if case["kind"] == "e2e" and case["size_class"] == "medium"),
        "e2e_large": sum(1 for case in cases if case["kind"] == "e2e" and case["size_class"] == "large"),
        "total": len(cases),
    }
    payload = {
        "version": "v2",
        "generated_by": "evaluation/experiment_v2/build_cases.py",
        "reference_source": "evaluation/test_cases.json (эталоны заданы до прогона)",
        "evaluation_cutoff": data.get("evaluation_cutoff"),
        "counts": counts,
        "cases": cases,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(counts, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
