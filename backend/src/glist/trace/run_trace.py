"""Best-effort трассировка запуска в LangFuse v4 (этап 7).

LangFuse v4 работает в events-only режиме и не поддерживает legacy
``client.trace()``. Используются v4-наблюдения: корневой span запуска, спаны
агентов и generation для LLM. Любая ошибка трассировки логируется и не
прерывает анализ; серверные тайминги и ``run_stage`` пишутся всегда.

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
from glist.trace.langfuse import LangfuseError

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
        self.analysis_type = analysis_type
        self.trace_id = trace_id
        self._query_length = len(query_text)
        self._client: Any | None = None
        self._root_cm: Any | None = None
        self._root: Any | None = None
        self._spans: dict[str, Any] = {}
        self._started_at = time.perf_counter()
        self._enabled = False
        settings = get_settings()
        if settings.glist_testing:
            return
        try:
            from langfuse import Langfuse

            self._client = Langfuse(
                public_key=settings.langfuse_public_key,
                secret_key=settings.langfuse_secret_key.get_secret_value(),
                host=settings.langfuse_host,
            )
            self._enabled = True
        except Exception as exc:  # noqa: BLE001 — LangFuse не должен ломать анализ
            logger.warning("LangFuse недоступен, трассировка отключена: %s", exc)

    def open(self) -> None:
        """Открывает корневой span и делает его текущим контекстом."""
        if not self._enabled or self._client is None:
            return
        try:
            self._root_cm = self._client.start_as_current_observation(
                name="GOIST analysis",
                as_type="span",
                trace_context={"trace_id": self.trace_id},
                input={"queryLength": self._query_length},
                metadata={
                    "runId": self.run_id,
                    "analysisType": self.analysis_type,
                },
            )
            self._root = self._root_cm.__enter__()
            current = self._client.get_current_trace_id()
            if isinstance(current, str) and current:
                self.trace_id = current
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse корневой span не создан: %s", exc)
            self._enabled = False

    async def start_span(
        self,
        name: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Открывает спан этапа; возвращает локальный id или ``None``."""
        if not self._enabled or self._client is None:
            return None
        try:
            span = self._client.start_observation(
                name=name,
                as_type="span",
                metadata={**(metadata or {}), "runId": self.run_id},
            )
            span_id = uuid4().hex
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
            span.update(
                metadata={
                    **(metadata or {}),
                    "status": status,
                    "durationMs": round(duration_ms, 1) if duration_ms else None,
                },
                level="ERROR" if status == "failed" else "DEFAULT",
            )
            span.end()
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
        if not self._enabled or self._client is None:
            return
        try:
            generation = self._client.start_observation(
                name=name,
                as_type="generation",
                model=model,
                input={"promptLength": input_length},
                output={"responseLength": output_length},
                metadata={
                    "runId": self.run_id,
                    "durationMs": round(duration_ms, 1),
                    "error": error,
                    "costUsd": 0.0 if model == "ollama" else None,
                },
            )
            generation.update(
                level="ERROR" if error else "DEFAULT",
                status_message=(error or None),
            )
            generation.end()
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse generation не создан: %s", exc)

    def finish(
        self,
        status: str,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Обновляет корневую трассу и отправляет события (best-effort)."""
        if not self._enabled or self._client is None:
            return
        duration_ms = (time.perf_counter() - self._started_at) * 1000.0
        try:
            if self._root is not None:
                self._root.update(
                    output={"status": status},
                    metadata={
                        "runId": self.run_id,
                        "analysisType": self.analysis_type,
                        "status": status,
                        "durationMs": round(duration_ms, 1),
                        "error": (error or "")[:300] or None,
                        **(metadata or {}),
                    },
                    level="ERROR" if status != "completed" else "DEFAULT",
                )
            self._client.set_current_trace_io(
                input={"queryLength": self._query_length},
                output={"status": status},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse трасса не обновлена: %s", exc)

    def close(self) -> None:
        """Закрывает корневой span и отправляет накопленные события."""
        if self._root_cm is not None:
            try:
                self._root_cm.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LangFuse корневой span не закрыт: %s", exc)
            self._root_cm = None
        if self._client is None:
            return
        try:
            self._client.flush()
        except LangfuseError as exc:
            logger.warning("LangFuse flush не выполнен: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LangFuse flush не выполнен: %s", exc)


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
    trace.open()
    token = _ACTIVE.set(trace)
    try:
        yield trace
    finally:
        _ACTIVE.reset(token)
        trace.close()
