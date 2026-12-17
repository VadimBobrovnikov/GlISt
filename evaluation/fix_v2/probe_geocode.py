"""Диагностика: что геокодер возвращает для района и падежных форм."""

from __future__ import annotations

import asyncio
import json

from glist.tools.geocode import geocode_territory, toponym_variants


async def main() -> None:
    print("variants Тулуне:", toponym_variants("Тулуне"))
    print("variants Москве:", toponym_variants("Москве"))
    print("variants Ханты-Мансийске:", toponym_variants("Ханты-Мансийске"))
    print("variants Симферополе:", toponym_variants("Симферополе"))
    for name, parent, kind in [
        ("Хамовники", "Москвы", "district"),
        ("Тулуне", None, "city"),
        ("Москве", None, "district"),
    ]:
        payload = await geocode_territory(name, parent=parent, object_type=kind, use_cache=False)
        if payload is None:
            print(name, "-> None", flush=True)
            continue
        bbox = payload.get("bbox")
        span = None
        if isinstance(bbox, list) and len(bbox) == 4:
            span = (round(float(bbox[2]) - float(bbox[0]), 3), round(float(bbox[3]) - float(bbox[1]), 3))
        print(
            name,
            "->",
            payload.get("name"),
            payload.get("kind"),
            "score",
            payload.get("score"),
            "span",
            span,
            "geo",
            payload.get("geometry", {}).get("type") if isinstance(payload.get("geometry"), dict) else None,
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
