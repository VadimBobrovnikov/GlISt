"""Контрольные замеры этапов Validator через API (исправление зависания).

Запускает пользовательские запросы, ждёт терминальный статус и печатает
компактную сводку: общее время, реальные этапы из ``GET /runs/{id}``
(включая длительность Validator) и число вызовов Analyst.

Запуск:
    uv run --project backend python evaluation/validator_check.py --only moscow
    uv run --project backend python evaluation/validator_check.py
"""

from __future__ import annotations

import argparse
import json
import os
import time
from typing import Any

import httpx

BASE = os.environ.get("EVAL_API_BASE", "http://localhost:8000/api/v1")
TERMINAL = ("завершён", "не прошёл проверку", "ошибка", "данные недоступны")

CASES: list[dict[str, Any]] = [
    {
        "name": "moscow",
        "text": "Как изменилась площадь зелёных зон Москвы за 5 лет?",
        "analysisType": "vegetation_change",
    },
    {
        "name": "park-loop",
        "text": (
            "Как изменилась зеленая зона парка Маяковского в Екатеринбурге "
            "с 2019-06-01 по 2023-08-31"
        ),
        "analysisType": "vegetation_change",
        "territory": "парк Маяковского, Екатеринбург",
    },
    {
        "name": "park-loop-text",
        "text": (
            "Как изменилась зеленая зона парка Маяковского в Екатеринбурге "
            "с 2019-06-01 по 2023-08-31"
        ),
        "analysisType": "vegetation_change",
    },
    {
        "name": "kazan",
        "text": "Оцени изменение растительности в Казани с 2020-06-01 по 2023-08-31",
        "analysisType": "vegetation_change",
    },
    {
        "name": "built-up",
        "text": "Покажи изменение застройки в Туле с 2019-06-01 по 2023-08-31",
        "analysisType": "built_up_change",
    },
    {
        "name": "flood",
        "text": "Оцени зоны затопления в Уссурийске 12 августа 2023 года",
        "analysisType": "flood_extent",
    },
]


def _resolve(client: httpx.Client, text: str) -> dict[str, Any] | None:
    body = client.post(f"{BASE}/territories/resolve", json={"text": text}, timeout=240.0).json()
    selected = body.get("selected") if isinstance(body.get("selected"), dict) else None
    if not selected or not selected.get("geometry"):
        return None
    return {
        "name": selected.get("name"),
        "displayName": selected.get("displayName"),
        "type": selected.get("type"),
        "parent": selected.get("parent"),
        "bbox": selected.get("bbox"),
        "geometry": selected.get("geometry"),
    }


def _run_case(client: httpx.Client, case: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    territory = None
    if case.get("territory"):
        territory = _resolve(client, str(case["territory"]))
    payload: dict[str, Any] = {"text": case["text"], "analysisType": case["analysisType"]}
    if territory is not None:
        payload["territory"] = territory
    created = client.post(f"{BASE}/queries", json=payload, timeout=120.0)
    if created.status_code >= 400:
        return {"name": case["name"], "create": created.status_code, "error": created.text[:300]}
    run_id = created.json()["run"]["id"]
    started = time.perf_counter()
    stages: list[dict[str, Any]] = []
    status = ""
    while time.perf_counter() - started < timeout_s:
        time.sleep(5)
        data = client.get(f"{BASE}/runs/{run_id}", timeout=60.0).json()
        status = str(data.get("status") or "")
        stages = data.get("stages") or []
        if status in TERMINAL:
            break
    total_s = round(time.perf_counter() - started, 1)
    timings: dict[str, Any] = {}
    calls: dict[str, Any] = {}
    for stage in stages:
        agent = str(stage.get("agent") or "")
        ms = (stage.get("details") or {}).get("durationMs")
        if agent and ms is not None:
            timings[agent] = round(float(timings.get(agent, 0.0)) + float(ms), 1)
            calls[agent] = int(calls.get(agent, 0)) + 1
    diagnostics: dict[str, Any] = {}
    if status in ("завершён", "не прошёл проверку"):
        result = client.get(f"{BASE}/runs/{run_id}/result", timeout=120.0)
        if result.status_code == 200:
            diagnostics = (result.json().get("diagnostics") or {})
    return {
        "name": case["name"],
        "run_id": run_id,
        "status": status,
        "total_s": total_s,
        "stages": [
            {
                "agent": stage.get("agent"),
                "status": stage.get("status"),
                "ms": (stage.get("details") or {}).get("durationMs"),
            }
            for stage in stages
        ],
        "timings_ms": timings,
        "calls": calls,
        "diagnostics_timings_ms": diagnostics.get("agentTimingsMs") or {},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Контрольные замеры этапов Validator")
    parser.add_argument("--only", type=str, default="", help="имена кейсов через запятую")
    parser.add_argument("--timeout", type=float, default=1200.0)
    args = parser.parse_args()
    wanted = {item.strip() for item in args.only.split(",") if item.strip()}
    cases = [case for case in CASES if not wanted or case["name"] in wanted]
    with httpx.Client(
        timeout=httpx.Timeout(120.0, connect=15.0), trust_env=False
    ) as client:
        for case in cases:
            summary = _run_case(client, case, args.timeout)
            print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
