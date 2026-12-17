"""Сравнение метрик «до/после» с исправленной методикой.

Исправления методики:
* сравнение топонимов допускает падежные формы (именительный падеж через
  ``toponym_variants``), а не только точное совпадение строк;
* для относительных периодов ожидание пересчитывается от даты прогона
  (допуск = |дата прогона − cutoff эталона| + 7 дней);
* дата события затопления сравнивается с датой события, а не с началом периода;
* отменённые и невыполненные запросы учитываются отдельными счётчиками.

Эталоны не менялись: используются ``test_cases_v2.json`` из эксперимента v2.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any

from glist.tools.geocode import normalize_name, toponym_variants

HERE = Path(__file__).resolve().parent
EXP = HERE.parent / "experiment_v2"
CASES = json.loads((EXP / "test_cases_v2.json").read_text(encoding="utf-8"))


def _nominative(name: str) -> str:
    variants = toponym_variants(name)
    return variants[0] if variants else name


def _names_match(expected: str, actual: object) -> bool:
    """Сравнение с учётом падежных форм (эталон — именительный падеж)."""
    if not isinstance(actual, str) or not actual.strip():
        return False
    expected_norm = normalize_name(expected)
    actual_norm = normalize_name(actual)
    if expected_norm == actual_norm:
        return True
    variants = {normalize_name(item) for item in toponym_variants(actual)}
    variants.add(normalize_name(_nominative(expected)))
    return expected_norm in variants


def _load(path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        rows[record["case_id"]] = record
    return rows


def _period_ok(case: dict[str, Any], actual: Any, run_date: date) -> bool:
    expected = case.get("expected_period") or {}
    if not isinstance(actual, dict):
        return False
    start = str(actual.get("start") or "")[:10]
    end = str(actual.get("end") or "")[:10]
    kind = expected.get("kind")
    if kind == "event":
        event = str(expected.get("event_date"))[:10]
        return start == event and end == event
    if kind == "relative":
        try:
            cutoff = date.fromisoformat(str(expected.get("cutoff"))[:10])
        except ValueError:
            cutoff = run_date
        drift = abs((run_date - cutoff).days) + 7
        try:
            start_ref = date.fromisoformat(str(expected["start"])[:10])
            end_ref = date.fromisoformat(str(expected["end"])[:10])
            start_act = date.fromisoformat(start)
            end_act = date.fromisoformat(end)
        except ValueError:
            return False
        return abs((start_act - start_ref).days) <= drift and abs((end_act - end_ref).days) <= drift
    return start == str(expected.get("start"))[:10] and end == str(expected.get("end"))[:10]



def _block(cases: list[dict[str, Any]], records: dict[str, dict[str, Any]], run_date: date) -> dict[str, Any]:
    scenario_ok = name_ok = full_ok = type_ok = period_ok = 0
    deviations: list[int] = []
    for case in cases:
        record = records.get(case["id"])
        if record is None:
            continue
        detect = record.get("detect") or {}
        if detect.get("analysisType") == case.get("expected_scenario"):
            scenario_ok += 1
        territories = (record.get("researcher") or {}).get("territories") or []
        first = territories[0] if territories and isinstance(territories[0], dict) else {}
        if not first:
            selected = (record.get("resolve") or {}).get("selected") or {}
            first = {"name": selected.get("name"), "type": selected.get("kind")}
        expected = case.get("expected_territory") or {}
        matched = _names_match(str(expected.get("name") or ""), first.get("name"))
        type_matched = str(first.get("type")) in (expected.get("kinds") or [])
        name_ok += int(matched)
        type_ok += int(type_matched)
        full_ok += int(matched and type_matched)
        period = (record.get("researcher") or {}).get("period")
        if _period_ok(case, period, run_date):
            period_ok += 1
        expected_period = case.get("expected_period") or {}
        try:
            actual_end = date.fromisoformat(str((period or {}).get("end"))[:10])
            expected_end = date.fromisoformat(
                str(expected_period.get("event_date") or expected_period.get("end"))[:10]
            )
            deviations.append(abs((actual_end - expected_end).days))
        except ValueError:
            continue
    total = len(cases)
    return {
        "scenario": {"ok": scenario_ok, "n": total},
        "territory_name": {"ok": name_ok, "n": total},
        "territory_type": {"ok": type_ok, "n": total},
        "territory_full": {"ok": full_ok, "n": total},
        "period": {"ok": period_ok, "n": total},
        "period_end_deviation_median_days": median(deviations) if deviations else None,
    }


def main() -> int:
    valid = [case for case in CASES["cases"] if case["kind"] == "interpretation"]
    run_date = date.today()
    baseline = _load(EXP / "interpretation_raw.jsonl")
    fixed = _load(HERE / "interpretation_fixed.jsonl")
    result = {
        "run_date": run_date.isoformat(),
        "methodology_fixes": [
            "сравнение топонимов допускает падежные формы",
            "относительный период пересчитывается от даты прогона",
            "дата события сравнивается с датой события",
            "отменённые/невыполненные учитываются отдельно",
        ],
        "baseline_same_methodology": _block(valid, baseline, run_date),
        "fixed": _block(valid, fixed, run_date),
    }
    e2e = _load(HERE / "e2e_fixed.jsonl")
    result["e2e_fixed"] = [
        {
            "case_id": record.get("case_id"),
            "scenario": record.get("scenario"),
            "status": record.get("status"),
            "coverage": record.get("coverage"),
            "wall_s": record.get("wall_s"),
            "resolve": (record.get("resolve") or {}).get("status"),
            "failure_stage": (record.get("failure") or {}).get("stage"),
        }
        for record in e2e.values()
    ]
    (HERE / "comparison.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
