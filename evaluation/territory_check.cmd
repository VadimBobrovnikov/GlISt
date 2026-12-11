@echo off
cd /d D:\glist
set "PATH=C:\Users\bvadi\.local\bin;%PATH%"
set PYTHONIOENCODING=utf-8
"C:\Users\bvadi\.local\bin\uv.exe" run --project backend python evaluation\territory_check.py > evaluation\territory_check.log 2>&1
