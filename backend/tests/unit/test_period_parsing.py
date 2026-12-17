"""Детерминированный разбор периода: явные даты, события, годы, «за N лет».

Регрессия эксперимента v2: резервный путь (без LLM) не разбирал явные даты
вида «с 2019-06-01 по 2023-08-31» и подставлял «последние 5 лет», из-за чего
точность периода была 1,7%.
"""

from __future__ import annotations

from datetime import date

from glist.tools.period import parse_period

TODAY = date(2026, 12, 17)


def test_iso_range_is_explicit() -> None:
    parsed = parse_period(
        "Оцени изменение растительности в Твери с 2019-06-01 по 2023-08-31", TODAY
    )
    assert parsed["kind"] == "explicit"
    assert parsed["start"] == "2019-06-01"
    assert parsed["end"] == "2023-08-31"


def test_dotted_range_is_explicit() -> None:
    parsed = parse_period("Покажи изменение застройки с 01.06.2015 по 31.08.2020", TODAY)
    assert parsed["kind"] == "explicit"
    assert parsed["start"] == "2015-06-01"
    assert parsed["end"] == "2020-08-31"


def test_textual_month_range_is_explicit() -> None:
    parsed = parse_period("Оцени растительность с 1 июня 2019 по 31 августа 2023", TODAY)
    assert parsed["kind"] == "explicit"
    assert parsed["start"] == "2019-06-01"
    assert parsed["end"] == "2023-08-31"


def test_single_event_date() -> None:
    parsed = parse_period("Оцени зоны затопления в Тулуне 29 июня 2019 года", TODAY)
    assert parsed["kind"] == "event"
    assert parsed["event_date"] == "2019-06-29"
    assert parsed["start"] == parsed["end"] == "2019-06-29"


def test_year_range_is_explicit() -> None:
    parsed = parse_period("Что изменилось в Казани с 2018 по 2024 год?", TODAY)
    assert parsed["kind"] == "explicit"
    assert parsed["start"] == "2018-01-01"
    assert parsed["end"] == "2024-12-31"


def test_single_year_is_period() -> None:
    parsed = parse_period("Оцени качество воздуха в Москве за 2023 год", TODAY)
    assert parsed["start"] == "2023-01-01"
    assert parsed["end"] == "2023-12-31"


def test_relative_years_count_from_today() -> None:
    parsed = parse_period("Оцени изменение растительности в Твери за последние 3 года", TODAY)
    assert parsed["kind"] == "relative"
    assert parsed["end"] == "2026-12-17"
    assert parsed["start"] == "2023-12-18"


def test_relative_single_year() -> None:
    parsed = parse_period("Покажи изменение за последний год", TODAY)
    assert parsed["kind"] == "relative"
    assert parsed["start"] == "2025-12-17"


def test_future_date_is_clamped() -> None:
    parsed = parse_period("Оцени застройку с 2030-01-01 по 2031-08-31", TODAY)
    assert parsed["end"] == TODAY.isoformat()


def test_no_period_returns_none() -> None:
    parsed = parse_period("Покажи парки в Москве", TODAY)
    assert parsed["kind"] is None
    assert parsed["start"] is None
