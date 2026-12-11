# Progress — GlISt evaluation

Updated: 2026-12-02 20:14 (локальное время)

## СТАТУС: ТЕСТИРОВАНИЕ ОСТАНОВЛЕНО

Остановлено по запросу пользователя. Прогон возобновляем с этой точки:
клиент пропускает кейсы с терминальным результатом в `raw_results.jsonl`.

## Где остановились

- Каталог: `evaluation/`
- Основной прогон: 23 записи в `raw_results.jsonl` (VEG-01…VEG-22, у VEG-13 две попытки)
- Пилот: `pilot_raw_results.jsonl` — 3 кейса (PILOT-01…03), сводка в `pilot_summary.json`
- Растительность обработана полностью (кроме исключённого VEG-12); застройка и затопления не начаты
- Статусы основного прогона: завершён 15, не прошёл проверку 5, ошибка 1,
  без терминального статуса 2 (таймауты VEG-12#1 и VEG-13#1)
- Территория: resolved 16, not_found 7
- Клиентский процесс (Docker `glist-eval`) остановлен
- Воркер `glist-worker-1` остановлен, чтобы прервать текущий анализ (VEG-23, парк Маяковского,
  run `cdf4fd2d-e536-47b3-91b0-a0420eb574e9`); api/postgres/redis работают

## Важные замечания по прогону

1. **VEG-12 исключён** (`--exclude-ids VEG-12`). Причина: бесконечный серверный цикл —
   агент повторяет «Район „Тверской район“ в „город Москва“ не найден», запуск не переходит
   в терминальный статус и блокирует последовательный воркер (`max_jobs=1`). Клиент записал
   таймаут (40 мин), job снят из очереди, кейс пропускается. Это дефект системы, а не тестовых данных.
2. Запуск в БД `0a0a63fc-65bc-49b6-a140-02a182f348ab` остался в статусе «в обработке» —
   артефакт снятого job; на `raw_results.jsonl` и метрики не влияет.
3. Прогон выполняется из detached-контейнера `glist-eval`, поэтому обрыв терминала его не прерывает.
4. Параметры прогона: `--concurrency 1 --max-attempts 2 --case-timeout 900 --poll-interval 10`.
5. Два ранних клиента были остановлены: дублирующие запуски переполняли очередь и давали
   ложные таймауты; после стабилизации работает ровно один клиент.

## Как продолжить

```powershell
# 1. Сервисы живы
docker compose up -d
Invoke-WebRequest http://localhost:8000/api/v1/health

# 2. Возобновить раннер (resume по raw_results.jsonl)
docker start glist-eval

#    Если контейнера нет — создать заново:
docker run -d --name glist-eval --network glist_default -v D:\glist:/work -w /work `
  -e PYTHONUNBUFFERED=1 -e EVAL_API_BASE=http://api:8000/api/v1 `
  --entrypoint sh glist-api:0.1.0 `
  -c "python evaluation/run_evaluation.py --all --concurrency 1 --max-attempts 2 --case-timeout 900 --poll-interval 10 --exclude-ids VEG-12 > evaluation/run_all.out.log 2>&1"

# 3. Прогресс
docker logs --tail 5 glist-eval
(Get-Content D:\glist\evaluation\raw_results.jsonl | Measure-Object -Line).Lines
```

## После завершения прогона

```powershell
uv run --project backend python evaluation/compute_metrics.py
uv run --project backend python evaluation/geospatial_validation.py --resume
uv run --project backend python evaluation/compute_metrics.py
```

Затем заполнить числами разделы 4–11 в `evaluation_report.md` и удалить контейнер:
`docker rm -f glist-eval`.

