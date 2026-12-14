@echo off
chcp 65001 >nul
title PYTHON_MT5 - AUTO DEMO SCALPER GLAUCIO (TRAVA FISICA DEMO_ONLY)
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

echo ===============================================================================
echo   AUTOMACAO SCALPER GLAUCIO (150 STOP / 100 ALVO / SEM BE / SEM CB STOPS)
echo   Se o MT5 estiver em conta REAL, a trava fisica DEMO_ONLY bloqueia na hora.
echo ===============================================================================
echo.
"%PY%" -u run_auto_demo_mt5.py --mode DEMO_ONLY --symbol WIN --contracts 1 --max-stops 0 --be-trigger 0 --be-offset 0 --expiry-min 15

pause
