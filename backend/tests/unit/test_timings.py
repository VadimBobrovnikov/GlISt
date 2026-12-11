"""Тайминги операций: измерение, агрегация и запись в диагностику."""

from __future__ import annotations

import time

from glist.trace.timings import attach_timings, measure_operation, timings_context


def test_measure_aggregates_operations() -> None:
    with timings_context():
        with measure_operation("stac_search"):
            time.sleep(0.001)
        with measure_operation("stac_search"):
            time.sleep(0.001)
        with measure_operation("raster_read"):
            time.sleep(0.001)
        diagnostics: dict[str, object] = {}
        attach_timings(diagnostics)
    timings = diagnostics["timings"]
    assert isinstance(timings, dict)
    assert timings["stac_search"]["count"] == 2
    assert timings["stac_search"]["totalMs"] >= 0
    assert timings["raster_read"]["count"] == 1


def test_measure_without_context_is_noop() -> None:
    with measure_operation("noop"):
        pass
    diagnostics: dict[str, object] = {}
    assert attach_timings(diagnostics) == {}
