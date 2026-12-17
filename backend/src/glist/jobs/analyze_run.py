"""Фоновая задача выполнения анализа (задача T033).

Запускает скомпилированный граф LangGraph для заданного run_id,
публикует события в Redis через EventPublisher и обновляет статус в БД.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from glist.agents.graph import build_graph
from glist.agents.stages import stage_recorder
from glist.agents.state import AgentState
from glist.db.models import (
    AnalysisResult,
    AnalysisRun,
    AreaOfInterest,
    ChangeZone,
    Query,
    ResultTerritory,
    SettingsProfile,
)
from glist.db.session import get_session_ctx
from glist.jobs.cancellation import (
    AnalysisCancelled,
    clear_cancel,
    is_cancelled,
    run_cancellation,
)
from glist.scenarios.registry import ScenarioUnavailable, run_scenario
from glist.scenarios.types import (
    DEFAULT_ANALYSIS_TYPE,
    AnalysisType,
    parse_analysis_type,
)
from glist.services.run_service import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_FAILED_VALIDATION,
    STATUS_PROCESSING,
    cancel_run,
)
from glist.trace.events import EventPublisher
from glist.trace.run_trace import run_trace

logger = logging.getLogger("glist.jobs.analyze_run")


def _as_dict(value: object) -> dict[str, Any]:
    """Приводит значение к JSON-объекту со строковыми ключами."""
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _as_list(value: object) -> list[Any]:
    """Приводит значение к списку."""
    if isinstance(value, list):
        return value
    return []


def _as_int(value: object) -> int:
    """Приводит значение к целому числу (иначе 0)."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _first_text(*values: object) -> str:
    """Возвращает первый непустой текст из аргументов."""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Анализ завершён."


def _rejection_reason(value: object) -> str:
    """Собирает текст причины отклонения для поля status_reason."""
    reasons = [str(item) for item in _as_list(value)]
    if reasons:
        return "; ".join(reasons)[:1000]
    return "Результат не прошёл проверку"


async def _mark_cancelled(run_id: str) -> None:
    """Гарантирует терминальный статус ``отменён`` в БД (best-effort)."""
    try:
        run_uuid = uuid.UUID(run_id)
        async with get_session_ctx() as session:
            await cancel_run(session, run_id=run_uuid)
            await session.commit()
    except Exception:  # noqa: BLE001 — отмена не должна падать из-за телеметрии
        logger.exception("Не удалось зафиксировать отмену run_id=%s", run_id)


def _attach_agent_timings(
    graph_result: dict[str, Any], run_id: str
) -> dict[str, Any]:
    """Переносит измеренные длительности агентов в диагностику результата.

    Длительности и число вызовов приходят из обёрток узлов графа
    (``context["agent_timings_ms"]`` / ``context["agent_calls"]``). Они
    попадают в ``sources_summary.diagnostics`` и журнал воркера, поэтому
    время Validator и повторы Analyst видны без Langfuse.
    """
    context = _as_dict(graph_result.get("context"))
    timings = _as_dict(context.get("agent_timings_ms"))
    calls = _as_dict(context.get("agent_calls"))
    if not timings:
        return graph_result
    diagnostics = _as_dict(context.get("analysis_diagnostics"))
    diagnostics["agentTimingsMs"] = timings
    diagnostics["agentCalls"] = calls
    operation_timings = _as_dict(diagnostics.get("timings"))
    context["analysis_diagnostics"] = diagnostics
    graph_result["context"] = context
    logger.info(
        "agent timings run_id=%s timings_ms=%s calls=%s operations_ms=%s",
        run_id,
        json.dumps(timings, ensure_ascii=False, sort_keys=True),
        json.dumps(calls, ensure_ascii=False, sort_keys=True),
        json.dumps(operation_timings, ensure_ascii=False, sort_keys=True),
    )
    return graph_result


async def analyze_run(ctx: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Основная задача ARQ: граф, сохранение AnalysisResult и статуса запуска.

    Args:
        ctx: Контекст ARQ.
        run_id: Идентификатор запуска analysis_run в БД.

    Returns:
        Результат выполнения со статусом и сообщениями графа.
    """
    publisher = EventPublisher()
    run_uuid = uuid.UUID(run_id)

    try:
        await publisher.publish(
            run_id=run_id,
            event="run.started",
            payload={"run_id": run_id},
        )

        query_text = ""
        query_id = ""
        language = "ru"
        analysis_context: dict[str, Any] = {}
        analysis_type: AnalysisType = DEFAULT_ANALYSIS_TYPE
        trace_id = run_id

        # Переводим запуск «в обработке» и читаем текст запроса для графа.
        async with get_session_ctx() as session:
            run = await session.get(AnalysisRun, run_uuid)
            if run is None:
                logger.warning("analysis_run %s не найден", run_id)
                return {"status": "missing", "run_id": run_id}
            if run.status == STATUS_CANCELLED or await is_cancelled(run_id):
                await cancel_run(session, run_id=run_uuid)
                await session.commit()
                await publisher.publish(
                    run_id=run_id,
                    event="run.cancelled",
                    payload={"run_id": run_id, "status": "cancelled"},
                )
                return {"status": "cancelled", "run_id": run_id}
            query = await session.get(Query, run.query_id)
            if query is not None:
                query_text = query.text
                query_id = str(query.id)
                language = query.language
                if isinstance(query.extracted, dict):
                    resolved = query.extracted.get("territory")
                    if isinstance(resolved, dict) and resolved.get("name"):
                        analysis_context["resolved_territory"] = resolved
            else:
                query_id = str(run.query_id)
            profile = await session.get(SettingsProfile, run.settings_hash)
            if profile is not None and isinstance(profile.values, dict):
                threshold = profile.values.get("ndvi_threshold")
                if threshold is not None:
                    analysis_context["ndvi_threshold"] = threshold
                min_area = profile.values.get("min_area_m2")
                if min_area is not None:
                    analysis_context["min_area_m2"] = min_area
            run.status = STATUS_PROCESSING
            run.started_at = datetime.now(UTC)
            trace_id = run.trace_id
            # Сценарий берём из записи запуска (он скопирован из запроса при
            # создании) и передаём в состояние графа без домысливания.
            analysis_type = parse_analysis_type(run.analysis_type) or DEFAULT_ANALYSIS_TYPE
            analysis_context["analysis_type"] = analysis_type.value
            await session.commit()

        initial_state: AgentState = {
            "run_id": run_id,
            "query_id": query_id,
            "query_text": query_text,
            "language": language,
            "mode": "single",
            "next_agent": "researcher",
            "attempt_count": 0,
            "context": analysis_context,
            "datasets": {},
            "analysis_result": None,
            "visualization": None,
            "validation": None,
            "errors": [],
            "messages": [],
        }

        # Все сценарии проходят один жизненный цикл Researcher → Analyst →
        # Visualizer → Validator → Finalize; Analyst выбирает алгоритм по типу.
        graph = build_graph()
        try:
            with run_cancellation(run_id), run_trace(
                run_id=run_id,
                trace_id=trace_id,
                query_text=query_text,
                analysis_type=analysis_type.value,
            ) as active_trace:
                with stage_recorder(run_uuid):
                    graph_result: dict[str, Any] = await graph.ainvoke(initial_state)

                graph_result = _attach_agent_timings(graph_result, run_id)
                validation = _as_dict(graph_result.get("validation"))
                passed = str(validation.get("outcome") or "failed") == "passed"
                diagnostics = _as_dict(
                    _as_dict(graph_result.get("context")).get(
                        "analysis_diagnostics"
                    )
                )
                active_trace.finish(
                    "completed" if passed else "failed",
                    None
                    if passed
                    else "; ".join(
                        str(item) for item in validation.get("reasons", [])
                    ),
                    metadata={
                        "agentTimingsMs": _as_dict(
                            diagnostics.get("agentTimingsMs")
                        ),
                        "agentCalls": _as_dict(diagnostics.get("agentCalls")),
                        "timings": _as_dict(diagnostics.get("timings")),
                        "coverage": _as_dict(diagnostics.get("coverage")),
                    },
                )
            if await is_cancelled(run_id):
                raise AnalysisCancelled("Запуск отменён пользователем")
        except AnalysisCancelled:
            raise
        except Exception:
            logger.exception("Ошибка графа анализа run_id=%s", run_id)
            raise

        async with get_session_ctx() as session:
            run = await session.get(AnalysisRun, run_uuid)
            if run is None:
                return {"status": "missing", "run_id": run_id}
            if run.status == STATUS_CANCELLED or await is_cancelled(run_id):
                await cancel_run(session, run_id=run_uuid)
                await session.commit()
                await publisher.publish(
                    run_id=run_id,
                    event="run.cancelled",
                    payload={"run_id": run_id, "status": "cancelled"},
                )
                return {"status": "cancelled", "run_id": run_id}
            await _save_result(session, run, graph_result)
            if await is_cancelled(run_id) or run.status == STATUS_CANCELLED:
                await cancel_run(session, run_id=run_uuid)
                await session.commit()
                await publisher.publish(
                    run_id=run_id,
                    event="run.cancelled",
                    payload={"run_id": run_id, "status": "cancelled"},
                )
                return {"status": "cancelled", "run_id": run_id}
            if passed:
                run.status = STATUS_COMPLETED
                run.status_reason = None
                run.rejection_category = None
            else:
                category = str(validation.get("category") or "analysis_error")
                run.status = STATUS_FAILED_VALIDATION
                run.rejection_category = (
                    category
                    if category in ("analysis_error", "data_quality")
                    else "analysis_error"
                )
                run.status_reason = _rejection_reason(validation.get("reasons"))
            attempt_no = _as_int(
                validation.get("attempt_no", validation.get("attemptNo", 0))
            )
            run.attempt_count = max(0, min(1, attempt_no))
            run.finished_at = datetime.now(UTC)
            query_record = await session.get(Query, run.query_id)
            if query_record is not None:
                query_record.status = run.status
            await session.commit()

        await publisher.publish(
            run_id=run_id,
            event="run.completed" if passed else "run.validation.rejected",
            payload={
                "run_id": run_id,
                "status": "completed" if passed else "validation_rejected",
                "next_agent": graph_result.get("next_agent"),
                "errors": graph_result.get("errors", []),
            },
        )

        return {
            "status": "completed" if passed else "validation_failed",
            "run_id": run_id,
            "messages": graph_result.get("messages", []),
            "errors": graph_result.get("errors", []),
        }

    except AnalysisCancelled:
        logger.info("run cancelled run_id=%s", run_id)
        await _mark_cancelled(run_id)
        await publisher.publish(
            run_id=run_id,
            event="run.cancelled",
            payload={"run_id": run_id, "status": "cancelled"},
        )
        return {"status": "cancelled", "run_id": run_id}

    except asyncio.CancelledError:
        # ARQ Job.abort прерывает asyncio-задачу; фиксируем терминальный статус.
        logger.info("run aborted by ARQ run_id=%s", run_id)
        await _mark_cancelled(run_id)
        await publisher.publish(
            run_id=run_id,
            event="run.cancelled",
            payload={"run_id": run_id, "status": "cancelled"},
        )
        raise

    except Exception as exc:  # noqa: BLE001
        logger.exception("Ошибка выполнения анализа run_id=%s", run_id)
        try:
            async with get_session_ctx() as session:
                run = await session.get(AnalysisRun, run_uuid)
                if run is not None:
                    run.status = STATUS_ERROR
                    run.status_reason = (str(exc) or "Ошибка выполнения анализа")[:1000]
                    run.finished_at = datetime.now(UTC)
                    query_record = await session.get(Query, run.query_id)
                    if query_record is not None:
                        query_record.status = run.status
                    await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось записать статус ошибки run_id=%s", run_id)

        await publisher.publish(
            run_id=run_id,
            event="run.failed",
            payload={"run_id": run_id, "error": str(exc)},
        )

        return {
            "status": "failed",
            "run_id": run_id,
            "error": str(exc),
        }

    finally:
        await clear_cancel(run_id)
        await publisher.close()


async def _run_scenario_pipeline(
    analysis_type: AnalysisType,
    state: AgentState,
) -> dict[str, Any]:
    """Выполняет сценарий (не растительность) и приводит результат к форме графа.

    Обработчик сценария обязан вернуть словарь с ключами ``context``,
    ``analysis_result``, ``visualization``, ``validation`` — как состояние
    графа LangGraph. Отключённый или нереализованный сценарий даёт явный
    технический отказ, а не результат анализа растительности.
    """
    try:
        return await run_scenario(analysis_type, dict(state))
    except ScenarioUnavailable as exc:
        reason = str(exc)
    except Exception as exc:  # noqa: BLE001 — сбой сценария не должен выдавать зелень
        logger.exception("Ошибка сценария %s", analysis_type)
        reason = f"Ошибка выполнения сценария: {exc}"

    context = _as_dict(state.get("context"))
    context["analysis_failure"] = {
        "category": "analysis_error",
        "stage": "scenario_dispatch",
        "message": reason,
        "technicalSuccess": False,
        "dataQualityAssessed": False,
    }
    context["analysis_diagnostics"] = {
        "analysisType": analysis_type.value,
        "technicalSuccess": False,
        "interpretability": {"status": "not_evaluated", "reasons": [reason]},
        "limitations": [reason],
        "failure": context["analysis_failure"],
    }
    return {
        "run_id": state.get("run_id"),
        "context": context,
        "analysis_result": {
            "mode": "single",
            "summary_text": f"Технический сбой: {reason}",
            "explanation_text": f"Технический сбой: {reason}",
        },
        "visualization": {"summary_text": f"Технический сбой: {reason}"},
        "validation": {
            "outcome": "failed",
            "category": "analysis_error",
            "reasons": [reason],
        },
        "messages": [f"Сценарий {analysis_type.value}: {reason}"],
        "errors": [reason],
    }


async def _save_result(
    session: AsyncSession,
    run: AnalysisRun,
    graph_result: dict[str, Any],
) -> AnalysisResult | None:
    """Сохраняет AnalysisResult и геозоны из состояния графа."""
    context = _as_dict(graph_result.get("context"))
    analysis = _as_dict(graph_result.get("analysis_result"))
    visualization = _as_dict(graph_result.get("visualization"))
    validation = _as_dict(graph_result.get("validation"))
    change_zones = _as_list(context.get("change_zones"))
    territories = _as_list(context.get("territories"))
    passed = str(validation.get("outcome") or "failed") == "passed"

    failure = _as_dict(context.get("analysis_failure"))
    if passed:
        summary_text = _first_text(
            analysis.get("summary_text"),
            visualization.get("summary_text"),
            context.get("summary_text"),
            context.get("analysis_error"),
            f"Анализ завершён: зон изменений — {len(change_zones)}.",
        )
        explanation_text = _first_text(
            analysis.get("explanation_text"),
            visualization.get("explanation_text"),
            context.get("text_explanation"),
            context.get("analysis_error"),
            summary_text,
        )
    else:
        # Неудачный запуск не должен выдавать себя за успешный результат.
        reason = _first_text(
            failure.get("message"),
            context.get("analysis_error"),
            "причина не сохранена",
        )
        prefix = (
            "Технический сбой"
            if str(failure.get("category") or "") == "analysis_error"
            else "Результат не прошёл проверку"
        )
        summary_text = f"{prefix}: {reason}"
        explanation_text = summary_text

    raw_citations = analysis.get("citations", visualization.get("citations"))
    citations = _as_dict(raw_citations)
    if isinstance(raw_citations, list):
        citations = {"items": raw_citations}

    raw_sources = analysis.get(
        "sources_summary", visualization.get("sources_summary")
    )
    sources_summary = _as_dict(raw_sources)
    if isinstance(raw_sources, list):
        sources_summary = {"items": raw_sources}
    if not sources_summary:
        sources_summary = {}
    diagnostics = _as_dict(context.get("analysis_diagnostics"))
    if diagnostics:
        sources_summary["diagnostics"] = diagnostics
    sources_summary.setdefault("datasets", _as_dict(context.get("datasets")))

    mode = str(analysis.get("mode") or "single")
    if mode not in ("single", "combined"):
        mode = "single"
    territories_count = max(1, min(5, len(territories)))
    has_overlap = bool(analysis.get("has_overlap", False))
    raw_total_area = analysis.get("total_area_km2")
    total_area_km2 = (
        _as_dict(raw_total_area)
        if isinstance(raw_total_area, dict)
        else {
            "note": "сумма по территориям (с возможным пересечением)",
            "zones": len(change_zones),
        }
    )
    validation_outcome = "passed" if passed else "failed"

    existing = (
        await session.execute(
            select(AnalysisResult).where(
                AnalysisResult.run_id == run.id  # type: ignore[arg-type]
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        await _clear_territories(session, existing.id)
        existing.mode = mode
        existing.territories_count = territories_count
        existing.has_overlap = has_overlap
        existing.total_area_km2 = total_area_km2
        existing.summary_text = summary_text
        existing.explanation_text = explanation_text
        existing.citations = citations
        existing.sources_summary = sources_summary
        existing.validation_outcome = validation_outcome
        await session.flush()
        await _save_territories(session, existing, run, graph_result)
        return existing

    duplicate = (
        await session.execute(
            select(AnalysisResult).where(
                AnalysisResult.params_hash == run.params_hash  # type: ignore[arg-type]
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None and duplicate.validation_outcome == "passed":
        # Идемпотентный повтор: переиспользуем только успешный результат.
        run.reused_result_id = duplicate.id
        await session.flush()
        return duplicate

    # Повтор после неудачи не должен прятать новый расчёт за старым пустым
    # результатом. params_hash уникален, поэтому даём результату свой ключ.
    result_params_hash = run.params_hash
    if duplicate is not None:
        result_params_hash = f"{run.params_hash}#{run.id}"

    result_row = AnalysisResult(
        run_id=run.id,
        params_hash=result_params_hash,
        mode=mode,
        territories_count=territories_count,
        has_overlap=has_overlap,
        total_area_km2=total_area_km2,
        summary_text=summary_text,
        explanation_text=explanation_text,
        citations=citations,
        sources_summary=sources_summary,
        validation_outcome=validation_outcome,
    )
    session.add(result_row)
    await session.flush()
    await _save_territories(session, result_row, run, graph_result)
    return result_row


async def _clear_territories(
    session: AsyncSession,
    result_id: uuid.UUID,
) -> None:
    """Удаляет прежние территории/зоны результата (для повторного сохранения)."""
    territory_rows = (
        await session.execute(
            select(ResultTerritory).where(
                ResultTerritory.result_id == result_id  # type: ignore[arg-type]
            )
        )
    ).scalars().all()
    for territory in territory_rows:
        # ChangeZone удаляются каскадом на уровне БД (ON DELETE CASCADE).
        await session.delete(territory)
    await session.flush()


def _zone_geometry(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Возвращает GeoJSON-геометрию зоны, если она задана."""
    geometry = zone.get("geometry")
    if isinstance(geometry, dict) and geometry.get("coordinates"):
        return geometry
    return None


def _zone_geom_expr(zone: dict[str, Any]) -> Any:
    """SQL-выражение PostGIS: валидный MultiPolygon SRID 4326 из GeoJSON зоны."""
    geometry = _zone_geometry(zone)
    if geometry is None:
        raise ValueError("У зоны отсутствует GeoJSON-геометрия")
    return func.ST_Multi(
        func.ST_CollectionExtract(
            func.ST_MakeValid(
                func.ST_SetSRID(
                    func.ST_GeomFromGeoJSON(json.dumps(geometry)),
                    4326,
                )
            ),
            3,
        )
    )


def _period_dates(graph_result: dict[str, Any]) -> tuple[date, date]:
    """Даты периода анализа из состояния графа (fallback — сегодня)."""
    context = _as_dict(graph_result.get("context"))
    period = _as_dict(context.get("period"))

    def _parse(value: object) -> date | None:
        if isinstance(value, str):
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                return None
        return None

    today = date.today()
    start = _parse(period.get("start")) or today
    end = _parse(period.get("end")) or today
    if start > end:
        start, end = end, start
    return start, end


_MAX_ZONES_PER_STATEMENT = 5000
# Допуск упрощения витринной геометрии для карты (как в /zones).
_DISPLAY_TOLERANCE_DEG = 0.0002

_INSERT_TEMP_ZONES_SQL = (
    "INSERT INTO {table} (change_class, geom) "
    "SELECT item->>'change_class', "
    "ST_SetSRID(ST_GeomFromGeoJSON(item->'geometry'), 4326) "
    "FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item"
)
_INSERT_STORED_ZONES_SQL = """
INSERT INTO change_zone (
    id, result_territory_id, change_class, geom, display_geom, area_m2, area_km2,
    period_start, period_end, cleaned, created_at
)
SELECT
    gen_random_uuid(), :territory_id, change_class, valid_geom,
    ST_Multi(ST_SimplifyPreserveTopology(valid_geom, :tolerance)),
    ST_Area(valid_geom::geography), ST_Area(valid_geom::geography) / 1000000.0,
    :period_start, :period_end, true, now()
FROM (
    SELECT change_class,
           CASE
               WHEN ST_IsValid(geom) THEN ST_Multi(geom)
               ELSE ST_Multi(ST_CollectionExtract(ST_MakeValid(geom), 3))
           END AS valid_geom
    FROM {table}
) prepared
WHERE NOT ST_IsEmpty(valid_geom)
"""
_ZONE_STATS_SQL = """
SELECT change_class, coalesce(sum(area_m2), 0) AS area_m2,
       coalesce(sum(ST_NumGeometries(geom)), 0) AS components
FROM change_zone
WHERE result_territory_id = :territory_id
GROUP BY change_class
"""
# Перекрытия окон участков: только там возможен двойной учёт площади.
# Область ограничивается bbox территории: зоны обрезаны маской AOI, за его
# пределами площади нет, а охваты сцен выходят за bbox заметно шире.
_CHUNK_OVERLAPS_SQL = """
WITH extents AS (
    SELECT row_number() OVER () AS position,
           ST_MakeEnvelope(
               (item->>'west')::float8, (item->>'south')::float8,
               (item->>'east')::float8, (item->>'north')::float8, 4326
           ) AS box
    FROM jsonb_array_elements(CAST(:extents AS jsonb)) AS item
), shared AS (
    SELECT ST_Union(ST_Intersection(a.box, b.box)) AS geom
    FROM extents a
    JOIN extents b ON a.position < b.position AND a.box && b.box
    HAVING count(*) > 0
)
SELECT ST_AsText(
    ST_Intersection(
        geom,
        ST_MakeEnvelope(:west, :south, :east, :north, 4326)
    )
)
FROM shared
"""


async def _insert_zones_bulk(
    session: AsyncSession,
    *,
    territory_id: uuid.UUID,
    zones: list[dict[str, Any]],
    period_start: date,
    period_end: date,
) -> dict[str, Any]:
    """Сохраняет зоны пакетно — без ST_Union и без построчных INSERT.

    Каждая зона Analyst хранится отдельной строкой: геометрия валидна по
    построению (полигонализация с 4-связностью), компоненты и малые зоны не
    теряются. ``ST_Union`` по десяткам тысяч полигонов занимал минуты (Москва:
    69 263 компоненты — 249 с на один проход) и не менял покрытие.

    Записи уходят одним JSON-массивом на пакет (вместо executemany по строке).
    Площадь считается ``ST_Area(geography)`` по каждой зоне, витринная
    (упрощённая) копия — один раз здесь, чтобы карта не считала simplify на
    запросе.

    Returns:
        ``{"components": int, "area_m2": {class: Decimal}}`` — число зон и
        площади классов (м²) для статистики территории.
    """
    payload: list[dict[str, Any]] = []
    for zone in zones:
        geometry = _zone_geometry(zone)
        change_class = str(zone.get("change_class") or "")
        if geometry is None or change_class not in ("retained", "lost", "new"):
            continue
        payload.append({"change_class": change_class, "geometry": geometry})
    if not payload:
        return {"components": 0, "area_m2": {}}

    table = f"tmp_zones_{uuid.uuid4().hex}"
    await session.execute(
        text(
            f"CREATE TEMP TABLE {table} "
            "(change_class text, geom geometry(Geometry, 4326)) ON COMMIT DROP"
        )
    )
    insert_sql = text(_INSERT_TEMP_ZONES_SQL.format(table=table))
    for start in range(0, len(payload), _MAX_ZONES_PER_STATEMENT):
        batch = payload[start : start + _MAX_ZONES_PER_STATEMENT]
        await session.execute(
            insert_sql,
            {"payload": json.dumps(batch, separators=(",", ":"))},
        )

    await session.execute(
        text(_INSERT_STORED_ZONES_SQL.format(table=table)),
        {
            "territory_id": territory_id,
            "period_start": period_start,
            "period_end": period_end,
            "tolerance": _DISPLAY_TOLERANCE_DEG,
        },
    )
    await session.execute(text(f"DROP TABLE IF EXISTS {table}"))

    stats = (
        await session.execute(
            text(_ZONE_STATS_SQL), {"territory_id": territory_id}
        )
    ).all()
    components = 0
    area_m2: dict[str, Decimal] = {}
    for row in stats:
        components += int(row.components or 0)
        area_m2[str(row.change_class)] = Decimal(str(row.area_m2 or 0))
    return {"components": components, "area_m2": area_m2}


def _bbox(raw: object) -> list[float] | None:
    """Возвращает bbox территории (west, south, east, north) или None."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        return [float(value) for value in raw]
    except (TypeError, ValueError):
        return None


def _chunk_extents(raw: object) -> list[dict[str, Any]]:
    """Охваты растра участков (lon/lat bbox) для поиска перекрытий.

    Окна участков перекрываются на десятки пикселей (окно чтения сцен шире
    bbox), поэтому площади классов нужно считать с дедупликацией перекрытий.
    Некорректные значения пропускаются.
    """
    extents: list[dict[str, Any]] = []
    for item in _as_list(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            continue
        try:
            west, south, east, north = (float(value) for value in item)
        except (TypeError, ValueError):
            continue
        extents.append({"west": west, "south": south, "east": east, "north": north})
    return extents


async def _class_areas_km2(
    session: AsyncSession,
    *,
    territory_id: uuid.UUID,
    stored: dict[str, Any],
    chunk_extents: list[dict[str, Any]],
    aoi_bbox: list[float] | None,
) -> dict[str, Decimal]:
    """Площади классов территории в км² без полного ST_Union.

    Сумма площадей строк завышена там, где охваты участков перекрываются
    (Москва: +3.8%). Перекрытия возможны только внутри пересечений охватов,
    поэтому площадь класса считается как
    ``сумма зон вне перекрытий + объединение зон внутри перекрытий``: дедупликация
    выполняется только для узких полос на швах участков, а не для всего набора.
    """
    classes = ("retained", "lost", "new")
    stored_area = _as_dict(stored.get("area_m2"))
    if not stored_area:
        return await _class_areas_union(session, territory_id)

    overlaps_wkt = ""
    if len(chunk_extents) > 1 and aoi_bbox is not None and len(aoi_bbox) == 4:
        overlaps_wkt = str(
            await session.scalar(
                text(_CHUNK_OVERLAPS_SQL),
                {
                    "extents": json.dumps(
                        chunk_extents, separators=(",", ":")
                    ),
                    "west": float(aoi_bbox[0]),
                    "south": float(aoi_bbox[1]),
                    "east": float(aoi_bbox[2]),
                    "north": float(aoi_bbox[3]),
                },
            )
            or ""
        )
    if not overlaps_wkt:
        return {
            change_class: Decimal(str(stored_area.get(change_class, 0)))
            / Decimal(1000000)
            for change_class in classes
        }

    areas: dict[str, Decimal] = {}
    overlap_geom = func.ST_GeomFromText(overlaps_wkt, 4326)
    for change_class in classes:
        outside_union = func.ST_Multi(
            func.ST_CollectionExtract(
                func.ST_MakeValid(func.ST_Union(ChangeZone.geom)), 3
            )
        )
        in_overlap = func.ST_Intersects(ChangeZone.geom, overlap_geom)
        outside = await session.scalar(
            select(func.coalesce(func.sum(ChangeZone.area_m2), 0)).where(
                ChangeZone.result_territory_id == territory_id,  # type: ignore[arg-type]
                ChangeZone.change_class == change_class,  # type: ignore[arg-type]
                func.not_(in_overlap),
            )
        )
        overlap_area = await session.scalar(
            select(
                func.coalesce(
                    func.ST_Area(outside_union.cast(Geography)), 0
                )
            ).where(
                ChangeZone.result_territory_id == territory_id,  # type: ignore[arg-type]
                ChangeZone.change_class == change_class,  # type: ignore[arg-type]
                in_overlap,
            )
        )
        total = Decimal(str(outside or 0)) + Decimal(str(overlap_area or 0))
        areas[change_class] = total / Decimal(1000000)
    return areas


async def _class_areas_union(
    session: AsyncSession,
    territory_id: uuid.UUID,
) -> dict[str, Decimal]:
    """Резервный путь: площади по объединению геометрий (для старых данных)."""
    classes = ("retained", "lost", "new")
    areas: dict[str, Decimal] = {}
    for change_class in classes:
        union_geom = func.ST_Multi(
            func.ST_CollectionExtract(
                func.ST_MakeValid(func.ST_Union(ChangeZone.geom)),
                3,
            )
        )
        area_value = await session.scalar(
            select(
                func.coalesce(
                    func.ST_Area(union_geom.cast(Geography)) / 1000000.0,
                    0,
                )
            ).where(
                ChangeZone.result_territory_id == territory_id,  # type: ignore[arg-type]
                ChangeZone.change_class == change_class,  # type: ignore[arg-type]
            )
        )
        areas[change_class] = Decimal(str(area_value or 0))
    return areas


async def _save_territories(
    session: AsyncSession,
    result_row: AnalysisResult,
    run: AnalysisRun,
    graph_result: dict[str, Any],
) -> None:
    """Сохраняет территории и зоны изменений (геометрия — через PostGIS)."""
    context = _as_dict(graph_result.get("context"))
    raw_zones = _as_list(context.get("change_zones"))
    zones = [zone for zone in raw_zones if isinstance(zone, dict)]
    if not zones:
        return

    period_start, period_end = _period_dates(graph_result)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for zone in zones:
        name = str(zone.get("territory_name") or "Москва")
        grouped.setdefault(name, []).append(zone)

    total_area = Decimal("0")
    zones_count = 0
    chunk_extents = _chunk_extents(context.get("chunk_extents"))
    raw_aoi_geometry = context.get("aoi_geometry")
    aoi_geometry = (
        raw_aoi_geometry
        if isinstance(raw_aoi_geometry, dict)
        and raw_aoi_geometry.get("coordinates")
        else None
    )
    for position, (name, group) in enumerate(list(grouped.items())[:5], start=1):
        zone_with_geometry = next(
            (zone for zone in group if _zone_geometry(zone) is not None), None
        )
        if zone_with_geometry is None:
            continue

        aoi_expr = (
            _zone_geom_expr({"geometry": aoi_geometry})
            if aoi_geometry is not None
            else _zone_geom_expr(zone_with_geometry)
        )
        aoi = AreaOfInterest(
            name=name,
            name_source="generated",
            aoi_type="admin",
            boundary=aoi_expr,
            validity_fixed=True,
            area_km2=Decimal("0"),
        )
        session.add(aoi)
        await session.flush()
        aoi_area = (
            await session.execute(
                select(
                    func.ST_Area(cast(aoi_expr, Geography)) / 1000000.0
                )
            )
        ).scalar()
        if aoi_area is not None:
            aoi.area_km2 = Decimal(str(aoi_area))
            await session.flush()

        territory = ResultTerritory(
            result_id=result_row.id,
            aoi_id=aoi.id,
            position=position,
            territory_name=name,
            retained_area_km2=Decimal("0"),
            lost_area_km2=Decimal("0"),
            new_area_km2=Decimal("0"),
            source_run_id=run.id,
        )
        session.add(territory)
        await session.flush()

        inserted = await _insert_zones_bulk(
            session,
            territory_id=territory.id,
            zones=group,
            period_start=period_start,
            period_end=period_end,
        )
        zones_count += int(inserted["components"])

        area_by_class = await _class_areas_km2(
            session,
            territory_id=territory.id,
            stored=inserted,
            chunk_extents=chunk_extents,
            aoi_bbox=_bbox(context.get("bbox")),
        )

        territory.retained_area_km2 = area_by_class["retained"]
        territory.lost_area_km2 = area_by_class["lost"]
        territory.new_area_km2 = area_by_class["new"]
        territory_total = sum(area_by_class.values(), Decimal("0"))
        aoi.area_km2 = territory_total
        total_area += territory_total
        await session.flush()

    result_row.territories_count = max(1, min(5, len(grouped)))
    result_row.total_area_km2 = {
        "total_km2": float(total_area),
        "note": "сумма по территориям (с возможным пересечением)",
        "zones": zones_count,
    }
    await session.flush()