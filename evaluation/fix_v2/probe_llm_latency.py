"""Замер локальной LLM на реальном промпте Researcher (причина таймаутов 30 с).

ProxyAPI в этом окружении не настроен (нет ключа и base_url), поэтому
сравнение с облачной моделью выполнить невозможно без платных вызовов.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"


async def main() -> None:
    os.environ.setdefault("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    from glist.agents.researcher import _build_prompt
    from glist.config import get_settings

    settings = get_settings()
    prompt = _build_prompt("Оцени изменение растительности в Твери с 2020-06-01 по 2023-08-31")
    print("configured timeout for researcher calls: 30.0 s", flush=True)
    async with httpx.AsyncClient(timeout=180.0, trust_env=False) as client:
        for index in range(3):
            started = time.perf_counter()
            response = await client.post(
                "http://127.0.0.1:11434/api/generate",
                json={"model": settings.llm_model, "prompt": prompt, "stream": False},
            )
            elapsed = time.perf_counter() - started
            data = response.json()
            print(
                f"run{index}: elapsed={elapsed:.1f}s "
                f"eval_count={data.get('eval_count')} "
                f"prompt_eval_count={data.get('prompt_eval_count')} "
                f"tok_per_s={round((data.get('eval_count') or 0) / max(elapsed, 0.001), 2)}",
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
