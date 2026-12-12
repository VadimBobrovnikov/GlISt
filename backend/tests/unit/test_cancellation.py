"""Серверная отмена: флаг, статус и проверка в узле графа."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from glist.agents import graph as graph_module
from glist.jobs import cancellation
from glist.services import run_service


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, **_kwargs: Any) -> bool:
        self.values[key] = value
        return True

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def delete(self, key: str) -> int:
        return int(self.values.pop(key, None) is not None)


@pytest.mark.asyncio
async def test_cancel_flag_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cancellation, "_REDIS", _FakeRedis())
    run_id = "run-1"
    assert await cancellation.is_cancelled(run_id) is False
    await cancellation.mark_cancelled(run_id)
    assert await cancellation.is_cancelled(run_id) is True
    with pytest.raises(cancellation.AnalysisCancelled):
        await cancellation.raise_if_cancelled(run_id)
    await cancellation.clear_cancel(run_id)
    assert await cancellation.is_cancelled(run_id) is False


@pytest.mark.asyncio
async def test_graph_node_checks_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_raise(_run_id: str | None = None) -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise cancellation.AnalysisCancelled("cancelled")

    monkeypatch.setattr(graph_module, "raise_if_cancelled", fake_raise)

    async def node(_state: dict[str, Any]) -> dict[str, Any]:
        return {"next_agent": "visualizer"}

    wrapped = graph_module._instrument("researcher", node)
    with pytest.raises(cancellation.AnalysisCancelled):
        await wrapped({"run_id": "run-1"})


@pytest.mark.asyncio
async def test_cancel_run_sets_terminal_status_and_stage() -> None:
    run_id = uuid.uuid4()
    run = SimpleNamespace(
        id=run_id,
        query_id=uuid.uuid4(),
        status=run_service.STATUS_PROCESSING,
    )
    query = SimpleNamespace(status=run_service.STATUS_PROCESSING)
    stage = SimpleNamespace(
        status="running",
        details={"progress": 0.4, "operation": "чтение"},
        finished_at=None,
    )

    class _Result:
        rowcount = 1

        def scalars(self) -> _Result:
            return self

        def all(self) -> list[Any]:
            return [stage]

    session = AsyncMock()
    session.execute.return_value = _Result()
    session.get.side_effect = [run, query]
    changed = await run_service.cancel_run(session, run_id=run_id)
    assert changed is True
    assert query.status == run_service.STATUS_CANCELLED
    assert stage.status == "failed"
    assert stage.details["error"]
    session.flush.assert_awaited()


@pytest.mark.asyncio
async def test_cancel_completed_run_is_noop() -> None:
    class _Result:
        rowcount = 0

    session = AsyncMock()
    session.execute.return_value = _Result()
    changed = await run_service.cancel_run(session, run_id=uuid.uuid4())
    assert changed is False
