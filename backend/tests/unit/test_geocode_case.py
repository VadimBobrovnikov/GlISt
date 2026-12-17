"""Регрессия геокодирования: падежные формы топонимов.

Nominatim на «Москвы»/«Санкт-Петербурга»/«Приморском районе» возвращает
посторонние объекты (канал, вуз, офисы), поэтому геокодер обязан
детерминированно пробовать именительный падеж. Тесты не ходят в сеть и БД:
_fetch_nominatim и кэш подменяются.
"""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from glist.tools import geocode


def _osm_city(
    name: str, display: str, bbox: tuple[float, float, float, float]
) -> dict[str, Any]:
    west, south, east, north = bbox
    return {
        "name": name,
        "display_name": display,
        "addresstype": "city",
        "type": "city",
        "class": "place",
        "boundingbox": [str(south), str(north), str(west), str(east)],
        "lat": str((south + north) / 2),
        "lon": str((west + east) / 2),
        "geojson": {
            "type": "Polygon",
            "coordinates": [
                [
                    [west, south],
                    [east, south],
                    [east, north],
                    [west, north],
                    [west, south],
                ]
            ],
        },
    }


def _osm_district(
    name: str, display: str, bbox: tuple[float, float, float, float]
) -> dict[str, Any]:
    item = _osm_city(name, display, bbox)
    item["addresstype"] = "district"
    item["type"] = "administrative"
    item["class"] = "boundary"
    return item


def _osm_junk(name: str, display: str) -> dict[str, Any]:
    return {
        "name": name,
        "display_name": display,
        "addresstype": "office",
        "type": "office",
        "class": "office",
        "boundingbox": ["55.7", "55.8", "37.5", "37.6"],
        "lat": "55.75",
        "lon": "37.55",
        "geojson": None,
    }


@contextlib.asynccontextmanager
async def _no_db():  # type: ignore[no-untyped-def]
    raise RuntimeError("unit test without database")
    yield  # pragma: no cover


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(geocode, "get_session_ctx", _no_db)


MOSCOW = _osm_city("Москва", "Москва, Россия", (37.2, 55.5, 37.9, 56.0))
SPB = _osm_city(
    "Санкт-Петербург", "Санкт-Петербург, Россия", (30.1, 59.7, 30.6, 60.1)
)
PRIMORSKY = _osm_district(
    "Приморский район",
    "Приморский район, Санкт-Петербург, Россия",
    (30.0, 59.9, 30.4, 60.1),
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Москвы", "Москва"),
        ("Санкт-Петербурга", "Санкт-Петербург"),
        ("Казани", "Казань"),
        ("Приморском районе", "Приморский район"),
        ("Тверского района", "Тверской район"),
        ("Кировском районе", "Кировский район"),
        ("микрорайоне Сокол", "микрорайон Сокол"),
    ],
)
def test_toponym_variants_cover_cases(raw: str, expected: str) -> None:
    """Для падежных форм строится вариант в именительном падеже."""
    assert expected in geocode.toponym_variants(raw)


def test_toponym_variants_keep_invariant_names() -> None:
    """Несклоняемые названия не получают искажённых вариантов."""
    assert geocode.toponym_variants("метро Девяткино") == []
    assert all(variant != "Сочь" for variant in geocode.toponym_variants("Сочи"))


@pytest.mark.asyncio
async def test_genitive_city_is_resolved_via_nominative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Москвы» → исходный запрос даёт мусор, затем «Москва» находит город."""
    queries: list[str] = []

    async def fake_fetch(query: str) -> list[Any] | None:
        queries.append(query)
        if query == "Москва":
            return [MOSCOW]
        return [_osm_junk("Канал имени Москвы", "Канал имени Москвы")]

    monkeypatch.setattr(geocode, "_fetch_nominatim", fake_fetch)
    payload = await geocode.geocode_territory("Москвы", object_type="city", use_cache=False)
    assert payload is not None
    assert payload["name"] == "Москва"
    assert queries[0] == "Москвы"
    assert "Москва" in queries


@pytest.mark.asyncio
async def test_genitive_city_without_match_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Если подходящего объекта нет, город не подменяется мусорным кандидатом."""

    async def fake_fetch(query: str) -> list[Any] | None:
        return [_osm_junk("Парк 850-летия Москвы", "Парк 850-летия Москвы")]

    monkeypatch.setattr(geocode, "_fetch_nominatim", fake_fetch)
    payload = await geocode.geocode_territory("Москвы", object_type="city", use_cache=False)
    assert payload is None


@pytest.mark.asyncio
async def test_district_genitive_with_parent_city(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Приморском районе» + «Санкт-Петербурга» → район, а не город."""
    queries: list[str] = []

    async def fake_fetch(query: str) -> list[Any] | None:
        queries.append(query)
        if query.startswith("Санкт-Петербург"):
            return [SPB]
        if query.startswith("Приморск") and "Санкт-Петербург" in query:
            return [PRIMORSKY]
        return None

    monkeypatch.setattr(geocode, "_fetch_nominatim", fake_fetch)
    payload = await geocode.geocode_territory(
        "Приморском районе",
        parent="Санкт-Петербурга",
        object_type="district",
        use_cache=False,
    )
    assert payload is not None
    assert payload["kind"] == "district"
    assert "Санкт-Петербург" in payload["displayName"]
    assert any("Петербург" in query for query in queries), queries


@pytest.mark.asyncio
async def test_district_request_is_not_replaced_by_city(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Запрос района не должен молча вернуть весь город."""

    async def fake_fetch(query: str) -> list[Any] | None:
        return [SPB]

    monkeypatch.setattr(geocode, "_fetch_nominatim", fake_fetch)
    payload = await geocode.geocode_territory(
        "Приморском районе",
        parent="Санкт-Петербург",
        object_type="district",
        use_cache=False,
    )
    assert payload is None



TULA = _osm_city("Тулун", "Тулун, Иркутская область, Россия", (100.5, 54.5, 100.7, 54.7))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Тулуне", "Тулун"),
        ("Якутске", "Якутск"),
        ("Ханты-Мансийске", "Ханты-Мансийск"),
        ("Москве", "Москва"),
        ("Симферополе", "Симферополь"),
        ("Абакане", "Абакан"),
        ("Ленинском", "Ленинский"),
    ],
)
def test_prepositional_forms_get_nominative_variants(raw: str, expected: str) -> None:
    """Предложный падеж («-е») даёт варианты именительного падежа."""
    assert expected in geocode.toponym_variants(raw)


@pytest.mark.asyncio
async def test_prepositional_city_is_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Тулуне» находит город Тулун через детерминированный вариант «Тулун»."""
    queries: list[str] = []

    async def fake_fetch(query: str) -> list[Any] | None:
        queries.append(query)
        if query == "Тулун":
            return [TULA]
        return None

    monkeypatch.setattr(geocode, "_fetch_nominatim", fake_fetch)
    payload = await geocode.geocode_territory("Тулуне", object_type="city", use_cache=False)
    assert payload is not None
    assert payload["name"] == "Тулун"
    assert "Тулун" in queries

