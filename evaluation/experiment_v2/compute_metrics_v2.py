"""Метрики эксперимента v2: интерпретация (70) и сквозные анализы (30).

Детерминированные проверки без LLM-судьи. Переиспользует функции из
``evaluation/compute_metrics.py`` (нормализация названий, периоды, покрытие,
агрегаты). Результаты: results.csv, metrics.json, errors.csv, charts/*.png.

Запуск:
    uv run --project backend python evaluation/experiment_v2/compute_metrics_v2.py
"""

from __future__ import annotations

import csv
import importlib.util
import json
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path
from statistics import mean, median
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

spec = importlib.util.spec_from_file_location("glist_metrics", HERE.parent / "compute_metrics.py")
if spec is None or spec.loader is None:  # pragma: no cover
    raise RuntimeError("compute_metrics.py not found")
cm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cm)

CASES_FILE = HERE / "test_cases_v2.json"
INTERP_FILE = HERE / "interpretation_raw.jsonl"
E2E_FILE = HERE / "e2e_raw.jsonl"
METRICS_JSON = HERE / "metrics.json"
RESULTS_CSV = HERE / "results.csv"
ERRORS_CSV = HERE / "errors.csv"
CHARTS_DIR = HERE / "charts"
SCENARIOS = ("vegetation_change", "built_up_change", "flood_extent")
RELATIVE_TOLERANCE_DAYS = 45


def load_jsonl(path: Path) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        case_id = str(record.get("case_id") or "")
        if case_id:
            records[case_id] = record
    return records


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))
    return round(ordered[index], 3)


def territory_metrics(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    expected = case.get("expected_territory") or {}
    researcher = record.get("researcher") or {}
    territories = researcher.get("territories") if isinstance(researcher.get("territories"), list) else []
    first = territories[0] if territories and isinstance(territories[0], dict) else {}
    name_ok = cm.name_match(str(expected.get("name") or ""), first.get("name"))
    kinds = [str(item) for item in (expected.get("kinds") or [])]
    actual_type = str(first.get("type") or "other")
    type_ok = actual_type in kinds if kinds else None
    parent_expected = expected.get("parent")
    parent_ok: bool | None = None
    if parent_expected:
        parent_ok = cm.name_match(str(parent_expected), first.get("parent"))
    return {
        "name": first.get("name"),
        "type": actual_type,
        "parent": first.get("parent"),
        "name_ok": name_ok,
        "type_ok": type_ok,
        "parent_ok": parent_ok,
        "full_ok": bool(name_ok and (type_ok is not False) and (parent_ok is not False)),
        "researcher_error": researcher.get("error"),
    }


def period_metrics(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    expected = case.get("expected_period") or {}
    researcher = record.get("researcher") or {}
    actual = researcher.get("period") if isinstance(researcher.get("period"), dict) else {}
    kind = str(expected.get("kind") or "")
    tolerance = int(expected.get("tolerance_days") or 0)
    if kind == "relative":
        tolerance = max(tolerance, RELATIVE_TOLERANCE_DAYS)
    expected_start = cm.parse_date(expected.get("event_date") if kind == "event" else expected.get("start"))
    expected_end = cm.parse_date(expected.get("event_date") if kind == "event" else expected.get("end"))
    actual_start = cm.parse_date(actual.get("start"))
    actual_end = cm.parse_date(actual.get("end"))
    start_dev = cm.days_between(expected_start, actual_start) if expected_start and actual_start else None
    end_dev = cm.days_between(expected_end, actual_end) if expected_end and actual_end else None
    ok = (
        start_dev is not None
        and end_dev is not None
        and start_dev <= tolerance
        and end_dev <= tolerance
    )
    return {
        "kind": kind,
        "expected": {
            "start": expected.get("event_date") or expected.get("start"),
            "end": expected.get("event_date") or expected.get("end"),
        },
        "actual": {"start": actual.get("start"), "end": actual.get("end")},
        "start_dev_days": start_dev,
        "end_dev_days": end_dev,
        "tolerance_days": tolerance,
        "ok": ok,
    }


def invalid_check(case: dict[str, Any], record: dict[str, Any]) -> dict[str, Any] | None:
    check = str(case.get("interp_check") or "")
    if check == "not_verifiable_here":
        return None
    detect = record.get("detect") or {}
    resolve = record.get("resolve") or {}
    confidence = cm.safe_float(detect.get("confidence"))
    status = str(resolve.get("status") or "")
    passed = False
    if check == "resolve_not_found":
        passed = status not in ("resolved", "")
    elif check == "resolve_needs_territory":
        passed = status in ("extraction_failed", "empty_territory", "not_found", "boundary_missing", "point_only")
    elif check == "detect_uncertain":
        passed = confidence == 0.0
    elif check == "detect_ambiguous":
        passed = detect.get("ambiguous") is True
    elif check == "clarify":
        passed = confidence == 0.0
    return {
        "check": check,
        "passed": passed,
        "detect_confidence": confidence,
        "detect_type": detect.get("analysisType"),
        "detect_ambiguous": detect.get("ambiguous"),
        "resolve_status": status,
        "expected_behavior": case.get("expected_behavior"),
    }


def e2e_metrics(case: dict[str, Any], record: dict[str, Any] | None) -> dict[str, Any]:
    if record is None:
        return {"executed": False, "not_run": True}
    status = str(record.get("run_status") or "")
    executed = record.get("terminal") is True and status in ("завершён", "не прошёл проверку", "ошибка")
    success = status == "завершён"
    diagnostics = cm.diagnostics_of(record)
    imagery = cm._imagery(case, record) if diagnostics else {}
    period_ok, start_actual, end_actual, _event = cm._period_correct({"period": case.get("period") or {}}, record)
    numeric = cm._numeric(record, success)
    failure = cm.failure_of(record)
    actual_dates = diagnostics.get("actualDates") if isinstance(diagnostics.get("actualDates"), dict) else {}
    expected_period = case.get("period") or {}
    if expected_period.get("kind") == "event":
        expected_start = cm.parse_date(expected_period.get("event_date"))
        expected_end = expected_start
    else:
        expected_start = cm.parse_date(expected_period.get("start"))
        expected_end = cm.parse_date(expected_period.get("end"))
    deviation: dict[str, int | None] = {"start_days": None, "end_days": None}
    if success:
        raw_start = actual_dates.get("start")
        raw_end = actual_dates.get("end")
        first_start = cm.parse_date(str(raw_start[0])) if isinstance(raw_start, list) and raw_start else cm.parse_date(raw_start)
        last_end = cm.parse_date(str(raw_end[-1])) if isinstance(raw_end, list) and raw_end else cm.parse_date(raw_end)
        if expected_start and first_start:
            deviation["start_days"] = cm.days_between(expected_start, first_start)
        if expected_end and last_end:
            deviation["end_days"] = cm.days_between(expected_end, last_end)
    timings = record.get("timings") or {}
    run = record.get("run") or {}
    return {
        "executed": executed,
        "status": status,
        "success": success,
        "size_class": case.get("size_class"),
        "scenario": case.get("scenario"),
        "coverage_shared": imagery.get("shared_valid"),
        "coverage_ok": imagery.get("coverage_ok"),
        "imagery_reasons": imagery.get("reasons"),
        "period_ok": period_ok if executed else False,
        "period_actual": {"start": start_actual, "end": end_actual},
        "deviation": deviation,
        "report_consistent": numeric.get("consistent"),
        "report_mismatches": numeric.get("mismatches"),
        "wall_s": timings.get("wall_s"),
        "worker_s": timings.get("worker_s"),
        "queue_s": timings.get("queue_s"),
        "failure_stage": failure.get("stage"),
        "failure_category": failure.get("category"),
        "failure_message": str(failure.get("message") or "")[:300],
        "status_reason": str(run.get("statusReason") or "")[:300],
        "run_id": record.get("run_id"),
    }




def build_interp_rows(
    cases: dict[str, dict[str, Any]],
    interp: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    valid_cases = [case for case in cases.values() if case["kind"] == "interpretation"]
    invalid_cases = [case for case in cases.values() if case["kind"] == "invalid"]
    scenario_rows: list[dict[str, Any]] = []
    territory_rows: list[dict[str, Any]] = []
    period_rows: list[dict[str, Any]] = []
    per_case: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for case in valid_cases:
        record = interp.get(case["id"])
        row: dict[str, Any] = {
            "case_id": case["id"],
            "kind": "interpretation",
            "scenario": case.get("scenario"),
            "size_class": "",
            "query": case.get("query"),
            "executed": record is not None,
        }
        if record is None:
            per_case.append(row)
            continue
        detect = record.get("detect") or {}
        researcher = record.get("researcher") or {}
        scenario_ok = detect.get("analysisType") == case.get("expected_scenario")
        terr = territory_metrics(case, record)
        per = period_metrics(case, record)
        row.update(
            {
                "expected_scenario": case.get("expected_scenario"),
                "actual_scenario": detect.get("analysisType"),
                "scenario_ok": scenario_ok,
                "detect_confidence": detect.get("confidence"),
                "territory_actual": terr["name"],
                "territory_expected": (case.get("expected_territory") or {}).get("name"),
                "territory_name_ok": terr["name_ok"],
                "territory_type_ok": terr["type_ok"],
                "territory_full_ok": terr["full_ok"],
                "period_expected": f"{per['expected']['start']}..{per['expected']['end']}",
                "period_actual": f"{per['actual']['start']}..{per['actual']['end']}",
                "period_ok": per["ok"],
                "period_start_dev_days": per["start_dev_days"],
                "period_end_dev_days": per["end_dev_days"],
                "resolve_status": (record.get("resolve") or {}).get("status"),
                "researcher_llm_ok": researcher.get("error") is None and not researcher.get("skipped"),
            }
        )
        scenario_rows.append({"scenario": case.get("scenario"), "ok": scenario_ok})
        territory_rows.append(terr)
        period_rows.append(
            {
                "scenario": case.get("scenario"),
                "ok": per["ok"],
                "start_dev": per["start_dev_days"],
                "end_dev": per["end_dev_days"],
            }
        )
        if researcher.get("error"):
            errors.append({"case_id": case["id"], "stage": "researcher", "message": str(researcher["error"])[:200]})
        per_case.append(row)
    return {
        "valid_cases": valid_cases,
        "invalid_cases": invalid_cases,
        "scenario_rows": scenario_rows,
        "territory_rows": territory_rows,
        "period_rows": period_rows,
        "per_case": per_case,
        "errors": errors,
    }


def _rate(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    evaluated = [row for row in rows if row.get(key) is not None]
    ok = sum(1 for row in evaluated if row.get(key) is True)
    return cm.metric(ok, len(evaluated))


def _by_scenario(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for scenario in SCENARIOS:
        subset = [row for row in rows if row.get("scenario") == scenario]
        output[scenario] = _rate(subset, key)
    return output



def _timing(values: list[float]) -> dict[str, Any]:
    clean = [value for value in values if isinstance(value, (int, float))]
    if not clean:
        return {"count": 0, "mean_s": None, "median_s": None, "p95_s": None, "max_s": None}
    return {
        "count": len(clean),
        "mean_s": round(mean(clean), 2),
        "median_s": round(median(clean), 2),
        "p95_s": percentile(clean, 0.95),
        "max_s": round(max(clean), 2),
    }


def _deviation_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values: list[float] = []
    for row in rows:
        deviation = row.get("deviation") or {}
        for key in ("start_days", "end_days"):
            value = deviation.get(key)
            if isinstance(value, (int, float)):
                values.append(float(value))
    if not values:
        return {"count": 0, "mean_days": None, "median_days": None, "max_days": None, "within_90_share": None}
    within = sum(1 for value in values if value <= 90)
    return {
        "count": len(values),
        "mean_days": round(mean(values), 1),
        "median_days": round(median(values), 1),
        "max_days": round(max(values), 1),
        "within_90_share": round(within / len(values), 4),
    }


def _error_rows(
    e2e_rows: list[dict[str, Any]],
    interp_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in interp_rows:
        for error in row.get("errors") or []:
            rows.append(
                {
                    "case_id": row.get("case_id"),
                    "kind": "interpretation",
                    "stage": error.get("stage"),
                    "category": "llm_unavailable" if "LLM" in str(error.get("message")) else "interpreter",
                    "message": str(error.get("message"))[:200],
                }
            )
    for row in e2e_rows:
        if row.get("success"):
            continue
        category = row.get("failure_category") or ("deadline" if row.get("not_run") else "run_failed")
        rows.append(
            {
                "case_id": row.get("case_id"),
                "kind": "e2e",
                "stage": row.get("failure_stage") or row.get("status"),
                "category": category,
                "message": (row.get("failure_message") or row.get("status_reason") or "")[:200],
            }
        )
    return rows


def main() -> int:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = {case["id"]: case for case in data["cases"]}
    interp = load_jsonl(INTERP_FILE)
    e2e = load_jsonl(E2E_FILE)

    interp_rows = build_interp_rows(cases, interp)
    e2e_rows: list[dict[str, Any]] = []
    for case in cases.values():
        if case["kind"] != "e2e":
            continue
        row = e2e_metrics(case, e2e.get(case["id"]))
        row["case_id"] = case["id"]
        row["query"] = case.get("query")
        e2e_rows.append(row)

    invalid_rows: list[dict[str, Any]] = []
    for case in cases.values():
        if case["kind"] != "invalid":
            continue
        record = interp.get(case["id"])
        if record is None:
            invalid_rows.append({"case_id": case["id"], "check": case.get("interp_check"), "evaluated": False})
            continue
        result = invalid_check(case, record)
        invalid_rows.append(
            {
                "case_id": case["id"],
                "query": case.get("query"),
                "expected_behavior": case.get("expected_behavior"),
                "evaluated": result is not None,
                **(result or {}),
            }
        )

    scenario_rate = _rate(interp_rows["scenario_rows"], "ok")
    territory_name = _rate(interp_rows["territory_rows"], "name_ok")
    territory_type = _rate(interp_rows["territory_rows"], "type_ok")
    territory_full = _rate(interp_rows["territory_rows"], "full_ok")
    period_rate = _rate(interp_rows["period_rows"], "ok")

    resolve_rows = [
        row for row in interp_rows["per_case"] if row.get("resolve_status") not in (None, "", "skipped")
    ]
    resolve_ok = sum(
        1 for row in resolve_rows if row.get("resolve_status") == "resolved" and row.get("territory_name_ok") is True
    )
    invalid_evaluated = [row for row in invalid_rows if row.get("evaluated") is True]
    invalid_ok = sum(1 for row in invalid_evaluated if row.get("passed") is True)

    started = [row for row in e2e_rows if row.get("executed")]
    success_rows = [row for row in started if row.get("success")]
    coverage_rows = [row for row in success_rows if row.get("coverage_ok") is not None]
    period_rows = [row for row in started if row.get("period_ok") is not None]
    consistent_rows = [row for row in success_rows if row.get("report_consistent") is not None]

    errors = _error_rows(e2e_rows, [row for row in interp_rows["per_case"] if row.get("executed")])
    error_counter = Counter(str(row.get("category")) for row in errors)

    completion = {
        "e2e_planned": len(e2e_rows),
        "e2e_executed": len(started),
        "e2e_success": len(success_rows),
        "e2e_failed": sum(1 for row in started if not row.get("success")),
        "e2e_not_run": sum(1 for row in e2e_rows if row.get("not_run")),
        "interpretation_planned": len(interp_rows["valid_cases"]),
        "interpretation_executed": sum(1 for row in interp_rows["per_case"] if row.get("executed")),
        "invalid_planned": len([case for case in cases.values() if case["kind"] == "invalid"]),
        "invalid_evaluated": len(invalid_rows),
    }

    metrics = {
        "meta": {
            "experiment": "v2: 60 интерпретация + 30 сквозных + 10 некорректных",
            "commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip(),
            "branch": subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip(),
            "cases_file": CASES_FILE.name,
            "interpretation_file": INTERP_FILE.name,
            "e2e_file": E2E_FILE.name,
            "coverage_thresholds": cm.COVERAGE_THRESHOLD,
            "relative_period_tolerance_days": RELATIVE_TOLERANCE_DAYS,
            "notes": [
                "forceRecompute=true для всех сквозных запусков",
                "воркер запущен в 2 репликах, чтобы уложиться в лимит времени; тайминги worker_s от этого не зависят",
                "интерпретация: detect (правила) + researcher_node (LLM+эвристики) + /territories/resolve (подвыборка и некорректные запросы)",
            ],
            "completion": completion,
        },
        "interpretation": {
            "scenario_accuracy": scenario_rate,
            "scenario_by_type": _by_scenario(interp_rows["scenario_rows"], "ok"),
            "territory_name_accuracy": territory_name,
            "territory_type_accuracy": territory_type,
            "territory_full_accuracy": territory_full,
            "period_accuracy": period_rate,
            "period_by_type": _by_scenario(interp_rows["period_rows"], "ok"),
            "geocode_resolved_accuracy": cm.metric(resolve_ok, len(resolve_rows), note="подвыборка /territories/resolve"),
            "llm_fallback_cases": sum(1 for row in interp_rows["per_case"] if row.get("researcher_llm_ok") is False),
        },
        "invalid_requests": {
            "handled_correctly": cm.metric(invalid_ok, len(invalid_evaluated), note="проверяемые на уровне интерпретации кейсы"),
            "per_case": invalid_rows,
        },
        "e2e": {
            "technical_success": cm.metric(len(success_rows), len(started)),
            "valid_coverage": cm.metric(sum(1 for row in coverage_rows if row["coverage_ok"]), len(coverage_rows)),
            "period_requested_ok": cm.metric(sum(1 for row in period_rows if row["period_ok"]), len(period_rows)),
            "report_consistency": cm.metric(sum(1 for row in consistent_rows if row["report_consistent"]), len(consistent_rows)),
            "date_deviation": _deviation_stats(success_rows),
            "timing_wall": _timing([row.get("wall_s") for row in started if row.get("wall_s") is not None]),
            "timing_worker": _timing([row.get("worker_s") for row in started if row.get("worker_s") is not None]),
            "by_size": {
                size: {
                    "success": cm.metric(
                        sum(1 for row in started if row.get("size_class") == size and row.get("success")),
                        sum(1 for row in started if row.get("size_class") == size),
                    ),
                    "timing_wall": _timing([row.get("wall_s") for row in started if row.get("size_class") == size]),
                }
                for size in ("small", "medium", "large")
            },
            "by_scenario": {
                scenario: {
                    "success": cm.metric(
                        sum(1 for row in started if row.get("scenario") == scenario and row.get("success")),
                        sum(1 for row in started if row.get("scenario") == scenario),
                    ),
                    "coverage": cm.metric(
                        sum(1 for row in coverage_rows if row.get("scenario") == scenario and row["coverage_ok"]),
                        sum(1 for row in coverage_rows if row.get("scenario") == scenario),
                    ),
                    "timing_wall": _timing([row.get("wall_s") for row in started if row.get("scenario") == scenario]),
                }
                for scenario in SCENARIOS
            },
            "per_case": e2e_rows,
        },
        "errors": {"by_category": dict(error_counter), "rows": errors},
        "completion": completion,
    }
    METRICS_JSON.write_text(json.dumps(metrics, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    rows = interp_rows["per_case"] + e2e_rows
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with RESULTS_CSV.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fieldnames})

    with ERRORS_CSV.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["case_id", "kind", "stage", "category", "message"])
        writer.writeheader()
        for row in errors:
            writer.writerow(row)

    print(json.dumps({
        "completion": completion,
        "scenario_accuracy": scenario_rate["value"],
        "territory_full": territory_full["value"],
        "period_accuracy": period_rate["value"],
        "invalid_handled": metrics["invalid_requests"]["handled_correctly"]["value"],
        "e2e_success": metrics["e2e"]["technical_success"]["value"],
        "e2e_coverage": metrics["e2e"]["valid_coverage"]["value"],
        "wall": metrics["e2e"]["timing_wall"],
        "errors": dict(error_counter),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

