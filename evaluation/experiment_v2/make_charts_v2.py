"""Графики эксперимента v2 по metrics.json (PNG в charts/).

Запуск:
    uv run --project backend python evaluation/experiment_v2/make_charts_v2.py
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CHARTS = HERE / "charts"
SCENARIO_LABELS = {
    "vegetation_change": "растительность",
    "built_up_change": "застройка",
    "flood_extent": "затопления",
}

spec = importlib.util.spec_from_file_location("glist_metrics", HERE.parent / "compute_metrics.py")
if spec is None or spec.loader is None:  # pragma: no cover
    raise RuntimeError("compute_metrics.py not found")
cm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cm)


def _value(item: dict[str, Any] | None) -> float:
    if not item or item.get("value") is None:
        return 0.0
    return float(item["value"]) * 100.0


def main() -> int:
    metrics = json.loads((HERE / "metrics.json").read_text(encoding="utf-8"))
    CHARTS.mkdir(exist_ok=True)
    plt = cm._setup_matplotlib()

    interp = metrics["interpretation"]
    labels = [SCENARIO_LABELS[key] for key in SCENARIO_LABELS]
    values = [_value(interp["scenario_by_type"].get(key)) for key in SCENARIO_LABELS]
    cm._bar_chart(labels, values, "Точность выбора сценария по типам (%)", "%", CHARTS / "scenario_accuracy.png")

    labels2 = ["сценарий", "территория", "тип объекта", "период"]
    values2 = [
        _value(interp["scenario_accuracy"]),
        _value(interp["territory_name_accuracy"]),
        _value(interp["territory_type_accuracy"]),
        _value(interp["period_accuracy"]),
    ]
    cm._bar_chart(labels2, values2, "Интерпретация запроса (%)", "%", CHARTS / "interpretation.png")

    e2e = metrics["e2e"]
    rows = [row for row in e2e["per_case"] if row.get("executed") and row.get("wall_s") is not None]
    fig, axis = plt.subplots(figsize=(8, 4.5))
    for class_name, color in (("small", "#3b82f6"), ("medium", "#f59e0b"), ("large", "#ef4444")):
        points = [row for row in rows if row.get("size_class") == class_name]
        axis.scatter(
            [row["wall_s"] / 60.0 for row in points],
            [row.get("coverage_shared") or 0.0 for row in points],
            label=class_name,
            color=color,
            s=46,
        )
    axis.axhline(0.5, color="#9ca3af", linestyle="--", linewidth=1)
    axis.set_xlabel("длительность запуска, мин")
    axis.set_ylabel("совместное валидное покрытие")
    axis.set_title("Сквозные анализы: время и покрытие")
    axis.legend()
    axis.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(CHARTS / "e2e_time_coverage.png", dpi=140)
    plt.close(fig)

    errors = metrics["errors"]["by_category"]
    if errors:
        cm._bar_chart(
            list(errors.keys()),
            [float(value) for value in errors.values()],
            "Категории ошибок (число случаев)",
            "шт.",
            CHARTS / "errors.png",
        )
    print(json.dumps(sorted(path.name for path in CHARTS.glob("*.png")), ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
