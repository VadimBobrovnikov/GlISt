"""Единый жизненный цикл сценариев (этап 6): Analyst → Visualizer → Validator."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from glist.agents import analyst as analyst_module
from glist.agents.visualizer import visualizer_node


def _state(analysis_type: str) -> dict[str, Any]:
    return {
        "run_id": "run-1",
        "query_id": "query-1",
        "query_text": "Как изменилась застройка Москвы за 5 лет?",
        "language": "ru",
        "mode": "single",
        "next_agent": "analyst",
        "attempt_count": 0,
        "context": {
            "analysis_type": analysis_type,
            "territories": [{"name": "Москва"}],
            "period": {"start": "2020-01-01", "end": "2025-01-01"},
        },
        "datasets": {},
        "analysis_result": None,
        "visualization": None,
        "validation": None,
        "errors": [],
        "messages": [],
    }


@pytest.mark.asyncio
async def test_built_up_uses_common_analyst_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сценарий застройки выполняется внутри Analyst, а не отдельным pipeline."""
    monkeypatch.delenv("GLIST_TESTING", raising=False)
    scenario_context = {
        **_state("built_up_change")["context"],
        "change_zones": [],
        "summary_text": "Застройка: зон не обнаружено",
        "text_explanation": "Расчёт NDBI завершён.",
        "analysis_diagnostics": {"analysisType": "built_up_change"},
    }
    outcome = {
        "context": scenario_context,
        "analysis_result": {"summary_text": "Застройка: зон не обнаружено"},
        "visualization": {"summary_text": "Застройка: зон не обнаружено"},
        "validation": {"outcome": "passed", "category": "none", "reasons": []},
    }
    with patch(
        "glist.scenarios.registry.run_scenario", AsyncMock(return_value=outcome)
    ) as run_scenario:
        update = await analyst_module.analyst_node(_state("built_up_change"))

    run_scenario.assert_awaited_once()
    assert update["next_agent"] == "visualizer"
    assert update["context"]["analysis_type"] == "built_up_change"
    assert update["analysis_result"]["summary_text"].startswith("Застройка")


@pytest.mark.asyncio
async def test_researcher_does_not_override_selected_scenario() -> None:
    """LLM не должен возвращать запуск built_up/flood в vegetation_change."""

    class _VegetationLLM:
        async def generate(self, *_args: Any, **_kwargs: Any) -> str:
            return (
                '{"territories":[{"name":"Москва","type":"city"}],'
                '"period":{"start":"2020-01-01","end":"2025-01-01"},'
                '"analysis_type":"vegetation_change"}'
            )

    from glist.agents.researcher import researcher_node

    state = _state("built_up_change")
    update = await researcher_node(state, llm=_VegetationLLM())
    assert update["context"]["analysis_type"] == "built_up_change"


@pytest.mark.asyncio
async def test_visualizer_scenario_does_not_call_llm() -> None:
    """Сценарий уже дал объяснение: лишний LLM-вызов не нужен."""

    class _Boom:
        async def generate(self, *_args: Any, **_kwargs: Any) -> str:
            raise AssertionError("LLM не должен вызываться для сценария")

    state = {
        **_state("flood_extent"),
        "context": {
            **_state("flood_extent")["context"],
            "summary_text": "Затопление: результат сформирован",
            "text_explanation": "MNDWI рассчитан.",
            "change_zones": [{"change_class": "new"}],
        },
    }
    update = await visualizer_node(state, llm=_Boom())
    assert update["next_agent"] == "validator"
    assert update["visualization"]["summary_text"].startswith("Затопление")
