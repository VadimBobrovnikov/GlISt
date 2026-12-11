"""Логирование этапов работы агентов в таблицу run_stage (задача T032).

Вспомогательные функции для записи этапов (researcher, analyst, visualizer,
validator) в таблицу run_stage с соблюдением Принципа III:
description не может быть пустым.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from glist.db.models import RunStage
from glist.db.session import get_session_ctx

logger = logging.getLogger("glist.agents.stages")

#: Человекочитаемые параметры этапов для API и экрана прогресса.
AGENT_STAGES: dict[str, tuple[str, str, str]] = {
    "researcher": (
        "data_search",
        "Поиск данных",
        "Поиск сцен и подготовка входных данных для анализа.",
    ),
    "analyst": (
        "analysis",
        "Анализ данных",
        "Расчёт спектральных индексов и зон изменений.",
    ),
    "visualizer": (
        "map_layers",
        "Построение карты",
        "Подготовка слоёв карты и текстового описания.",
    ),
    "validator": (
        "validation",
        "Проверка результата",
        "Проверка зон изменений и пригодности данных.",
    ),
}

_RECORDER: ContextVar[StageRecorder | None] = ContextVar(
    "glist_stage_recorder", default=None
)


class StageRecorder:
    """Пишет реальные этапы запуска в ``run_stage`` (для API и UI).

    Использует отдельную короткую сессию на этап: узлы графа не имеют
    доступа к сессии задачи, а общая сессия не должна жить всё время анализа.
    """

    def __init__(self, run_id: UUID, attempt_no: int = 0) -> None:
        self.run_id = run_id
        self.attempt_no = attempt_no
        self._stage_ids: dict[str, UUID] = {}
        self._last_progress: dict[str, float] = {}

    async def start(self, agent: str) -> UUID | None:
        """Создаёт этап со статусом ``running`` и возвращает его id."""
        code, title, description = AGENT_STAGES[agent]
        try:
            async with get_session_ctx() as session:
                stage = await log_run_stage(
                    session,
                    run_id=self.run_id,
                    agent=agent,
                    stage_code=code,
                    title=title,
                    description=description,
                    status="running",
                    attempt_no=self.attempt_no,
                    details={"progress": 0.0, "operation": description},
                )
                await session.commit()
                self._stage_ids[agent] = stage.id
                self._last_progress[agent] = 0.0
                return stage.id
        except Exception:  # noqa: BLE001 — телеметрия не должна ломать анализ
            logger.exception("Не удалось записать начало этапа %s", agent)
            return None

    async def progress(
        self,
        agent: str,
        value: float,
        operation: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Сохраняет фактический прогресс этапа для экрана выполнения.

        Вызывается из узлов, когда известны измеримые подэтапы (прочитанные
        сцены, обработанные участки). Проценты не наращиваются таймером: если
        значение не изменилось, запись пропускается.
        """
        stage_id = self._stage_ids.get(agent)
        if stage_id is None:
            return
        clamped = max(0.0, min(1.0, float(value)))
        if abs(clamped - self._last_progress.get(agent, -1.0)) < 0.02:
            return
        self._last_progress[agent] = clamped
        details: dict[str, Any] = {"progress": clamped, "operation": operation}
        if extra:
            details.update(extra)
        try:
            async with get_session_ctx() as session:
                await update_run_stage(session, stage_id, status="running", details=details)
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("Не удалось обновить прогресс этапа %s", agent)

    async def finish(
        self,
        stage_id: UUID,
        status: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Закрывает этап (``completed``/``failed``) и сохраняет детали."""
        try:
            async with get_session_ctx() as session:
                await update_run_stage(
                    session, stage_id, status=status, details=details
                )
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось обновить этап %s", stage_id)

    def agent_for_stage(self, stage_id: UUID) -> str | None:
        """Имя агента по id этапа (для отчёта о прогрессе)."""
        for agent, value in self._stage_ids.items():
            if value == stage_id:
                return agent
        return None


def get_stage_recorder() -> StageRecorder | None:
    """Возвращает активный рекордер этапов (если анализ запущен воркером)."""
    return _RECORDER.get()


@contextmanager
def stage_recorder(run_id: UUID, attempt_no: int = 0) -> Iterator[StageRecorder]:
    """Активирует запись этапов в текущей задаче воркера."""
    recorder = StageRecorder(run_id, attempt_no)
    token = _RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _RECORDER.reset(token)


async def log_run_stage(
    session: AsyncSession,
    *,
    run_id: UUID,
    agent: str,
    stage_code: str,
    title: str,
    description: str,
    status: str,
    attempt_no: int = 0,
    details: dict[str, Any] | None = None,
) -> RunStage:
    """Записывает этап работы агента в таблицу run_stage.

    Args:
        session: Асинхронная сессия БД.
        run_id: Идентификатор запуска analysis_run.
        agent: Имя агента (researcher/analyst/visualizer/validator).
        stage_code: Код этапа (например, 'data_collection').
        title: Краткое название этапа.
        description: Подробное описание (обязательно, не пустое — Принцип III).
        status: Статус этапа (running/completed/failed/skipped).
        attempt_no: Номер попытки (по умолчанию 0).
        details: Дополнительные детали в формате JSONB.

    Returns:
        Созданный объект RunStage.

    Raises:
        ValueError: если description пустой.
    """
    if not description or not description.strip():
        raise ValueError("description не может быть пустым (Принцип III)")

    # Вычисляем seq как максимальный существующий + 1
    result = await session.execute(
        select(RunStage).where(RunStage.run_id == run_id)  # type: ignore[arg-type]
    )
    existing_stages = result.scalars().all()
    existing_seqs = [s.seq for s in existing_stages if s.seq is not None]
    next_seq = max(existing_seqs) + 1 if existing_seqs else 1

    stage = RunStage(
        run_id=run_id,
        seq=next_seq,
        agent=agent,
        stage_code=stage_code,
        title=title,
        description=description,
        status=status,
        attempt_no=attempt_no,
        details=details,
        started_at=datetime.now(UTC) if status == "running" else None,
        finished_at=datetime.now(UTC)
        if status in ("completed", "failed", "skipped")
        else None,
    )

    session.add(stage)
    await session.flush()
    await session.refresh(stage)
    return stage


async def update_run_stage(
    session: AsyncSession,
    stage_id: UUID,
    *,
    status: str,
    details: dict[str, Any] | None = None,
) -> RunStage | None:
    """Обновляет статус существующего этапа run_stage.

    Args:
        session: Асинхронная сессия БД.
        stage_id: Идентификатор этапа RunStage.
        status: Новый статус (running/completed/failed/skipped).
        details: Дополнительные детали (опционально).

    Returns:
        Обновлённый объект RunStage или None, если этап не найден.
    """
    result = await session.execute(select(RunStage).where(RunStage.id == stage_id))  # type: ignore[arg-type]
    stage = result.scalar_one_or_none()
    if stage is None:
        return None

    stage.status = status
    if details is not None:
        existing = stage.details if isinstance(stage.details, dict) else {}
        stage.details = {**existing, **details}
    if status in ("completed", "failed", "skipped"):
        stage.finished_at = datetime.now(UTC)

    await session.flush()
    await session.refresh(stage)
    return stage