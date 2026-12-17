"""Регрессия T061: Validator не должен зацикливать граф.

Причина зависания «Validator в процессе»: узел возвращал ``attempt_no``,
но ``attempt_count`` в состоянии никто не увеличивал, поэтому маршрут
``validator → analyst`` повторялся бесконечно при технической ошибке
(например, неразрешённой территории). Здесь проверяется ограничение
ровно одной повторной попытки и измерение длительности узла.
"""

from __future__ import annotations

from typing import Any

import pytest

from glist.agents.graph import _instrument, route_after_validator
from glist.agents.state import AgentState
from glist.agents.validator import validator_node


def _state(attempt_count: int = 0) -> dict[str, Any]:
    state: AgentState = AgentState(
        run_id="run-1",
        query_id="query-1",
        query_text="Как изменилась площадь зелёных зон Москвы за 5 лет?",
        language="ru",
        mode="single",
        next_agent="validator",
        attempt_count=attempt_count,
        context={
            "change_zones": [],
            "analysis_sufficient": False,
            "analysis_error": "Район «Тверской район» в «город Москва» не найден",
            "analysis_failure": {
                "category": "analysis_error",
                "stage": "territory",
                "message": "Район не найден",
            },
        },
        datasets={},
        analysis_result=None,
        visualization=None,
        validation=None,
        errors=[],
        messages=[],
    )
    return dict(state)


@pytest.mark.asyncio
async def test_analysis_error_allows_single_retry() -> None:
    """Первая техническая ошибка разрешает один повтор и закрывает цикл."""
    update = await validator_node(_state(attempt_count=0))
    assert update["attempt_count"] == 1
    merged = {**_state(attempt_count=0), **update}
    assert route_after_validator(merged) == "finalize"


@pytest.mark.asyncio
async def test_analysis_error_second_failure_stops_retry() -> None:
    """Вторая техническая ошибка уже не возвращает управление Analyst."""
    update = await validator_node(_state(attempt_count=1))
    assert update["attempt_count"] == 1
    merged = {**_state(attempt_count=1), **update}
    assert route_after_validator(merged) == "finalize"


@pytest.mark.asyncio
async def test_data_quality_failure_is_not_retried() -> None:
    """Недостаточное качество данных — сразу finalize, без повторов."""
    state = _state(attempt_count=0)
    failure = dict(state["context"]["analysis_failure"])
    failure["category"] = "data_quality"
    state["context"]["analysis_failure"] = failure
    update = await validator_node(state)
    assert update["attempt_count"] == 0
    merged = {**state, **update}
    assert route_after_validator(merged) != "analyst"


@pytest.mark.asyncio
async def test_geocoding_failure_is_not_retried() -> None:
    """Неразрешённая территория — детерминированная ошибка: повторов нет."""
    state = _state(attempt_count=0)
    failure = dict(state["context"]["analysis_failure"])
    failure["stage"] = "geocoding"
    state["context"]["analysis_failure"] = failure
    update = await validator_node(state)
    assert update["attempt_count"] == 1
    merged = {**state, **update}
    assert route_after_validator(merged) != "analyst"


@pytest.mark.asyncio
async def test_instrument_measures_validator_duration() -> None:
    """Обёртка узла пишет длительность и число вызовов в контекст."""

    async def fake_node(state: dict[str, Any]) -> dict[str, Any]:
        return {"validation": {"outcome": "passed"}, "attempt_count": 0}

    wrapped = _instrument("validator", fake_node)
    update = await wrapped(_state())
    timings = update["context"]["agent_timings_ms"]
    calls = update["context"]["agent_calls"]
    assert timings["validator"] >= 0
    assert calls["validator"] == 1
