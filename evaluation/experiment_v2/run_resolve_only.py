"""Добор /territories/resolve для 10 некорректных запросов (если фаза не успела).

Обновляет записи interpretation_raw.jsonl полем ``resolve`` без изменения
остальных данных. Запуск:
    uv run --project backend python evaluation/experiment_v2/run_resolve_only.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE / "test_cases_v2.json"
RAW_FILE = HERE / "interpretation_raw.jsonl"
BASE_URL = "http://127.0.0.1:8000/api/v1"


async def main() -> int:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    invalid = [case for case in data["cases"] if case["kind"] == "invalid"]
    records: list[dict[str, Any]] = []
    if RAW_FILE.exists():
        for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    by_id = {record["case_id"]: record for record in records}

    async with httpx.AsyncClient(timeout=200.0, trust_env=False) as client:
        sem = asyncio.Semaphore(3)

        async def resolve(case: dict[str, Any]) -> None:
            async with sem:
                try:
                    response = await client.post(f"{BASE_URL}/territories/resolve", json={"text": case["query"]})
                    body = response.json() if response.status_code == 200 else {}
                except Exception as exc:  # noqa: BLE001
                    body = {"status": None, "error": f"{type(exc).__name__}: {exc}"}
            selected = body.get("selected") if isinstance(body.get("selected"), dict) else {}
            by_id.setdefault(
                case["id"],
                {
                    "case_id": case["id"],
                    "kind": case["kind"],
                    "scenario": case.get("scenario"),
                    "query": case["query"],
                },
            )
            by_id[case["id"]]["resolve"] = {
                "http_status": response.status_code if "response" in dir() else None,
                "status": body.get("status"),
                "reason": body.get("reason"),
                "selected": {
                    "name": selected.get("name"),
                    "type": selected.get("type"),
                    "parent": selected.get("parent"),
                    "addresstype": selected.get("addresstype"),
                    "bbox": selected.get("bbox"),
                    "geometry_present": isinstance(selected.get("geometry"), dict),
                },
                "candidates_count": len(body.get("candidates") or []),
                "error": body.get("error"),
            }
            print(case["id"], body.get("status"), flush=True)

        await asyncio.gather(*[resolve(case) for case in invalid])

    with RAW_FILE.open("w", encoding="utf-8") as handle:
        for record in by_id.values():
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print("updated", RAW_FILE.name, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
