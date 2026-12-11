"""Проверка извлечения и геокодирования территории без запуска анализа.

Запуск: uv run --project backend python evaluation/territory_check.py
"""

from __future__ import annotations

import json
import time

import httpx

BASE = "http://localhost:8000/api/v1"

QUERIES = [
    "Как изменилась площадь зелёных зон Москвы за 5 лет?",
    "Москва: изменение растительности за 5 лет",
    "Как изменилась растительность Санкт-Петербурга за 3 года?",
    "Изменение застройки Казани с 2020 по 2023 год",
    "Изменение растительности в Приморском районе Санкт-Петербурга",
    "Изменение зелёных зон около метро Девяткино",
]


def main() -> None:
    with httpx.Client(timeout=httpx.Timeout(240.0, connect=15.0), trust_env=False) as client:
        for text in QUERIES:
            started = time.perf_counter()
            try:
                response = client.post(f"{BASE}/territories/resolve", json={"text": text})
                body = response.json() if response.content else {}
            except Exception as exc:  # noqa: BLE001
                print(json.dumps({"query": text, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
                continue
            requested = body.get("requested") or {}
            selected = body.get("selected") or {}
            print(
                json.dumps(
                    {
                        "query": text,
                        "http": response.status_code,
                        "status": body.get("status"),
                        "reason": body.get("reason"),
                        "requested": [requested.get("name"), requested.get("type"), requested.get("parent")],
                        "selected": selected.get("name"),
                        "message": (body.get("message") or "")[:120],
                        "elapsed_s": round(time.perf_counter() - started, 1),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            time.sleep(2)


if __name__ == "__main__":
    main()
