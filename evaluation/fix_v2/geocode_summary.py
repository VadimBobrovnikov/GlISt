"""Краткая сводка: разрешение территорий и совпадение названий после исправлений."""

from __future__ import annotations

import json
from pathlib import Path

from glist.tools.geocode import normalize_name, toponym_variants

HERE = Path(__file__).resolve().parent
rows = [json.loads(line) for line in (HERE / "interpretation_fixed.jsonl").read_text(encoding="utf-8").splitlines()]
cases = {
    case["id"]: case
    for case in json.loads((HERE.parent / "experiment_v2" / "test_cases_v2.json").read_text(encoding="utf-8"))["cases"]
}


def name_ok(expected: str, actual: object) -> bool:
    if not isinstance(actual, str) or not actual.strip():
        return False
    if normalize_name(expected) == normalize_name(actual):
        return True
    return normalize_name(expected) in {normalize_name(item) for item in toponym_variants(actual)}


valid = [row for row in rows if row["kind"] == "interpretation"]
resolved = [row for row in valid if (row.get("resolve") or {}).get("status") == "resolved"]
matched = sum(
    1
    for row in resolved
    if name_ok(
        cases[row["case_id"]]["expected_territory"]["name"],
        (row["resolve"]["selected"] or {}).get("name"),
    )
)
invalid = [row for row in rows if row["kind"] == "invalid"]
print(
    json.dumps(
        {
            "valid": len(valid),
            "resolved": len(resolved),
            "name_ok_among_resolved": matched,
            "invalid_resolved": sum(
                1 for row in invalid if (row.get("resolve") or {}).get("status") == "resolved"
            ),
            "invalid_total": len(invalid),
        },
        ensure_ascii=False,
    ),
    flush=True,
)
