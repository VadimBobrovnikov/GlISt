"""Повтор фазы Researcher (LLM) для 60 кейсов интерпретации после снятия нагрузки.

Обновляет в interpretation_raw.jsonl только поле ``researcher`` и фиксирует,
сработал ли LLM или эвристики. Запуск:
    uv run --project backend python evaluation/experiment_v2/run_researcher_retry.py --minutes 7
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE / "test_cases_v2.json"
RAW_FILE = HERE / "interpretation_raw.jsonl"


async def main_async(minutes: float, concurrency: int) -> int:
    import glist.agents.researcher as researcher
    from glist.agents.researcher import researcher_node

    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = [case for case in data["cases"] if case["kind"] == "interpretation"]
    records: dict[str, dict[str, Any]] = {}
    for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        records[record["case_id"]] = record

    deadline = time.monotonic() + minutes * 60
    sem = asyncio.Semaphore(concurrency)
    original = researcher._generate_traced

    async def run_case(case: dict[str, Any]) -> None:
        if time.monotonic() >= deadline:
            return
        state: dict[str, Any] = {"llm": {"ok": False, "error": None}}

        async def traced(*args: Any, **kwargs: Any) -> Any:
            try:
                result = await original(*args, **kwargs)
                state["llm"] = {"ok": True, "error": None}
                return result
            except Exception as exc:  # noqa: BLE001
                state["llm"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
                raise

        researcher._generate_traced = traced
        async with sem:
            started = time.perf_counter()
            try:
                out = await researcher_node({"query_text": case["query"], "context": {}})
            except Exception as exc:  # noqa: BLE001
                out = {"context": {}}
                state["llm"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
            elapsed = round(time.perf_counter() - started, 3)
        context = out.get("context") or {}
        records[case["id"]]["researcher"] = {
            "elapsed_s": elapsed,
            "period": context.get("period"),
            "territories": context.get("territories"),
            "llm_ok": state["llm"]["ok"],
            "llm_error": state["llm"]["error"],
            "error": None,
        }
        print(case["id"], "llm_ok=" + str(state["llm"]["ok"]), elapsed, flush=True)

    await asyncio.gather(*[run_case(case) for case in cases])

    researcher._generate_traced = original
    with RAW_FILE.open("w", encoding="utf-8") as handle:
        for record in records.values():
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    ok = sum(1 for record in records.values() if (record.get("researcher") or {}).get("llm_ok") is True)
    print("updated researcher records, llm_ok=", ok, "of", len(records), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=7.0)
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()
    return asyncio.run(main_async(args.minutes, args.concurrency))


if __name__ == "__main__":
    raise SystemExit(main())
