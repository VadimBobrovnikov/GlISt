# Эксперимент v2 (100 запросов): как воспроизвести

Каталог содержит выборку, раннеры, сырые ответы, метрики и отчёт.
Подробные результаты — `report.md`, метрики — `metrics.json`.

```powershell
# сервисы
docker compose up -d

# 1. выборка (эталоны заданы заранее в evaluation/test_cases.json)
uv run --project backend python evaluation/experiment_v2/build_cases.py

# 2. интерпретация: 60 валидных + 10 некорректных (без растров)
$env:PYTHONPATH='backend/src'
uv run --project backend python evaluation/experiment_v2/run_interpretation.py --minutes 14 --concurrency 3 --sample 6

# 3. сквозные анализы (forceRecompute=true), малые → средние → крупные
uv run --project backend python evaluation/experiment_v2/run_e2e.py --minutes 43 --concurrency 2

# 4. метрики и графики
uv run --project backend python evaluation/experiment_v2/compute_metrics_v2.py
uv run --project backend python evaluation/experiment_v2/make_charts_v2.py
```

Замечания по окружению (Windows):

* API опрашивается по `http://127.0.0.1:8000/api/v1` — системный прокси
  (`127.0.0.1:10809`) перехватывает запросы к `localhost`, поэтому в скриптах
  стоит `trust_env=False` и явный IP.
* `OLLAMA_BASE_URL=http://127.0.0.1:11434` для вызовов LLM из host-процесса;
  в контейнерах воркера этот адрес задан как `host.docker.internal:11434`.
* интерпретация сохраняется в `interpretation_raw.jsonl` только в конце
  прогона; при жёстком лимите времени добор фаз выполняют
  `run_resolve_only.py` и `run_researcher_retry.py`.
