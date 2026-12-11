"""Best-effort трассировка запуска в LangFuse (этап 7).

Трассировка не является условием выполнения анализа: любая ошибка LangFuse
логируется и игнорируется. Серверные тайминги и ``run_stage`` пишутся всегда.

В LangFuse передаются только метаданные: идентификаторы анализа, имена этапов,
длительности, модель и длины промпта/ответа. Растры, GeoJSON, промпты целиком и
секреты не отправляются.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from glist.config import get_settings
from glist.trace.langfuse import LangfuseError, get_tracer

logger = logging.getLogger("glist.trace.run")


class RunTrace:
    """Трасса одного запуска анализа; все методы безопасны при сбоях."""

    def __init__(
        self,
        *,
        run_id: str,
        trace_id: str,
        query_text: str,
        analysis_type: str,
    ) -> None:
        self.run_id = run_id
        self.trace_id = trace_id
        self.analysis_type = analysis_type
        self._trace: Any | None = None
        self._spans: dict[str, Any] = {}
        self._started_at = time.perf_counter()
        self._enabled = False
        settings = get_settings()
        if settings.glist_testing:
            return
        try:
            tracer = get_tracer()
            self._trace = tracer.create_trace(
                trace_id=trace_id,
                run_id=run_id,
                name="GOIST analysis",
                session_id=run_id,
                metadata={
                    "runId": run_id,
                    "analysisType": analysis_type,
                    "queryLength": len(query_text),
                },
                tags=["goist", analysis_type],
            )
            self._enabled = True
        except Exception as exc:  # noqa: BLE001 — LangFuse не должен ломать анализ
            logger.warning("LangFuse недоступен, трассировка отключена: %s", exc)

    async def start_span(
        self,
        name: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Открывает спан этапа; возвращает id или ``None``."""
        if not self._enabled:
            return None
        span_id = uuid4().hex
        try:
            tracer = get_tracer()
            span = tracer.create_span(
                trace_id=self.trace_id,
                span_id=span_id,
                name=name,
                metadata={**(metadata or {}), "runId": self.run_id},
            )
            self._spans[span_id] = span
            return span_id
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse span %s не создан: %s", name, exc)
            return None

    async def finish_span(
        self,
        span_id: str | None,
        status: str,
        duration_ms: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Закрывает спан; ошибка LangFuse не влияет на анализ."""
        if span_id is None:
            return
        span = self._spans.pop(span_id, None)
        if span is None:
            return
        try:
            span.end(
                metadata={
                    **(metadata or {}),
                    "status": status,
                    "durationMs": round(duration_ms, 1) if duration_ms else None,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse span не закрыт: %s", exc)

    async def record_generation(
        self,
        *,
        name: str,
        model: str,
        input_length: int,
        output_length: int,
        duration_ms: float,
        span_id: str | None = None,
        error: str | None = None,
    ) -> None:
        """Фиксирует LLM-вызов без передачи полного промпта и ответа."""
        if not self._enabled:
            return
        try:
            tracer = get_tracer()
            generation = tracer.create_generation(
                trace_id=self.trace_id,
                span_id=span_id,
                generation_id=uuid4().hex,
                name=name,
                model=model,
                input={"promptLength": input_length},
                output={"responseLength": output_length},
                usage={"unit": "TOKENS", "input": None, "output": None},
            )
            generation.end(
                metadata={
                    "durationMs": round(duration_ms, 1),
                    "runId": self.run_id,
                    "error": error,
                    "costUsd": 0.0 if model == "ollama" else None,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse generation не создан: %s", exc)

    def finish(self, status: str, error: str | None = None) -> None:
        """Закрывает трассу и отправляет события (best-effort)."""
        if not self._enabled or self._trace is None:
            return
        duration_ms = (time.perf_counter() - self._started_at) * 1000.0
        try:
            self._trace.update(
                metadata={
                    "runId": self.run_id,
                    "analysisType": self.analysis_type,
                    "status": status,
                    "durationMs": round(duration_ms, 1),
                    "error": (error or "")[:300] or None,
                }
            )
            get_tracer().flush()
        except LangfuseError as exc:
            logger.warning("LangFuse flush не выполнен: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse трасса не закрыта: %s", exc)


_ACTIVE: ContextVar[RunTrace | None] = ContextVar("glist_run_trace", default=None)


def get_run_trace() -> RunTrace | None:
    """Возвращает активную трассу запуска (или ``None``)."""
    return _ACTIVE.get()


@contextmanager
def run_trace(
    *,
    run_id: str,
    trace_id: str,
    query_text: str,
    analysis_type: str,
) -> Iterator[RunTrace]:
    """Активирует трассу; при завершении закрывает её без исключений."""
    trace = RunTrace(
        run_id=run_id,
        trace_id=trace_id,
        query_text=query_text,
        analysis_type=analysis_type,
    )
    token = _ACTIVE.set(trace)
    try:
        yield trace
    finally:
        _ACTIVE.reset(token)
