"""Запуск 100 пользовательских запросов через API GlISt.

Скрипт воспроизводит поток клиента:
1. ``POST /analysis-types/detect`` — предложение сценария по тексту;
2. ``POST /territories/resolve`` — извлечение и геокодирование территории;
3. ``POST /queries`` — создание запуска (сценарий подтверждён эталонным для
   валидных запросов; для некорректных передаётся предложенный системой);
4. опрос ``GET /runs/{id}`` до терминального статуса;
5. сохранение ``GET /runs/{id}/result`` и ``GET /runs/{id}/zones``.

Особенности:
* ограниченная параллельность (по умолчанию 2) при последовательном воркере;
* таймауты на HTTP и на весь запуск;
* возобновление по ``raw_results.jsonl`` (завершённые кейсы не повторяются);
* промежуточные параметры агентов сохраняются в result.diagnostics;
* никаких LLM-вызовов для оценки: только детерминированный Python.

Запуск:
    uv run --project backend python evaluation/run_evaluation.py --pilot
    uv run --project backend python evaluation/run_evaluation.py --all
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

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = Path(__file__).resolve().parent
CASES_FILE = EVAL_DIR / "test_cases.json"
RAW_FILE = EVAL_DIR / "raw_results.jsonl"
PILOT_RAW_FILE = EVAL_DIR / "pilot_raw_results.jsonl"
ZONES_DIR = EVAL_DIR / "zones"
PROGRESS_FILE = EVAL_DIR / "progress.md"

DEFAULT_BASE_URL = "http://localhost:8000/api/v1"
ANALYSIS_TYPES = ("vegetation_change", "built_up_change", "flood_extent")
TERMINAL_STATUSES = ("завершён", "не прошёл проверку", "ошибка")

PILOT_CASES: list[dict[str, Any]] = [
    {
        "id": "PILOT-01",
        "query": "Оцени изменение растительности в Твери с 2020-06-01 по 2023-08-31",
        "category": "valid",
        "expected_scenario": "vegetation_change",
    },
    {
        "id": "PILOT-02",
        "query": "Покажи изменение застройки в Туле с 2019-06-01 по 2023-08-31",
        "category": "valid",
        "expected_scenario": "built_up_change",
    },
    {
        "id": "PILOT-03",
        "query": "Оцени зоны затопления в Уссурийске 12 августа 2023 года",
        "category": "valid",
        "expected_scenario": "flood_extent",
    },
    {
        "id": "PILOT-04",
        "query": "Покажи изменение растительности в районе Сокол города Москвы за последние 2 года",
        "category": "valid",
        "expected_scenario": "vegetation_change",
    },
    {
        "id": "PILOT-05",
        "query": "Оцени качество воды в Волге у Казани в 2024 году",
        "category": "invalid",
        "expected_scenario": None,
    },
]


def _load_llm_config() -> dict[str, str]:
    """Читает только несекретные параметры LLM из .env (без вывода значений)."""
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, value = text.split("=", 1)
            if key.strip() in {"LLM_PROVIDER", "LLM_MODEL", "EMBEDDING_MODEL"}:
                values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("LLM_PROVIDER", "LLM_MODEL", "EMBEDDING_MODEL"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _json_default(value: object) -> str:
    return str(value)


class Runner:
    """Оркестратор HTTP-сценариев и записи результатов."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.base_url = args.base_url.rstrip("/")
        self.raw_file = PILOT_RAW_FILE if args.pilot else RAW_FILE
        self.zones_dir = ZONES_DIR
        self.semaphore = asyncio.Semaphore(max(1, args.concurrency))
        self.write_lock = asyncio.Lock()
        self.llm_config = _load_llm_config()
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=args.http_timeout, write=60.0, pool=30.0),
            limits=httpx.Limits(max_connections=args.concurrency + 2),
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def health(self) -> dict[str, Any]:
        response = await self.client.get(f"{self.base_url}/health", timeout=30.0)
        response.raise_for_status()
        return response.json()

    async def capabilities(self) -> dict[str, Any]:
        response = await self.client.get(f"{self.base_url}/capabilities", timeout=30.0)
        response.raise_for_status()
        return response.json()

    def load_done(self) -> dict[str, int]:
        """Возвращает case_id -> номер последней завершённой попытки."""
        done: dict[str, int] = {}
        if not self.raw_file.exists() or self.args.rerun:
            return done
        for line in self.raw_file.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            case_id = str(record.get("case_id") or "")
            if record.get("terminal") is True and case_id:
                done[case_id] = max(done.get(case_id, 0), int(record.get("attempt", 1)))
        return done

    def load_attempts(self) -> dict[str, int]:
        attempts: dict[str, int] = {}
        if not self.raw_file.exists() or self.args.rerun:
            return attempts
        for line in self.raw_file.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            case_id = str(record.get("case_id") or "")
            if case_id:
                attempts[case_id] = max(attempts.get(case_id, 0), int(record.get("attempt", 1)))
        return attempts

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 60.0,
    ) -> tuple[int | None, Any, float, str | None]:
        started = time.perf_counter()
        try:
            response = await self.client.request(
                method,
                f"{self.base_url}{path}",
                json=payload,
                timeout=timeout,
            )
            elapsed = time.perf_counter() - started
            try:
                body: Any = response.json()
            except ValueError:
                body = response.text[:2000]
            return response.status_code, body, elapsed, None
        except Exception as exc:  # noqa: BLE001 — сетевой сбой фиксируется в записи
            elapsed = time.perf_counter() - started
            return None, None, elapsed, f"{type(exc).__name__}: {exc}"

    async def run(self, cases: list[dict[str, Any]]) -> None:
        self.zones_dir.mkdir(parents=True, exist_ok=True)
        done = self.load_done()
        attempts = self.load_attempts()
        pending = [case for case in cases if case["id"] not in done]
        print(
            f"start: total={len(cases)} done={len(done)} pending={len(pending)} "
            f"concurrency={self.args.concurrency}",
            flush=True,
        )
        if not pending:
            print("nothing to do", flush=True)
            return
        tasks = [self._run_case(case, attempts.get(case["id"], 0)) for case in pending]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failed = [item for item in results if isinstance(item, Exception)]
        for item in failed:
            print(f"worker-exception: {type(item).__name__}: {item}", flush=True)

    async def _run_case(self, case: dict[str, Any], previous_attempts: int) -> None:
        async with self.semaphore:
            for attempt in range(previous_attempts + 1, self.args.max_attempts + 1):
                record = await self._attempt(case, attempt)
                await self._write(record)
                if record.get("terminal"):
                    return
                if attempt < self.args.max_attempts:
                    await asyncio.sleep(min(30, 5 * attempt))

    async def _attempt(self, case: dict[str, Any], attempt: int) -> dict[str, Any]:
        started = time.perf_counter()
        record: dict[str, Any] = {
            "case_id": case["id"],
            "attempt": attempt,
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "terminal": False,
            "transport_ok": False,
            "query": case.get("query", ""),
            "category": case.get("category"),
            "expected_scenario": case.get("expected_scenario"),
            "errors": [],
            "llm": self.llm_config,
        }
        status, body, elapsed, error = await self._request(
            "POST", "/analysis-types/detect", {"text": record["query"]}, timeout=45.0
        )
        record["detect"] = {"http_status": status, "elapsed_s": round(elapsed, 3), "result": body, "error": error}
        detected = body if isinstance(body, dict) else {}
        if error:
            record["errors"].append({"stage": "detect", "kind": "transport", "message": error})

        status, body, elapsed, error = await self._request(
            "POST", "/territories/resolve", {"text": record["query"]}, timeout=self.args.resolve_timeout
        )
        resolve_payload = body if isinstance(body, dict) else {}
        selected = resolve_payload.get("selected") if isinstance(resolve_payload.get("selected"), dict) else {}
        record["resolve"] = {
            "http_status": status,
            "elapsed_s": round(elapsed, 3),
            "status": resolve_payload.get("status"),
            "reason": resolve_payload.get("reason"),
            "message": resolve_payload.get("message"),
            "selected": selected,
            "candidates_count": len(resolve_payload.get("candidates") or []),
            "error": error,
        }
        if error:
            record["errors"].append({"stage": "resolve", "kind": "transport", "message": error})

        expected = case.get("expected_scenario")
        if case.get("category") == "valid" and expected in ANALYSIS_TYPES:
            analysis_type = expected
        elif detected.get("analysisType") in ANALYSIS_TYPES:
            analysis_type = str(detected["analysisType"])
        else:
            analysis_type = "vegetation_change"
        record["analysis_type_submitted"] = analysis_type

        territory_payload: dict[str, Any] | None = None
        if isinstance(selected.get("geometry"), dict) and isinstance(selected.get("bbox"), list):
            territory_payload = {
                "name": selected.get("name"),
                "displayName": selected.get("displayName"),
                "type": selected.get("type"),
                "parent": selected.get("parent"),
                "bbox": selected.get("bbox"),
                "geometry": selected.get("geometry"),
            }
        record["territory_submitted"] = territory_payload is not None

        create_started = time.perf_counter()
        create_wall = datetime.now(UTC)
        status, body, elapsed, error = await self._request(
            "POST",
            "/queries",
            {"text": record["query"], "analysisType": analysis_type, "territory": territory_payload},
            timeout=90.0,
        )
        record["create"] = {"http_status": status, "elapsed_s": round(elapsed, 3), "response": body, "error": error}
        if error:
            record["errors"].append({"stage": "create", "kind": "transport", "message": error})
        if status is None:
            record["transport_ok"] = False
            record["finished_at"] = datetime.now(UTC).isoformat()
            record["timings"] = {"total_s": round(time.perf_counter() - started, 3)}
            return record

        run_id: str | None = None
        if status == 201 and isinstance(body, dict):
            run = body.get("run") if isinstance(body.get("run"), dict) else {}
            run_id = str(run.get("id") or "") or None
        if run_id is None:
            record["terminal"] = True
            record["transport_ok"] = status < 500
            record["finished_at"] = datetime.now(UTC).isoformat()
            record["timings"] = {
                "detect_s": record["detect"]["elapsed_s"],
                "resolve_s": record["resolve"]["elapsed_s"],
                "create_s": record["create"]["elapsed_s"],
                "total_s": round(time.perf_counter() - started, 3),
            }
            return record

        record["run_id"] = run_id
        status_history: list[dict[str, str]] = []
        last_status: str | None = None
        timed_out = False
        poll_started = time.perf_counter()
        while time.perf_counter() - create_started < self.args.case_timeout:
            status, body, elapsed, error = await self._request("GET", f"/runs/{run_id}", timeout=60.0)
            if error:
                record["errors"].append({"stage": "poll", "kind": "transport", "message": error})
                await asyncio.sleep(self.args.poll_interval)
                continue
            run_status = str(body.get("status") or "") if isinstance(body, dict) else ""
            if run_status != last_status:
                status_history.append({"at": datetime.now(UTC).isoformat(), "status": run_status})
                last_status = run_status
            if run_status in TERMINAL_STATUSES:
                break
            await asyncio.sleep(self.args.poll_interval)
        else:
            timed_out = True
        poll_elapsed = time.perf_counter() - poll_started

        record["poll"] = {
            "elapsed_s": round(poll_elapsed, 3),
            "status_history": status_history,
            "timed_out": timed_out,
        }
        if timed_out or last_status not in TERMINAL_STATUSES:
            record["terminal"] = False
            record["transport_ok"] = False
            record["finished_at"] = datetime.now(UTC).isoformat()
            record["timings"] = {
                "detect_s": record["detect"]["elapsed_s"],
                "resolve_s": record["resolve"]["elapsed_s"],
                "create_s": record["create"]["elapsed_s"],
                "poll_s": round(poll_elapsed, 3),
                "wall_s": round(time.perf_counter() - create_started, 3),
                "total_s": round(time.perf_counter() - started, 3),
            }
            return record

        record["terminal"] = True
        record["transport_ok"] = True
        record["run_status"] = last_status

        status, body, elapsed, error = await self._request("GET", f"/runs/{run_id}", timeout=60.0)
        run_data = body if isinstance(body, dict) else {}
        record["run"] = run_data
        if error:
            record["errors"].append({"stage": "run_detail", "kind": "transport", "message": error})

        result_payload: dict[str, Any] | None = None
        result_error: str | None = None
        if last_status in ("завершён", "не прошёл проверку"):
            status, body, elapsed, error = await self._request(
                "GET", f"/runs/{run_id}/result", timeout=120.0
            )
            if status == 200 and isinstance(body, dict):
                result_payload = body
            else:
                result_error = error or f"HTTP {status}: {str(body)[:300]}"
                record["errors"].append({"stage": "result", "kind": "http", "message": result_error})
        record["result"] = result_payload
        record["result_error"] = result_error

        zones_info: dict[str, Any] = {"path": None, "features": 0, "zonesCount": None, "error": None}
        if result_payload is not None:
            status, body, elapsed, error = await self._request(
                "GET", f"/runs/{run_id}/zones?dissolve=false&limit=5000", timeout=180.0
            )
            if status == 200 and isinstance(body, dict):
                features = body.get("features") or []
                properties = body.get("properties") if isinstance(body.get("properties"), dict) else {}
                zones_info["features"] = len(features)
                zones_info["zonesCount"] = properties.get("zonesCount")
                zones_path = self.zones_dir / f"{case['id']}_{run_id}.geojson"
                zones_path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
                zones_info["path"] = str(zones_path.relative_to(EVAL_DIR))
            else:
                zones_info["error"] = error or f"HTTP {status}: {str(body)[:300]}"
                record["errors"].append({"stage": "zones", "kind": "http", "message": zones_info["error"]})
        record["zones"] = zones_info

        started_at = _parse_dt(run_data.get("startedAt"))
        finished_at = _parse_dt(run_data.get("finishedAt"))
        worker_s = (
            (finished_at - started_at).total_seconds()
            if started_at is not None and finished_at is not None
            else None
        )
        queue_s = (
            (started_at - create_wall).total_seconds()
            if started_at is not None
            else None
        )
        record["timings"] = {
            "detect_s": record["detect"]["elapsed_s"],
            "resolve_s": record["resolve"]["elapsed_s"],
            "create_s": record["create"]["elapsed_s"],
            "poll_s": round(poll_elapsed, 3),
            "wall_s": round(time.perf_counter() - create_started, 3),
            "worker_s": round(worker_s, 3) if worker_s is not None else None,
            "queue_s": round(queue_s, 3) if queue_s is not None else None,
            "total_s": round(time.perf_counter() - started, 3),
        }
        provider = self.llm_config.get("LLM_PROVIDER", "")
        record["cost"] = {
            "currency": "RUB",
            "amount": 0.0 if provider == "ollama" else None,
            "note": (
                "локальный Ollama: платных вызовов нет"
                if provider == "ollama"
                else "стоимость внешнего LLM-провайдера не задана в конфигурации эксперимента"
            ),
        }
        record["tokens"] = {
            "available": False,
            "prompt": None,
            "completion": None,
            "reason": "API GlISt не отдаёт usage LLM; в эксперименте LangFuse не развёрнут",
        }
        record["finished_at"] = datetime.now(UTC).isoformat()
        return record

    async def _write(self, record: dict[str, Any]) -> None:
        async with self.write_lock:
            line = json.dumps(record, ensure_ascii=False, default=_json_default)
            with self.raw_file.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            print(
                f"{record['case_id']}#{record['attempt']} "
                f"detect={((record.get('detect') or {}).get('result') or {}).get('analysisType')} "
                f"resolve={((record.get('resolve') or {}).get('status'))} "
                f"type={record.get('analysis_type_submitted')} "
                f"run={record.get('run_status')} "
                f"wall={((record.get('timings') or {}).get('wall_s'))}s "
                f"terminal={record.get('terminal')}",
                flush=True,
            )
            self._write_progress(record)

    def _write_progress(self, record: dict[str, Any]) -> None:
        lines = [
            "# Progress — GlISt evaluation",
            "",
            f"Updated: {datetime.now(UTC).isoformat()}",
            f"Raw file: `{self.raw_file.name}`",
            "",
            "## Последний кейс",
            "",
            f"- case: {record.get('case_id')} (attempt {record.get('attempt')})",
            f"- run_status: {record.get('run_status')}",
            f"- terminal: {record.get('terminal')}",
            f"- wall_s: {(record.get('timings') or {}).get('wall_s')}",
            "",
            "## Восстановление",
            "",
            "```powershell",
            "uv run --project backend python evaluation/run_evaluation.py --all",
            "uv run --project backend python evaluation/compute_metrics.py",
            "```",
        ]
        PROGRESS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def _excluded_ids(args: argparse.Namespace) -> set[str]:
    """Кейсы, которые нельзя прогонять повторно (серверный цикл без терминального статуса)."""
    return {item.strip() for item in getattr(args, "exclude_ids", "").split(",") if item.strip()}


def _select_cases(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.pilot:
        return PILOT_CASES[: args.limit or len(PILOT_CASES)]
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = list(data["cases"])
    excluded = _excluded_ids(args)
    if excluded:
        cases = [case for case in cases if case["id"] not in excluded]
    if args.ids:
        wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
        cases = [case for case in cases if case["id"] in wanted]
    if args.scenario:
        cases = [case for case in cases if case["scenario"] == args.scenario]
    if args.limit:
        cases = cases[: args.limit]
    return cases


def _pilot_summary(raw_file: Path) -> dict[str, Any]:
    latest: dict[str, dict[str, Any]] = {}
    if raw_file.exists():
        for line in raw_file.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            latest[record["case_id"]] = record
    walls = [
        float(record["timings"]["wall_s"])
        for record in latest.values()
        if isinstance(record.get("timings"), dict) and record["timings"].get("wall_s") is not None
    ]
    statuses: dict[str, int] = {}
    for record in latest.values():
        key = str(record.get("run_status") or record.get("create", {}).get("http_status"))
        statuses[key] = statuses.get(key, 0) + 1
    return {
        "cases": len(latest),
        "statuses": statuses,
        "wall_total_s": round(sum(walls), 1),
        "wall_mean_s": round(sum(walls) / len(walls), 1) if walls else None,
        "wall_max_s": round(max(walls), 1) if walls else None,
        "evaluation_dir_bytes": _dir_size(EVAL_DIR),
        "raw_file_bytes": raw_file.stat().st_size if raw_file.exists() else 0,
    }


async def _main_async(args: argparse.Namespace) -> int:
    cases = _select_cases(args)
    if not cases:
        print("no cases selected", flush=True)
        return 2
    runner = Runner(args)
    try:
        health = await runner.health()
        capabilities = await runner.capabilities()
        enabled = {
            item.get("analysisType"): item.get("enabled")
            for item in capabilities.get("analysisTypes", [])
            if isinstance(item, dict)
        }
        print(
            f"health={health.get('status')} llm={runner.llm_config} "
            f"enabled={enabled} cases={len(cases)}",
            flush=True,
        )
        await runner.run(cases)
    finally:
        await runner.close()
    if args.pilot:
        summary = _pilot_summary(PILOT_RAW_FILE)
        (EVAL_DIR / "pilot_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("pilot_summary=" + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GlISt evaluation runner")
    parser.add_argument("--all", action="store_true", help="run all selected cases")
    parser.add_argument("--pilot", action="store_true", help="run 5 pilot queries only")
    parser.add_argument("--ids", type=str, default="", help="comma-separated case IDs")
    parser.add_argument(
        "--exclude-ids",
        type=str,
        default="",
        help="comma-separated case IDs to skip (серверный цикл без терминального статуса)",
    )
    parser.add_argument("--scenario", type=str, default="", help="filter by scenario")
    parser.add_argument("--limit", type=int, default=0, help="limit number of cases")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--case-timeout", type=float, default=2400.0)
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--http-timeout", type=float, default=180.0)
    parser.add_argument("--resolve-timeout", type=float, default=240.0)
    parser.add_argument("--base-url", type=str, default=os.environ.get("EVAL_API_BASE", DEFAULT_BASE_URL))
    parser.add_argument("--rerun", action="store_true", help="ignore existing raw results")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if not args.all and not args.pilot and not args.ids and not args.scenario and not args.limit:
        print("Укажите --all, --pilot, --ids, --scenario или --limit", flush=True)
        return 2
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
