@echo off
cd /d D:\glist
set "PATH=C:\Users\bvadi\.local\bin;%PATH%"
"C:\Users\bvadi\.local\bin\uv.exe" run --project backend python evaluation\run_evaluation.py --all --concurrency 1 --max-attempts 2 --case-timeout 900 --poll-interval 10 --exclude-ids VEG-12 > evaluation\run_all.out.log 2> evaluation\run_all.err.log
