"""RunTrace: безопасное отключение и отсутствие влияния на анализ."""

from __future__ import annotations

from glist.config import get_settings
from glist.trace.run_trace import RunTrace, get_run_trace, run_trace


def test_run_trace_disabled_in_testing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("GLIST_TESTING", "1")
    get_settings.cache_clear()
    try:
        trace = RunTrace(
            run_id="run-1",
            trace_id="trace-1",
            query_text="тест",
            analysis_type="vegetation_change",
        )
        assert trace._enabled is False
        trace.open()
        trace.finish("completed")
        trace.close()
    finally:
        get_settings.cache_clear()


def test_run_trace_context_is_active(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("GLIST_TESTING", "1")
    get_settings.cache_clear()
    try:
        with run_trace(
            run_id="run-1",
            trace_id="trace-1",
            query_text="тест",
            analysis_type="flood_extent",
        ) as trace:
            assert get_run_trace() is trace
            assert trace.analysis_type == "flood_extent"
        assert get_run_trace() is None
    finally:
        get_settings.cache_clear()
