"""Измерение длительности операций анализа (этап 2).

Тайминги не заменяют LangFuse: они всегда пишутся в диагностику результата и
журнал воркера, поэтому узкие места видны даже без внешней трассировки.

Использование::

    with timings_context() as timings:
        with timings.measure("stac_search"):
            ...

    diagnostics["timings"] = timings.snapshot()

Длительности агрегируются по имени операции: ``count``, ``totalMs``,
``maxMs``. Вложенные ``measure`` одного имени суммируются.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


class OperationTimings:
    """Копит длительности операций в миллисекундах."""

    def __init__(self) -> None:
        self._durations: dict[str, list[float]] = {}

    def add(self, operation: str, duration_ms: float) -> None:
        """Добавляет одно измерение (мс)."""
        if duration_ms < 0:
            return
        self._durations.setdefault(operation, []).append(float(duration_ms))

    @contextmanager
    def measure(self, operation: str) -> Iterator[None]:
        """Измеряет блок кода; исключение не глотается."""
        started = time.perf_counter()
        try:
            yield
        finally:
            self.add(operation, (time.perf_counter() - started) * 1000.0)

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        """Возвращает агрегированную статистику по операциям."""
        result: dict[str, dict[str, float | int]] = {}
        for operation, values in self._durations.items():
            if not values:
                continue
            result[operation] = {
                "count": len(values),
                "totalMs": round(sum(values), 1),
                "maxMs": round(max(values), 1),
            }
        return result


_ACTIVE: ContextVar[OperationTimings | None] = ContextVar(
    "glist_operation_timings", default=None
)


def get_timings() -> OperationTimings | None:
    """Возвращает активный сборщик таймингов (или ``None``)."""
    return _ACTIVE.get()


@contextmanager
def timings_context() -> Iterator[OperationTimings]:
    """Активирует сбор таймингов в текущей задаче/запросе."""
    timings = OperationTimings()
    token = _ACTIVE.set(timings)
    try:
        yield timings
    finally:
        _ACTIVE.reset(token)


def measure_operation(operation: str) -> Any:
    """Возвращает контекстный менеджер измерения или пустой, если сбор выключен."""
    timings = get_timings()
    if timings is None:
        return _null_measure()
    return timings.measure(operation)


@contextmanager
def _null_measure() -> Iterator[None]:
    yield


def attach_timings(target: dict[str, Any]) -> dict[str, Any]:
    """Добавляет ``timings`` в диагностику, если измерения есть."""
    timings = get_timings()
    if timings is not None:
        snapshot = timings.snapshot()
        if snapshot:
            target["timings"] = snapshot
    return target
