"""Интерпретация запросов без загрузки спутниковых снимков.

Реальные компоненты системы:
* ``POST /analysis-types/detect`` — выбор сценария по правилам;
* ``glist.agents.researcher.researcher_node`` — извлечение территории и периода
  (LLM + эвристики), вызов в процессе без растрового анализа;
* ``POST /territories/resolve`` — геокодирование территории (LLM + Nominatim),
  вызывается для подвыборки и всех некорректных запросов (дорогой вызов).

При исчерпании времени фаза помечается skipped и не подменяется результатами.

Запуск:
    uv run --project backend python evaluation/experiment_v2/run_interpretation.py --minutes 14
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE / "test_cases_v2.json"
RAW_FILE = HERE / "interpretation_raw.jsonl"
BASE_URL = "http://127.0.0.1:8000/api/v1"
SCENARIOS = ("vegetation_change", "built_up_change", "flood_extent")


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Runner:
    def __init__(self, minutes: float, concurrency: int) -> None:
        self.deadline = time.monotonic() + minutes * 60
        self.concurrency = concurrency
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=200.0, write=60.0, pool=30.0),
            limits=httpx.Limits(max_connections=concurrency + 2),
            trust_env=False,
        )
        self.sem = asyncio.Semaphore(concurrency)
        self.llm_sem = asyncio.Semaphore(concurrency)

    async def close(self) -> None:
        await self.http.aclose()

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    async def post(self, path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            response = await self.http.post(f"{BASE_URL}{path}", json=payload, timeout=timeout)
            elapsed = time.perf_counter() - started
            try:
                body: Any = response.json()
            except ValueError:
                body = {"raw": response.text[:400]}
            return {"http_status": response.status_code, "elapsed_s": round(elapsed, 3), "body": body, "error": None}
        except Exception as exc:  # noqa: BLE001
            return {
                "http_status": None,
                "elapsed_s": round(time.perf_counter() - started, 3),
                "body": None,
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def detect(self, case: dict[str, Any], record: dict[str, Any]) -> None:
        if self.expired():
            record["detect"] = {"skipped": True, "reason": "deadline"}
            return
        async with self.sem:
            out = await self.post("/analysis-types/detect", {"text": case["query"]}, 60.0)
        body = out["body"] if isinstance(out["body"], dict) else {}
        record["detect"] = {
            "http_status": out["http_status"],
            "elapsed_s": out["elapsed_s"],
            "analysisType": body.get("analysisType"),
            "confidence": body.get("confidence"),
            "ambiguous": body.get("ambiguous"),
            "matched": body.get("matched"),
            "candidates": body.get("candidates"),
            "error": out["error"],
        }

    async def researcher(self, case: dict[str, Any], record: dict[str, Any], node: Any) -> None:
        if self.expired():
            record["researcher"] = {"skipped": True, "reason": "deadline"}
            return
        async with self.llm_sem:
            started = time.perf_counter()
            try:
                out = await node({"query_text": case["query"], "context": {}})
            except Exception as exc:  # noqa: BLE001
                record["researcher"] = {
                    "error": f"{type(exc).__name__}: {exc}",
                    "elapsed_s": round(time.perf_counter() - started, 3),
                }
                return
            context = out.get("context") or {}
            record["researcher"] = {
                "elapsed_s": round(time.perf_counter() - started, 3),
                "period": context.get("period"),
                "territories": context.get("territories"),
                "error": None,
            }

    async def resolve(self, case: dict[str, Any], record: dict[str, Any]) -> None:
        if self.expired():
            record["resolve"] = {"skipped": True, "reason": "deadline"}
            return
        async with self.sem:
            out = await self.post("/territories/resolve", {"text": case["query"]}, 200.0)
        body = out["body"] if isinstance(out["body"], dict) else {}
        selected = body.get("selected") if isinstance(body.get("selected"), dict) else {}
        record["resolve"] = {
            "http_status": out["http_status"],
            "elapsed_s": out["elapsed_s"],
            "status": body.get("status"),
            "reason": body.get("reason"),
            "selected": {
                "name": selected.get("name"),
                "displayName": selected.get("displayName"),
                "type": selected.get("type"),
                "parent": selected.get("parent"),
                "addresstype": selected.get("addresstype"),
                "bbox": selected.get("bbox"),
                "geometry_present": isinstance(selected.get("geometry"), dict),
            },
            "candidates_count": len(body.get("candidates") or []),
            "error": out["error"],
        }



async def main_async(args: argparse.Namespace) -> int:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = [case for case in data["cases"] if case["kind"] in ("interpretation", "invalid")]
    runner = Runner(args.minutes, args.concurrency)
    records: dict[str, dict[str, Any]] = {
        case["id"]: {
            "case_id": case["id"],
            "kind": case["kind"],
            "scenario": case.get("scenario"),
            "query": case["query"],
            "started_at": _now(),
        }
        for case in cases
    }
    try:
        health = await runner.http.get(f"{BASE_URL}/health", timeout=30.0)
        print("health", health.status_code, flush=True)

        await asyncio.gather(*[runner.detect(case, records[case["id"]]) for case in cases])
        print("phase detect done", flush=True)

        from glist.agents.researcher import researcher_node

        valid = [case for case in cases if case["kind"] == "interpretation"]
        await asyncio.gather(*[runner.researcher(case, records[case["id"]], researcher_node) for case in valid])
        print("phase researcher done", flush=True)

        sampled: list[dict[str, Any]] = []
        for scenario in SCENARIOS:
            group = [case for case in valid if case["scenario"] == scenario]
            step = max(1, len(group) // max(1, args.sample))
            sampled.extend(group[::step][: args.sample])
        invalid = [case for case in cases if case["kind"] == "invalid"]
        resolve_cases = sampled + invalid
        print(f"phase resolve: {len(resolve_cases)} cases", flush=True)
        await asyncio.gather(*[runner.resolve(case, records[case["id"]]) for case in resolve_cases])
        print("phase resolve done", flush=True)
    finally:
        await runner.close()

    with RAW_FILE.open("w", encoding="utf-8") as handle:
        for case in cases:
            record = records[case["id"]]
            record["finished_at"] = _now()
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print("written", RAW_FILE.name, flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="GlISt interpretation experiment")
    parser.add_argument("--minutes", type=float, default=14.0)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument(
        "--sample",
        type=int,
        default=6,
        help="сколько валидных кейсов на сценарий проверять через /territories/resolve",
    )
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
