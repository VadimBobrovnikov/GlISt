"""Сквозные анализы 30 кейсов через API с forceRecompute=true.

Переиспользует проверенный раннер ``evaluation/run_evaluation.py`` (клиентский
путь detect → resolve → POST /queries → опрос → /result → /zones), но:
* читает выборку ``test_cases_v2.json`` (только кейсы kind=e2e);
* передаёт ``forceRecompute=true`` в POST /queries;
* пишет результаты в ``e2e_raw.jsonl`` этого каталога;
* запрашивает у /zones только метаданные (limit=1), чтобы не тратить время;
* считает ``отменён`` терминальным статусом;
* не запускает новые кейсы после дедлайна и отменяет выполняющийся.

Запуск:
    uv run --project backend python evaluation/experiment_v2/run_e2e.py --minutes 55
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE.parent / "run_evaluation.py"

spec = importlib.util.spec_from_file_location("glist_eval_runner", MODULE_PATH)
if spec is None or spec.loader is None:  # pragma: no cover — защита от переезда файла
    raise RuntimeError("run_evaluation.py not found")
rev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rev)

rev.CASES_FILE = HERE / "test_cases_v2.json"
rev.RAW_FILE = HERE / "e2e_raw.jsonl"
rev.PROGRESS_FILE = HERE / "e2e_progress.md"
rev.ZONES_DIR = HERE / "zones"
rev.TERMINAL_STATUSES = (*rev.TERMINAL_STATUSES, "отменён")

DEADLINE = time.monotonic()
_CANCELLED: list[str] = []


def _selected_cases(_args: argparse.Namespace) -> list[dict[str, Any]]:
    data = json.loads(rev.CASES_FILE.read_text(encoding="utf-8"))
    cases = [case for case in data["cases"] if case["kind"] == "e2e"]
    order = {"small": 0, "medium": 1, "large": 2}
    cases.sort(key=lambda case: order.get(str(case.get("size_class")), 3))
    return cases


rev._select_cases = _selected_cases

_original_request = rev.Runner._request


async def _request_with_force(
    self: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> Any:
    if method == "POST" and path == "/queries" and isinstance(payload, dict):
        payload = {**payload, "forceRecompute": True}
    if method == "GET" and path.startswith("/runs/") and "/zones" in path:
        path = path.replace("limit=5000", "limit=1")
    return await _original_request(self, method, path, payload, timeout=timeout)


rev.Runner._request = _request_with_force

_original_run_case = rev.Runner._run_case


async def _run_case_with_deadline(self: Any, case: dict[str, Any], previous_attempts: int) -> None:
    if time.monotonic() >= DEADLINE:
        print(f"{case['id']} skipped_deadline", flush=True)
        return
    started = time.monotonic()
    await _original_run_case(self, case, previous_attempts)
    print(f"{case['id']} finished_in={round(time.monotonic() - started, 1)}s", flush=True)


rev.Runner._run_case = _run_case_with_deadline


async def _cancel_running(cases: list[dict[str, Any]]) -> None:
    """Отменяет незавершённые запуски после дедлайна (серверная отмена)."""
    import httpx

    records: dict[str, dict[str, Any]] = {}
    if rev.RAW_FILE.exists():
        for line in rev.RAW_FILE.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            records[str(record.get("case_id"))] = record
    async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
        for case in cases:
            record = records.get(case["id"])
            run_id = str((record or {}).get("run_id") or "")
            if not run_id or (record or {}).get("terminal") is True:
                continue
            try:
                await client.post(f"http://127.0.0.1:8000/api/v1/runs/{run_id}/cancel")
                print(f"{case['id']} cancel_requested", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"{case['id']} cancel_failed {type(exc).__name__}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="GlISt e2e experiment")
    parser.add_argument("--minutes", type=float, default=55.0)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--case-timeout", type=float, default=1500.0)
    parser.add_argument("--poll-interval", type=float, default=5.0)
    args = parser.parse_args()

    global DEADLINE
    DEADLINE = time.monotonic() + args.minutes * 60
    namespace = argparse.Namespace(
        all=True,
        pilot=False,
        ids="",
        exclude_ids="",
        scenario="",
        limit=0,
        concurrency=args.concurrency,
        max_attempts=1,
        case_timeout=args.case_timeout,
        poll_interval=args.poll_interval,
        http_timeout=300.0,
        resolve_timeout=300.0,
        base_url="http://127.0.0.1:8000/api/v1",
        rerun=False,
    )
    cases = _selected_cases(namespace)
    print(f"e2e: cases={len(cases)} deadline_minutes={args.minutes}", flush=True)
    code = asyncio.run(rev._main_async(namespace))
    if time.monotonic() >= DEADLINE:
        asyncio.run(_cancel_running(cases))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
