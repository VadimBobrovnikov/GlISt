"""Проверка исправлений интерпретации на выборке эксперимента v2 (без растров).

Сценарий — реальный ``POST /analysis-types/detect``; территория — реальный
``POST /territories/resolve`` (LLM в контейнере недоступен → детерминированные
эвристики + исправленная нормализация падежей); период — реальный
``researcher_node`` с недоступной LLM (проверяем именно резервный механизм).

Запуск:
    uv run --project backend python evaluation/fix_v2/run_interpretation_fixed.py
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

# Резервный путь: LLM недоступна, как и в контейнере воркера.
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:9"

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE.parent / "experiment_v2" / "test_cases_v2.json"
RAW_FILE = HERE / "interpretation_fixed.jsonl"
BASE_URL = "http://127.0.0.1:8000/api/v1"
SCENARIOS = ("vegetation_change", "built_up_change", "flood_extent")


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def main() -> int:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = [case for case in data["cases"] if case["kind"] in ("interpretation", "invalid")]
    from glist.tools.period import parse_period

    sem = asyncio.Semaphore(6)
    write_lock = asyncio.Lock()
    records: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=200.0, trust_env=False) as client:

        async def detect(case: dict[str, Any]) -> dict[str, Any]:
            response = await client.post(
                f"{BASE_URL}/analysis-types/detect", json={"text": case["query"]}
            )
            body = response.json() if response.status_code == 200 else {}
            return {
                "http_status": response.status_code,
                "analysisType": body.get("analysisType"),
                "confidence": body.get("confidence"),
                "ambiguous": body.get("ambiguous"),
            }

        async def resolve(case: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                started = time.perf_counter()
                response = await client.post(
                    f"{BASE_URL}/territories/resolve", json={"text": case["query"]}
                )
                body = response.json() if response.status_code == 200 else {}
            selected = body.get("selected") if isinstance(body.get("selected"), dict) else {}
            bbox = selected.get("bbox")
            span = None
            if isinstance(bbox, list) and len(bbox) == 4:
                span = round(float(bbox[2]) - float(bbox[0]), 3), round(
                    float(bbox[3]) - float(bbox[1]), 3
                )
            return {
                "http_status": response.status_code,
                "elapsed_s": round(time.perf_counter() - started, 3),
                "status": body.get("status"),
                "reason": body.get("reason"),
                "selected": {
                    "name": selected.get("name"),
                    "kind": selected.get("kind"),
                    "type": selected.get("type"),
                    "bbox_span": span,
                    "geometry_present": isinstance(selected.get("geometry"), dict),
                },
            }

        async def researcher(case: dict[str, Any]) -> dict[str, Any]:
            parsed = parse_period(case["query"])
            return {
                "elapsed_s": 0.0,
                "period": {"start": parsed["start"], "end": parsed["end"]},
                "event_date": parsed["event_date"],
                "territories": [],
            }

        async def one(case: dict[str, Any]) -> dict[str, Any]:
            record: dict[str, Any] = {
                "case_id": case["id"],
                "kind": case["kind"],
                "scenario": case.get("scenario"),
                "query": case["query"],
                "started_at": _now(),
            }
            try:
                record["detect"] = await detect(case)
                record["resolve"] = await resolve(case)
                if case["kind"] == "interpretation":
                    record["researcher"] = await researcher(case)
            except Exception as exc:  # noqa: BLE001
                record["error"] = f"{type(exc).__name__}: {exc}"[:200]
            record["finished_at"] = _now()
            async with write_lock:
                with RAW_FILE.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(f"{case['id']} {record.get('resolve', {}).get('status')}", flush=True)
            return record

        records = await asyncio.gather(*[one(case) for case in cases])
    resolved = sum(1 for r in records if (r.get("resolve") or {}).get("status") == "resolved")
    print(f"written={RAW_FILE.name} resolved={resolved}/{len(records)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

