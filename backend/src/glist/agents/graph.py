"""Graph assembly for LangGraph multi-agent workflow (T041/T058-T062).

Assembles the full workflow graph: Researcher -> Analyst -> Visualizer -> Validator -> Finalize.
Communicates only through the shared AgentState.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.graph import END, StateGraph

from glist.agents.analyst import analyst_node
from glist.agents.researcher import researcher_node
from glist.agents.stages import get_stage_recorder
from glist.agents.state import AgentState
from glist.agents.validator import validator_node
from glist.agents.visualizer import visualizer_node
from glist.jobs.cancellation import raise_if_cancelled
from glist.trace.run_trace import get_run_trace

logger = logging.getLogger("glist.agents.timings")

NodeFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _instrument(name: str, node: NodeFn) -> Any:
    """Оборачивает узел графа: пишет этап в run_stage и измеряет длительность.

    Длительности накапливаются в ``context["agent_timings_ms"]`` (мс) и
    ``context["agent_calls"]`` (число вызовов), чтобы отличить долгий узел
    от бесконечной повторной попытки.
    """

    async def wrapper(state: dict[str, Any]) -> dict[str, Any]:
        run_id = str(state.get("run_id") or "") or None
        await raise_if_cancelled(run_id)
        recorder = get_stage_recorder()
        stage_id = await recorder.start(name) if recorder is not None else None
        trace = get_run_trace()
        span_id = (
            await trace.start_span(name, {"agent": name}) if trace is not None else None
        )
        started = time.perf_counter()
        try:
            update = await node(state)
            await raise_if_cancelled(run_id)
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            if recorder is not None and stage_id is not None:
                await recorder.finish(
                    stage_id,
                    "failed",
                    {"durationMs": duration_ms, "error": str(exc)[:300]},
                )
            logger.exception(
                "agent=%s duration_ms=%s status=failed", name, duration_ms
            )
            if trace is not None:
                await trace.finish_span(
                    span_id, "failed", duration_ms, {"error": str(exc)[:300]}
                )
            raise
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        if recorder is not None and stage_id is not None:
            await recorder.finish(
                stage_id,
                "completed",
                {"durationMs": duration_ms, "progress": 1.0},
            )

        context = dict(state.get("context") or {})
        context.update(update.get("context") or {})
        timings = dict(context.get("agent_timings_ms") or {})
        timings[name] = round(float(timings.get(name, 0.0)) + duration_ms, 1)
        calls = dict(context.get("agent_calls") or {})
        calls[name] = int(calls.get(name, 0)) + 1
        context["agent_timings_ms"] = timings
        context["agent_calls"] = calls
        update["context"] = context
        logger.info(
            "agent=%s duration_ms=%s calls=%s status=completed",
            name,
            duration_ms,
            calls[name],
        )
        if trace is not None:
            await trace.finish_span(span_id, "completed", duration_ms)
        return update

    return wrapper


def route_after_validator(state: dict[str, Any]) -> str:
    """Route after validator node extracts outcome and category.

    Returns only the string name of the next agent node.
    """
    validation: dict[str, Any] = state.get("validation", {})
    outcome: str = validation.get("outcome", "failed")
    category: str = validation.get("category", "analysis_error")
    attempt_count: int = state.get("attempt_count", 0)

    # Logic for routing
    if outcome == "passed":
        return "finalize"
    if outcome == "failed" and category == "analysis_error" and attempt_count < 1:
        return "analyst"
    # All other cases: proceed to finalize
    return "finalize"


def finalize_node(state: dict[str, Any]) -> dict[str, Any]:
    """Finalize node: mark workflow as completed."""
    return {"messages": ["Finalize: завершено"]}


def build_graph() -> Any:
    """Build and return the full LangGraph workflow graph."""
    # Initialize graph with AgentState schema
    workflow = StateGraph(AgentState)

    # Add all nodes (обёрнуты измерением длительности и записью этапа)
    workflow.add_node("researcher", _instrument("researcher", researcher_node))
    workflow.add_node("analyst", _instrument("analyst", analyst_node))
    workflow.add_node("visualizer", _instrument("visualizer", visualizer_node))
    workflow.add_node("validator", _instrument("validator", validator_node))
    workflow.add_node("finalize", finalize_node)  # type: ignore[type-var]

    # Add edges
    workflow.set_entry_point("researcher")

    workflow.add_edge("researcher", "analyst")
    workflow.add_edge("analyst", "visualizer")
    workflow.add_edge("visualizer", "validator")
    # Use conditional edge from validator using route_after_validator
    workflow.add_conditional_edges(
        "validator",
        route_after_validator,
        {"finalize": "finalize", "analyst": "analyst"},
    )
    workflow.add_edge("finalize", END)

    return workflow.compile()