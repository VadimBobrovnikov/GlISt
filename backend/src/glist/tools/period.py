"""Детерминированный разбор периода из текста запроса.

Поддерживаются явные диапазоны (ISO, dd.mm.yyyy, «1 июня 2019 по 31 августа
2023», годы «с 2018 по 2024»), одиночные даты событий, месяцы/годы и
относительные периоды («за последние 3 года», «за 5 лет», «за последний год»).

Функции чистые (без сети и LLM), поэтому используются и как резервный механизм,
и как приоритетный источник для явно указанных дат.
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

EARLIEST_YEAR = 2015

_MONTHS: dict[str, int] = {
    "январь": 1, "января": 1,
    "февраль": 2, "февраля": 2,
    "март": 3, "марта": 3,
    "апрель": 4, "апреля": 4,
    "май": 5, "мая": 5,
    "июнь": 6, "июня": 6,
    "июль": 7, "июля": 7,
    "август": 8, "августа": 8,
    "сентябрь": 9, "сентября": 9,
    "октябрь": 10, "октября": 10,
    "ноябрь": 11, "ноября": 11,
    "декабрь": 12, "декабря": 12,
}
_MONTH_PATTERN = "|".join(sorted(_MONTHS, key=len, reverse=True))

_DATE_ISO = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
_DATE_DOT = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
_DATE_TEXT = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_PATTERN})\s+(20\d{{2}})")
_MONTH_YEAR = re.compile(rf"\b({_MONTH_PATTERN})\s+(20\d{{2}})")
_YEAR = re.compile(r"\b(20\d{2})\b")
_RELATIVE = re.compile(
    r"за\s+(?:последн\w+\s+|прошедш\w+\s+)?(\d{1,2})?\s*"
    r"(год|года|лет|месяц|месяца|месяцев|полгода|полугодие)",
)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _clamp(value: date, today: date) -> date | None:
    lower = date(EARLIEST_YEAR, 1, 1)
    if value < lower:
        return lower
    if value > today:
        return today
    return value



def _dates_in_text(text: str) -> list[tuple[int, int, date]]:
    """Все даты текста с позицией и точностью (день/месяц/год)."""
    found: list[tuple[int, int, date, int, int]] = []
    for match in _DATE_ISO.finditer(text):
        value = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if value is not None:
            found.append((match.start(), match.end(), value, 3, 1))
    for match in _DATE_DOT.finditer(text):
        value = _safe_date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
        if value is not None:
            found.append((match.start(), match.end(), value, 3, 2))
    for match in _DATE_TEXT.finditer(text):
        month = _MONTHS.get(match.group(2))
        if month is not None:
            value = _safe_date(int(match.group(3)), month, int(match.group(1)))
            if value is not None:
                found.append((match.start(), match.end(), value, 3, 3))
    for match in _MONTH_YEAR.finditer(text):
        if any(item[0] <= match.start() < item[1] for item in found):
            continue
        month = _MONTHS.get(match.group(1))
        year = int(match.group(2))
        if month is not None:
            found.append((match.start(), match.end(), date(year, month, 1), 2, 4))
            last_day = calendar.monthrange(year, month)[1]
            found.append((match.end(), match.end(), date(year, month, last_day), 2, 5))
    for match in _YEAR.finditer(text):
        if any(item[0] <= match.start() < item[1] for item in found):
            continue
        year = int(match.group(1))
        found.append((match.start(), match.end(), date(year, 1, 1), 1, 6))
        found.append((match.end(), match.end(), date(year, 12, 31), 1, 7))
    found.sort(key=lambda item: (item[0], item[3], item[4]))
    return [(start, end, value) for start, end, value, _, _ in found]


def parse_period(text: str, today: date | None = None) -> dict[str, Any]:
    """Разбирает запрошенный период/дату события.

    ``kind``: ``relative`` (относительный), ``explicit`` (диапазон),
    ``event`` (одна дата) или ``None``, если период не найден.
    """
    current = today or datetime.now(UTC).date()
    normalized = (text or "").lower().replace("ё", "е")

    relative = _RELATIVE.search(normalized)
    if relative is not None:
        amount = int(relative.group(1)) if relative.group(1) else 1
        unit = relative.group(2)
        if unit.startswith("полугод") or unit == "полгода":
            days, years = 183, None
        elif unit.startswith("месяц"):
            days, years = 30 * max(1, amount), None
        else:
            days, years = 365 * max(1, amount), max(1, amount)
        start_value = _clamp(current - timedelta(days=days), current)
        return {
            "kind": "relative",
            "start": start_value.isoformat() if start_value else None,
            "end": current.isoformat(),
            "event_date": None,
            "years": years,
        }

    dates = _dates_in_text(normalized)
    if not dates:
        return {"kind": None, "start": None, "end": None, "event_date": None, "years": None}

    first = dates[0][2]
    last = dates[-1][2]
    between = normalized[dates[0][1] : dates[-1][0]] if len(dates) >= 2 else ""
    has_range = len(dates) >= 2 and (
        re.search(r"\b(по|до|между|и)\b|[–—-]", between) is not None
    )
    if has_range and first <= last:
        start_value = _clamp(first, current)
        end_value = _clamp(last, current)
        if start_value is not None and end_value is not None:
            return {
                "kind": "explicit",
                "start": start_value.isoformat(),
                "end": end_value.isoformat(),
                "event_date": None,
                "years": None,
            }

    if len(dates) == 1 or first == last:
        single = _clamp(first, current)
        if single is not None:
            return {
                "kind": "event",
                "start": single.isoformat(),
                "end": single.isoformat(),
                "event_date": single.isoformat(),
                "years": None,
            }
    if (
        len(dates) == 2
        and first.year == last.year
        and (first.month, first.day) == (1, 1)
        and (last.month, last.day) == (12, 31)
    ):
        # Год без диапазона: «в 2023 году» → 2023-01-01…2023-12-31.
        start_value = _clamp(first, current)
        end_value = _clamp(last, current)
        if start_value is not None and end_value is not None:
            return {
                "kind": "explicit",
                "start": start_value.isoformat(),
                "end": end_value.isoformat(),
                "event_date": None,
                "years": None,
            }
    return {"kind": None, "start": None, "end": None, "event_date": None, "years": None}
