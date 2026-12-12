"""Force-recompute и версия алгоритма в params_hash."""

from __future__ import annotations

from glist.scenarios import version


def _hash(**overrides: object) -> str:
    params: dict[str, object] = {
        "analysis_type": "vegetation_change",
        "query_text": "зелёные зоны Москвы",
        "parent_query_id": "",
        "mode": "",
        "territory": {"name": "Москва", "bbox": [37.3, 55.5, 37.9, 56.0]},
        "settings_hash": "default_settings_hash",
        "llm_model": "gpt-4o-mini",
        "seed": 42,
        "force_recompute": False,
    }
    params.update(overrides)
    return version.build_params_hash(**params)  # type: ignore[arg-type]


def test_hash_is_deterministic() -> None:
    assert _hash() == _hash()


def test_force_recompute_changes_hash() -> None:
    normal = _hash()
    forced = _hash(force_recompute=True, force_nonce="nonce-1")
    assert forced != normal


def test_territory_and_settings_change_hash() -> None:
    base = _hash()
    assert _hash(territory={"name": "Тверской район"}) != base
    assert _hash(settings_hash="other") != base
    assert _hash(mode="combined") != base


def test_algorithm_version_change_invalidates_cache(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    before = _hash()
    monkeypatch.setattr(version, "ALGORITHM_VERSION", "next-version")
    assert _hash() != before
