"""Три контрольных сквозных анализа (по одному на сценарий) после исправлений.

forceRecompute=true, территории — малые районы из выборки v2. Сохраняет
``e2e_fixed.jsonl``. Запуск:
    uv run --project backend python evaluation/fix_v2/run_e2e_three.py
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE.parent / "experiment_v2" / "test_cases_v2.json"
RAW_FILE = HERE / "e2e_fixed.jsonl"
BASE_URL = "http://127.0.0.1:8000/api/v1"
TERMINAL = ("завершён", "не прошёл проверку", "ошибка", "отменён")
import os

PICK = set(
    os.environ.get("FIX_E2E_IDS", "E-VEG-19,E-BLD-16,E-FLD-20").split(",")
)


async def _one(client: httpx.AsyncClient, case: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {"case_id": case["id"], "scenario": case["scenario"], "query": case["query"]}
    resolve = await client.post(f"{BASE_URL}/territories/resolve", json={"text": case["query"]})
    body = resolve.json() if resolve.status_code == 200 else {}
    selected = body.get("selected") if isinstance(body.get("selected"), dict) else {}
    record["resolve"] = {"status": body.get("status"), "name": selected.get("name"), "kind": selected.get("kind")}
    territory = None
    if isinstance(selected.get("geometry"), dict) and isinstance(selected.get("bbox"), list):
        territory = {
            "name": selected.get("name"),
            "displayName": selected.get("displayName"),
            "type": selected.get("type"),
            "parent": selected.get("parent"),
            "bbox": selected.get("bbox"),
            "geometry": selected.get("geometry"),
        }
    started = time.perf_counter()
    created = await client.post(
        f"{BASE_URL}/queries",
        json={
            "text": case["query"],
            "analysisType": case["expected_scenario"],
            "territory": territory,
            "forceRecompute": True,
        },
    )
    if created.status_code != 201:
        record.update({"status": f"HTTP {created.status_code}", "body": created.text[:300]})
        return record
    run_id = created.json()["run"]["id"]
    record["run_id"] = run_id
    status = ""
    while time.perf_counter() - started < 900:
        await asyncio.sleep(4)
        detail = await client.get(f"{BASE_URL}/runs/{run_id}")
        if detail.status_code == 200:
            status = str(detail.json().get("status") or "")
            if status in TERMINAL:
                break
    record["status"] = status
    record["wall_s"] = round(time.perf_counter() - started, 1)
    if status in ("завершён", "не прошёл проверку"):
        result = await client.get(f"{BASE_URL}/runs/{run_id}/result")
        if result.status_code == 200:
            payload = result.json()
            diagnostics = payload.get("diagnostics") or {}
            coverage = diagnostics.get("coverage") or {}
            record["coverage"] = coverage.get("sharedValid")
            record["actual_dates"] = diagnostics.get("actualDates")
            record["failure"] = diagnostics.get("failure")
            record["aggregate"] = payload.get("aggregate")
            record["summary_head"] = str(payload.get("summaryText") or "")[:200]
    return record


async def main() -> int:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = [case for case in data["cases"] if case["id"] in PICK]
    async with httpx.AsyncClient(timeout=300.0, trust_env=False) as client:
        records = []
        for case in cases:
            record = await _one(client, case)
            records.append(record)
            print(f"{case['id']} {record.get('status')} {record.get('wall_s')}s", flush=True)
    existing: dict[str, dict[str, Any]] = {}
    if RAW_FILE.exists():
        for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            existing[record["case_id"]] = record
    for record in records:
        existing[record["case_id"]] = record
    with RAW_FILE.open("w", encoding="utf-8") as handle:
        for record in existing.values():
            record["finished_at"] = datetime.now(UTC).isoformat()
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
