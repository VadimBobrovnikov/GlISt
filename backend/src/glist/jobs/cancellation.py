"""Кооперативная отмена анализа (этап подготовки к эксперименту).

Отмена выполняется в два слоя:
1. API переводит запуск в ``отменён`` и вызывает ARQ ``Job.abort`` — это
   прерывает ожидающую задачу и asyncio-задачу воркера (``allow_abort_jobs``).
2. Узлы графа и длинные циклы проверяют Redis-флаг отмены и поднимают
   :class:`AnalysisCancelled`, чтобы освободить ресурсы до следующего участка.

Флаг живёт ограниченное время и удаляется после завершения задачи; БД —
источник истины для терминального статуса.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import redis.asyncio as aioredis

from glist.config import get_settings

logger = logging.getLogger("glist.jobs.cancellation")

_CANCEL_TTL_SECONDS = 24 * 60 * 60
_CURRENT_RUN: ContextVar[str | None] = ContextVar("glist_current_run", default=None)
_REDIS: aioredis.Redis | None = None


class AnalysisCancelled(Exception):
    """Запуск отменён пользователем."""


def cancel_key(run_id: str) -> str:
    """Ключ флага отмены запуска."""
    return f"glist:cancel:{run_id}"


async def _client() -> aioredis.Redis:
    global _REDIS
    if _REDIS is None:
        settings = get_settings()
        _REDIS = aioredis.from_url(  # type: ignore[no-untyped-call]
            settings.redis_url.get_secret_value(),
            encoding="utf-8",
            decode_responses=True,
        )
    return _REDIS


async def mark_cancelled(run_id: str) -> None:
    """Ставит флаг отмены для запуска (TTL 24 часа)."""
    try:
        redis = await _client()
        await redis.set(cancel_key(run_id), "1", ex=_CANCEL_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — БД-статус уже выставлен API
        logger.warning("Не удалось поставить флаг отмены run_id=%s", run_id)


async def clear_cancel(run_id: str) -> None:
    """Удаляет флаг отмены после завершения задачи."""
    try:
        redis = await _client()
        await redis.delete(cancel_key(run_id))
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось удалить флаг отмены run_id=%s", run_id)


async def is_cancelled(run_id: str | None = None) -> bool:
    """True, если для запуска выставлен флаг отмены."""
    target = run_id or _CURRENT_RUN.get()
    if not target:
        return False
    try:
        redis = await _client()
        return bool(await redis.exists(cancel_key(target)))
    except Exception:  # noqa: BLE001 — отмена не должна ломать анализ при сбое Redis
        logger.warning("Не удалось проверить флаг отмены run_id=%s", target)
        return False


async def raise_if_cancelled(run_id: str | None = None) -> None:
    """Поднимает :class:`AnalysisCancelled`, если запуск отменён."""
    if await is_cancelled(run_id):
        raise AnalysisCancelled("Запуск отменён пользователем")


@contextmanager
def run_cancellation(run_id: str) -> Iterator[str]:
    """Делает run_id текущим для проверок отмены в глубине вызовов."""
    token = _CURRENT_RUN.set(run_id)
    try:
        yield run_id
    finally:
        _CURRENT_RUN.reset(token)
