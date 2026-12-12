"""Версии алгоритмов и параметров кэширования результатов анализа.

``params_hash`` должен меняться при изменении алгоритма/конфигурации, иначе
эксперимент может переиспользовать результат, посчитанный старой версией.
Версию повышайте при любом изменении спектральных порогов, композитинга,
выбора сцен или формата результата.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

#: Версия геопространственного алгоритма и правил выбора сцен.
ALGORITHM_VERSION = "2026.12.1"
#: Версия схемы кэша/формата params_hash.
CACHE_SCHEMA_VERSION = "v2"


def build_params_hash(
    *,
    analysis_type: str,
    query_text: str,
    parent_query_id: str,
    mode: str,
    territory: dict[str, Any] | None,
    settings_hash: str,
    llm_model: str,
    seed: int,
    force_recompute: bool,
    force_nonce: str | None = None,
    ndvi_threshold: float = 0.25,
    min_area_m2: float = 1000.0,
) -> str:
    """Строит детерминированный хэш параметров запуска.

    При ``force_recompute=True`` добавляется одноразовый nonce: запуск никогда
    не переиспользует старый результат и не может быть переиспользован сам.
    """
    payload: dict[str, Any] = {
        "algorithmVersion": ALGORITHM_VERSION,
        "cacheSchemaVersion": CACHE_SCHEMA_VERSION,
        "analysisType": analysis_type,
        "queryText": query_text,
        "parentQueryId": parent_query_id,
        "mode": mode,
        "territory": territory,
        "settingsHash": settings_hash,
        "llmModel": llm_model,
        "seed": seed,
        "ndviThreshold": ndvi_threshold,
        "minAreaM2": min_area_m2,
        "forceRecompute": force_recompute,
        "forceNonce": force_nonce if force_recompute else None,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
