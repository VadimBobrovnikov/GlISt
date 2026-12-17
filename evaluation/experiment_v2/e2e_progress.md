# Progress — GlISt evaluation

Updated: 2026-12-17T20:13:48.423289+00:00
Raw file: `e2e_raw.jsonl`

## Последний кейс

- case: E-FLD-03 (attempt 1)
- run_status: не прошёл проверку
- terminal: True
- wall_s: 129.013

## Восстановление

```powershell
uv run --project backend python evaluation/run_evaluation.py --all
uv run --project backend python evaluation/compute_metrics.py
```
